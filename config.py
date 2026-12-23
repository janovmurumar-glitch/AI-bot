import os
from dotenv import load_dotenv

load_dotenv()


def _parse_int_set(value: str) -> set[int]:
    result = set()
    for part in value.split(","):
        s = part.strip()
        if s.isdigit():
            result.add(int(s))
    return result


TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
ONLINECOMPILER_API_KEY = os.getenv("ONLINECOMPILER_API_KEY", "").strip()

# Модели по умолчанию (можно переопределить через .env)
GEMINI_DEFAULT_MODEL = os.getenv("GEMINI_DEFAULT_MODEL", "gemini-3.5-flash-lite").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()
GROQ_FALLBACK_MODEL = os.getenv("GROQ_FALLBACK_MODEL", "openai/gpt-oss-20b").strip()
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openrouter/free").strip()
OPENROUTER_FALLBACK_MODELS = [
    m.strip()
    for m in os.getenv(
        "OPENROUTER_FALLBACK_MODELS",
        "nvidia/nemotron-3-ultra-550b-a55b:free,google/gemma-4-31b-it:free",
    ).split(",")
    if m.strip()
]

WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

OWNER_ID = int(os.getenv("OWNER_ID", "8476738296").strip() or "8476738296")
BASE_ADMIN_IDS = _parse_int_set(os.getenv("BASE_ADMIN_IDS", "7341350695"))
PORT = int(os.getenv("PORT", "8000"))

if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN в .env")
if not (GEMINI_API_KEY or GROQ_API_KEY or OPENROUTER_API_KEY):
    raise RuntimeError(
        "Нужен хотя бы один AI-ключ в .env: GEMINI_API_KEY, GROQ_API_KEY или OPENROUTER_API_KEY"
    )
if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
    raise RuntimeError("Не заданы SUPABASE_URL или SUPABASE_SERVICE_ROLE_KEY в .env")