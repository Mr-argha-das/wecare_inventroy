"""Automatic Digiforest WhatsApp invoice delivery after bill creation.

Tests the complete billing -> existing invoice PDF -> /messages/template flow,
including variable mapping, PDF attachment, mobile validation, retries,
duplicate prevention and API failure handling.
"""
import base64
import json
import re

import httpx
import pytest

from app import config, database as db
from app.services import document_service, whatsapp_service

API_KEY = "digiforest-test-token-1234567890"


@pytest.fixture()
def pdf_dir(tmp_path, monkeypatch):
    folder = tmp_path / "pdf"
    folder.mkdir()
    monkeypatch.setattr(config, "PDF_DIR", folder)
    monkeypatch.setattr(document_service, "PDF_DIR", folder)
    return folder


@pytest.fixture()
def whatsapp_env(tmp_data, pdf_dir, monkeypatch):
    monkeypatch.setattr(config, "DIGIFOREST_ENABLED", True)
    monkeypatch.setattr(config, "DIGIFOREST_API_BASE_URL", "https://api.digiforest.in")
    monkeypatch.setattr(config, "DIGIFOREST_API_KEY", API_KEY)
    monkeypatch.setattr(config, "DIGIFOREST_TEMPLATE_NAME", "invoicefinal")
    monkeypatch.setattr(config, "DIGIFOREST_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(config, "DIGIFOREST_COUNTRY_CODE", "91")
    monkeypatch.setattr(config, "DIGIFOREST_PUBLIC_BASE_URL", "https://billing.example.com")
    monkeypatch.setattr(config, "DIGIFOREST_PDF_MODE", "url")
    monkeypatch.setattr(config, "DIGIFOREST_MAX_RETRIES", 2)
    monkeypatch.setattr(config, "DIGIFOREST_PAYLOAD_STYLE", "digiforest")
    monkeypatch.setattr(whatsapp_service, "time", type("T", (), {"sleep": staticmethod(lambda _s: None)})())
    # Make the existing invoice PDF completely deterministic across calls.
    db.set_setting("company_settings", "show_time", "0")
    return pdf_dir


@pytest.fixture()
def patch_api(monkeypatch):
    """Install a MockTransport and return the captured request list + responder."""
    calls = []
    responder = {"handler": lambda request: httpx.Response(200, json={"status": "success", "data": {"message_id": "wamid.1"}})}

    def factory(*args, **kwargs):
        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return responder["handler"](request)
        return httpx.Client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(whatsapp_service, "_http_client", factory)
    return calls, responder


@pytest.fixture()
def client(admin_user):
    from fastapi.testclient import TestClient
    from app.main import app

    c = TestClient(app)
    page = c.get("/auth/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    res = c.post("/auth/login", data={"username": "admin", "password": "Admin@123",
                                      "csrf_token": token}, follow_redirects=True)
    assert res.status_code == 200
    return c


def _csrf(client, url="/bills/new"):
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get(url).text).group(1)


def _patient(mobile="9876543210", name="Khalid bhai"):
    return db.append_record("patients", {
        "patient_id": db.generate_patient_id(), "patient_name": name, "mobile": mobile,
        "address": "Satellite, Ahmedabad", "created_at": db.now_iso(),
        "updated_at": db.now_iso(), "status": "Active",
    })


def _items():
    return [{
        "item_type": "service", "ref_id": "", "description": "Nurse Care 24hrs",
        "start_date": "2026-09-01", "end_date": "2026-09-05", "billing_type": "Per Day",
        "unit_type": "days", "quantity": 0, "days": 5, "rate": 1700, "discount": 0,
    }]


def _bill_form(patient, csrf, **extra):
    data = {
        "csrf_token": csrf, "action": "save", "patient_id": patient["patient_id"],
        "bill_type": "service", "bill_date": db.today_str(),
        "items_json": json.dumps(_items()), "gst_applicable": "no", "gst_type": "CGST_SGST",
        "gst_rate": "0", "tax_rate": "0",
    }
    data.update(extra)
    return data


def _payload(request: httpx.Request) -> dict:
    assert str(request.url) == "https://api.digiforest.in/messages/template"
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    return json.loads(request.content)


def _body_params(payload: dict) -> list[str]:
    body = next(c for c in payload["components"] if c["type"] == "body")
    return [p["text"] for p in body["parameters"]]


def _document_param(payload: dict) -> dict:
    header = next(c for c in payload["components"] if c["type"] == "header")
    return header["parameters"][0]["document"]


# ---------------------------------------------------------------------------
# Complete billing-to-WhatsApp workflow
# ---------------------------------------------------------------------------
def test_bill_creation_sends_exact_existing_invoice_pdf(whatsapp_env, patch_api, client):
    calls, _ = patch_api
    patient = _patient()
    res = client.post("/bills/new", data=_bill_form(patient, _csrf(client), pay_amount="1000",
                                                    pay_method="Cash"), follow_redirects=True)
    assert res.status_code == 200
    assert len(calls) == 1

    bill = db.find_records("bills", patient_id=patient["patient_id"]).iloc[0].to_dict()
    delivery = whatsapp_service.get_delivery_for_bill(bill["bill_id"])
    assert delivery and delivery["status"] == "Sent"
    assert delivery["phone"] == "+919876543210"
    assert delivery["message_id"] == "wamid.1"

    payload = _payload(calls[0])
    assert payload["phone"] == "+919876543210"
    assert payload["template_name"] == "invoicefinal"
    assert payload["template_language"] == "en_US"
    assert payload["language"] == "en_US"
    assert _body_params(payload) == [
        "Khalid bhai",
        bill["bill_number"],
        db.today_str()[8:10] + "/" + db.today_str()[5:7] + "/" + db.today_str()[:4],
        "8500",
        "Partially Paid",
    ]

    doc = _document_param(payload)
    assert doc["link"] == whatsapp_service.public_pdf_url(bill["bill_id"])
    assert doc["filename"] == f"Invoice_{bill['bill_number']}.pdf"

    # The exact PDF produced by the project's existing /documents/.../pdf route.
    expected = client.get(f"/documents/service_invoice/{bill['bill_id']}/pdf").content
    assert expected[:5] == b"%PDF-"
    assert db.get_record("whatsapp_deliveries", delivery["delivery_id"])["pdf_path"] == str(
        whatsapp_env / f"service_invoice_{bill['bill_id']}_{db.today_str()}.pdf"
    )
    public_pdf = client.get(doc["link"].replace("https://billing.example.com", ""))
    assert public_pdf.status_code == 200
    assert public_pdf.headers["content-type"] == "application/pdf"
    # fpdf2 embeds a /CreationDate and time-derived /ID on every render;
    # ignore only those metadata fields when asserting the PDF content matches.
    def strip_metadata(data: bytes) -> bytes:
        data = re.sub(rb"/CreationDate \(D:\d{14}Z?\)", b"/CreationDate", data)
        return re.sub(rb"/ID \[<[0-9A-F]+><[0-9A-F]+>\]", b"/ID", data)

    assert strip_metadata(public_pdf.content) == strip_metadata(expected)
    # Bad token must not expose the PDF.
    assert client.get(f"/whatsapp/invoice-pdf/{bill['bill_id']}/bad-token").status_code == 404
    # Status indicator visible on the existing bill details page.
    assert "WhatsApp Delivery" in res.text
    assert "Sent" in res.text


def test_meta_payload_style_uses_nested_template(whatsapp_env, patch_api, client, monkeypatch):
    monkeypatch.setattr(config, "DIGIFOREST_PAYLOAD_STYLE", "meta")
    calls, _ = patch_api
    patient = _patient()
    client.post("/bills/new", data=_bill_form(patient, _csrf(client)), follow_redirects=True)
    assert len(calls) == 1
    payload = json.loads(calls[0].content)
    assert payload["messaging_product"] == "whatsapp"
    assert payload["to"] == "+919876543210"
    assert payload["type"] == "template"
    assert payload["template"]["name"] == "invoicefinal"
    assert payload["template"]["language"] == {"code": "en_US"}
    assert len(payload["template"]["components"][1]["parameters"]) == 5
    assert whatsapp_service.get_delivery_for_bill(
        db.find_records("bills", patient_id=patient["patient_id"]).iloc[0].to_dict()["bill_id"]
    )["status"] == "Sent"


def test_amount_and_status_formatting():
    assert whatsapp_service.format_amount(5000) == "5000"
    assert whatsapp_service.format_amount(1350.5) == "1350.50"
    assert whatsapp_service.format_amount(None) == "0"
    assert whatsapp_service.payment_status_label({"status": "Partial"}) == "Partially Paid"
    assert whatsapp_service.payment_status_label({"status": "Paid"}) == "Paid"
    assert whatsapp_service.payment_status_label({}) == "Pending"


def test_preview_confirm_also_delivers_invoice(whatsapp_env, patch_api, client):
    calls, _ = patch_api
    patient = _patient()
    csrf = _csrf(client)
    preview = client.post("/bills/new", data=_bill_form(patient, csrf, action="preview"))
    assert preview.status_code == 200
    payload_json = re.search(r'name="payload_json" value=\'([^\']+)\'', preview.text)
    assert payload_json, preview.text[:500]
    # HTML-escaped JSON in the hidden input
    import html
    data = json.loads(html.unescape(payload_json.group(1)))
    res = client.post("/bills/new/confirm", data={
        "csrf_token": csrf, "payload_json": json.dumps(data), "initial_payment_json": "{}",
    }, follow_redirects=True)
    assert res.status_code == 200
    assert len(calls) == 1
    bill = db.find_records("bills", patient_id=patient["patient_id"]).iloc[0].to_dict()
    assert _body_params(_payload(calls[0])) == [
        "Khalid bhai", bill["bill_number"],
        db.today_str()[8:10] + "/" + db.today_str()[5:7] + "/" + db.today_str()[:4],
        "8500", "Pending",
    ]


# ---------------------------------------------------------------------------
# Validation & failure handling
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("mobile", ["", "12345"])
def test_invalid_or_missing_mobile_skips_whatsapp_but_saves_bill(whatsapp_env, patch_api, client, mobile):
    calls, _ = patch_api
    patient = _patient(mobile=mobile)
    res = client.post("/bills/new", data=_bill_form(patient, _csrf(client)), follow_redirects=True)
    assert res.status_code == 200
    assert not db.find_records("bills", patient_id=patient["patient_id"]).empty
    assert delivery_status_for(patient) == "Skipped"
    assert not calls
    assert "WhatsApp invoice not sent" in res.text


def delivery_status_for(patient):
    bills = db.find_records("bills", patient_id=patient["patient_id"])
    d = whatsapp_service.get_delivery_for_bill(bills.iloc[0]["bill_id"])
    return d["status"]


def test_bill_validation_failure_sends_nothing(whatsapp_env, patch_api, client):
    calls, _ = patch_api
    patient = _patient()
    res = client.post("/bills/new", data=_bill_form(patient, _csrf(client), items_json="[]"))
    assert res.status_code == 422
    assert not calls
    assert db.read_table("whatsapp_deliveries").empty


def test_api_failure_retries_and_bill_remains_saved(whatsapp_env, patch_api, client):
    calls, responder = patch_api
    responder["handler"] = lambda req: httpx.Response(503, json={"message": "Service unavailable"})
    patient = _patient()
    res = client.post("/bills/new", data=_bill_form(patient, _csrf(client)), follow_redirects=True)
    assert res.status_code == 200
    assert len(calls) == 2  # DIGIFOREST_MAX_RETRIES
    bill = db.find_records("bills", patient_id=patient["patient_id"]).iloc[0].to_dict()
    assert bill["bill_number"] in res.text
    delivery = whatsapp_service.get_delivery_for_bill(bill["bill_id"])
    assert delivery["status"] == "Failed"
    assert delivery["attempts"] == 2
    assert "503" in delivery["error"]
    assert API_KEY not in delivery["error"]
    assert "Failed" in res.text and "Retry WhatsApp" in res.text

    # Manual retry succeeds without creating a duplicate bill/PDF.
    responder["handler"] = lambda req: httpx.Response(200, json={"status": "success", "messages": [{"id": "wamid.ok"}]})
    retry = client.post(f"/bills/{bill['bill_id']}/whatsapp/retry",
                        data={"csrf_token": _csrf(client, f"/bills/{bill['bill_id']}")},
                        follow_redirects=True)
    assert retry.status_code == 200
    assert len(calls) == 3
    delivery = whatsapp_service.get_delivery_for_bill(bill["bill_id"])
    assert delivery["status"] == "Sent"
    assert delivery["message_id"] == "wamid.ok"
    assert API_KEY not in retry.text
    assert len(db.find_records("bills", patient_id=patient["patient_id"])) == 1

    # Retrying an already sent invoice must not send another message.
    client.post(f"/bills/{bill['bill_id']}/whatsapp/retry",
                data={"csrf_token": _csrf(client, f"/bills/{bill['bill_id']}")},
                follow_redirects=True)
    assert len(calls) == 3


def test_permanent_api_error_does_not_retry(whatsapp_env, patch_api, client):
    calls, responder = patch_api
    responder["handler"] = lambda req: httpx.Response(400, json={"message": "template_not_approved"})
    patient = _patient()
    res = client.post("/bills/new", data=_bill_form(patient, _csrf(client)), follow_redirects=True)
    assert res.status_code == 200
    assert len(calls) == 1
    assert "template_not_approved" in whatsapp_service.get_delivery_for_bill(
        db.find_records("bills", patient_id=patient["patient_id"]).iloc[0]["bill_id"]
    )["error"]


def test_data_uri_mode_attaches_base64_of_exact_pdf(whatsapp_env, patch_api, client, monkeypatch):
    calls, _ = patch_api
    monkeypatch.setattr(config, "DIGIFOREST_PDF_MODE", "data_uri")
    patient = _patient()
    res = client.post("/bills/new", data=_bill_form(patient, _csrf(client)), follow_redirects=True)
    assert res.status_code == 200
    assert len(calls) == 1
    doc = _document_param(_payload(calls[0]))
    assert doc["link"].startswith("data:application/pdf;base64,")
    bill = db.find_records("bills", patient_id=patient["patient_id"]).iloc[0].to_dict()
    delivery = whatsapp_service.get_delivery_for_bill(bill["bill_id"])
    attached = base64.b64decode(doc["link"].split(",", 1)[1])
    assert attached == open(delivery["pdf_path"], "rb").read()
    assert attached[:5] == b"%PDF-"


def test_html_404_error_is_summarised_with_endpoint(whatsapp_env, patch_api, client):
    calls, responder = patch_api
    responder["handler"] = lambda req: httpx.Response(
        404, text="<!doctype html><html><head><style>.container{padding-top:12%}</style></head></html>"
    )
    patient = _patient()
    res = client.post("/bills/new", data=_bill_form(patient, _csrf(client)), follow_redirects=True)
    assert res.status_code == 200
    bill = db.find_records("bills", patient_id=patient["patient_id"]).iloc[0].to_dict()
    error = whatsapp_service.get_delivery_for_bill(bill["bill_id"])["error"]
    assert "HTTP 404" in error and "https://api.digiforest.in/messages/template" in error
    assert "padding-top" not in error and "<html>" not in error
    assert "API endpoint path is likely incorrect" in error


def test_without_api_credentials_billing_still_works(whatsapp_env, patch_api, client, monkeypatch):
    calls, _ = patch_api
    monkeypatch.setattr(config, "DIGIFOREST_API_KEY", "")
    patient = _patient()
    res = client.post("/bills/new", data=_bill_form(patient, _csrf(client)), follow_redirects=True)
    assert res.status_code == 200
    assert not calls
    assert delivery_status_for(patient) == "Skipped"
    assert "credentials are not configured" in res.text


def test_no_api_credentials_in_activity_logs_or_ui(whatsapp_env, patch_api, client):
    patient = _patient()
    res = client.post("/bills/new", data=_bill_form(patient, _csrf(client)), follow_redirects=True)
    assert API_KEY not in res.text
    logs = db.read_table("activity_logs").to_dict("records")
    assert any(l["action"] == "WHATSAPP_INVOICE_SENT" for l in logs)
    assert all(API_KEY not in json.dumps(l) for l in logs)
