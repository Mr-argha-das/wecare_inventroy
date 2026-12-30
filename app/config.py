"""Application configuration loaded from environment variables."""
import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-key-change-in-production")
SESSION_COOKIE_NAME = os.environ.get("SESSION_COOKIE_NAME", "wecare_session")
SESSION_MAX_AGE_SECONDS = int(os.environ.get("SESSION_MAX_AGE_SECONDS", "43200"))
TIMEZONE = os.environ.get("TIMEZONE", "Asia/Kolkata")

DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data")))
DOCUMENTS_DIR = Path(os.environ.get("DOCUMENTS_DIR", str(BASE_DIR / "documents")))
PDF_DIR = DOCUMENTS_DIR / "pdf"
GENERATED_DIR = DOCUMENTS_DIR / "generated"
BACKUP_DIR = Path(os.environ.get("BACKUP_DIR", str(BASE_DIR / "backups")))
LOGS_DIR = Path(os.environ.get("LOGS_DIR", str(BASE_DIR / "logs")))
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", str(BASE_DIR / "app" / "static" / "uploads")))
MAX_UPLOAD_MB = float(os.environ.get("MAX_UPLOAD_MB", "5"))

DEFAULT_ADMIN_USERNAME = os.environ.get("DEFAULT_ADMIN_USERNAME", "admin")
DEFAULT_ADMIN_PASSWORD = os.environ.get("DEFAULT_ADMIN_PASSWORD", "Admin@123")

GST_DEFAULT_RATE = float(os.environ.get("GST_DEFAULT_RATE", "0"))
CURRENCY_SYMBOL = os.environ.get("CURRENCY_SYMBOL", "₹")

# ---------------------------------------------------------------------------
# Digiforest WhatsApp Business API (invoice delivery)
# Credentials live ONLY in environment variables; never in the DB or templates.
# ---------------------------------------------------------------------------
DIGIFOREST_API_BASE_URL = os.environ.get("DIGIFOREST_API_BASE_URL", "").strip().rstrip("/")
DIGIFOREST_API_KEY = os.environ.get("DIGIFOREST_API_KEY", "").strip()
DIGIFOREST_TEMPLATE_NAME = os.environ.get("DIGIFOREST_TEMPLATE_NAME", "invoicefinal").strip()
DIGIFOREST_TEMPLATE_LANGUAGE = os.environ.get("DIGIFOREST_TEMPLATE_LANGUAGE", "en_US").strip()
DIGIFOREST_COUNTRY_CODE = os.environ.get("DIGIFOREST_COUNTRY_CODE", "91").strip()
# "e164_plus" -> +919876543210 (default); "digits" -> 919876543210
DIGIFOREST_PHONE_FORMAT = os.environ.get("DIGIFOREST_PHONE_FORMAT", "e164_plus").strip().lower()
DIGIFOREST_ENABLED = os.environ.get("DIGIFOREST_ENABLED", "1").strip().lower() not in ("0", "false", "no")
# Public HTTPS base URL of this app, reachable by Digiforest/Meta to fetch the PDF.
DIGIFOREST_PUBLIC_BASE_URL = os.environ.get("DIGIFOREST_PUBLIC_BASE_URL", "").strip().rstrip("/")
# "auto" (URL when public base is set, else base64 data URI), "url" or "data_uri".
DIGIFOREST_PDF_MODE = os.environ.get("DIGIFOREST_PDF_MODE", "auto").strip().lower()
# Request body shape for POST /messages/template:
#   "digiforest" (default) -> {"phone", "template_name", "template_language", "language", "components"}
#   "meta"                 -> Meta Cloud API style {"messaging_product", "to", "type", "template": {...}}
# Use scripts/probe_digiforest.py to find which one your Digiforest account accepts.
DIGIFOREST_PAYLOAD_STYLE = os.environ.get("DIGIFOREST_PAYLOAD_STYLE", "digiforest").strip().lower()
DIGIFOREST_TIMEOUT_SECONDS = float(os.environ.get("DIGIFOREST_TIMEOUT_SECONDS", "20"))
DIGIFOREST_MAX_RETRIES = max(1, int(os.environ.get("DIGIFOREST_MAX_RETRIES", "3")))

ALLOWED_LOGO_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}

APP_NAME = "WE CARE HOME HEALTHCARE"
APP_SHORT = "WE CARE"

for _d in (DATA_DIR, PDF_DIR, GENERATED_DIR, BACKUP_DIR, LOGS_DIR, UPLOAD_DIR, DATA_DIR / "backups"):
    _d.mkdir(parents=True, exist_ok=True)
