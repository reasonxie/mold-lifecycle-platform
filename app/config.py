from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("MOLD_DATA_DIR", str(BASE_DIR / "data")))
UPLOAD_DIR = Path(os.getenv("MOLD_UPLOAD_DIR", str(DATA_DIR / "uploads")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

DB_URL = os.getenv("MOLD_DB_URL", f"sqlite:///{(DATA_DIR / 'mold_platform.db').as_posix()}")
SECRET_KEY = os.getenv("MOLD_SECRET_KEY", "dev-only-change-me-in-production")
SESSION_COOKIE_NAME = "mold_platform_session"
SESSION_MAX_AGE = 60 * 60 * 12  # 12 hours

AI_ENABLED = os.getenv("MOLD_AI_ENABLED", "true").lower() in ("1", "true", "yes")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")

APP_TITLE = "集团模具全生命周期智能管理平台"
APP_VERSION = "v2.0"
