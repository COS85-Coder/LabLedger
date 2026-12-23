"""Environment configuration (reads .env if present)."""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on", "y"}


def db_path() -> str:
    return os.getenv("DB_PATH", str(BASE_DIR / "data" / "labledger.db"))


def auto_seed() -> bool:
    return _bool("AUTO_SEED", True)


def scheduler_enabled() -> bool:
    return _bool("ENABLE_SCHEDULER", True)


def public_base_url() -> str:
    return os.getenv("PUBLIC_BASE_URL", "").rstrip("/")


def env_alert_defaults() -> dict:
    """Defaults for alert settings from .env (only used when initializing / as fallback)."""
    return {
        "webhook_type": os.getenv("ALERT_WEBHOOK_TYPE", "feishu"),
        "webhook_url": os.getenv("ALERT_WEBHOOK_URL", ""),
        "smtp_host": os.getenv("SMTP_HOST", ""),
        "smtp_port": int(os.getenv("SMTP_PORT", "465") or 465),
        "smtp_user": os.getenv("SMTP_USER", ""),
        "smtp_pass": os.getenv("SMTP_PASS", ""),
        "smtp_to": os.getenv("SMTP_TO", ""),
    }


def llm_config() -> dict:
    return {
        "api_key": os.getenv("LLM_API_KEY", "").strip(),
        "base_url": os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/"),
        "model": os.getenv("LLM_MODEL", "gpt-4o-mini"),
        "timeout": float(os.getenv("LLM_TIMEOUT", "30") or 30),
    }
