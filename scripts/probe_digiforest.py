"""Probe Digiforest send-payload variants for the ``invoicefinal`` template.

The template is approved as ``invoicefinal`` / ``en_US``; if the provider still
reports "does not exist in en", it is not reading the locale from the field we
send. This script tries the known payload shapes against the configured
``DIGIFOREST_API_BASE_URL`` and prints the HTTP status so the working variant
can be pinned with ``DIGIFOREST_PAYLOAD_STYLE`` / ``DIGIFOREST_API_BASE_URL``.

Run it on the server from the project root (reads the same ``.env``):

    .venv/bin/python scripts/probe_digiforest.py 9876543210

WARNING: every variant the provider accepts will actually send a WhatsApp
template message (with a placeholder PDF link) to that phone number. Use your
own number. Nothing is written to the database.
"""
import sys
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

from app import config  # noqa: E402
from app.services.whatsapp_service import (  # noqa: E402
    build_template_payload,
    template_variables,
    _response_detail,
)

SAMPLE_BILL = {"bill_number": "WC-INV-2026-000004", "bill_date": "30/12/2026", "grand_total": 5000, "status": "Paid"}
SAMPLE_PATIENT = {"patient_name": "Probe Test"}
PLACEHOLDER_PDF = "https://example.com/probe.pdf"


def send_url(base: str) -> str:
    return base if base.endswith("/messages/template") else f"{base}/messages/template"


def headers() -> dict:
    return {"Authorization": f"Bearer {config.DIGIFOREST_API_KEY}", "Content-Type": "application/json"}


def variants(phone: str, variables: list[str]) -> list[tuple[str, dict]]:
    base = build_template_payload(phone, variables, PLACEHOLDER_PDF, "Invoice_probe.pdf")
    components = base["components"]
    name = config.DIGIFOREST_TEMPLATE_NAME
    lang = config.DIGIFOREST_TEMPLATE_LANGUAGE

    bare = {"phone": phone, "template_name": name, "components": components}
    return [
        ("current (template_language + language)", base),
        ("template_language only", {**bare, "template_language": lang}),
        ("language only", {**bare, "language": lang}),
        ("language_code", {**bare, "language_code": lang}),
        ("nested template", {**bare, "template": {"name": name, "language": {"code": lang}, "components": components}}),
        ("meta native", {
            "messaging_product": "whatsapp",
            "to": phone,
            "type": "template",
            "template": {"name": name, "language": {"code": lang}, "components": components},
        }),
    ]


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: python scripts/probe_digiforest.py <whatsapp-number-with-country-code>")
        return 2
    phone = sys.argv[1].strip()
    if not phone.startswith("+"):
        phone = "+" + phone
    if not config.DIGIFOREST_API_BASE_URL or not config.DIGIFOREST_API_KEY:
        print("DIGIFOREST_API_BASE_URL / DIGIFOREST_API_KEY missing in .env")
        return 2

    url = send_url(config.DIGIFOREST_API_BASE_URL)
    variables = template_variables(SAMPLE_BILL, SAMPLE_PATIENT)
    print(f"POST {url}\nphone={phone} template={config.DIGIFOREST_TEMPLATE_NAME} language={config.DIGIFOREST_TEMPLATE_LANGUAGE}\n")

    ok = False
    with httpx.Client(timeout=config.DIGIFOREST_TIMEOUT_SECONDS) as client:
        for label, payload in variants(phone, variables):
            try:
                response = client.post(url, json=payload, headers=headers())
            except Exception as exc:  # network / TLS
                print(f"[{label}] connection error: {exc}")
                continue
            status = response.status_code
            try:
                body = response.json()
            except Exception:
                body = response.text
            detail = _response_detail(body, status)
            print(f"[{label}] HTTP {status} -> {detail}")
            if 200 <= status < 300:
                ok = True
                print(f"    ✓ accepted. Pin it with DIGIFOREST_PAYLOAD_STYLE="
                      f"{'meta' if label == 'meta native' else 'digiforest'}")
            elif "132001" in detail:
                print("    ✗ template/locale still not resolved by Meta")
            print()

    print("RESULT:", "at least one variant accepted — see above" if ok else "no variant accepted; check template approval/WABA")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
