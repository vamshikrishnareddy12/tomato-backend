import os
import secrets
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///tomato.db")
JWT_SECRET = os.getenv("JWT_SECRET") or secrets.token_urlsafe(48)
EVAL_ENABLED = os.getenv("EVAL_ENABLED", "false").lower() in {"1", "true", "yes"}
PAYMENT_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
POSTGIS_ENABLED = os.getenv("POSTGIS_ENABLED", "true").lower() in {"1", "true", "yes"}
RADIUS_KM = float(os.getenv("DISPATCH_RADIUS_KM", "15"))
WORKERS = max(1, int(os.getenv("DISPATCH_WORKERS", "2")))
OFFER_SECONDS = 30
OFFLINE_SECONDS = 60
