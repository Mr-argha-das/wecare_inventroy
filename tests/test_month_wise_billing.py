"""Month wise (flat monthly charge) billing.

Charge By = Months: From/To month choose karo, system month count nikaalta hai
aur charge = monthly rate x months (din count se koi farq nahi padta).

Yeh tests calculation engine, bill creation, preview aur invoice PDF cover karte
hain — Qty / Days ka existing behaviour bilkul same rehna chahiye.
"""
import json
import re

import pytest

from app import database as db
from app.calculations import (
    bill_totals,
    line_total,
    month_quantity,
    parse_month,
    resolve_units,
    validate_item_units,
)
from app.services import billing_service


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------
def test_parse_month_accepts_common_formats():
    assert parse_month("2026-12") == (2026, 12)
    assert parse_month("2026-12-01") == (2026, 12)
    assert parse_month("01/12/2026") == (2026, 12)
    assert parse_month("12/2026") == (2026, 12)
    assert parse_month("") is None
    assert parse_month("not-a-month") is None


def test_month_quantity_is_inclusive():
    assert month_quantity("2026-12", "2026-12") == 1
    assert month_quantity("2026-12", "2027-02") == 3
    assert month_quantity("2026-01", "2026-12") == 12
    assert month_quantity("2026-12", "2026-01") == 0
    assert month_quantity("") == 0
    # Date range diya ho to month span nikle
    assert month_quantity("2026-12-01", "2027-01-31") == 2


def test_resolve_units_months_basis_uses_month_count():
    resolved = resolve_units(
        {"unit_type": "months", "months": 3, "quantity": 1, "days": 1, "rate": 5000}
    )
    assert resolved["unit_type"] == "months"
    assert float(resolved["units"]) == 3


def test_resolve_units_months_derived_from_month_range():
    resolved = resolve_units(
        {"unit_type": "months", "start_month": "2026-12", "end_month": "2027-02"}
    )
    assert float(resolved["units"]) == 3


def test_resolve_units_months_does_not_depend_on_days():
    """Monthly flat hai: din count 31/28 ho, units month count hi rehta hai."""
    resolved = resolve_units(
        {
            "unit_type": "months",
            "start_month": "2026-02",
            "end_month": "2026-02",
            "start_date": "2026-02-01",
            "end_date": "2026-02-28",
        }
    )
    assert float(resolved["units"]) == 1


def test_months_requires_a_value():
    assert validate_item_units({"unit_type": "months", "months": 0}) is not None
    assert validate_item_units({"unit_type": "months", "months": 2}) is None


def test_line_total_and_totals_for_months():
    assert line_total(1, 5000, 0, days=1, months=3, unit_type="months") == 15000.0
    totals = bill_totals(
        [{"unit_type": "months", "months": 3, "quantity": 1, "days": 1, "rate": 5000}]
    )
    assert totals["subtotal"] == 15000.0
    assert totals["grand_total"] == 15000.0


def test_existing_qty_and_days_basis_unchanged():
    assert float(resolve_units({"unit_type": "qty", "quantity": 2})["units"]) == 2
    assert float(
        resolve_units(
            {"unit_type": "days", "start_date": "2026-12-01", "end_date": "2026-12-31"}
        )["units"]
    ) == 31
    # Purana data jisme unit_type nahi tha
    assert float(resolve_units({"quantity": 4, "rate": 100})["units"]) == 4


# ---------------------------------------------------------------------------
# Bill creation end to end
# ---------------------------------------------------------------------------
def _patient():
    return db.append_record("patients", {
        "patient_id": db.generate_patient_id(), "patient_name": "Month Patient",
        "mobile": "9876543210", "address": "Addr", "attendant_name": "Att",
        "doctor_name": "Doc", "created_at": db.now_iso(), "updated_at": db.now_iso(),
        "status": "Active",
    })


def _service(rate=5000, billing_type="Monthly"):
    return db.append_record("services", {
        "service_id": db.generate_service_id(), "service_name": "Nursing Monthly",
        "description": "", "default_rate": rate, "billing_type": billing_type,
        "status": "Active", "created_at": db.now_iso(), "updated_at": db.now_iso(),
    })


def _month_item(service, months=3, start_month="2026-12", end_month="2027-02", rate=5000):
    return {
        "item_type": "service", "ref_id": service["service_id"],
        "description": "Nursing Monthly", "serial_number": "",
        "start_date": f"{start_month}-01", "end_date": f"{end_month}-28",
        "billing_type": "Monthly",
        "unit_type": "months", "charge_mode": "months",
        "quantity": 1, "days": 1, "months": months,
        "start_month": start_month, "end_month": end_month,
        "rate": rate, "discount": 0,
    }


def test_create_bill_with_months_charge(admin_user):
    p = _patient()
    s = _service()

    payload, errors = billing_service.prepare_bill_payload(
        patient_id=p["patient_id"], bill_type="service", bill_date=db.today_str(),
        items=[_month_item(s)], gst_applicable="no", gst_rate=0,
    )
    assert not errors

    item = payload["items"][0]
    assert item["unit_type"] == "months"
    assert item["months"] == 3
    assert item["units"] == 3
    assert item["amount"] == 15000.0
    assert payload["subtotal"] == 15000.0
    assert payload["grand_total"] == 15000.0

    bill = billing_service.create_bill(payload, user=admin_user, ip="test")
    saved = db.get_record("bills", bill["bill_id"])
    assert saved["grand_total"] == 15000.0

    saved_item = db.find_records("bill_items", bill_id=bill["bill_id"]).iloc[0].to_dict()
    assert saved_item["unit_type"] == "months"
    assert saved_item["months"] == 3
    assert saved_item["start_month"] == "2026-12"
    assert saved_item["end_month"] == "2027-02"


def test_months_item_from_json_like_the_form(admin_user):
    """Form items_json -> _parse_items -> billing (jitna frontend bhejta hai)."""
    from app.routers.bills import _parse_items

    s = _service()
    raw = json.dumps([_month_item(s, months=2, start_month="2026-11", end_month="2026-12")])
    items = _parse_items(raw)

    assert items[0]["unit_type"] == "months"
    assert items[0]["months"] == 2
    assert items[0]["start_month"] == "2026-11"
    assert items[0]["end_month"] == "2026-12"

    p = _patient()
    payload, errors = billing_service.prepare_bill_payload(
        patient_id=p["patient_id"], bill_type="service", bill_date=db.today_str(),
        items=items, gst_applicable="no", gst_rate=0,
    )
    assert not errors
    assert payload["grand_total"] == 10000.0


def test_months_count_derived_from_month_range_in_parser():
    from app.routers.bills import _parse_items

    s = _service()
    item = _month_item(s)
    item.pop("months")  # frontend ne count nahi bheja
    items = _parse_items(json.dumps([item]))
    assert items[0]["months"] == 3


def test_invoice_pdf_shows_months_unit(admin_user, tmp_path, monkeypatch):
    from app.services import document_service
    from app import config

    folder = tmp_path / "pdf"
    folder.mkdir()
    monkeypatch.setattr(config, "PDF_DIR", folder)
    monkeypatch.setattr(document_service, "PDF_DIR", folder)
    db.set_setting("company_settings", "show_time", "0")

    p = _patient()
    s = _service()
    payload, _ = billing_service.prepare_bill_payload(
        patient_id=p["patient_id"], bill_type="service", bill_date=db.today_str(),
        items=[_month_item(s, months=2, start_month="2026-11", end_month="2026-12")],
        gst_applicable="no", gst_rate=0,
    )
    bill = billing_service.create_bill(payload, user=admin_user, ip="test")

    ctx = document_service.document_context("service_invoice", bill["bill_id"])
    assert ctx is not None

    from app.services.invoice_layout import build_document
    layout = build_document("service_invoice", ctx)
    labels = [c["label"] for c in layout["table"]["columns"]]
    assert "Months" in labels and "Days" not in labels

    path, err = document_service.save_pdf("service_invoice", bill["bill_id"])
    assert err == ""
    data = open(path, "rb").read()
    assert data[:5] == b"%PDF-"
    assert len(data) > 1000


# ---------------------------------------------------------------------------
# Web form flow (bill builder -> preview -> save -> detail page)
# ---------------------------------------------------------------------------
def _login(client):
    import re
    page = client.get("/auth/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    res = client.post("/auth/login", data={"username": "admin", "password": "Admin@123",
                                           "csrf_token": token}, follow_redirects=True)
    assert res.status_code == 200


def _csrf(client, url="/bills/new"):
    import re
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get(url).text).group(1)


def _form(patient, csrf, items):
    return {
        "csrf_token": csrf, "action": "save", "patient_id": patient["patient_id"],
        "bill_type": "service", "bill_date": db.today_str(),
        "items_json": json.dumps(items), "gst_applicable": "no",
        "gst_type": "CGST_SGST", "gst_rate": "0", "tax_rate": "0",
    }


def test_bill_form_month_wise_flow(admin_user):
    from fastapi.testclient import TestClient
    from app.main import app

    db.set_setting("company_settings", "show_time", "0")
    client = TestClient(app)
    _login(client)

    p = _patient()
    s = _service()
    csrf = _csrf(client)

    item = _month_item(s, months=3, start_month="2026-12", end_month="2027-02", rate=5000)
    item["quantity"] = 1
    item["days"] = 1

    res = client.post("/bills/new", data=_form(p, csrf, [item]), follow_redirects=True)
    assert res.status_code == 200

    bills = db.find_records("bills", patient_id=p["patient_id"])
    assert len(bills) == 1
    bill = bills.iloc[0].to_dict()
    assert bill["grand_total"] == 15000.0

    detail = client.get(f"/bills/{bill['bill_id']}")
    assert detail.status_code == 200
    assert "3 Months" in detail.text
    assert "15,000" in detail.text or "15000" in detail.text


def test_bill_preview_shows_months(admin_user):
    from fastapi.testclient import TestClient
    from app.main import app

    client = TestClient(app)
    _login(client)

    p = _patient()
    s = _service()
    csrf = _csrf(client)

    item = _month_item(s, months=2, start_month="2026-11", end_month="2026-12")

    data = _form(p, csrf, [item])
    data["action"] = "preview"
    preview = client.post("/bills/new", data=data)

    assert preview.status_code == 200
    assert "2 Months" in preview.text
    assert "10,000" in preview.text or "10000" in preview.text


# ---------------------------------------------------------------------------
# Bill numbering: WC-INV-YYYY-01, -02 ... (har saal 01 se reset)
# ---------------------------------------------------------------------------
def test_bill_numbers_start_from_01_and_increment(admin_user):
    assert db.generate_bill_number("2026-07-01") == "WC-INV-2026-01"

    db.append_record("bills", {"bill_id": "B-1", "bill_number": "WC-INV-2026-01",
                               "bill_date": "2026-07-01"})
    assert db.generate_bill_number("2026-07-01") == "WC-INV-2026-02"

    db.append_record("bills", {"bill_id": "B-2", "bill_number": "WC-INV-2026-02",
                               "bill_date": "2026-07-01"})
    assert db.generate_bill_number("2026-07-01") == "WC-INV-2026-03"


def test_legacy_six_digit_numbers_are_ignored(admin_user):
    for i in (1, 2, 3, 4):
        db.append_record("bills", {
            "bill_id": f"LEG-{i}", "bill_number": f"WC-INV-2026-{i:06d}",
            "bill_date": "2026-01-01",
        })

    # Purane 000001..000004 count me nahi aate -> naya counter 01 se
    assert db.generate_bill_number("2026-07-01") == "WC-INV-2026-01"


def test_bill_numbering_resets_every_year(admin_user):
    db.append_record("bills", {"bill_id": "Y-2026", "bill_number": "WC-INV-2026-07",
                               "bill_date": "2026-12-31"})
    assert db.generate_bill_number("2026-12-31") == "WC-INV-2026-08"
    assert db.generate_bill_number("2027-01-01") == "WC-INV-2027-01"


def test_bill_number_padding_grows_after_99(admin_user):
    assert db.format_bill_number("WC-INV-2026-", 1) == "WC-INV-2026-01"
    assert db.format_bill_number("WC-INV-2026-", 9) == "WC-INV-2026-09"
    assert db.format_bill_number("WC-INV-2026-", 10) == "WC-INV-2026-10"
    assert db.format_bill_number("WC-INV-2026-", 99) == "WC-INV-2026-99"
    assert db.format_bill_number("WC-INV-2026-", 100) == "WC-INV-2026-100"


def test_created_bill_gets_short_number(admin_user):
    p = _patient()
    s = _service()
    payload, _ = billing_service.prepare_bill_payload(
        patient_id=p["patient_id"], bill_type="service", bill_date=db.today_str(),
        items=[_month_item(s)], gst_applicable="no", gst_rate=0,
    )
    first = billing_service.create_bill(payload, user=admin_user, ip="test")
    second = billing_service.create_bill(payload, user=admin_user, ip="test")

    year = db.today_str()[:4]
    assert first["bill_number"] == f"WC-INV-{year}-01"
    assert second["bill_number"] == f"WC-INV-{year}-02"
