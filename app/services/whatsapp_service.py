"""Digiforest WhatsApp Business API — automatic invoice PDF delivery.

The PDF is always produced by the project's existing document engine
(``document_service.save_pdf``); this module only delivers that exact PDF
using the pre-approved ``invoicefinal`` template on ``POST /messages/template``.

Delivery is performed outside the billing request (see ``bills.py``) so a slow
or failing WhatsApp API never blocks or rolls back bill creation. Every attempt,
status and error is persisted in ``whatsapp_deliveries`` and the activity log.
"""
import base64
import hashlib
import json
import hmac
import logging
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx

from .. import config, database as db
from ..audit import log_activity
from ..utils import format_date, normalize_mobile, safe_filename, valid_mobile
from . import document_service

logger = logging.getLogger("wecare.whatsapp")

MAX_PDF_BYTES = 100 * 1024 * 1024  # WhatsApp document limit

_bill_locks: dict[str, threading.Lock] = {}
_bill_locks_guard = threading.Lock()


class WhatsAppAPIError(Exception):
    """Raised when Digiforest rejects or cannot be reached."""

    def __init__(self, message: str, status_code: int = 0, retryable: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


def _bill_lock(bill_id: str) -> threading.Lock:
    with _bill_locks_guard:
        return _bill_locks.setdefault(str(bill_id), threading.Lock())


def invoice_doc_type(bill: dict) -> str:
    """Exact document type used by the existing PDF button on the bill page."""
    bill_type = str(bill.get("bill_type", "service")).lower()
    if bill_type == "service":
        return "service_invoice"
    if bill_type == "equipment":
        return "equipment_invoice"
    return "combined_invoice"


def invoice_filename(bill: dict) -> str:
    name = safe_filename(f"Invoice_{bill.get('bill_number', bill.get('bill_id', 'invoice'))}.pdf")
    return name if name.lower().endswith(".pdf") else name + ".pdf"


def pdf_access_token(bill_id: str) -> str:
    """Unguessable token for the public PDF media URL (no credentials exposed)."""
    return hmac.new(
        config.SECRET_KEY.encode("utf-8"),
        f"wecare-invoice-pdf:{bill_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_pdf_access_token(bill_id: str, token: str) -> bool:
    return hmac.compare_digest(pdf_access_token(str(bill_id)), str(token or ""))


def public_pdf_url(bill_id: str) -> str:
    """HTTPS URL from which Digiforest/Meta can fetch the generated PDF."""
    base = config.DIGIFOREST_PUBLIC_BASE_URL
    if not base or not base.lower().startswith("https://"):
        return ""
    return f"{base}/whatsapp/invoice-pdf/{bill_id}/{pdf_access_token(bill_id)}"


def effective_pdf_mode() -> str:
    mode = config.DIGIFOREST_PDF_MODE
    if mode in ("url", "data_uri"):
        return mode
    return "url" if config.DIGIFOREST_PUBLIC_BASE_URL.lower().startswith("https://") else "data_uri"


def recipient_phone(mobile: str) -> str:
    """Convert the patient's validated registered mobile to E.164."""
    digits = normalize_mobile(mobile)
    if len(digits) != 10:
        return ""
    cc = "".join(ch for ch in str(config.DIGIFOREST_COUNTRY_CODE or "91") if ch.isdigit()).lstrip("0")
    return ("+" if config.DIGIFOREST_PHONE_FORMAT != "digits" else "") + cc + digits


def format_amount(value: object) -> str:
    """Total without the currency symbol, matching the template sample ("5000")."""
    try:
        amount = float(value or 0)
    except (TypeError, ValueError):
        amount = 0.0
    return f"{amount:.0f}" if amount == int(amount) else f"{amount:.2f}"


def payment_status_label(bill: dict) -> str:
    """Patient-facing wording for ``{{5}}`` Payment Status."""
    status = str(bill.get("status", "") or "Pending").strip()
    return {"Partial": "Partially Paid", "Canceled": "Cancelled", "Cancelled": "Cancelled"}.get(status, status) or "Pending"


def template_variables(bill: dict, patient: dict) -> list[str]:
    """Body variables for ``invoicefinal`` in exact {{1}}..{{5}} order."""
    return [
        str(patient.get("patient_name", "")).strip(),                        # {{1}} Patient Name
        str(bill.get("bill_number", "")).strip(),                            # {{2}} Invoice Number
        format_date(bill.get("bill_date", "")),                              # {{3}} Invoice Date
        format_amount(bill.get("grand_total", 0)),                           # {{4}} Total Amount
        payment_status_label(bill),                                          # {{5}} Payment Status
    ]


def build_template_payload(phone: str, variables: list[str], pdf_reference: str, filename: str) -> dict:
    """Cloud API components payload for POST /messages/template.

    The DOCUMENT header attaches the exact invoice PDF; the BODY component
    supplies the five ``invoicefinal`` variables, so one message carries both.
    """
    components = [
        {
            "type": "header",
            "parameters": [
                {
                    "type": "document",
                    "document": {
                        "link": pdf_reference,
                        "filename": filename,
                    },
                }
            ],
        },
        {
            "type": "body",
            "parameters": [{"type": "text", "text": str(v)} for v in variables],
        },
    ]

    if config.DIGIFOREST_PAYLOAD_STYLE == "meta":
        # Meta Cloud API native shape (pass-through endpoints).
        return {
            "messaging_product": "whatsapp",
            "to": phone,
            "type": "template",
            "template": {
                "name": config.DIGIFOREST_TEMPLATE_NAME,
                "language": {"code": config.DIGIFOREST_TEMPLATE_LANGUAGE},
                "components": components,
            },
        }

    return {
        "phone": phone,
        "template_name": config.DIGIFOREST_TEMPLATE_NAME,
        "template_language": config.DIGIFOREST_TEMPLATE_LANGUAGE,
        # Digiforest reads the locale from here; without it the provider falls
        # back to "en" and Meta rejects an en_US-only template with 132001.
        "language": config.DIGIFOREST_TEMPLATE_LANGUAGE,
        "components": components,
    }


def _redact(text: object) -> str:
    s = " ".join(str(text or "").split())
    key = config.DIGIFOREST_API_KEY
    if key and len(key) >= 6:
        s = s.replace(key, "[REDACTED]")
    return s[:300]


def _response_detail(body: object, status: int) -> str:
    """Short, readable error detail (never dump full HTML error pages)."""
    if isinstance(body, dict):
        detail = body.get("message") or body.get("error") or body.get("detail") or body
        try:
            detail = json.dumps(detail, ensure_ascii=False)
        except Exception:
            detail = str(detail)
    else:
        detail = str(body or "")
    stripped = detail.lstrip().lower()
    if stripped.startswith("<!doctype") or stripped.startswith("<html"):
        return "HTML response — API endpoint path is likely incorrect (check DIGIFOREST_API_BASE_URL)"
    return _redact(detail)


def _http_client() -> httpx.Client:
    return httpx.Client(timeout=config.DIGIFOREST_TIMEOUT_SECONDS)


def _extract_message_id(data: object) -> str:
    if not isinstance(data, dict):
        return ""
    payload = data.get("data") if isinstance(data.get("data"), dict) else {}
    candidates = [
        data.get("message_id"),
        payload.get("message_id"),
        payload.get("id"),
        data.get("id"),
    ]
    for container in (payload, data):
        messages = container.get("messages")
        if isinstance(messages, list) and messages and isinstance(messages[0], dict):
            candidates.append(messages[0].get("id"))
    for value in candidates:
        if value:
            return str(value)[:120]
    return ""


def send_template(payload: dict) -> str:
    """POST /messages/template. Returns the provider message ID or raises."""
    base = config.DIGIFOREST_API_BASE_URL
    key = config.DIGIFOREST_API_KEY
    if not base or not key:
        raise WhatsAppAPIError("Digiforest API is not configured.", retryable=False)

    url = base if base.endswith("/messages/template") else f"{base}/messages/template"
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    try:
        with _http_client() as client:
            response = client.post(url, json=payload, headers=headers)
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        raise WhatsAppAPIError(_redact(f"WhatsApp API unreachable: {exc}"), retryable=True) from None
    except Exception as exc:  # defensive: never leak unexpected internals
        raise WhatsAppAPIError(_redact(f"WhatsApp API error: {exc}"), retryable=False) from None

    status = response.status_code
    body: object = None
    try:
        body = response.json()
    except Exception:
        body = _redact(response.text)

    if not (200 <= status < 300):
        raise WhatsAppAPIError(
            _redact(f"WhatsApp API returned HTTP {status} at {url}: {_response_detail(body, status)}"),
            status_code=status,
            retryable=(status == 429 or status >= 500),
        )
    if isinstance(body, dict):
        state = str(body.get("status", "")).lower()
        if state in ("error", "failed", "failure") or body.get("success") is False:
            raise WhatsAppAPIError(
                _redact(f"WhatsApp API rejected message: {_response_detail(body, status)}"),
                status_code=status,
                retryable=False,
            )
    return _extract_message_id(body)


# ---------------------------------------------------------------------------
# Delivery records
# ---------------------------------------------------------------------------
def get_delivery(delivery_id: str) -> dict | None:
    return db.get_record("whatsapp_deliveries", str(delivery_id))


def get_delivery_for_bill(bill_id: str) -> dict | None:
    hits = db.find_records("whatsapp_deliveries", bill_id=str(bill_id))
    return hits.iloc[0].to_dict() if not hits.empty else None


def _update_delivery(delivery_id: str, **fields) -> dict | None:
    data = dict(fields)
    data["updated_at"] = db.now_iso()
    return db.update_record("whatsapp_deliveries", str(delivery_id), data)


def _log(action: str, delivery: dict, description: str, *, user: dict | None = None, ip: str = "") -> None:
    log_activity(
        user=user,
        action=action,
        entity_type="bill",
        entity_id=str(delivery.get("bill_id", "")),
        description=description,
        after={
            "delivery_id": delivery.get("delivery_id", ""),
            "bill_number": delivery.get("bill_number", ""),
            "phone": delivery.get("phone", ""),
            "status": delivery.get("status", ""),
            "attempts": delivery.get("attempts", 0),
            "error": delivery.get("error", ""),
        },
        ip=ip,
    )


def _stale_queued(delivery: dict, minutes: int = 10) -> bool:
    try:
        updated = datetime.fromisoformat(str(delivery.get("updated_at", "")))
        return (datetime.now() - updated).total_seconds() > minutes * 60
    except Exception:
        return False


def _configuration_issue() -> str:
    if not config.DIGIFOREST_ENABLED:
        return "Automatic WhatsApp delivery is disabled."
    if not config.DIGIFOREST_API_BASE_URL or not config.DIGIFOREST_API_KEY:
        return "Digiforest WhatsApp API credentials are not configured."
    if effective_pdf_mode() == "url" and not public_pdf_url("check"):
        return "DIGIFOREST_PUBLIC_BASE_URL must be a public HTTPS URL for PDF delivery."
    return ""


def _save_delivery_state(delivery: dict, status: str, error: str = "", **fields) -> dict | None:
    updated = _update_delivery(delivery["delivery_id"], status=status, error=error, **fields)
    if updated:
        delivery.update(updated)
    return updated


def prepare_invoice_delivery(bill_id: str, *, user: dict | None = None, ip: str = "") -> dict | None:
    """Validate and prepare the exact invoice PDF for a newly created bill.

    No network call happens here — this runs synchronously right after the bill
    is saved so any configuration / number problem is reported to the admin
    immediately, while the actual API request runs in the background.
    """
    bill = db.get_record("bills", str(bill_id))
    if not bill:
        return None

    existing = get_delivery_for_bill(bill_id)
    if existing and existing.get("status") in ("Queued", "Sent"):
        if existing.get("status") == "Queued" and _stale_queued(existing):
            _save_delivery_state(existing, "Failed", "Delivery was interrupted; please retry.")
            _log("WHATSAPP_INVOICE_FAILED", existing, "WhatsApp invoice delivery was interrupted.", user=user, ip=ip)
        else:
            return existing  # never send the same invoice twice

    patient = db.get_record("patients", str(bill.get("patient_id", "")))
    raw_mobile = str((patient or {}).get("mobile", ""))
    phone = recipient_phone(raw_mobile) if valid_mobile(raw_mobile) else ""
    reason = ""
    if _configuration_issue():
        reason = _configuration_issue()
    elif bool(bill.get("cancelled", False)):
        reason = "Bill is canceled; no WhatsApp invoice sent."
    elif not patient or not phone:
        reason = "Patient has no valid registered mobile number for WhatsApp."

    if not reason:
        # Reuse the exact existing invoice PDF generator and storage location.
        pdf_path, err = document_service.save_pdf(invoice_doc_type(bill), str(bill_id))
        if err or not pdf_path or not Path(pdf_path).is_file():
            reason = f"Could not generate invoice PDF: {err or 'unknown error'}"
        elif Path(pdf_path).stat().st_size > MAX_PDF_BYTES:
            reason = "Generated invoice PDF exceeds WhatsApp's 100 MB document limit."

    if reason:
        status = "Failed" if reason.startswith("Could not generate") or "100 MB" in reason else "Skipped"
        if existing:
            delivery = _save_delivery_state(existing, status, reason)
        else:
            delivery = db.append_record("whatsapp_deliveries", {
                "delivery_id": db.new_uuid("WA-"),
                "bill_id": str(bill_id),
                "bill_number": str(bill.get("bill_number", "")),
                "patient_id": str(bill.get("patient_id", "")),
                "phone": phone,
                "status": status,
                "attempts": 0,
                "error": reason,
                "pdf_path": "",
                "pdf_url": "",
                "message_id": "",
                "created_at": db.now_iso(),
                "updated_at": db.now_iso(),
            })
        if delivery:
            _log("WHATSAPP_INVOICE_SKIPPED" if status == "Skipped" else "WHATSAPP_INVOICE_FAILED",
                 delivery, f"WhatsApp invoice not sent: {reason}", user=user, ip=ip)
        return delivery

    pdf_url = public_pdf_url(bill_id) if effective_pdf_mode() == "url" else ""
    fields = {
        "bill_number": str(bill.get("bill_number", "")),
        "patient_id": str(bill.get("patient_id", "")),
        "phone": phone,
        "status": "Queued",
        "attempts": 0,
        "error": "",
        "pdf_path": str(pdf_path),
        "pdf_url": pdf_url,
        "message_id": "",
    }
    if existing:
        delivery = _save_delivery_state(existing, "Queued", "", **fields)
    else:
        delivery = db.append_record("whatsapp_deliveries", {
            "delivery_id": db.new_uuid("WA-"),
            "bill_id": str(bill_id),
            **fields,
            "created_at": db.now_iso(),
            "updated_at": db.now_iso(),
        })
    if delivery:
        _log("WHATSAPP_INVOICE_QUEUED", delivery,
             f"Queued invoice {bill.get('bill_number')} for WhatsApp delivery to {phone}.",
             user=user, ip=ip)
    return delivery


def _pdf_reference(delivery: dict) -> tuple[str, str]:
    """Return (media link, filename) for the document header."""
    bill_id = str(delivery.get("bill_id", ""))
    pdf_path = str(delivery.get("pdf_path", ""))
    if not pdf_path or not Path(pdf_path).is_file():
        bill = db.get_record("bills", bill_id)
        if bill:
            pdf_path, err = document_service.save_pdf(invoice_doc_type(bill), bill_id)
            if not err and pdf_path:
                _update_delivery(delivery["delivery_id"], pdf_path=str(pdf_path))
    data = Path(pdf_path).read_bytes() if pdf_path and Path(pdf_path).is_file() else b""
    if not data:
        raise WhatsAppAPIError("Generated invoice PDF is missing on disk.", retryable=False)
    if effective_pdf_mode() == "url":
        url = public_pdf_url(bill_id)
        if not url:
            raise WhatsAppAPIError("DIGIFOREST_PUBLIC_BASE_URL must be a public HTTPS URL.", retryable=False)
        return url, Path(pdf_path).name
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:application/pdf;base64,{encoded}", Path(pdf_path).name


def deliver_invoice(delivery_id: str) -> dict | None:
    """Send the prepared invoice PDF via Digiforest (retrying transient errors)."""
    delivery = get_delivery(delivery_id)
    if not delivery:
        return None
    with _bill_lock(delivery["bill_id"]):
        delivery = get_delivery(delivery_id)
        if not delivery or delivery.get("status") == "Sent":
            return delivery

        bill = db.get_record("bills", str(delivery["bill_id"]))
        patient = db.get_record("patients", str(delivery["patient_id"]))
        raw_mobile = str((patient or {}).get("mobile", "")) if patient else ""
        if not bill or bool(bill.get("cancelled", False)) or not patient or not valid_mobile(raw_mobile):
            reason = "Bill or patient mobile is no longer valid for WhatsApp delivery."
            _save_delivery_state(delivery, "Failed", reason)
            _log("WHATSAPP_INVOICE_FAILED", delivery, reason)
            return get_delivery(delivery_id)

        phone = recipient_phone(raw_mobile)
        attempts = 0
        last_error = ""
        try:
            pdf_reference, _ = _pdf_reference(delivery)
            payload = build_template_payload(
                phone=phone,
                variables=template_variables(bill, patient),
                pdf_reference=pdf_reference,
                filename=invoice_filename(bill),
            )
        except WhatsAppAPIError as exc:
            last_error = str(exc)
        else:
            max_attempts = max(1, int(config.DIGIFOREST_MAX_RETRIES))
            for attempt in range(1, max_attempts + 1):
                attempts = attempt
                try:
                    message_id = send_template(payload)
                except WhatsAppAPIError as exc:
                    last_error = str(exc)
                    logger.warning("WhatsApp invoice %s attempt %d failed: %s",
                                   bill.get("bill_number"), attempt, last_error)
                    if exc.retryable and attempt < max_attempts:
                        time.sleep(min(2 ** (attempt - 1), 4))
                        continue
                    break
                else:
                    updated = _update_delivery(
                        delivery["delivery_id"],
                        status="Sent",
                        attempts=attempts,
                        error="",
                        message_id=message_id,
                    )
                    if updated:
                        delivery.update(updated)
                    _log("WHATSAPP_INVOICE_SENT", delivery,
                         f"Sent invoice {bill.get('bill_number')} via WhatsApp to {phone}.")
                    return get_delivery(delivery_id)

        updated = _save_delivery_state(delivery, "Failed", last_error or "WhatsApp delivery failed.")
        _update_delivery(delivery["delivery_id"], attempts=attempts)
        delivery["attempts"] = attempts
        logger.error("WhatsApp invoice %s failed after %d attempt(s): %s",
                     bill.get("bill_number"), attempts, last_error)
        _log("WHATSAPP_INVOICE_FAILED", delivery,
             f"Failed to send invoice {bill.get('bill_number')} via WhatsApp: {last_error}")
        return get_delivery(delivery_id)


def retry_invoice_delivery(bill_id: str, *, user: dict | None = None, ip: str = "") -> tuple[dict | None, str]:
    """Reset a failed/skipped delivery so the admin can retry it."""
    delivery = get_delivery_for_bill(bill_id)
    if not delivery:
        return None, "No WhatsApp delivery record found for this bill."
    if delivery.get("status") == "Sent":
        return delivery, "Invoice was already sent via WhatsApp."
    if not config.DIGIFOREST_API_KEY or not config.DIGIFOREST_API_BASE_URL:
        return delivery, "Digiforest WhatsApp API credentials are not configured."
    bill = db.get_record("bills", str(bill_id))
    patient = db.get_record("patients", str((bill or {}).get("patient_id", "")))
    if not bill or bool(bill.get("cancelled", False)) or not patient or not valid_mobile(patient.get("mobile", "")):
        return delivery, "Bill or patient's registered mobile number is not valid."
    delivery = _update_delivery(delivery["delivery_id"], status="Queued", error="", phone=recipient_phone(patient["mobile"]))
    if delivery:
        _log("WHATSAPP_INVOICE_RETRY", delivery,
             f"Admin requested WhatsApp retry for invoice {bill.get('bill_number')}.", user=user, ip=ip)
    return delivery, ""


def pdf_path_for_token(bill_id: str, token: str) -> Path | None:
    """Resolve the exact saved invoice PDF for the authenticated media URL."""
    if not verify_pdf_access_token(bill_id, token):
        return None
    delivery = get_delivery_for_bill(bill_id)
    if not delivery:
        return None
    path = Path(str(delivery.get("pdf_path", "")))
    pdf_root = Path(config.PDF_DIR).resolve()
    try:
        resolved = path.resolve()
        if not resolved.is_file() or pdf_root not in resolved.parents:
            return None
    except OSError:
        return None
    return resolved
