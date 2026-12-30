"""Public media URL for the exact invoice PDF sent to Digiforest WhatsApp API.

The URL carries an HMAC token derived from the app secret and the bill ID so
Digiforest / Meta can fetch the PDF without a login session, while remaining
unguessable and limited to that one invoice PDF.
"""
from fastapi import APIRouter
from fastapi.responses import Response

from ..services import whatsapp_service

router = APIRouter(tags=["whatsapp"])


@router.get("/whatsapp/invoice-pdf/{bill_id}/{token}")
def whatsapp_invoice_pdf(bill_id: str, token: str):
    path = whatsapp_service.pdf_path_for_token(bill_id, token)
    if not path:
        return Response(status_code=404)
    delivery = whatsapp_service.get_delivery_for_bill(bill_id) or {}
    filename = whatsapp_service.invoice_filename(delivery)
    return Response(
        content=path.read_bytes(),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "private, no-store",
        },
    )
