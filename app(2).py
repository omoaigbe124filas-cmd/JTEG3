# ============================================================
# VINCI AI — JTEG INTELLIGENCE PLATFORM
# BLOCK 1 OF 6
# FOUNDATION, CONFIGURATION AND POSTGRESQL DATABASE
# ============================================================

# FIXED: 21 — removed unused imports and dead policy declarations.
import os
import re
import io
import json
import uuid
import base64
import hashlib
import hmac
import secrets
import logging
import time
import zipfile
from html.parser import HTMLParser
from urllib.parse import quote_plus, urlparse
from pathlib import Path
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

import streamlit as st
import httpx
import bcrypt
import streamlit.components.v1 as components

from sqlalchemy import create_engine, text
from sqlalchemy.pool import QueuePool


# ============================================================
# 1. APPLICATION CONFIGURATION
# ============================================================

APP_NAME = "VINCI AI"
APP_VERSION = "4.1"
APP_BRAND = "JTEG INTELLIGENCE PLATFORM"

PRIMARY_MODEL = "gemini-3.5-flash-lite"
FALLBACK_MODEL = "gemini-3.1-flash-lite"
FALLBACK_2_MODEL = "gemma-4-26b"
RESEARCH_PRIMARY_MODEL = PRIMARY_MODEL
RESEARCH_FALLBACK_MODEL = FALLBACK_MODEL

MAX_UPLOAD_MB = 15
MAX_DOCUMENT_CHARS = 50000

SESSION_DAYS = 30
VERIFICATION_MINUTES = 10
MAX_VERIFICATION_ATTEMPTS = 5
MAX_AUTH_FAILURES = 5
AUTH_LOCKOUT_MINUTES = 15
AI_POLICY = {
    "free_only": True,
    "paid_models": False,
    "automatic_purchases": False,
    "paid_fallback": False
}

OPENROUTER_POLICY = {
    "enabled": True,
    "research_only": True,
    "image_only_approved_free_models": True,
    "paid_models": False
}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("vinci")


# ============================================================
# 2. SECRET MANAGEMENT
# ============================================================

def get_secret(name, default=None):

    try:
        value = st.secrets.get(name)

        if value:
            return value

    except Exception:
        pass

    return os.environ.get(name, default)


# App-level usage limits; these are not Google's account/project quota values.
# Resolve secrets only after get_secret has been defined.
DAILY_AI_CALL_LIMIT = max(1, int(get_secret("DAILY_AI_CALL_LIMIT", 20)))
DAILY_AI_TOKEN_LIMIT = max(1, int(get_secret("DAILY_AI_TOKEN_LIMIT", 50000)))
MAX_OUTPUT_TOKENS = max(256, min(int(get_secret("MAX_OUTPUT_TOKENS", 2048)), 8192))


AI_429_FALLBACK_DELAY_SECONDS = max(
    0.0, float(get_secret("AI_429_FALLBACK_DELAY_SECONDS", 2))
)


DATABASE_URL = get_secret("DATABASE_URL")

GEMINI_API_KEY = get_secret("GEMINI_API_KEY")
_raw_gemini_keys = get_secret("GEMINI_API_KEYS", "") or ""
GEMINI_API_KEYS = list(dict.fromkeys(
    [str(k).strip() for k in str(_raw_gemini_keys).replace("\n", ",").split(",") if str(k).strip()]
    + ([str(GEMINI_API_KEY).strip()] if GEMINI_API_KEY else [])
))
OPENROUTER_API_KEY = get_secret("OPENROUTER_API_KEY")

OPENROUTER_RESEARCH_MODEL = get_secret(
    "OPENROUTER_RESEARCH_MODEL"
)

SMTP_HOST = get_secret("SMTP_HOST")
SMTP_PORT = int(get_secret("SMTP_PORT", 587))
SMTP_USERNAME = get_secret("SMTP_USERNAME")
SMTP_PASSWORD = get_secret("SMTP_PASSWORD")
SMTP_FROM_EMAIL = get_secret("SMTP_FROM_EMAIL")

COOKIE_SECRET = get_secret("COOKIE_SECRET")
if not COOKIE_SECRET:
    logger.warning("COOKIE_SECRET is not configured; persistent login cookies are disabled.")

ADMIN_EMAILS = [
    item.strip().lower()
    for item in get_secret("ADMIN_EMAILS", "").split(",")
    if item.strip()
]


# ============================================================
# 3. STREAMLIT CONFIGURATION
# ============================================================

st.set_page_config(
    page_title=APP_NAME,
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="expanded"
)


# ============================================================
# 4. GENERAL UTILITIES
# ============================================================

def utc_now():
    return datetime.now(timezone.utc)


def get_user_timezone():
    try:
        browser_timezone = st.context.timezone
        if browser_timezone:
            return ZoneInfo(browser_timezone)
    except Exception:
        pass
    return datetime.now().astimezone().tzinfo or timezone.utc


def new_id():
    return str(uuid.uuid4())


def normalize_email(email):
    return str(email or "").strip().lower()


def hash_value(value):
    return hashlib.sha256(
        str(value).encode("utf-8")
    ).hexdigest()


def safe_text(value, maximum=50000):
    # FIXED: 12 — user-provided strings are treated as text, never trusted HTML.
    return str(value or "").strip()[:maximum]


def generate_token():
    return secrets.token_urlsafe(48)




# ============================================================
# 5. POSTGRESQL ENGINE
# ============================================================

@st.cache_resource(show_spinner=False)
def get_database_engine():

    if not DATABASE_URL:
        raise RuntimeError(
            "DATABASE_URL is missing from Streamlit secrets."
        )

    url = DATABASE_URL.strip()

    if url.startswith("postgres://"):
        url = url.replace(
            "postgres://",
            "postgresql+psycopg://",
            1
        )

    elif url.startswith("postgresql://"):
        url = url.replace(
            "postgresql://",
            "postgresql+psycopg://",
            1
        )

    return create_engine(
        url,
        poolclass=QueuePool,
        pool_size=5,
        max_overflow=5,
        pool_pre_ping=True,
        pool_recycle=1800,
        connect_args={"connect_timeout": 15}
    )


def execute_sql(query, params=None, fetch=False):

    engine = get_database_engine()

    with engine.begin() as connection:

        result = connection.execute(
            text(query),
            params or {}
        )

        if fetch:
            return [dict(row) for row in result.mappings()]

        return result.rowcount


# FIXED: 1, 10, 24 — database-backed rate limits survive Streamlit reruns.
def _rate_scope(action, identifier):
    return hash_value(f"{action}:{normalize_email(identifier)}")


def check_rate_limit(action, identifier, max_attempts=MAX_AUTH_FAILURES):
    scope = _rate_scope(action, identifier)
    rows = execute_sql(
        "SELECT failures, window_started_at, locked_until FROM auth_rate_limits WHERE scope = :scope",
        {"scope": scope},
        fetch=True
    )
    if not rows:
        return True
    row = rows[0]
    now = utc_now()
    if row.get("locked_until") and row["locked_until"] > now:
        return False
    if row["window_started_at"] and row["window_started_at"] < now - timedelta(minutes=AUTH_LOCKOUT_MINUTES):
        execute_sql("DELETE FROM auth_rate_limits WHERE scope = :scope", {"scope": scope})
        return True
    return int(row.get("failures") or 0) < max_attempts


def record_failed_attempt(action, identifier, details=""):
    # FIXED: 24 — failed sign-in attempts are recorded for security monitoring.
    scope = _rate_scope(action, identifier)
    execute_sql(
        """
        INSERT INTO auth_rate_limits (scope, failures, window_started_at, locked_until)
        VALUES (:scope, 1, NOW(), NULL)
        ON CONFLICT (scope) DO UPDATE SET
            failures = CASE
                WHEN auth_rate_limits.window_started_at < NOW() - (:window_minutes * INTERVAL '1 minute')
                THEN 1 ELSE auth_rate_limits.failures + 1 END,
            window_started_at = CASE
                WHEN auth_rate_limits.window_started_at < NOW() - (:window_minutes * INTERVAL '1 minute')
                THEN NOW() ELSE auth_rate_limits.window_started_at END,
            locked_until = CASE
                WHEN (
                    CASE WHEN auth_rate_limits.window_started_at < NOW() - (:window_minutes * INTERVAL '1 minute')
                         THEN 1 ELSE auth_rate_limits.failures + 1 END
                ) >= :max_attempts
                THEN NOW() + (:window_minutes * INTERVAL '1 minute')
                ELSE auth_rate_limits.locked_until END
        """,
        {"scope": scope, "window_minutes": AUTH_LOCKOUT_MINUTES, "max_attempts": MAX_AUTH_FAILURES}
    )
    # Failed login events are recorded without storing the supplied password.
    if action == "login":
        try:
            execute_sql(
                """INSERT INTO admin_activity_logs (id, user_id, action, details, created_at)
                   VALUES (:id, NULL, 'failed_login', :details, NOW())""",
                {"id": new_id(), "details": safe_text(details or "Failed sign-in attempt", 300)}
            )
        except Exception:
            logger.exception("Failed-login audit logging failed.")


def clear_rate_limit(action, identifier):
    execute_sql(
        "DELETE FROM auth_rate_limits WHERE scope = :scope",
        {"scope": _rate_scope(action, identifier)}
    )


def enforce_ai_daily_limit(user_id):
    # FIXED: 1 — cap aggregate Gemini/OpenRouter requests per user per UTC day.
    if not user_id:
        raise PermissionError("Sign in is required for AI requests.")
    rows = execute_sql(
        """SELECT COUNT(*) AS total FROM provider_usage
           WHERE user_id = :user_id AND created_at >= date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'""",
        {"user_id": str(user_id)},
        fetch=True
    )
    if rows and int(rows[0]["total"]) >= DAILY_AI_CALL_LIMIT:
        raise RuntimeError("Your daily AI request limit has been reached. Please try again tomorrow.")
    token_rows = execute_sql(
        """SELECT COALESCE(SUM(total_tokens), 0) AS total_tokens FROM provider_usage
           WHERE user_id = :user_id AND success = TRUE
             AND created_at >= date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'""",
        {"user_id": str(user_id)}, fetch=True
    )
    used_tokens = int(token_rows[0]["total_tokens"] or 0) if token_rows else 0
    if used_tokens >= DAILY_AI_TOKEN_LIMIT:
        raise RuntimeError("Your daily AI token allowance has been reached. Please try again tomorrow.")


# FIXED: 2 — browser cookie is signed with COOKIE_SECRET; database token remains hashed.
def _cookie_signature(token):
    if not COOKIE_SECRET:
        return ""
    return hmac.new(str(COOKIE_SECRET).encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()


def set_auth_cookie(token, max_age=SESSION_DAYS * 86400):
    # FIXED: 2 — cookie is signed and set with 30-day lifetime and Secure/SameSite flags.
    if not COOKIE_SECRET or not token:
        return False
    signed_value = f"{token}.{_cookie_signature(token)}"
    cookie_value = json.dumps(signed_value)
    components.html(
        f"""<script>
        try {{
          const v = {cookie_value};
          window.parent.document.cookie = "vinci_auth=" + encodeURIComponent(v) +
            "; Max-Age={int(max_age)}; Path=/; SameSite=Lax; Secure";
        }} catch (e) {{ }}
        </script>""",
        height=0,
        width=0
    )
    return True


def get_auth_cookie():
    try:
        raw = st.context.cookies.get("vinci_auth")
    except Exception:
        raw = None
    if not raw:
        return None
    try:
        from urllib.parse import unquote
        value = unquote(raw)
        if value.startswith('"') and value.endswith('"'):
            value = json.loads(value)
        token, signature = value.rsplit(".", 1)
        if not secrets.compare_digest(signature, _cookie_signature(token)):
            return None
        return token
    except Exception:
        return None


def clear_auth_cookie():
    components.html(
        """<script>
        try { window.parent.document.cookie = "vinci_auth=; Max-Age=0; Path=/; SameSite=Lax; Secure"; }
        catch (e) {}
        </script>""",
        height=0,
        width=0
    )


def test_database_connection():

    try:

        execute_sql("SELECT 1")

        return True

    except Exception as error:

        logger.exception("Database connection failed.")
        raise error


# ============================================================
# 6. DATABASE INITIALIZATION
# ============================================================

def initialize_database():

    statements = [

        """
        CREATE TABLE IF NOT EXISTS users (
            id VARCHAR(36) PRIMARY KEY,
            full_name VARCHAR(200) NOT NULL,
            email VARCHAR(320) UNIQUE NOT NULL,
            phone VARCHAR(40),
            job_description TEXT,
            password_hash TEXT NOT NULL,
            is_verified BOOLEAN DEFAULT FALSE,
            is_active BOOLEAN DEFAULT TRUE,
            role VARCHAR(30) DEFAULT 'user',
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW(),
            last_login TIMESTAMPTZ,
            login_count INTEGER DEFAULT 0
        )
        """,
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS account_status VARCHAR(30) NOT NULL DEFAULT 'active'",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS full_name VARCHAR(200)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS email VARCHAR(320)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone VARCHAR(40)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS job_description TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_verified BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS role VARCHAR(30) NOT NULL DEFAULT 'user'",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT NOW()",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login TIMESTAMPTZ",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS login_count INTEGER NOT NULL DEFAULT 0",

        """
        CREATE TABLE IF NOT EXISTS verification_codes (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id)
                ON DELETE CASCADE,
            code_hash TEXT NOT NULL,
            code_salt VARCHAR(64),
            expires_at TIMESTAMPTZ NOT NULL,
            attempts INTEGER DEFAULT 0,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """,
        "ALTER TABLE verification_codes ADD COLUMN IF NOT EXISTS code_salt VARCHAR(64)",

        """
        CREATE TABLE IF NOT EXISTS sessions (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id)
                ON DELETE CASCADE,
            token_hash TEXT UNIQUE NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            revoked BOOLEAN DEFAULT FALSE
        )
        """,

        """
        CREATE TABLE IF NOT EXISTS conversations (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id)
                ON DELETE CASCADE,
            title VARCHAR(300) DEFAULT 'New conversation',
            is_archived BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        )
        """,

        """
        CREATE TABLE IF NOT EXISTS messages (
            id VARCHAR(36) PRIMARY KEY,
            conversation_id VARCHAR(36) NOT NULL
                REFERENCES conversations(id) ON DELETE CASCADE,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id)
                ON DELETE CASCADE,
            role VARCHAR(30) NOT NULL,
            content TEXT NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """,

        """
        CREATE TABLE IF NOT EXISTS saved_items (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id)
                ON DELETE CASCADE,
            title VARCHAR(300),
            content TEXT,
            item_type VARCHAR(50) DEFAULT 'general',
            created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """,

        """
        CREATE TABLE IF NOT EXISTS library_files (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id)
                ON DELETE CASCADE,
            filename VARCHAR(500) NOT NULL,
            storage_path TEXT NOT NULL,
            file_type VARCHAR(100),
            file_size BIGINT DEFAULT 0,
            extracted_text TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """,

        """
        CREATE TABLE IF NOT EXISTS reminders (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id)
                ON DELETE CASCADE,
            title VARCHAR(300) NOT NULL,
            description TEXT,
            reminder_time TIMESTAMPTZ NOT NULL,
            is_completed BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """,

        """
        CREATE TABLE IF NOT EXISTS workspace_sessions (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id)
                ON DELETE CASCADE,
            workspace VARCHAR(100) NOT NULL,
            session_data JSONB DEFAULT '{}'::jsonb,
            updated_at TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(user_id, workspace)
        )
        """,

        """
        CREATE TABLE IF NOT EXISTS provider_usage (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36),
            provider VARCHAR(100),
            model VARCHAR(200),
            workspace VARCHAR(100),
            success BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """,

        """
        CREATE TABLE IF NOT EXISTS admin_activity_logs (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36),
            action VARCHAR(200),
            details TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """,

        """
        CREATE TABLE IF NOT EXISTS generated_images (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id)
                ON DELETE CASCADE,
            prompt TEXT,
            storage_path TEXT NOT NULL,
            model VARCHAR(200),
            created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """,
        # FIXED: 1, 5, 10 — persistent authentication throttling and password resets.
        """
        CREATE TABLE IF NOT EXISTS auth_rate_limits (
            scope VARCHAR(128) PRIMARY KEY,
            failures INTEGER NOT NULL DEFAULT 0,
            window_started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            locked_until TIMESTAMPTZ
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS password_reset_codes (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            code_hash TEXT NOT NULL,
            code_salt VARCHAR(64),
            expires_at TIMESTAMPTZ NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """,
        "ALTER TABLE password_reset_codes ADD COLUMN IF NOT EXISTS code_salt VARCHAR(64)",
        "ALTER TABLE provider_usage ADD COLUMN IF NOT EXISTS input_tokens BIGINT",
        "ALTER TABLE provider_usage ADD COLUMN IF NOT EXISTS output_tokens BIGINT",
        "ALTER TABLE provider_usage ADD COLUMN IF NOT EXISTS total_tokens BIGINT",
        "ALTER TABLE provider_usage ADD COLUMN IF NOT EXISTS failed_attempts JSONB NOT NULL DEFAULT '[]'::jsonb",
        "ALTER TABLE provider_usage ADD COLUMN IF NOT EXISTS final_model VARCHAR(200)",
        """
        CREATE TABLE IF NOT EXISTS user_preferences (
            user_id VARCHAR(36) PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            preferences JSONB NOT NULL DEFAULT '{}'::jsonb,
            onboarding_completed BOOLEAN NOT NULL DEFAULT FALSE,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS user_memories (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            memory_text TEXT NOT NULL,
            category VARCHAR(60) NOT NULL DEFAULT 'general',
            importance INTEGER NOT NULL DEFAULT 3,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS projects (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name VARCHAR(240) NOT NULL,
            description TEXT,
            status VARCHAR(40) NOT NULL DEFAULT 'active',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tasks (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            project_id VARCHAR(36) REFERENCES projects(id) ON DELETE SET NULL,
            title VARCHAR(300) NOT NULL,
            description TEXT,
            priority VARCHAR(20) NOT NULL DEFAULT 'normal',
            due_at TIMESTAMPTZ,
            status VARCHAR(30) NOT NULL DEFAULT 'open',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS research_reports (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            title VARCHAR(300) NOT NULL,
            research_type VARCHAR(80) NOT NULL DEFAULT 'General',
            question TEXT NOT NULL,
            source_material TEXT,
            source_results JSONB NOT NULL DEFAULT '[]'::jsonb,
            report_text TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            parent_report_id VARCHAR(36) REFERENCES research_reports(id) ON DELETE SET NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS user_notifications (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            title VARCHAR(300) NOT NULL,
            body TEXT,
            notification_type VARCHAR(50) NOT NULL DEFAULT 'info',
            is_read BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS login_mfa_challenges (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            code_hash TEXT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            used BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_login_mfa_user_created ON login_mfa_challenges(user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_memories_user_updated ON user_memories(user_id, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_projects_user_updated ON projects(user_id, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_tasks_user_due ON tasks(user_id, due_at)",
        "CREATE INDEX IF NOT EXISTS idx_research_user_updated ON research_reports(user_id, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_notifications_user_read ON user_notifications(user_id, is_read, created_at DESC)"
    ]

    indexes = [

        "CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)",

        "CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id)",

        "CREATE INDEX IF NOT EXISTS idx_sessions_expiry ON sessions(expires_at)",

        "CREATE INDEX IF NOT EXISTS idx_conversations_user ON conversations(user_id)",

        "CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id)",

        "CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at)",

        "CREATE INDEX IF NOT EXISTS idx_saved_user ON saved_items(user_id)",

        "CREATE INDEX IF NOT EXISTS idx_library_user ON library_files(user_id)",

        "CREATE INDEX IF NOT EXISTS idx_reminders_user ON reminders(user_id)",

        "CREATE INDEX IF NOT EXISTS idx_provider_created ON provider_usage(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_provider_user_created ON provider_usage(user_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_reset_codes_user ON password_reset_codes(user_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_auth_rate_locked ON auth_rate_limits(locked_until)",

        "CREATE INDEX IF NOT EXISTS idx_images_user ON generated_images(user_id)"
    ]

    engine = get_database_engine()

    with engine.begin() as connection:

        for statement in statements:
            connection.execute(text(statement))

        for statement in indexes:
            connection.execute(text(statement))

    return True


# ============================================================
# 7. DEFAULT SESSION STATE
# ============================================================

DEFAULT_STATE = {

    "auth_user": None,
    "authenticated": False,

    "pending_email": None,

    "page": "Dashboard",

    "conversation_id": None,

    "document_context": "",

    "chat_image": None,
    "chat_image_mime": None,

    "chat_uploaded_document_name": None,

    "research_result": None,

    # FIXED: 16 — generation and analysis results have separate state keys.
    "image_gen_result": None,
    "image_analysis_result": None,
    "design_result": None,

    "workspace_sessions": {},
    "is_admin_cached": False,
    "admin_cache_user_id": None
}

for key, value in DEFAULT_STATE.items():

    if key not in st.session_state:
        st.session_state[key] = value


# ============================================================
# 8. STARTUP DATABASE INITIALIZATION
# ============================================================

@st.cache_resource(show_spinner="Connecting to VINCI database...")
def vinci_initialize():

    test_database_connection()

    initialize_database()

    return True


try:

    vinci_initialize()

except Exception as error:

    logger.exception("VINCI AI database initialization failed.")
    st.error("VINCI AI could not start. Please check the deployment configuration.")

    st.info(
        "Check DATABASE_URL and confirm that PostgreSQL "
        "is accessible."
    )

    st.stop()


# ============================================================
# END OF BLOCK 1
# ============================================================


# ============================================================
# VINCI AI — JTEG INTELLIGENCE PLATFORM
# BLOCK 2 OF 6
# AUTHENTICATION, REGISTRATION AND SECURITY
# ============================================================

import smtplib
from email.message import EmailMessage


# ============================================================
# 1. PASSWORD SECURITY
# ============================================================

def hash_password(password):

    password_bytes = password.encode("utf-8")

    return bcrypt.hashpw(
        password_bytes,
        bcrypt.gensalt(rounds=12)
    ).decode("utf-8")


def password_is_strong(password):
    # FIXED: 5 — reject common passwords and require mixed character classes.
    value = str(password or "")
    common = {
        "1234567890", "password123", "password", "qwerty",
        "qwerty123", "12345678", "1111111111", "admin123",
        "letmein123", "iloveyou"
    }
    if len(value) < 10 or value.lower() in common:
        return False
    if value.lower() in {"abcdefghij", "abc1234567"}:
        return False
    return (
        any(c.islower() for c in value)
        and any(c.isupper() for c in value)
        and any(c.isdigit() for c in value)
        and any(not c.isalnum() for c in value)
    )


def verify_password(password, stored_hash):

    try:

        return bcrypt.checkpw(
            password.encode("utf-8"),
            stored_hash.encode("utf-8")
        )

    except Exception:

        return False


# ============================================================
# 2. EMAIL DELIVERY
# ============================================================

def send_email(to_email, subject, body):
    """Send SMTP email without exposing credentials or one-time codes in logs."""
    if not all([SMTP_HOST, SMTP_USERNAME, SMTP_PASSWORD, SMTP_FROM_EMAIL]):
        raise RuntimeError("SMTP configuration is incomplete.")

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = SMTP_FROM_EMAIL
    message["To"] = to_email
    message.set_content(body)

    stage = "connection"
    try:
        import ssl
        context = ssl.create_default_context()
        if int(SMTP_PORT) == 465:
            stage = "implicit TLS handshake"
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=25, context=context) as server:
                stage = "SMTP authentication"
                server.login(SMTP_USERNAME, SMTP_PASSWORD)
                stage = "message delivery"
                server.send_message(message)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=25) as server:
                stage = "EHLO"
                server.ehlo()
                stage = "STARTTLS negotiation"
                server.starttls(context=context)
                server.ehlo()
                stage = "SMTP authentication"
                server.login(SMTP_USERNAME, SMTP_PASSWORD)
                stage = "message delivery"
                server.send_message(message)
    except Exception as exc:
        logger.exception("SMTP delivery failed during %s (host=%s, port=%s).",
                         stage, safe_text(SMTP_HOST, 120), SMTP_PORT)
        raise RuntimeError(
            f"Email delivery failed during {stage}. Check SMTP host, port and security settings."
        ) from exc
    return True


def send_verification_email(email, code):

    body = f"""
Welcome to VINCI AI.

Your email verification code is:

{code}

This code expires in {VERIFICATION_MINUTES} minutes.

If you did not create this account, you can ignore this email.

VINCI AI
JTEG Intelligence Platform
"""

    return send_email(
        email,
        "VINCI AI — Email Verification",
        body
    )


# ============================================================
# 3. USER LOOKUP
# ============================================================

def get_user_by_email(email):

    email = normalize_email(email)

    rows = execute_sql(
        """
        SELECT *
        FROM users
        WHERE email = :email
        LIMIT 1
        """,
        {"email": email},
        fetch=True
    )

    return rows[0] if rows else None


def get_user_by_id(user_id):

    rows = execute_sql(
        """
        SELECT *
        FROM users
        WHERE id = :user_id
        LIMIT 1
        """,
        {"user_id": str(user_id)},
        fetch=True
    )

    return rows[0] if rows else None


# ============================================================
# 4. ADMIN ROLE
# ============================================================

def sync_user_role(user_id):

    user = get_user_by_id(user_id)

    if not user:
        return False

    email = normalize_email(user["email"])

    role = "admin" if email in ADMIN_EMAILS else "user"

    execute_sql(
        """
        UPDATE users
        SET role = :role,
            updated_at = NOW()
        WHERE id = :user_id
        """,
        {
            "role": role,
            "user_id": str(user_id)
        }
    )

    return role


def current_user_is_admin(force_refresh=False):

    # FIXED: 11 — cache the verified role in session state after authentication.
    user = st.session_state.get("auth_user")
    if not isinstance(user, dict):
        return False

    user_id = str(user.get("id") or "")
    if not user_id:
        return False

    if (
        not force_refresh
        and st.session_state.get("admin_cache_user_id") == user_id
    ):
        return bool(st.session_state.get("is_admin_cached", False))

    fresh_user = get_user_by_id(user_id)
    if not fresh_user or not fresh_user.get("is_active"):
        st.session_state["is_admin_cached"] = False
        st.session_state["admin_cache_user_id"] = user_id
        return False

    role = "admin" if normalize_email(fresh_user["email"]) in ADMIN_EMAILS else "user"
    if fresh_user.get("role") != role:
        execute_sql(
            "UPDATE users SET role = :role, updated_at = NOW() WHERE id = :user_id",
            {"role": role, "user_id": user_id}
        )
    st.session_state["is_admin_cached"] = role == "admin"
    st.session_state["admin_cache_user_id"] = user_id
    return role == "admin"


# ============================================================
# 5. VERIFICATION CODE CREATION
# ============================================================

def create_verification_code(user_id):

    code = f"{secrets.randbelow(1000000):06d}"
    code_salt = secrets.token_hex(16)

    execute_sql(
        """
        DELETE FROM verification_codes
        WHERE user_id = :user_id
        """,
        {"user_id": str(user_id)}
    )

    execute_sql(
        """
        INSERT INTO verification_codes (
            id, user_id, code_hash, code_salt, expires_at,
            attempts, created_at
        )
        VALUES (
            :id, :user_id, :code_hash, :code_salt, :expires_at,
            0, NOW()
        )
        """,
        {
            "id": new_id(),
            "user_id": str(user_id),
            "code_hash": hmac.new(
                str(COOKIE_SECRET or "vinci-verification-pepper").encode("utf-8"),
                f"{user_id}:{code_salt}:{code}".encode("utf-8"),
                hashlib.sha256
            ).hexdigest(),
            "code_salt": code_salt,
            "expires_at": utc_now() + timedelta(
                minutes=VERIFICATION_MINUTES
            )
        }
    )

    return code


# ============================================================
# 6. USER REGISTRATION
# ============================================================

def register_user(
    full_name,
    email,
    phone,
    job_description,
    password
):

    full_name = safe_text(full_name, 200)
    email = normalize_email(email)
    phone = safe_text(phone, 40)
    job_description = safe_text(job_description, 1000)

    if not all([
        full_name,
        email,
        phone,
        job_description,
        password
    ]):

        raise ValueError(
            "All registration fields are required."
        )

    if not re.match(
        r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
        email
    ):

        raise ValueError("Invalid email address.")

    if not password_is_strong(password):
        raise ValueError(
            "Use at least 10 characters with uppercase, lowercase, a number and a symbol. Avoid common passwords."
        )

    # FIXED: 3 — duplicate addresses receive the same generic registration response.
    existing_user = get_user_by_email(email)
    if existing_user:
        st.session_state["pending_email"] = email
        if not existing_user.get("is_verified") and check_rate_limit("resend", email):
            record_failed_attempt("resend", email, "Registration verification resend requested")
            existing_code = create_verification_code(existing_user["id"])
            send_verification_email(email, existing_code)
        return True

    user_id = new_id()

    password_hash = hash_password(password)

    execute_sql(
        """
        INSERT INTO users (
            id, full_name, email, phone,
            job_description, password_hash,
            is_verified, is_active, role,
            created_at, updated_at
        )
        VALUES (
            :id, :full_name, :email, :phone,
            :job_description, :password_hash,
            FALSE, TRUE, 'user',
            NOW(), NOW()
        )
        """,
        {
            "id": user_id,
            "full_name": full_name,
            "email": email,
            "phone": phone,
            "job_description": job_description,
            "password_hash": password_hash
        }
    )

    code = create_verification_code(user_id)

    try:

        send_verification_email(email, code)

    except Exception:

        logger.exception(
            "Verification email delivery failed."
        )

        raise RuntimeError(
            "We could not complete the request right now. Please try again later."
        )

    st.session_state["pending_email"] = email

    return True


# ============================================================
# 7. EMAIL VERIFICATION
# ============================================================

def verify_registration_code(email, code):

    email = normalize_email(email)
    code = str(code).strip()

    user = get_user_by_email(email)

    # FIXED: 10 — verification is HMAC-hashed with a server-side secret and rate-limited.
    if not check_rate_limit("verify", email):
        return False
    if not user or user.get("is_verified"):
        record_failed_attempt("verify", email, "Invalid or unavailable verification attempt")
        return False

    rows = execute_sql(
        """
        SELECT *
        FROM verification_codes
        WHERE user_id = :user_id
        ORDER BY created_at DESC
        LIMIT 1
        """,
        {"user_id": user["id"]},
        fetch=True
    )

    if not rows:
        record_failed_attempt("verify", email, "Missing verification code")
        return False

    verification = rows[0]

    if verification["attempts"] >= MAX_VERIFICATION_ATTEMPTS:
        record_failed_attempt("verify", email, "Verification attempt limit reached")
        return False

    if verification["expires_at"] < utc_now():
        record_failed_attempt("verify", email, "Expired verification code")
        return False

    expected_hash = hmac.new(
        str(COOKIE_SECRET or "vinci-verification-pepper").encode("utf-8"),
        f"{user['id']}:{verification.get('code_salt') or ''}:{code}".encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    if not secrets.compare_digest(
        expected_hash,
        verification["code_hash"]
    ):

        execute_sql(
            """
            UPDATE verification_codes
            SET attempts = attempts + 1
            WHERE id = :id
            """,
            {"id": verification["id"]}
        )
        record_failed_attempt("verify", email, "Incorrect verification code")
        return False

    execute_sql(
        """
        UPDATE users
        SET is_verified = TRUE,
            updated_at = NOW()
        WHERE id = :user_id
        """,
        {"user_id": user["id"]}
    )

    execute_sql(
        """
        DELETE FROM verification_codes
        WHERE user_id = :user_id
        """,
        {"user_id": user["id"]}
    )

    clear_rate_limit("verify", email)
    verified_user = get_user_by_id(user["id"])
    sync_user_role(user["id"])
    record_login_activity(user["id"])
    token = create_user_session(user["id"])
    st.session_state["auth_user"] = get_user_by_id(user["id"])
    st.session_state["authenticated"] = True
    st.session_state["is_admin_cached"] = normalize_email(user["email"]) in ADMIN_EMAILS
    st.session_state["admin_cache_user_id"] = user["id"]
    set_auth_cookie(token)
    st.session_state["page"] = "Dashboard"
    return True


# ============================================================
# 8. RESEND VERIFICATION CODE
# ============================================================

def resend_verification_code(email):

    email = normalize_email(email)

    # FIXED: 3 — response does not disclose account existence.
    if not check_rate_limit("resend", email):
        return True
    record_failed_attempt("resend", email, "Verification resend requested")
    user = get_user_by_email(email)
    if user and not user.get("is_verified"):
        code = create_verification_code(user["id"])
        send_verification_email(email, code)
    return True




# FIXED: 5 — password reset codes are short-lived, salted and attempt-limited.
def send_password_reset_code(email):
    email = normalize_email(email)
    if not check_rate_limit("password_reset", email):
        return True
    record_failed_attempt("password_reset", email, "Password reset code requested")
    user = get_user_by_email(email)
    if user and user.get("is_active") and user.get("is_verified"):
        code = f"{secrets.randbelow(1000000):06d}"
        code_salt = secrets.token_hex(16)
        execute_sql("DELETE FROM password_reset_codes WHERE user_id = :uid", {"uid": user["id"]})
        digest = hmac.new(
            str(COOKIE_SECRET or "vinci-reset-pepper").encode("utf-8"),
            f"{user['id']}:{code_salt}:{code}".encode("utf-8"),
            hashlib.sha256
        ).hexdigest()
        execute_sql(
            """INSERT INTO password_reset_codes
               (id, user_id, code_hash, code_salt, expires_at, attempts, created_at)
               VALUES (:id, :uid, :digest, :salt, :expires, 0, NOW())""",
            {"id": new_id(), "uid": user["id"], "digest": digest,
             "salt": code_salt,
             "expires": utc_now() + timedelta(minutes=VERIFICATION_MINUTES)}
        )
        try:
            send_email(
                email,
                "VINCI AI — Password Reset",
                f"Your password reset code is {code}. It expires in {VERIFICATION_MINUTES} minutes."
            )
        except Exception:
            logger.exception("Password reset email delivery failed.")
            raise
    return True


def reset_user_password(email, code, new_password):
    email = normalize_email(email)
    if not check_rate_limit("password_reset", email):
        return False
    if not password_is_strong(new_password):
        raise ValueError("Use a strong password with uppercase, lowercase, a number and a symbol.")
    user = get_user_by_email(email)
    if not user:
        record_failed_attempt("password_reset", email)
        return False
    rows = execute_sql(
        """SELECT * FROM password_reset_codes
           WHERE user_id = :uid ORDER BY created_at DESC LIMIT 1""",
        {"uid": user["id"]}, fetch=True
    )
    if not rows:
        record_failed_attempt("password_reset", email)
        return False
    item = rows[0]
    expected = hmac.new(
        str(COOKIE_SECRET or "vinci-reset-pepper").encode("utf-8"),
        f"{user['id']}:{item.get('code_salt') or ''}:{str(code).strip()}".encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    if item["attempts"] >= MAX_VERIFICATION_ATTEMPTS or item["expires_at"] < utc_now() or not secrets.compare_digest(expected, item["code_hash"]):
        execute_sql("UPDATE password_reset_codes SET attempts = attempts + 1 WHERE id = :id", {"id": item["id"]})
        record_failed_attempt("password_reset", email)
        return False
    execute_sql("UPDATE users SET password_hash = :ph, updated_at = NOW() WHERE id = :uid",
                {"ph": hash_password(new_password), "uid": user["id"]})
    execute_sql("DELETE FROM password_reset_codes WHERE user_id = :uid", {"uid": user["id"]})
    execute_sql("UPDATE sessions SET revoked = TRUE WHERE user_id = :uid", {"uid": user["id"]})
    clear_rate_limit("password_reset", email)
    return True

# ============================================================
# 9. LOGIN ACTIVITY
# ============================================================

def record_login_activity(user_id):

    execute_sql(
        """
        UPDATE users
        SET last_login = NOW(),
            login_count = login_count + 1,
            updated_at = NOW()
        WHERE id = :user_id
        """,
        {"user_id": str(user_id)}
    )

    execute_sql(
        """
        INSERT INTO admin_activity_logs (
            id, user_id, action, details, created_at
        )
        VALUES (
            :id, :user_id, 'login',
            'User signed in', NOW()
        )
        """,
        {
            "id": new_id(),
            "user_id": str(user_id)
        }
    )


# ============================================================
# 10. CREATE USER SESSION
# ============================================================

def create_user_session(user_id):

    token = generate_token()

    token_hash = hash_value(token)

    session_user = get_user_by_id(user_id)
    # Administrators receive a shorter database-backed session lifetime.
    session_lifetime = timedelta(hours=12) if session_user and normalize_email(session_user.get("email")) in ADMIN_EMAILS else timedelta(days=SESSION_DAYS)
    expires_at = utc_now() + session_lifetime

    execute_sql(
        """
        INSERT INTO sessions (
            id, user_id, token_hash,
            expires_at, created_at, revoked
        )
        VALUES (
            :id, :user_id, :token_hash,
            :expires_at, NOW(), FALSE
        )
        """,
        {
            "id": new_id(),
            "user_id": str(user_id),
            "token_hash": token_hash,
            "expires_at": expires_at
        }
    )

    st.session_state["vinci_session_token"] = token

    return token


# ============================================================
# 11. SESSION VALIDATION
# ============================================================

def validate_user_session(token):

    if not token:
        return None

    token_hash = hash_value(token)

    rows = execute_sql(
        """
        SELECT u.*
        FROM sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = :token_hash
          AND s.revoked = FALSE
          AND s.expires_at > NOW()
          AND u.is_active = TRUE
          AND u.is_verified = TRUE
        LIMIT 1
        """,
        {"token_hash": token_hash},
        fetch=True
    )

    return rows[0] if rows else None


# ============================================================
# 12. RESTORE AUTHENTICATED SESSION
# ============================================================

def restore_authenticated_session():

    token = st.session_state.get("vinci_session_token")
    if not token:
        token = get_auth_cookie()
        if token:
            st.session_state["vinci_session_token"] = token

    if not token:
        return False

    user = validate_user_session(token)

    if not user:
        clear_auth_cookie()
        st.session_state.pop("vinci_session_token", None)
        return False

    st.session_state["auth_user"] = user
    st.session_state["authenticated"] = True
    st.session_state["is_admin_cached"] = normalize_email(user["email"]) in ADMIN_EMAILS
    st.session_state["admin_cache_user_id"] = user["id"]

    return True


# ============================================================
# 13. REVOKE SESSION
# ============================================================

def revoke_user_session(token):

    if not token:
        return False

    execute_sql(
        """
        UPDATE sessions
        SET revoked = TRUE
        WHERE token_hash = :token_hash
        """,
        {"token_hash": hash_value(token)}
    )

    return True


# ============================================================
# 14. USER AUTHENTICATION
# ============================================================

def _mfa_required_for_user(user):
    """Determine whether email MFA is required at sign-in.

    Administrator accounts listed in ADMIN_EMAILS intentionally bypass the
    email-MFA challenge so an SMTP outage cannot lock the administrator out.
    Admin access still requires a valid password, an active account, a
    previously verified account email, and the normal database-backed
    session and rate-limit checks. Non-admin users can enable MFA in their
    personal preferences.
    """
    email = normalize_email(user.get("email"))
    if email in ADMIN_EMAILS:
        return False
    prefs = get_user_preferences(user.get("id"))
    return bool((prefs.get("preferences") or {}).get("mfa_enabled", False))


def _mfa_code_hash(challenge_id, code):
    if not COOKIE_SECRET:
        raise RuntimeError('COOKIE_SECRET must be configured before email MFA can be used.')
    payload=f'{challenge_id}:{str(code).strip()}'.encode('utf-8')
    return hmac.new(str(COOKIE_SECRET).encode('utf-8'),payload,hashlib.sha256).hexdigest()


def begin_login_mfa(user):
    code=f"{secrets.randbelow(1000000):06d}"
    challenge_id=new_id()
    execute_sql("INSERT INTO login_mfa_challenges(id,user_id,code_hash,expires_at) VALUES(:id,:uid,:hash,:expiry)",
                {'id':challenge_id,'uid':user['id'],'hash':_mfa_code_hash(challenge_id,code),
                 'expiry':utc_now()+timedelta(minutes=7)})
    send_email(user['email'],'Your VINCI AI sign-in verification code',
               f'Your VINCI AI verification code is {code}. It expires in 7 minutes. If you did not attempt to sign in, ignore this email.')
    st.session_state['pending_mfa_user_id']=user['id']
    st.session_state['pending_mfa_email']=user['email']
    st.session_state['pending_mfa_challenge_id']=challenge_id
    return True


def complete_login_mfa(code):
    challenge_id=st.session_state.get('pending_mfa_challenge_id')
    user_id=st.session_state.get('pending_mfa_user_id')
    if not challenge_id or not user_id: return False
    rows=execute_sql('''SELECT * FROM login_mfa_challenges WHERE id=:id AND user_id=:uid
                        AND used=FALSE AND expires_at>NOW() AND attempts<5''',
                     {'id':challenge_id,'uid':user_id},fetch=True)
    if not rows: return False
    row=rows[0]
    if not hmac.compare_digest(str(row['code_hash']),_mfa_code_hash(challenge_id,code)):
        execute_sql('UPDATE login_mfa_challenges SET attempts=attempts+1 WHERE id=:id',{'id':challenge_id})
        return False
    execute_sql('UPDATE login_mfa_challenges SET used=TRUE WHERE id=:id',{'id':challenge_id})
    user=get_user_by_id(user_id)
    if not user or not user.get('is_active') or not user.get('is_verified'): return False
    record_login_activity(user_id)
    token=create_user_session(user_id)
    user=get_user_by_id(user_id)
    st.session_state['auth_user']=user
    st.session_state['authenticated']=True
    st.session_state['is_admin_cached']=normalize_email(user['email']) in ADMIN_EMAILS
    st.session_state['admin_cache_user_id']=user_id
    set_auth_cookie(token)
    for key in ['pending_mfa_user_id','pending_mfa_email','pending_mfa_challenge_id']:
        st.session_state.pop(key,None)
    if st.session_state['is_admin_cached']:
        record_admin_activity('admin_mfa_login','Administrator completed mandatory email MFA.')
    return True


def authenticate_user(email, password):
    email = normalize_email(email)
    if not check_rate_limit("login", email):
        return False
    user = get_user_by_email(email)
    valid = bool(user and user.get("is_active") and user.get("is_verified")
                 and verify_password(password, user["password_hash"]))
    if not valid:
        record_failed_attempt("login", email, f"Failed login for {email[:3]}***")
        return False
    clear_rate_limit("login", email)
    sync_user_role(user["id"])
    if _mfa_required_for_user(user):
        begin_login_mfa(user)
        return "mfa_required"
    record_login_activity(user["id"])
    token = create_user_session(user["id"])
    user = get_user_by_id(user["id"])
    st.session_state["auth_user"] = user
    st.session_state["authenticated"] = True
    st.session_state["is_admin_cached"] = normalize_email(user["email"]) in ADMIN_EMAILS
    st.session_state["admin_cache_user_id"] = user["id"]
    set_auth_cookie(token)
    return True


# ============================================================
# 15. LOGOUT
# ============================================================

def logout_user():

    token = st.session_state.get(
        "vinci_session_token"
    )

    if token:
        try:
            active_user = st.session_state.get("auth_user") or {}
            if active_user.get("id"):
                execute_sql(
                    """INSERT INTO admin_activity_logs (id, user_id, action, details, created_at)
                       VALUES (:id, :user_id, 'logout', 'User signed out', NOW())""",
                    {"id": new_id(), "user_id": str(active_user["id"])}
                )
        except Exception:
            logger.exception("Logout audit logging failed.")
        revoke_user_session(token)
    clear_auth_cookie()

    for key in [
        "vinci_session_token",
        "auth_user",
        "authenticated",
        "conversation_id",
        "document_context",
        "chat_image",
        "chat_image_mime",
        "chat_uploaded_document_name",
        "is_admin_cached",
        "admin_cache_user_id"
    ]:

        st.session_state.pop(key, None)

    return True


# ============================================================
# 16. ADMIN USER RECORDS
# ============================================================

def get_admin_user_records(limit=50, offset=0):
    # FIXED: 4 — enforce admin authorization inside the data function.
    # FIXED: 20 — paginate user records with limit and offset.
    if not current_user_is_admin(force_refresh=True):
        raise PermissionError("Administrator access required.")
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    return execute_sql(
        """
        SELECT id, full_name, email, role, is_verified, is_active, account_status,
               created_at, last_login, login_count
        FROM users
        ORDER BY created_at DESC, id ASC
        LIMIT :limit OFFSET :offset
        """,
        {"limit": limit, "offset": offset},
        fetch=True
    )


# ============================================================
# 17. ADMIN STATISTICS
# ============================================================

def get_admin_statistics():

    # FIXED: 4 — statistics cannot be queried by non-admin callers.
    if not current_user_is_admin(force_refresh=True):
        raise PermissionError("Administrator access required.")

    queries = {

        "total_users": "SELECT COUNT(*) AS total FROM users",

        "verified_users": """
            SELECT COUNT(*) AS total
            FROM users WHERE is_verified = TRUE
        """,

        "total_conversations": """
            SELECT COUNT(*) AS total FROM conversations
        """,

        "total_messages": """
            SELECT COUNT(*) AS total FROM messages
        """,

        "total_images": """
            SELECT COUNT(*) AS total FROM generated_images
        """
    }

    statistics = {}

    for name, query in queries.items():

        result = execute_sql(
            query,
            fetch=True
        )

        statistics[name] = result[0]["total"]

    return statistics


# ============================================================
# END OF BLOCK 2
# ============================================================


# ============================================================
# VINCI AI — JTEG INTELLIGENCE PLATFORM
# BLOCK 3 OF 6
# AI PROVIDERS, GEMINI, OPENROUTER AND MODEL ROUTING
# ============================================================


# ============================================================
# 1. PROVIDER CONFIGURATION
# ============================================================

GEMINI_API_BASE = (
    "https://generativelanguage.googleapis.com/v1beta/models"
)

OPENROUTER_API_BASE = "https://openrouter.ai/api/v1"

AI_REQUEST_TIMEOUT = 90

AI_SYSTEM_INSTRUCTION = """
You are VINCI AI, the intelligent assistant of the
JTEG Intelligence Platform.

You are a capable, professional, accurate and helpful
AI assistant.

Your areas of assistance include:
- Engineering and technology
- Science and mathematics
- Software development
- Artificial intelligence
- Robotics and automation
- Business and entrepreneurship
- Education and research
- General knowledge and productivity

Give clear, structured and accurate answers.

Do not invent facts, sources, capabilities or results.
When uncertain, explain the uncertainty.

For engineering and technical subjects, explain
important safety limitations.
"""


# ============================================================
# 2. PROVIDER USAGE LOGGING
# ============================================================

def record_provider_usage(
    provider, model, workspace="Chat", success=True, user_id=None,
    input_tokens=None, output_tokens=None, total_tokens=None,
    failed_attempts=None, final_model=None
):
    """One provider_usage row per generation request, including its failover trail."""
    try:
        execute_sql(
            """INSERT INTO provider_usage (
                id, user_id, provider, model, workspace, success, created_at,
                input_tokens, output_tokens, total_tokens, failed_attempts, final_model
            ) VALUES (
                :id, :user_id, :provider, :model, :workspace, :success, NOW(),
                :input_tokens, :output_tokens, :total_tokens,
                CAST(:failed_attempts AS JSONB), :final_model
            )""",
            {
                "id": new_id(), "user_id": str(user_id) if user_id else None,
                "provider": safe_text(provider, 100), "model": safe_text(model, 200),
                "workspace": safe_text(workspace, 100), "success": bool(success),
                "input_tokens": input_tokens, "output_tokens": output_tokens,
                "total_tokens": total_tokens,
                "failed_attempts": json.dumps(failed_attempts or []),
                "final_model": safe_text(final_model or (model if success else ""), 200) or None
            }
        )
    except Exception:
        logger.exception("Provider usage logging failed; preserving successful AI response.")


class GeminiAPIError(RuntimeError):
    def __init__(self, status_code, message, retry_delay=None, reason=None):
        super().__init__(message)
        self.status_code = int(status_code or 0)
        self.retry_delay = retry_delay
        self.reason = reason or ""


def _gemini_post(url, *, json_payload, timeout=AI_REQUEST_TIMEOUT):
    """Try Gemini API keys in order; do not reveal key values in logs/errors."""
    if not GEMINI_API_KEYS:
        raise PermissionError("Gemini API key is missing or invalid.")
    last_response = None
    for index, api_key in enumerate(GEMINI_API_KEYS):
        try:
            response = httpx.post(url, params={"key": api_key}, json=json_payload, timeout=timeout)
        except (httpx.TimeoutException, httpx.NetworkError):
            if index < len(GEMINI_API_KEYS) - 1:
                continue
            raise
        last_response = response
        if response.status_code == 200:
            return response
        if response.status_code not in (401, 403, 429):
            return response
    return last_response


def _parse_retry_delay(error_data, response_text=""):
    values = []
    if isinstance(error_data, dict):
        error_obj = error_data.get("error", {})
        details = error_obj.get("details", []) if isinstance(error_obj, dict) else []
        for detail in details if isinstance(details, list) else []:
            if isinstance(detail, dict):
                if str(detail.get("@type", "")).endswith("RetryInfo"):
                    values.append(detail.get("retryDelay"))
                values.extend(v for k, v in detail.items() if k.lower() in {"retrydelay", "retry_delay"})
        if isinstance(error_obj, dict):
            values.extend(v for k, v in error_obj.items() if k.lower() in {"retrydelay", "retry_delay"})
    for value in values:
        if isinstance(value, (int, float)):
            return max(0.0, float(value))
        if isinstance(value, str):
            m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)s\s*", value)
            if m:
                return max(0.0, float(m.group(1)))
    m = re.search(r'"retryDelay"\s*:\s*"([0-9.]+)s"', response_text or "")
    return max(0.0, float(m.group(1))) if m else None


def _classify_gemini_error(error):
    status = getattr(error, "status_code", 0)
    message = str(error).lower()
    reason = str(getattr(error, "reason", "")).lower()
    if status == 429 or "resource_exhausted" in reason or "quota exceeded" in message:
        return "rate_limit"
    if status == 503:
        return "overload"
    if status in (401, 403) or "api_key_invalid" in message or "invalid api key" in message:
        return "authentication"
    if status == 404 or "model not found" in message or "not supported for generatecontent" in message:
        return "invalid_model"
    if status in (400, 422):
        return "invalid_request"
    if status in (408, 500, 502, 504) or isinstance(error, (httpx.TimeoutException, httpx.NetworkError)):
        return "temporary"
    return "other"


def call_gemini(prompt, history=None, model=None, system_instruction=None, _usage_out=None):
    if not GEMINI_API_KEYS:
        raise PermissionError("Gemini API key is missing or invalid.")
    selected_model = model or PRIMARY_MODEL
    contents = []
    for item in history or []:
        role = item.get("role", "user")
        if role not in ["user", "assistant", "model"]:
            continue
        content = safe_text(item.get("content"), 30000)
        if content:
            contents.append({"role": "model" if role == "assistant" else role, "parts": [{"text": content}]})
    contents.append({"role": "user", "parts": [{"text": safe_text(prompt, 50000)}]})
    payload = {
        "systemInstruction": {"parts": [{"text": system_instruction or AI_SYSTEM_INSTRUCTION}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.7, "topP": 0.95, "maxOutputTokens": MAX_OUTPUT_TOKENS}
    }
    response = _gemini_post(
        f"{GEMINI_API_BASE}/{selected_model}:generateContent", json_payload=payload,
        timeout=AI_REQUEST_TIMEOUT
    )
    if response.status_code != 200:
        try: error_data = response.json()
        except Exception: error_data = {}
        err = error_data.get("error", {}) if isinstance(error_data, dict) else {}
        details = err.get("details", []) if isinstance(err, dict) else []
        reasons = " ".join(str(d.get("reason", "")) for d in details if isinstance(d, dict))
        raise GeminiAPIError(
            response.status_code,
            str(err.get("message") or response.text[:1000]),
            _parse_retry_delay(error_data, response.text), reasons
        )
    data = response.json()
    if _usage_out is not None:
        meta = data.get("usageMetadata", {}) or {}
        _usage_out.update({
            "input_tokens": meta.get("promptTokenCount"),
            "output_tokens": meta.get("candidatesTokenCount"),
            "total_tokens": meta.get("totalTokenCount")
        })
    candidates = data.get("candidates", [])
    if not candidates:
        raise RuntimeError("Gemini returned no response.")
    parts = candidates[0].get("content", {}).get("parts", [])
    answer = "\n".join(p.get("text", "") for p in parts if p.get("text")).strip()
    if not answer:
        raise RuntimeError("Gemini returned empty text.")
    return answer


def _workspace_models(workspace):
    if str(workspace or "").strip().lower() == "deep research":
        return [PRIMARY_MODEL, FALLBACK_MODEL]
    return [PRIMARY_MODEL, FALLBACK_MODEL, FALLBACK_2_MODEL]


def _call_gemini_multimodal(prompt, image_parts, model, generation_config=None, usage_out=None):
    payload = {
        "systemInstruction": {"parts": [{"text": AI_SYSTEM_INSTRUCTION}]},
        "contents": [{"role": "user", "parts": [{"text": safe_text(prompt, 10000)}] + image_parts}],
        "generationConfig": generation_config or {"temperature": 0.4, "maxOutputTokens": MAX_OUTPUT_TOKENS}
    }
    response = _gemini_post(
        f"{GEMINI_API_BASE}/{model}:generateContent", json_payload=payload,
        timeout=AI_REQUEST_TIMEOUT
    )
    if response.status_code != 200:
        try: error_data = response.json()
        except Exception: error_data = {}
        err = error_data.get("error", {}) if isinstance(error_data, dict) else {}
        raise GeminiAPIError(
            response.status_code, str(err.get("message") or response.text[:1000]),
            _parse_retry_delay(error_data, response.text)
        )
    data = response.json()
    if usage_out is not None:
        meta = data.get("usageMetadata", {}) or {}
        usage_out.update({
            "input_tokens": meta.get("promptTokenCount"),
            "output_tokens": meta.get("candidatesTokenCount"),
            "total_tokens": meta.get("totalTokenCount")
        })
    parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
    answer = "\n".join(p.get("text", "") for p in parts if p.get("text")).strip()
    if not answer:
        raise RuntimeError("Gemini returned no image analysis.")
    return answer


def _generate_with_model_failover(prompt, history, workspace, user_id, system_instruction=None,
                                  image_parts=None, generation_config=None):
    models = _workspace_models(workspace)
    failures, usage = [], {}
    for model in models:
        try:
            if image_parts is None:
                answer = call_gemini(prompt, history, model, system_instruction, usage)
            else:
                answer = _call_gemini_multimodal(prompt, image_parts, model, generation_config, usage)
            record_provider_usage(
                "Gemini", model, workspace, True, user_id,
                usage.get("input_tokens"), usage.get("output_tokens"), usage.get("total_tokens"),
                failures, model
            )
            clear_rate_limit("ai", user_id)
            return {"success": True, "answer": answer, "provider": "Gemini",
                    "model": model, "failed_attempts": failures}
        except Exception as error:
            kind = _classify_gemini_error(error)
            failures.append({
                "model": model, "error_type": kind,
                "http_status": getattr(error, "status_code", None)
            })
            logger.warning("Gemini model %s failed (%s).", model, kind)
            if kind not in {"rate_limit", "overload", "invalid_model", "temporary"}:
                break
            if kind == "rate_limit":
                delay = getattr(error, "retry_delay", None)
                time.sleep(AI_429_FALLBACK_DELAY_SECONDS if delay is None else delay)
            # 503: immediate next model. No model is retried in this request.
            # Invalid-model, network and transient service errors move to next model.
    last_model = failures[-1]["model"] if failures else models[0]
    try:
        record_failed_attempt("ai", user_id, "All eligible Gemini models failed")
    except Exception:
        logger.exception("AI failure rate-limit logging failed.")
    record_provider_usage("Gemini", last_model, workspace, False, user_id,
                          failed_attempts=failures, final_model=None)
    raise RuntimeError("VINCI AI is temporarily unable to complete this request. Please try again shortly.")


def is_approved_free_model(model):

    model = str(model or "").strip()

    if not model:
        return False

    # Only explicitly identified free models are accepted.
    return model.endswith(":free")


# ============================================================
# 5. OPENROUTER REQUEST
# ============================================================

def call_openrouter(
    prompt,
    history=None,
    model=None,
    system_instruction=None
):

    if not OPENROUTER_API_KEY:
        raise RuntimeError("OpenRouter API key is missing.")

    selected_model = model

    if not is_approved_free_model(selected_model):

        raise RuntimeError(
            "OpenRouter model rejected. "
            "Only models ending in :free are permitted."
        )

    messages = [{
        "role": "system",
        "content": system_instruction or AI_SYSTEM_INSTRUCTION
    }]

    for item in history or []:

        role = item.get("role", "user")

        if role not in ["user", "assistant"]:
            continue

        content = safe_text(item.get("content"), 30000)

        if content:
            messages.append({
                "role": role,
                "content": content
            })

    messages.append({
        "role": "user",
        "content": safe_text(prompt, 50000)
    })

    response = httpx.post(
        f"{OPENROUTER_API_BASE}/chat/completions",
        headers={
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://vinci-ai.streamlit.app",
            "X-Title": "VINCI AI"
        },
        json={
            "model": selected_model,
            "messages": messages,
            "temperature": 0.7,
            "max_tokens": 8192
        },
        timeout=AI_REQUEST_TIMEOUT
    )

    if response.status_code != 200:

        raise RuntimeError(
            f"OpenRouter returned HTTP {response.status_code}: "
            f"{response.text[:1000]}"
        )

    data = response.json()

    choices = data.get("choices", [])

    if not choices:
        raise RuntimeError("OpenRouter returned no response.")

    answer = (
        choices[0]
        .get("message", {})
        .get("content", "")
    )

    if isinstance(answer, list):

        answer = "\n".join(
            item.get("text", "")
            for item in answer
            if isinstance(item, dict)
        )

    answer = str(answer or "").strip()

    if not answer:
        raise RuntimeError("OpenRouter returned empty text.")

    return answer


# ============================================================
# 6. GENERAL CHAT MODEL ROUTER
# ============================================================

def generate_ai_response(
    prompt, history=None, workspace="Chat", user_id=None, system_instruction=None
):
    prompt = safe_text(prompt, MAX_DOCUMENT_CHARS)
    if not prompt:
        raise ValueError("Your message cannot be empty.")
    enforce_ai_daily_limit(user_id)
    if not check_rate_limit("ai", user_id):
        raise RuntimeError("AI requests are temporarily paused after repeated failures. Please wait and retry.")
    return _generate_with_model_failover(
        prompt, history, workspace, user_id, system_instruction
    )


def generate_research_ai_response(
    prompt, history=None, user_id=None, system_instruction=None
):
    prompt = safe_text(prompt, MAX_DOCUMENT_CHARS)
    if not prompt:
        raise ValueError("Research prompt cannot be empty.")
    enforce_ai_daily_limit(user_id)
    if not check_rate_limit("ai", user_id):
        raise RuntimeError("AI requests are temporarily paused after repeated failures. Please wait and retry.")
    # Strict Gemini-only research chain: Gemma and OpenRouter are not eligible.
    return _generate_with_model_failover(
        prompt, history, "Deep Research", user_id, system_instruction
    )


def get_ai_provider_status():

    return {
        "Gemini configured": bool(GEMINI_API_KEYS),
        "Gemini keys configured": len(GEMINI_API_KEYS),
        "Daily request limit per user": DAILY_AI_CALL_LIMIT,
        "Daily token limit per user": DAILY_AI_TOKEN_LIMIT,
        "Maximum output tokens per request": MAX_OUTPUT_TOKENS,
        "OpenRouter configured": bool(OPENROUTER_API_KEY),
        "OpenRouter research model approved": (
            is_approved_free_model(
                OPENROUTER_RESEARCH_MODEL
            )
        ),
        "General primary model": PRIMARY_MODEL,
         "General fallback model": FALLBACK_MODEL,
        "General second fallback model": FALLBACK_2_MODEL,
        "Research primary model": PRIMARY_MODEL,
        "Research fallback model": FALLBACK_MODEL,
        "Deep Research Gemma enabled": False
    }


# ============================================================
# END OF BLOCK 3
# ============================================================


# ============================================================
# VINCI AI — JTEG INTELLIGENCE PLATFORM
# BLOCK 4 OF 6
# CHAT HISTORY, SAVED ITEMS, LIBRARY AND WORKSPACES
# ============================================================


# ============================================================
# 1. AUTHENTICATED USER HELPER
# ============================================================

def get_current_user_id():

    user = st.session_state.get("auth_user")

    if not isinstance(user, dict):
        return None

    return user.get("id")


def require_user_id():

    user_id = get_current_user_id()

    if not user_id:
        raise PermissionError(
            "Please sign in to continue."
        )

    return str(user_id)


# ============================================================
# 2. CONVERSATION MANAGEMENT
# ============================================================

def create_conversation(title="New conversation"):

    user_id = require_user_id()
    conversation_id = new_id()

    execute_sql(
        """
        INSERT INTO conversations (
            id, user_id, title, is_archived,
            created_at, updated_at
        )
        VALUES (
            :id, :user_id, :title, FALSE, NOW(), NOW()
        )
        """,
        {
            "id": conversation_id,
            "user_id": user_id,
            "title": safe_text(title, 300)
        }
    )

    st.session_state["conversation_id"] = conversation_id
    # FIXED: 15 — document and image context never leaks into a new chat.
    st.session_state["document_context"] = ""
    st.session_state["chat_image"] = None
    st.session_state["chat_image_mime"] = None
    st.session_state["chat_uploaded_document_name"] = None

    return conversation_id


def get_conversations(limit=100, include_archived=False):

    user_id = require_user_id()

    limit = max(1, min(int(limit), 200))

    return execute_sql(
        """
        SELECT
            id, title, is_archived,
            created_at, updated_at
        FROM conversations
        WHERE user_id = :user_id
          AND (
              :include_archived = TRUE
              OR is_archived = FALSE
          )
        ORDER BY updated_at DESC
        LIMIT :limit
        """,
        {
            "user_id": user_id,
            "include_archived": bool(include_archived),
            "limit": limit
        },
        fetch=True
    )


def get_conversation(conversation_id):

    user_id = require_user_id()

    rows = execute_sql(
        """
        SELECT *
        FROM conversations
        WHERE id = :id
          AND user_id = :user_id
        LIMIT 1
        """,
        {
            "id": str(conversation_id),
            "user_id": user_id
        },
        fetch=True
    )

    return rows[0] if rows else None


def rename_conversation(conversation_id, title):

    user_id = require_user_id()

    return execute_sql(
        """
        UPDATE conversations
        SET title = :title,
            updated_at = NOW()
        WHERE id = :id
          AND user_id = :user_id
        """,
        {
            "id": str(conversation_id),
            "user_id": user_id,
            "title": safe_text(title, 300)
        }
    ) > 0


def archive_conversation(conversation_id):

    user_id = require_user_id()

    return execute_sql(
        """
        UPDATE conversations
        SET is_archived = TRUE,
            updated_at = NOW()
        WHERE id = :id
          AND user_id = :user_id
        """,
        {
            "id": str(conversation_id),
            "user_id": user_id
        }
    ) > 0


def delete_conversation(conversation_id):

    user_id = require_user_id()

    deleted = execute_sql(
        """
        DELETE FROM conversations
        WHERE id = :id
          AND user_id = :user_id
        """,
        {
            "id": str(conversation_id),
            "user_id": user_id
        }
    )

    if (
        st.session_state.get("conversation_id")
        == str(conversation_id)
    ):
        st.session_state["conversation_id"] = None

    return deleted > 0


# ============================================================
# 3. MESSAGE MANAGEMENT
# ============================================================

def save_message(
    conversation_id,
    role,
    content
):

    user_id = require_user_id()

    role = str(role).lower().strip()

    if role not in ["user", "assistant", "system"]:
        raise ValueError("Invalid message role.")

    conversation = get_conversation(conversation_id)

    if not conversation:
        raise PermissionError(
            "Conversation not found or access denied."
        )

    content = safe_text(content, MAX_DOCUMENT_CHARS)

    if not content:
        raise ValueError("Message content cannot be empty.")

    message_id = new_id()

    execute_sql(
        """
        INSERT INTO messages (
            id, conversation_id, user_id,
            role, content, created_at
        )
        VALUES (
            :id, :conversation_id, :user_id,
            :role, :content, NOW()
        )
        """,
        {
            "id": message_id,
            "conversation_id": str(conversation_id),
            "user_id": user_id,
            "role": role,
            "content": content
        }
    )

    execute_sql(
        """
        UPDATE conversations
        SET updated_at = NOW()
        WHERE id = :id
          AND user_id = :user_id
        """,
        {
            "id": str(conversation_id),
            "user_id": user_id
        }
    )

    return message_id


def get_messages(conversation_id, limit=100):

    # FIXED: 26 — deterministic secondary ordering by message ID.
    user_id = require_user_id()

    conversation = get_conversation(conversation_id)

    if not conversation:
        raise PermissionError(
            "Conversation not found or access denied."
        )

    limit = max(1, min(int(limit), 300))

    return execute_sql(
        """
        SELECT id, role, content, created_at
        FROM messages
        WHERE conversation_id = :conversation_id
          AND user_id = :user_id
        ORDER BY created_at DESC, id DESC
        LIMIT :limit
        """,
        {
            "conversation_id": str(conversation_id),
            "user_id": user_id,
            "limit": limit
        },
        fetch=True
    )[::-1]


def get_ai_history(conversation_id, limit=20):

    messages = get_messages(
        conversation_id,
        limit=limit
    )

    return [
        {
            "role": item["role"],
            "content": item["content"]
        }
        for item in messages
        if item["role"] in ["user", "assistant"]
    ]


def generate_conversation_title(first_message):

    raw_title = str(first_message or "").strip()
    if not raw_title:
        return "New conversation"
    # FIXED: 18 — test the original length before truncating.
    return raw_title[:77].rstrip() + "..." if len(raw_title) > 80 else raw_title


# ============================================================
# 4. SAVED ITEMS
# ============================================================

def save_item(
    title,
    content,
    item_type="general"
):

    user_id = require_user_id()

    item_id = new_id()

    execute_sql(
        """
        INSERT INTO saved_items (
            id, user_id, title,
            content, item_type, created_at
        )
        VALUES (
            :id, :user_id, :title,
            :content, :item_type, NOW()
        )
        """,
        {
            "id": item_id,
            "user_id": user_id,
            "title": safe_text(title, 300),
            "content": safe_text(content, MAX_DOCUMENT_CHARS),
            "item_type": safe_text(item_type, 50)
        }
    )

    return item_id


def get_saved_items(limit=100):

    user_id = require_user_id()

    limit = max(1, min(int(limit), 200))

    return execute_sql(
        """
        SELECT *
        FROM saved_items
        WHERE user_id = :user_id
        ORDER BY created_at DESC
        LIMIT :limit
        """,
        {
            "user_id": user_id,
            "limit": limit
        },
        fetch=True
    )


def delete_saved_item(item_id):

    user_id = require_user_id()

    return execute_sql(
        """
        DELETE FROM saved_items
        WHERE id = :id
          AND user_id = :user_id
        """,
        {
            "id": str(item_id),
            "user_id": user_id
        }
    ) > 0


# ============================================================
# 5. LIBRARY FILE RECORDS
# ============================================================

def save_library_file(
    filename,
    storage_path,
    file_type=None,
    file_size=0,
    extracted_text=""
):

    user_id = require_user_id()

    file_id = new_id()

    execute_sql(
        """
        INSERT INTO library_files (
            id, user_id, filename, storage_path,
            file_type, file_size, extracted_text,
            created_at
        )
        VALUES (
            :id, :user_id, :filename, :storage_path,
            :file_type, :file_size, :extracted_text,
            NOW()
        )
        """,
        {
            "id": file_id,
            "user_id": user_id,
            "filename": safe_text(filename, 500),
            "storage_path": safe_text(storage_path, 2000),
            "file_type": safe_text(file_type, 100),
            "file_size": max(0, int(file_size)),
            "extracted_text": safe_text(
                extracted_text,
                MAX_DOCUMENT_CHARS
            )
        }
    )

    return file_id


def get_library_files(limit=100):

    user_id = require_user_id()

    limit = max(1, min(int(limit), 200))

    return execute_sql(
        """
        SELECT
            id, filename, file_type,
            file_size, created_at
        FROM library_files
        WHERE user_id = :user_id
        ORDER BY created_at DESC
        LIMIT :limit
        """,
        {
            "user_id": user_id,
            "limit": limit
        },
        fetch=True
    )


def get_library_file(file_id):

    user_id = require_user_id()

    rows = execute_sql(
        """
        SELECT *
        FROM library_files
        WHERE id = :id
          AND user_id = :user_id
        LIMIT 1
        """,
        {
            "id": str(file_id),
            "user_id": user_id
        },
        fetch=True
    )

    return rows[0] if rows else None


def delete_library_file(file_id):

    user_id = require_user_id()

    file_record = get_library_file(file_id)

    if not file_record:
        return False

    storage_path = file_record.get("storage_path")

    execute_sql(
        """
        DELETE FROM library_files
        WHERE id = :id
          AND user_id = :user_id
        """,
        {
            "id": str(file_id),
            "user_id": user_id
        }
    )

    # Delete only files inside the application's
    # configured local storage directory.
    if storage_path:

        try:

            base = STORAGE_DIRECTORY.resolve()
            target = Path(storage_path).resolve()

            if base in target.parents and target.is_file():
                target.unlink()

        except Exception:

            logger.exception(
                "Library file cleanup failed."
            )

    return True


# ============================================================
# 6. REMINDERS AND SCHEDULE
# ============================================================

def create_reminder(
    title,
    reminder_time,
    description=""
):

    user_id = require_user_id()

    if isinstance(reminder_time, str):

        reminder_time = datetime.fromisoformat(
            reminder_time.replace("Z", "+00:00")
        )

    if reminder_time.tzinfo is None:

        reminder_time = reminder_time.replace(
            tzinfo=timezone.utc
        )

    reminder_id = new_id()

    execute_sql(
        """
        INSERT INTO reminders (
            id, user_id, title, description,
            reminder_time, is_completed, created_at
        )
        VALUES (
            :id, :user_id, :title, :description,
            :reminder_time, FALSE, NOW()
        )
        """,
        {
            "id": reminder_id,
            "user_id": user_id,
            "title": safe_text(title, 300),
            "description": safe_text(description, 5000),
            "reminder_time": reminder_time
        }
    )

    return reminder_id


def get_reminders(limit=100):

    user_id = require_user_id()

    limit = max(1, min(int(limit), 200))

    return execute_sql(
        """
        SELECT *
        FROM reminders
        WHERE user_id = :user_id
        ORDER BY reminder_time ASC
        LIMIT :limit
        """,
        {
            "user_id": user_id,
            "limit": limit
        },
        fetch=True
    )


def complete_reminder(reminder_id):

    user_id = require_user_id()

    return execute_sql(
        """
        UPDATE reminders
        SET is_completed = TRUE
        WHERE id = :id
          AND user_id = :user_id
        """,
        {
            "id": str(reminder_id),
            "user_id": user_id
        }
    ) > 0


def delete_reminder(reminder_id):

    user_id = require_user_id()

    return execute_sql(
        """
        DELETE FROM reminders
        WHERE id = :id
          AND user_id = :user_id
        """,
        {
            "id": str(reminder_id),
            "user_id": user_id
        }
    ) > 0


# ============================================================
# 7. WORKSPACE SESSION PERSISTENCE
# ============================================================

def save_workspace_session(workspace, session_data):

    user_id = require_user_id()

    workspace = safe_text(workspace, 100)

    if not workspace:
        raise ValueError("Workspace name is required.")

    if not isinstance(session_data, dict):
        raise ValueError("Workspace data must be a dictionary.")

    serialized = json.dumps(
        session_data,
        ensure_ascii=False,
        default=str
    )

    execute_sql(
        """
        INSERT INTO workspace_sessions (
            id, user_id, workspace,
            session_data, updated_at
        )
        VALUES (
            :id, :user_id, :workspace,
            CAST(:session_data AS JSONB), NOW()
        )
        ON CONFLICT (user_id, workspace)
        DO UPDATE SET
            session_data = EXCLUDED.session_data,
            updated_at = NOW()
        """,
        {
            "id": new_id(),
            "user_id": user_id,
            "workspace": workspace,
            "session_data": serialized
        }
    )

    st.session_state.setdefault(
        "workspace_sessions", {}
    )[workspace] = session_data

    return True


def load_workspace_session(workspace):

    user_id = require_user_id()

    rows = execute_sql(
        """
        SELECT session_data
        FROM workspace_sessions
        WHERE user_id = :user_id
          AND workspace = :workspace
        LIMIT 1
        """,
        {
            "user_id": user_id,
            "workspace": safe_text(workspace, 100)
        },
        fetch=True
    )

    if not rows:
        return {}

    data = rows[0]["session_data"]

    if isinstance(data, str):

        try:
            data = json.loads(data)

        except Exception:
            data = {}

    if not isinstance(data, dict):
        data = {}

    st.session_state.setdefault(
        "workspace_sessions", {}
    )[workspace] = data

    return data


# ============================================================
# 8. ADMIN ACTIVITY LOGGING
# ============================================================

def record_admin_activity(action, details=""):

    user_id = get_current_user_id()

    execute_sql(
        """
        INSERT INTO admin_activity_logs (
            id, user_id, action, details, created_at
        )
        VALUES (
            :id, :user_id, :action, :details, NOW()
        )
        """,
        {
            "id": new_id(),
            "user_id": str(user_id) if user_id else None,
            "action": safe_text(action, 200),
            "details": safe_text(details, 5000)
        }
    )

    return True


# ============================================================
# 9. ADMIN USER MANAGEMENT
# ============================================================

def admin_update_user_status(user_id, is_active):

    if not current_user_is_admin(force_refresh=True):
        raise PermissionError("Administrator access required.")

    # FIXED: 19 — self-deactivation is blocked in the function itself.
    if not bool(is_active) and str(user_id) == str(get_current_user_id()):
        raise PermissionError("You cannot deactivate your own administrator account.")

    result = execute_sql(
        """
        UPDATE users
        SET is_active = :is_active,
            updated_at = NOW()
        WHERE id = :user_id
        """,
        {
            "user_id": str(user_id),
            "is_active": bool(is_active)
        }
    )

    if result:

        if not is_active:

            execute_sql(
                """
                UPDATE sessions
                SET revoked = TRUE
                WHERE user_id = :user_id
                """,
                {"user_id": str(user_id)}
            )

        record_admin_activity(
            "user_status_changed",
            f"User {user_id}; active={bool(is_active)}"
        )

    return result > 0


def admin_set_account_status(user_id, status):
    """Suspend, deactivate or reactivate a non-admin user account."""
    if not current_user_is_admin(force_refresh=True):
        raise PermissionError("Administrator access required.")
    status = str(status).strip().lower()
    if status not in {"active", "suspended", "deactivated"}:
        raise ValueError("Unsupported account status.")
    user_id = str(user_id)
    if user_id == str(get_current_user_id()):
        raise PermissionError("You cannot change your own administrator account status here.")
    target = execute_sql("SELECT id, email FROM users WHERE id=:uid LIMIT 1", {"uid": user_id}, fetch=True)
    if not target:
        return False
    if normalize_email(target[0].get("email")) in ADMIN_EMAILS:
        raise PermissionError("This action cannot be applied to an administrator account.")
    active = status == "active"
    result = execute_sql(
        "UPDATE users SET is_active=:active, account_status=:status, updated_at=NOW() WHERE id=:uid",
        {"active": active, "status": status, "uid": user_id}
    )
    if not active:
        execute_sql("UPDATE sessions SET revoked=TRUE WHERE user_id=:uid", {"uid": user_id})
    record_admin_activity("user_" + status, f"Account {target[0]['email']} set to {status}.")
    return result > 0


def admin_delete_user_account(user_id):
    """Permanently delete a non-admin user and database rows with cascading ownership."""
    if not current_user_is_admin(force_refresh=True):
        raise PermissionError("Administrator access required.")
    user_id = str(user_id)
    if user_id == str(get_current_user_id()):
        raise PermissionError("You cannot delete your own administrator account.")
    target = execute_sql("SELECT id, email FROM users WHERE id=:uid LIMIT 1", {"uid": user_id}, fetch=True)
    if not target:
        return False
    email = normalize_email(target[0].get("email"))
    if email in ADMIN_EMAILS:
        raise PermissionError("Administrator accounts cannot be deleted from this panel.")
    # Record the action before deletion; the audit row intentionally survives user deletion.
    record_admin_activity("user_account_deleted", f"Permanently deleted user account {email} (id {user_id}).")
    # Owned rows in the application schema use ON DELETE CASCADE. If a deployment
    # has a legacy restrictive FK, PostgreSQL rejects this transaction safely.
    execute_sql("DELETE FROM users WHERE id=:uid", {"uid": user_id})
    return True


def get_admin_recent_activity(limit=50, offset=0):

    if not current_user_is_admin(force_refresh=True):
        raise PermissionError("Administrator access required.")

    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))

    return execute_sql(
        """
        SELECT l.id, l.user_id, u.email, u.full_name, l.action, l.details, l.created_at
        FROM admin_activity_logs l
        LEFT JOIN users u ON u.id = l.user_id
        ORDER BY l.created_at DESC, l.id ASC
        LIMIT :limit OFFSET :offset
        """,
        {"limit": limit, "offset": offset},
        fetch=True
    )


# ============================================================
# END OF BLOCK 4
# ============================================================

# ============================================================
# VINCI AI — JTEG INTELLIGENCE PLATFORM
# BLOCK 5 OF 6
# DEEP RESEARCH, IMAGE STUDIO, DOCUMENTS AND VOICE
# ============================================================



# ============================================================
# 1. STORAGE CONFIGURATION
# ============================================================

# FIXED: 9 — configurable local path. Streamlit Cloud ephemeral storage is
# cleared on redeploy; set VINCI_STORAGE_PATH to a mounted persistent volume
# during migration to S3/Supabase Storage.
STORAGE_DIRECTORY = Path(get_secret("VINCI_STORAGE_PATH", "vinci_storage")).expanduser()

STORAGE_DIRECTORY.mkdir(
    parents=True,
    exist_ok=True
)
if str(STORAGE_DIRECTORY) == "vinci_storage":
    logger.warning(
        "VINCI is using local ephemeral storage. Streamlit Cloud redeploys can erase uploaded files and generated images; configure VINCI_STORAGE_PATH for persistent mounted storage."
    )

MAX_AUDIO_MB = 20
MAX_IMAGE_MB = 15



# FIXED: 8 — verify content signatures/container members, not browser MIME/extensions.
def validate_file_content(file_bytes, filename):
    if not file_bytes:
        raise ValueError("The uploaded file is empty.")
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        valid = file_bytes.startswith(b"%PDF-")
    elif ext == ".png":
        valid = file_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    elif ext in {".jpg", ".jpeg"}:
        valid = file_bytes.startswith(b"\xff\xd8\xff")
    elif ext == ".webp":
        valid = len(file_bytes) >= 12 and file_bytes[:4] == b"RIFF" and file_bytes[8:12] == b"WEBP"
    elif ext in {".docx", ".xlsx"}:
        valid = False
        try:
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as archive:
                names = set(archive.namelist())
                total_uncompressed = sum(info.file_size for info in archive.infolist())
                if total_uncompressed > 100 * 1024 * 1024:
                    raise ValueError("Document expands beyond the safe processing limit.")
                if archive.testzip() is not None:
                    raise ValueError("The document archive is corrupted.")
                if ext == ".docx":
                    valid = "[Content_Types].xml" in names and "word/document.xml" in names
                else:
                    valid = "[Content_Types].xml" in names and "xl/workbook.xml" in names
        except (zipfile.BadZipFile, OSError):
            valid = False
    elif ext in {".txt", ".csv"}:
        valid = b"\x00" not in file_bytes
        if valid:
            try:
                file_bytes.decode("utf-8-sig")
            except UnicodeDecodeError:
                valid = False
    else:
        raise ValueError("Unsupported file type.")
    if valid and ext in {".png", ".jpg", ".jpeg", ".webp"}:
        try:
            from PIL import Image
            Image.MAX_IMAGE_PIXELS = 25_000_000
            checked_image = Image.open(io.BytesIO(file_bytes))
            expected_formats = {
                ".png": {"PNG"}, ".jpg": {"JPEG"},
                ".jpeg": {"JPEG"}, ".webp": {"WEBP"}
            }
            if checked_image.format not in expected_formats[ext]:
                valid = False
            checked_image.verify()
        except Exception:
            valid = False
    if not valid:
        raise ValueError("File content does not match its claimed file type.")
    return ext


def save_uploaded_file(uploaded_file, user_id):

    if uploaded_file is None:
        raise ValueError("No file was supplied.")

    file_bytes = uploaded_file.getvalue()

    if len(file_bytes) > MAX_UPLOAD_MB * 1024 * 1024:
        raise ValueError("File exceeds the upload limit.")
    validate_file_content(file_bytes, uploaded_file.name)

    user_directory = (
        STORAGE_DIRECTORY / str(user_id)
    ).resolve()

    user_directory.mkdir(
        parents=True,
        exist_ok=True
    )

    original_name = Path(
        uploaded_file.name
    ).name

    extension = Path(original_name).suffix.lower()

    if not re.fullmatch(r"\.[a-z0-9]{1,10}", extension):
        extension = ""

    stored_name = f"{new_id()}{extension}"

    destination = (
        user_directory / stored_name
    ).resolve()

    if user_directory not in destination.parents:
        raise ValueError("Invalid storage path.")

    destination.write_bytes(file_bytes)

    return {
        "path": str(destination),
        "filename": original_name,
        "size": len(file_bytes),
        "type": uploaded_file.type or "application/octet-stream"
    }


# ============================================================
# 2. DOCUMENT TEXT EXTRACTION
# ============================================================

def extract_document_text(file_bytes, filename):

    extension = validate_file_content(file_bytes, filename)

    if extension == ".txt":

        return file_bytes.decode(
            "utf-8",
            errors="replace"
        )[:MAX_DOCUMENT_CHARS]

    if extension == ".csv":

        text_content = file_bytes.decode(
            "utf-8",
            errors="replace"
        )

        return text_content[:MAX_DOCUMENT_CHARS]

    if extension == ".pdf":

        try:

            from pypdf import PdfReader

            reader = PdfReader(
                io.BytesIO(file_bytes)
            )

            extracted = []

            for page in reader.pages[:100]:

                extracted.append(
                    page.extract_text() or ""
                )

            return "\n".join(
                extracted
            )[:MAX_DOCUMENT_CHARS]

        except Exception:
            logger.exception("PDF extraction failed.")
            raise RuntimeError("PDF extraction failed. Check the file and try again.")

    if extension == ".docx":

        try:

            from docx import Document

            document = Document(
                io.BytesIO(file_bytes)
            )

            paragraphs = [
                paragraph.text
                for paragraph in document.paragraphs
                if paragraph.text.strip()
            ]

            return "\n".join(
                paragraphs
            )[:MAX_DOCUMENT_CHARS]

        except Exception:
            logger.exception("DOCX extraction failed.")
            raise RuntimeError("DOCX extraction failed. Check the file and try again.")

    if extension == ".xlsx":

        try:

            from openpyxl import load_workbook

            workbook = load_workbook(
                io.BytesIO(file_bytes),
                read_only=True,
                data_only=True
            )

            extracted = []

            for sheet in workbook.worksheets:

                extracted.append(
                    f"WORKSHEET: {sheet.title}"
                )

                for row in sheet.iter_rows(
                    max_row=500,
                    values_only=True
                ):

                    values = [
                        str(value)
                        for value in row
                        if value is not None
                    ]

                    if values:
                        extracted.append(
                            " | ".join(values)
                        )

            workbook.close()

            return "\n".join(
                extracted
            )[:MAX_DOCUMENT_CHARS]

        except Exception:
            logger.exception("Excel extraction failed.")
            raise RuntimeError("Spreadsheet extraction failed. Check the file and try again.")

    if extension in [".png", ".jpg", ".jpeg", ".webp"]:

        try:

            from PIL import Image
            import pytesseract

            image = Image.open(
                io.BytesIO(file_bytes)
            )

            return pytesseract.image_to_string(
                image
            )[:MAX_DOCUMENT_CHARS]

        except Exception:

            return (
                "Image uploaded. Text extraction is unavailable. "
                "Use VINCI AI image analysis."
            )

    raise ValueError(
        "Unsupported document format. "
        "Supported formats: PDF, DOCX, XLSX, CSV, TXT and images."
    )


# ============================================================
# 3. DOCUMENT UPLOAD AND LIBRARY REGISTRATION
# ============================================================

def process_library_upload(uploaded_file):

    user_id = require_user_id()

    stored = save_uploaded_file(
        uploaded_file,
        user_id
    )

    extracted = ""

    try:

        extracted = extract_document_text(
            uploaded_file.getvalue(),
            uploaded_file.name
        )

    except Exception:

        logger.exception(
            "Document extraction failed."
        )

    file_id = save_library_file(
        filename=stored["filename"],
        storage_path=stored["path"],
        file_type=stored["type"],
        file_size=stored["size"],
        extracted_text=extracted
    )

    return {
        "id": file_id,
        "filename": stored["filename"],
        "size": stored["size"],
        "type": stored["type"],
        "extracted_text": extracted
    }


# ============================================================
# 4. DOCUMENT ANALYSIS
# ============================================================

def analyze_document(
    document_text,
    question,
    user_id=None
):

    document_text = safe_text(
        document_text,
        MAX_DOCUMENT_CHARS
    )

    question = safe_text(question, 10000)

    if not document_text:
        raise ValueError("No document text is available.")

    prompt = f"""
Analyze the following document carefully.

USER'S QUESTION:
{question or "Provide a comprehensive summary."}

DOCUMENT:
{document_text}

Instructions:
1. Use only information supported by the document.
2. Distinguish facts from interpretations.
3. Identify important sections and findings.
4. Explain technical terms where necessary.
5. Mention missing or unclear information.
6. Do not invent information.
"""

    return generate_ai_response(
        prompt=prompt,
        workspace="Document Analysis",
        user_id=user_id
    )


# ============================================================
# 5. DEEP RESEARCH
# ============================================================

# FIXED: 22 — cache identical research reports for one hour to reduce provider usage.
@st.cache_data(ttl=3600, show_spinner=False)
def cached_research_response(research_prompt, user_id):
    return generate_research_ai_response(
        prompt=research_prompt,
        user_id=user_id,
        system_instruction=AI_SYSTEM_INSTRUCTION
    )


def run_deep_research(research_question, source_material="", user_id=None, research_type="General", report_id=None):
    result, sources = research_with_web(research_question, research_type, source_material, user_id)
    st.session_state["research_result"] = result
    st.session_state["research_sources"] = sources
    save_research_report(research_question, research_type, result["answer"], sources, source_material, report_id)
    return result


# ============================================================
# 6. IMAGE ANALYSIS
# ============================================================

def analyze_uploaded_image(image_bytes, mime_type, question="Describe and analyze this image."):
    if not GEMINI_API_KEYS:
        raise RuntimeError("Gemini API key is missing.")
    active_user_id = get_current_user_id()
    enforce_ai_daily_limit(active_user_id)
    if not check_rate_limit("ai", active_user_id):
        raise RuntimeError("AI requests are temporarily paused after repeated failures.")
    if len(image_bytes) > MAX_IMAGE_MB * 1024 * 1024:
        raise ValueError("Image is too large.")
    if mime_type not in ["image/png", "image/jpeg", "image/webp"]:
        raise ValueError("Unsupported image format.")
    from PIL import Image
    try:
        verified_image = Image.open(io.BytesIO(image_bytes))
        verified_image.verify()
        actual_format = verified_image.format
    except Exception:
        raise ValueError("The uploaded content is not a valid image.")
    if actual_format not in {"PNG", "JPEG", "WEBP"}:
        raise ValueError("Unsupported image content.")
    image_parts = [{
        "inlineData": {
            "mimeType": mime_type,
            "data": base64.b64encode(image_bytes).decode("utf-8")
        }
    }]
    result = _generate_with_model_failover(
        safe_text(question, 10000), None, "Image Analysis", active_user_id,
        image_parts=image_parts,
        generation_config={"temperature": 0.4, "maxOutputTokens": MAX_OUTPUT_TOKENS}
    )
    return result["answer"]


def fetch_https_image(url, timeout=120, max_redirects=5):
    current = str(url)
    from urllib.parse import urljoin
    for _ in range(max_redirects + 1):
        if not current.lower().startswith("https://"):
            raise RuntimeError("Image download redirects must remain on HTTPS.")
        response = httpx.get(current, timeout=timeout, follow_redirects=False)
        if response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("location")
            if not location:
                raise RuntimeError("Image provider returned an invalid redirect.")
            current = urljoin(current, location)
            continue
        return response
    raise RuntimeError("Image download exceeded the redirect limit.")


def generate_image(prompt, user_id=None):
    # FIXED: 6 — use the free Pollinations image endpoint instead of assuming
    # arbitrary OpenRouter :free chat models support /images/generations.
    active_user_id = str(user_id or get_current_user_id() or "")
    enforce_ai_daily_limit(active_user_id)
    if not check_rate_limit("ai", active_user_id):
        raise RuntimeError("AI requests are temporarily paused after repeated failures.")
    prompt = safe_text(prompt, 10000)
    if not prompt:
        raise ValueError("Image prompt is empty.")

    from urllib.parse import quote
    image_endpoint = (
        "https://image.pollinations.ai/prompt/"
        + quote(prompt, safe="")
    )
    image_endpoint += "?model=flux&nologo=true&safe=true"
    try:
        response = fetch_https_image(image_endpoint, timeout=120)
    except Exception:
        record_failed_attempt("ai", active_user_id, "Image generation transport failed")
        logger.exception("Free image generation transport failed.")
        raise RuntimeError("Free image generation service is temporarily unavailable.") from None

    if response.status_code != 200:
        record_failed_attempt("ai", active_user_id, "Free image generation request failed")
        raise RuntimeError("Free image generation service is temporarily unavailable.")
    clear_rate_limit("ai", active_user_id)

    image_bytes = response.content
    if len(image_bytes) > MAX_IMAGE_MB * 1024 * 1024:
        raise RuntimeError("Generated image exceeds the size limit.")

    from PIL import Image
    try:
        image = Image.open(io.BytesIO(image_bytes))
        image.verify()
        image = Image.open(io.BytesIO(image_bytes))
        image.load()
    except Exception:
        raise RuntimeError("The image provider did not return a valid image.")

    user_id = str(user_id or require_user_id())
    user_directory = (STORAGE_DIRECTORY / user_id).resolve()
    user_directory.mkdir(parents=True, exist_ok=True)
    image_id = new_id()
    image_path = (user_directory / f"{image_id}.png").resolve()
    if user_directory not in image_path.parents:
        raise RuntimeError("Invalid image storage path.")
    image.convert("RGB").save(image_path, format="PNG")

    execute_sql(
        """
        INSERT INTO generated_images (
            id, user_id, prompt, storage_path, model, created_at
        )
        VALUES (:id, :user_id, :prompt, :storage_path, :model, NOW())
        """,
        {
            "id": image_id,
            "user_id": user_id,
            "prompt": prompt,
            "storage_path": str(image_path),
            "model": "Pollinations Flux (free)"
        }
    )
    record_provider_usage(
        "Pollinations", "Flux", "Image Studio", True, user_id
    )
    return {
        "id": image_id,
        "path": str(image_path),
        "prompt": prompt,
        "model": "Pollinations Flux (free)"
    }


# ============================================================
# 8. AUDIO TRANSCRIPTION
# ============================================================

def transcribe_audio(audio_bytes, mime_type):

    if not GEMINI_API_KEYS:
        raise RuntimeError("Gemini API key is missing.")
    active_user_id = get_current_user_id()
    enforce_ai_daily_limit(active_user_id)  # FIXED: 1
    if not check_rate_limit("ai", active_user_id):
        raise RuntimeError("AI requests are temporarily paused after repeated failures.")

    if len(audio_bytes) > MAX_AUDIO_MB * 1024 * 1024:
        raise ValueError("Audio file is too large.")

    allowed_types = [
        "audio/wav",
        "audio/mpeg",
        "audio/mp3",
        "audio/mp4",
        "audio/aac",
        "audio/ogg",
        "audio/webm",
        "audio/flac"
    ]

    if mime_type not in allowed_types:
        raise ValueError("Unsupported audio format.")
    # FIXED: 8 — validate common audio container signatures.
    audio_signatures = (
        audio_bytes.startswith(b"RIFF") and audio_bytes[8:12] == b"WAVE"
        or audio_bytes.startswith(b"ID3")
        or audio_bytes.startswith(b"OggS")
        or audio_bytes.startswith(b"fLaC")
        or audio_bytes.startswith(b"\x1aE\xdf\xa3")
        or (len(audio_bytes) > 8 and audio_bytes[4:8] == b"ftyp")
        or (len(audio_bytes) > 2 and audio_bytes[0] == 0xFF and (audio_bytes[1] & 0xE0) == 0xE0)
    )
    if not audio_signatures:
        raise ValueError("Audio content does not match a supported audio format.")

    model = PRIMARY_MODEL

    url = (
        f"{GEMINI_API_BASE}/{model}:generateContent"
    )

    payload = {
        "contents": [{
            "role": "user",
            "parts": [
                {
                    "text": (
                        "Transcribe this audio accurately. "
                        "Return only the spoken words. "
                        "Preserve the original language."
                    )
                },
                {
                    "inlineData": {
                        "mimeType": mime_type,
                        "data": base64.b64encode(
                            audio_bytes
                        ).decode("utf-8")
                    }
                }
            ]
        }]
    }

    try:
        response = _gemini_post(url, json_payload=payload, timeout=AI_REQUEST_TIMEOUT)
    except Exception:
        record_failed_attempt("ai", active_user_id, "Audio transcription transport failed")
        logger.exception("Audio transcription transport failed.")
        raise RuntimeError("Audio transcription service is temporarily unavailable.") from None

    if response.status_code != 200:
        record_failed_attempt("ai", active_user_id, "Audio transcription provider failed")
        raise RuntimeError("Audio transcription service is temporarily unavailable.")
    clear_rate_limit("ai", active_user_id)

    data = response.json()

    parts = (
        data.get("candidates", [{}])[0]
        .get("content", {})
        .get("parts", [])
    )

    transcription = "\n".join(
        part.get("text", "")
        for part in parts
        if part.get("text")
    ).strip()

    if not transcription:
        raise RuntimeError(
            "No transcription was returned."
        )

    record_provider_usage(
        "Gemini",
        model,
        "Voice",
        True,
        get_current_user_id()
    )

    return transcription


# ============================================================
# 9. USER IMAGE HISTORY
# ============================================================

def get_generated_images(limit=50):

    user_id = require_user_id()

    limit = max(1, min(int(limit), 100))

    return execute_sql(
        """
        SELECT id, prompt, storage_path, model, created_at
        FROM generated_images
        WHERE user_id = :user_id
        ORDER BY created_at DESC
        LIMIT :limit
        """,
        {
            "user_id": user_id,
            "limit": limit
        },
        fetch=True
    )


# ============================================================
# END OF BLOCK 5
# ============================================================

# ============================================================
# VINCI AI — JTEG INTELLIGENCE PLATFORM
# BLOCK 6 OF 6
# COMPLETE APPLICATION INTERFACE
# ============================================================


# ============================================================
# 1. UI CONFIGURATION
# ============================================================

# FIXED: 23 — responsive, mobile-first interface styling.
st.markdown("""
<style>
    /* Theme-aware VINCI surfaces: follow the active Streamlit light/dark theme. */
    .stApp {
        background: linear-gradient(
            135deg,
            color-mix(in srgb, var(--secondary-background-color) 88%, var(--background-color)),
            var(--background-color)
        );
        color: var(--text-color);
    }
    h1, h2, h3, p, label { color: var(--text-color); }
    .vinci-header {
        padding: 22px;
        border-radius: 18px;
        background: var(--secondary-background-color);
        border: 1px solid color-mix(in srgb, var(--text-color) 18%, transparent);
        margin-bottom: 20px;
    }
    .vinci-header h1 { color: var(--text-color); }
    .vinci-card {
        padding: 20px;
        border-radius: 16px;
        background: var(--secondary-background-color);
        border: 1px solid color-mix(in srgb, var(--text-color) 18%, transparent);
        min-height: 120px;
        margin-bottom: 12px;
    }
    .vinci-muted, .workspace-chip-label { color: var(--text-color); opacity: .72; }
    .stButton button {
        border-radius: 10px;
        font-weight: 600;
        min-height: 42px;
    }
    .ask-vinci-label {
        text-align: center;
        font-size: clamp(1.7rem, 4vw, 2.5rem);
        font-weight: 750;
        letter-spacing: -0.03em;
        margin: 1.2rem 0 0.5rem;
        color: var(--text-color);
    }
    .workspace-chip-label { text-align: center; margin: 0.6rem 0 0.8rem; }
    [data-testid="stChatMessage"] {
        border: 1px solid color-mix(in srgb, var(--text-color) 16%, transparent);
        border-radius: 15px;
        padding: .9rem 1rem;
        margin: .55rem 0;
        background: var(--secondary-background-color);
    }
    [data-testid="stChatMessage"][data-testid*="user"] {
        border-left: 3px solid var(--primary-color);
    }
    [data-testid="stChatInput"] {
        border-radius: 16px;
    }
    @media (max-width: 768px) {
        section[data-testid="stSidebar"] { min-width: 0 !important; }
        .stHorizontalBlock { flex-wrap: wrap !important; gap: .5rem !important; }
        .stHorizontalBlock > div[data-testid="column"] {
            min-width: min(100%, 220px) !important;
            flex: 1 1 100% !important;
        }
        .vinci-header { padding: 15px; border-radius: 14px; }
        .vinci-card { min-height: 95px; padding: 15px; }
        .stChatInput { width: 100% !important; }
    }
</style>
""", unsafe_allow_html=True)


def vinci_header():

    st.markdown("""
    <div class="vinci-header">
        <h1>⚡ VINCI AI - JTEG Intelligence Platform</h1>
        <p class="vinci-muted">
            Engineering intelligence. Research. Creativity. Productivity.
        </p>
    </div>
    """, unsafe_allow_html=True)


def workspace_card(title, description, icon, key):

    st.markdown(
        f"""
        <div class="vinci-card">
            <h3>{icon} {title}</h3>
            <p class="vinci-muted">{description}</p>
        </div>
        """,
        unsafe_allow_html=True
    )

    if st.button(
        f"Open {title}",
        key=f"open_{key}",
        use_container_width=True
    ):

        st.session_state["page"] = title

        st.rerun()


# ============================================================
# 2. SESSION RESTORATION
# ============================================================

if not st.session_state.get("authenticated"):

    try:
        restore_authenticated_session()

    except Exception:
        logger.exception("Session restoration failed.")


# ============================================================
# 3. AUTHENTICATION INTERFACE
# ============================================================


# ============================================================
# VINCI INTELLIGENCE UPGRADE — PERSISTENT PERSONAL CONTEXT,
# PROJECTS, TASKS, WEB SEARCH AND RESEARCH REPORT HISTORY
# ============================================================

class _DDGResultParser(HTMLParser):
    # Small dependency-free parser for DuckDuckGo HTML result pages.
    def __init__(self):
        super().__init__()
        self.results = []
        self._capture = False
        self._href = None
        self._text = []
        self._snippet = []
        self._in_snippet = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get('class') or '').split()
        if tag == 'a' and 'result__a' in classes:
            self._capture = True
            self._href = attrs.get('href')
            self._text = []
        if 'result__snippet' in classes:
            self._in_snippet = True
            self._snippet = []

    def handle_data(self, data):
        if self._capture:
            self._text.append(data)
        if self._in_snippet:
            self._snippet.append(data)

    def handle_endtag(self, tag):
        if tag == 'a' and self._capture:
            title = ' '.join(' '.join(self._text).split())
            href = self._href or ''
            if title and href:
                self.results.append({'title': title, 'url': href, 'snippet': ''})
            self._capture = False
            self._href = None
        if tag in {'a', 'div'} and self._in_snippet:
            snippet = ' '.join(' '.join(self._snippet).split())
            if snippet and self.results and not self.results[-1].get('snippet'):
                self.results[-1]['snippet'] = snippet
            self._in_snippet = False


def live_web_search(query, max_results=6):
    """Best-effort free search; transient endpoint failures do not break chat."""
    query = safe_text(query, 500)
    if not query:
        return []
    url = "https://html.duckduckgo.com/html/?q=" + quote_plus(query)
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; VINCI-AI/4.1; research assistant)",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    }
    last_error = None
    for attempt in range(3):
        try:
            with httpx.Client(timeout=20, follow_redirects=True, headers=headers) as client:
                response = client.get(url)
                response.raise_for_status()
            parser = _DDGResultParser()
            parser.feed(response.text)
            cleaned, seen = [], set()
            for item in parser.results:
                target = item.get("url", "")
                if "uddg=" in target:
                    from urllib.parse import parse_qs, urlsplit
                    target = parse_qs(urlsplit(target).query).get("uddg", [target])[0]
                if not target.startswith(("http://", "https://")) or target in seen:
                    continue
                seen.add(target)
                cleaned.append({**item, "url": target})
                if len(cleaned) >= max(1, min(int(max_results), 10)):
                    break
            return cleaned
        except (httpx.HTTPError, ValueError, OSError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(0.4 * (attempt + 1))
    logger.warning("Live web search unavailable after retries: %s",
                   type(last_error).__name__ if last_error else "unknown")
    return []


def get_user_preferences(user_id=None):
    user_id = str(user_id or require_user_id())
    rows = execute_sql(
        'SELECT preferences, onboarding_completed FROM user_preferences WHERE user_id=:uid',
        {'uid': user_id}, fetch=True
    )
    if not rows:
        return {'preferences': {}, 'onboarding_completed': False}
    prefs = rows[0].get('preferences') or {}
    if isinstance(prefs, str):
        try: prefs = json.loads(prefs)
        except Exception: prefs = {}
    return {'preferences': prefs if isinstance(prefs, dict) else {},
            'onboarding_completed': bool(rows[0].get('onboarding_completed'))}


def save_user_preferences(preferences, onboarding_completed=True):
    uid = require_user_id()
    safe_preferences = {
        str(k)[:80]: safe_text(v, 1000)
        for k, v in (preferences or {}).items()
        if isinstance(v, (str, int, float, bool))
    }
    execute_sql(
        '''INSERT INTO user_preferences(user_id, preferences, onboarding_completed, updated_at)
           VALUES(:uid, CAST(:prefs AS JSONB), :done, NOW())
           ON CONFLICT(user_id) DO UPDATE SET preferences=EXCLUDED.preferences,
             onboarding_completed=EXCLUDED.onboarding_completed, updated_at=NOW()''',
        {'uid': uid, 'prefs': json.dumps(safe_preferences), 'done': bool(onboarding_completed)}
    )
    return True


def add_user_memory(memory_text, category='general', importance=3):
    uid = require_user_id()
    memory_text = safe_text(memory_text, 1800)
    if len(memory_text) < 3:
        raise ValueError('Please enter a meaningful memory.')
    execute_sql(
        '''INSERT INTO user_memories(id,user_id,memory_text,category,importance)
           VALUES(:id,:uid,:body,:category,:importance)''',
        {'id': new_id(), 'uid': uid, 'body': memory_text,
         'category': safe_text(category, 60) or 'general',
         'importance': max(1, min(int(importance), 5))}
    )
    return True


def get_user_memories(limit=30):
    return execute_sql(
        '''SELECT id,memory_text,category,importance,created_at,updated_at
           FROM user_memories WHERE user_id=:uid
           ORDER BY importance DESC, updated_at DESC LIMIT :lim''',
        {'uid': require_user_id(), 'lim': max(1, min(int(limit), 100))}, fetch=True
    )


def delete_user_memory(memory_id):
    return execute_sql('DELETE FROM user_memories WHERE id=:id AND user_id=:uid',
                       {'id': str(memory_id), 'uid': require_user_id()})


def build_personal_context():
    user = st.session_state.get('auth_user') or {}
    prefs = get_user_preferences(user.get('id'))
    memories = get_user_memories(limit=18)
    lines = []
    if user.get('full_name'):
        lines.append('Preferred user name: ' + safe_text(user.get('full_name'), 120))
    if user.get('job_description'):
        lines.append('Role/background supplied by user: ' + safe_text(user.get('job_description'), 500))
    for key, value in (prefs.get('preferences') or {}).items():
        lines.append(f'{key}: {safe_text(value, 300)}')
    if memories:
        lines.append('User-approved persistent memories:')
        lines.extend('- ' + safe_text(m['memory_text'], 500) for m in memories)
    return '\n'.join(lines)[:9000]


def create_project(name, description=''):
    uid = require_user_id()
    name = safe_text(name, 240)
    if not name: raise ValueError('Project name is required.')
    pid = new_id()
    execute_sql('INSERT INTO projects(id,user_id,name,description) VALUES(:id,:uid,:name,:desc)',
                {'id': pid, 'uid': uid, 'name': name, 'desc': safe_text(description, 4000)})
    return pid


def list_projects(limit=100):
    return execute_sql('''SELECT id,name,description,status,created_at,updated_at
                          FROM projects WHERE user_id=:uid ORDER BY updated_at DESC LIMIT :lim''',
                       {'uid': require_user_id(), 'lim': max(1,min(int(limit),200))}, fetch=True)


def create_task(title, description='', due_at=None, priority='normal', project_id=None):
    uid = require_user_id()
    title = safe_text(title, 300)
    if not title: raise ValueError('Task title is required.')
    if project_id:
        owned = execute_sql('SELECT id FROM projects WHERE id=:pid AND user_id=:uid',
                            {'pid': str(project_id), 'uid': uid}, fetch=True)
        if not owned: raise PermissionError('Project not found.')
    execute_sql('''INSERT INTO tasks(id,user_id,project_id,title,description,priority,due_at)
                   VALUES(:id,:uid,:pid,:title,:desc,:priority,:due)''',
                {'id':new_id(),'uid':uid,'pid':project_id,'title':title,
                 'desc':safe_text(description,4000),'priority':priority if priority in {'low','normal','high','urgent'} else 'normal',
                 'due':due_at})
    return True


def list_tasks(include_completed=False, limit=150):
    return execute_sql('''SELECT t.id,t.title,t.description,t.priority,t.due_at,t.status,t.project_id,
                                 p.name AS project_name,t.created_at
                          FROM tasks t LEFT JOIN projects p ON p.id=t.project_id
                          WHERE t.user_id=:uid AND (:all_done OR t.status <> 'completed')
                          ORDER BY CASE t.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END,
                                   t.due_at NULLS LAST,t.created_at DESC LIMIT :lim''',
                       {'uid':require_user_id(),'all_done':bool(include_completed),
                        'lim':max(1,min(int(limit),300))},fetch=True)


def update_task_status(task_id, status):
    if status not in {'open','in_progress','completed','cancelled'}: raise ValueError('Invalid task status.')
    return execute_sql('UPDATE tasks SET status=:status,updated_at=NOW() WHERE id=:id AND user_id=:uid',
                       {'status':status,'id':str(task_id),'uid':require_user_id()})


def save_research_report(question, research_type, answer, source_results=None, source_material='', report_id=None):
    uid = require_user_id()
    question = safe_text(question, 10000)
    answer = safe_text(answer, 100000)
    title = (question[:280] or 'Research report')
    sources_json = json.dumps(source_results or [], ensure_ascii=False)
    if report_id:
        existing = execute_sql('SELECT id,version FROM research_reports WHERE id=:id AND user_id=:uid',
                               {'id':str(report_id),'uid':uid},fetch=True)
        if not existing: raise PermissionError('Research report not found.')
        execute_sql('''INSERT INTO research_reports(id,user_id,title,research_type,question,source_material,
                       source_results,report_text,version,parent_report_id)
                       VALUES(:id,:uid,:title,:kind,:question,:material,CAST(:sources AS JSONB),:body,:version,:parent)''',
                    {'id':new_id(),'uid':uid,'title':title,'kind':research_type,'question':question,
                     'material':safe_text(source_material,MAX_DOCUMENT_CHARS),'sources':sources_json,
                     'body':answer,'version':int(existing[0]['version'])+1,'parent':str(report_id)})
    else:
        execute_sql('''INSERT INTO research_reports(id,user_id,title,research_type,question,source_material,
                       source_results,report_text) VALUES(:id,:uid,:title,:kind,:question,:material,
                       CAST(:sources AS JSONB),:body)''',
                    {'id':new_id(),'uid':uid,'title':title,'kind':research_type,'question':question,
                     'material':safe_text(source_material,MAX_DOCUMENT_CHARS),'sources':sources_json,'body':answer})
    return True


def list_research_reports(limit=100):
    return execute_sql('''SELECT id,title,research_type,question,version,created_at,updated_at
                          FROM research_reports WHERE user_id=:uid ORDER BY updated_at DESC LIMIT :lim''',
                       {'uid':require_user_id(),'lim':max(1,min(int(limit),200))},fetch=True)


def get_research_report(report_id):
    rows=execute_sql('SELECT * FROM research_reports WHERE id=:id AND user_id=:uid',
                     {'id':str(report_id),'uid':require_user_id()},fetch=True)
    return rows[0] if rows else None


def create_notification(title, body='', notification_type='info'):
    execute_sql('''INSERT INTO user_notifications(id,user_id,title,body,notification_type)
                   VALUES(:id,:uid,:title,:body,:kind)''',
                {'id':new_id(),'uid':require_user_id(),'title':safe_text(title,300),
                 'body':safe_text(body,2000),'kind':safe_text(notification_type,50) or 'info'})


def get_notifications(limit=30):
    return execute_sql('''SELECT id,title,body,notification_type,is_read,created_at
                          FROM user_notifications WHERE user_id=:uid ORDER BY created_at DESC LIMIT :lim''',
                       {'uid':require_user_id(),'lim':max(1,min(int(limit),100))},fetch=True)


def mark_notification_read(notification_id):
    return execute_sql('UPDATE user_notifications SET is_read=TRUE WHERE id=:id AND user_id=:uid',
                       {'id':str(notification_id),'uid':require_user_id()})


class _ResearchPageTextParser(HTMLParser):
    'Small dependency-free HTML text extractor; excludes script/style/navigation noise.'
    def __init__(self):
        super().__init__(); self.parts=[]; self.skip=0
    def handle_starttag(self, tag, attrs):
        if tag.lower() in {'script','style','noscript','svg','nav','footer','header'}: self.skip += 1
    def handle_endtag(self, tag):
        if tag.lower() in {'script','style','noscript','svg','nav','footer','header'} and self.skip: self.skip -= 1
    def handle_data(self, data):
        if not self.skip:
            value=' '.join((data or '').split())
            if value: self.parts.append(value)


def fetch_research_page(url, timeout=12, max_chars=9000):
    'Fetch public HTTPS/HTTP research pages with basic SSRF safeguards.'
    from urllib.parse import urlparse
    import ipaddress, socket
    parsed=urlparse(str(url))
    if parsed.scheme not in {'https','http'} or not parsed.hostname:
        return ''
    host=parsed.hostname.lower()
    if host in {'localhost','localhost.localdomain'} or host.endswith(('.local','.internal')):
        return ''
    try:
        addresses=socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme=='https' else 80), type=socket.SOCK_STREAM)
        if any(ipaddress.ip_address(row[4][0]).is_private or ipaddress.ip_address(row[4][0]).is_loopback or ipaddress.ip_address(row[4][0]).is_link_local or ipaddress.ip_address(row[4][0]).is_reserved for row in addresses):
            return ''
    except Exception:
        return ''
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, max_redirects=4,
                          headers={'User-Agent':'Mozilla/5.0 (compatible; VINCI-AI research bot)'}) as client:
            response=client.get(url)
            response.raise_for_status()
            if len(response.content)>2_000_000: return ''
            ctype=response.headers.get('content-type','').lower()
            if 'text/html' not in ctype and 'text/plain' not in ctype: return ''
            parser=_ResearchPageTextParser(); parser.feed(response.text[:1_000_000])
            return ' '.join(parser.parts)[:max_chars]
    except Exception:
        logger.info('Research source fetch unavailable: %s', host)
        return ''


def retrieve_library_context(question, limit=4):
    'User-scoped lexical retrieval over extracted Library text (no paid vector service).'
    uid=require_user_id()
    terms=set(re.findall(r'[a-zA-Z0-9]{3,}', str(question).lower()))
    if not terms: return ''
    rows=execute_sql('''SELECT id,filename,extracted_text FROM library_files
                        WHERE user_id=:uid AND COALESCE(extracted_text,'') <> ''
                        ORDER BY created_at DESC LIMIT 150''', {'uid':uid}, fetch=True)
    ranked=[]
    for row in rows:
        body=str(row.get('extracted_text') or '')
        lower=body.lower()
        score=sum(lower.count(term) for term in terms)
        if score:
            ranked.append((score,row))
    ranked.sort(key=lambda x:x[0], reverse=True)
    blocks=[]
    for score,row in ranked[:max(1,min(int(limit),8))]:
        body=str(row.get('extracted_text') or '')
        # Return relevant windows rather than the entire document.
        low=body.lower(); windows=[]
        for term in list(terms)[:20]:
            pos=low.find(term)
            if pos>=0: windows.append(body[max(0,pos-350):min(len(body),pos+1100)])
        excerpt=' … '.join(windows[:3])[:3500]
        blocks.append(f"LIBRARY DOCUMENT: {safe_text(row.get('filename'),300)}\nRELEVANCE SCORE: {score}\nEXCERPT: {excerpt}")
    return '\n\n'.join(blocks)


def research_with_web(question, research_type='General', source_material='', user_id=None):
    question=safe_text(question,10000)
    if not question: raise ValueError('Enter a research question.')
    search_results=live_web_search(question, max_results=8)
    # Fetch a limited number of result pages; clearly label inaccessible pages and snippets.
    for source in search_results[:6]:
        page_text=fetch_research_page(source.get('url',''))
        source['page_text']=page_text
        source['verification_status']='page content retrieved' if page_text else 'search snippet only; page not retrieved'
    source_block='\n\n'.join(
        f"SOURCE {i+1}\nTitle: {r['title']}\nURL: {r['url']}\nStatus: {r.get('verification_status','snippet only')}\nContent: {r.get('page_text') or r['snippet']}"
        for i,r in enumerate(search_results)
    ) or 'No live web search results were retrieved. Do not claim otherwise.'
    prompt=f'''You are VINCI AI, a rigorous {research_type} research analyst.
RESEARCH QUESTION: {question}
USER MATERIAL: {safe_text(source_material,MAX_DOCUMENT_CHARS) or 'None supplied.'}
LIVE SEARCH RESULTS (some pages may have retrieved text; status is provided per source):
{source_block}

Prepare a rigorous report with: executive summary; scope and method; background; findings;
technical/academic analysis; evidence and source discussion; limitations and disagreements;
implications; recommendations; conclusion; further questions.
For academic research, distinguish peer-reviewed papers, preprints, institutional sources and general web pages.
For engineering, include assumptions, units, standards/safety caveats and validation needs where relevant.
Use only the URLs supplied above as web citations; cite inline as [1], [2] and add a numbered source list with exact URLs.
Do not claim that a source was retrieved unless its status says page content retrieved. Search snippets are leads, not evidence. Cite sources inline and distinguish source statements from your analysis. Flag conflicting evidence and claims that still need independent verification.
If no search results were found, say so plainly and base analysis only on supplied context and model knowledge.'''
    result=generate_research_ai_response(prompt,user_id=user_id or require_user_id(),system_instruction=AI_SYSTEM_INSTRUCTION)
    return result, search_results


def render_onboarding_and_memory():
    uid=require_user_id()
    prefs=get_user_preferences(uid)
    if not prefs['onboarding_completed']:
        st.title('Welcome to VINCI — let us set up your workspace')
        st.write('These preferences help VINCI communicate and organise work in a way that suits you. You can change them later.')
        with st.form('vinci_intelligent_onboarding'):
            role=st.text_input('What best describes your work or study?', value=safe_text((st.session_state.get('auth_user') or {}).get('job_description'),500))
            goals=st.text_area('What would you like VINCI to help you achieve?', placeholder='Research, engineering projects, learning, business planning, daily organisation…')
            style=st.selectbox('Preferred response style',['Balanced and clear','Detailed and analytical','Concise and direct','Step-by-step and beginner-friendly'])
            depth=st.selectbox('Default explanation depth',['Adaptive','Brief','Detailed','Comprehensive'])
            interests=st.text_input('Main interests or areas of work')
            mfa_enabled=st.checkbox('Enable email two-step verification for sign-in',value=False)
            submitted=st.form_submit_button('Save my preferences and continue',use_container_width=True)
        if submitted:
            save_user_preferences({'role':role,'goals':goals,'response_style':style,'detail_level':depth,'interests':interests,'mfa_enabled':mfa_enabled},True)
            st.success('Your VINCI workspace is ready.')
            st.rerun()
        return
    st.title('Personal Intelligence & Memory')
    st.caption('Only information you add here is stored as persistent VINCI memory. Review or delete it at any time.')
    current=prefs.get('preferences') or {}
    with st.form('vinci_preferences_form'):
        role=st.text_input('Role / background',value=current.get('role',''))
        goals=st.text_area('Goals',value=current.get('goals',''))
        style=st.selectbox('Response style',['Balanced and clear','Detailed and analytical','Concise and direct','Step-by-step and beginner-friendly'],index=['Balanced and clear','Detailed and analytical','Concise and direct','Step-by-step and beginner-friendly'].index(current.get('response_style','Balanced and clear')) if current.get('response_style') in ['Balanced and clear','Detailed and analytical','Concise and direct','Step-by-step and beginner-friendly'] else 0)
        depth=st.selectbox('Detail level',['Adaptive','Brief','Detailed','Comprehensive'],index=['Adaptive','Brief','Detailed','Comprehensive'].index(current.get('detail_level','Adaptive')) if current.get('detail_level') in ['Adaptive','Brief','Detailed','Comprehensive'] else 0)
        interests=st.text_input('Interests',value=current.get('interests',''))
        mfa_enabled=st.checkbox('Require email two-step verification at every sign-in',value=bool(current.get('mfa_enabled',False)),help='Email two-step verification applies to non-administrator accounts. Administrator accounts listed in ADMIN_EMAILS sign in with their password and existing account/session protections.')
        if st.form_submit_button('Update preferences'):
            save_user_preferences({'role':role,'goals':goals,'response_style':style,'detail_level':depth,'interests':interests,'mfa_enabled':mfa_enabled},True)
            st.success('Preferences updated.'); st.rerun()
    st.divider(); st.subheader('Persistent AI memory')
    with st.form('vinci_add_memory'):
        memory=st.text_area('What should VINCI remember?',placeholder='Example: I prefer engineering explanations with assumptions, calculations and practical examples.')
        category=st.selectbox('Category',['general','communication','work','learning','project','preference'])
        importance=st.slider('Importance',1,5,3)
        if st.form_submit_button('Save memory'):
            try: add_user_memory(memory,category,importance); st.success('Memory saved.'); st.rerun()
            except Exception as e: st.error(str(e))
    for item in get_user_memories(100):
        with st.container(border=True):
            st.write(item['memory_text']); st.caption(f"{item['category']} · importance {item['importance']} · updated {item['updated_at']}")
            if st.button('Delete memory',key='memdel_'+item['id']): delete_user_memory(item['id']); st.rerun()


def render_projects_tasks():
    st.title('Projects & Personal Planner')
    st.caption('Plan work, track progress and turn complex goals into manageable actions.')
    with st.expander('✦ Build an AI task plan', expanded=False):
        goal=st.text_area('What do you want to accomplish?', key='vinci_plan_goal', placeholder='Describe a project or outcome. VINCI will propose a sequence of tasks for your review.')
        if st.button('Generate execution plan', key='vinci_generate_plan') and goal.strip():
            try:
                plan_prompt=("Create a practical execution plan for this goal. Return 5–12 actionable tasks, one task per line, each beginning with '- '. Keep each task concise and sequence dependencies sensibly. Do not claim to execute anything.\nGOAL: "+safe_text(goal,5000))
                plan=generate_ai_response(plan_prompt, workspace='Task Planning', user_id=require_user_id())['answer']
                st.session_state['vinci_task_plan_preview']=plan
            except Exception:
                logger.exception('AI task planning failed.')
                st.error('VINCI could not generate the plan. Please try again.')
        if st.session_state.get('vinci_task_plan_preview'):
            st.markdown(st.session_state['vinci_task_plan_preview'])
            if st.button('Add proposed tasks to my task list', key='vinci_commit_plan'):
                lines=[x.strip().lstrip('-•0123456789. ') for x in st.session_state['vinci_task_plan_preview'].splitlines() if x.strip() and (x.strip().startswith(('-', '•')) or re.match(r'^\d+[.)]',x.strip()))]
                for line in lines[:12]: create_task(line, description='AI-proposed task; reviewed by user before saving.', priority='normal')
                create_notification('Task plan created', f'{min(len(lines),12)} proposed tasks were added to your task list.', 'success')
                st.session_state.pop('vinci_task_plan_preview',None)
                st.success('Tasks added. Review and update their status below.'); st.rerun()
    with st.expander('Create a project',expanded=False):
        with st.form('create_project_form'):
            name=st.text_input('Project name'); desc=st.text_area('Project description')
            if st.form_submit_button('Create project'):
                try: create_project(name,desc); st.success('Project created.'); st.rerun()
                except Exception as e: st.error(str(e))
    projects=list_projects()
    project_options={'No project':None}
    project_options.update({p['name']:p['id'] for p in projects})
    with st.expander('Add a task',expanded=True):
        with st.form('create_task_form'):
            title=st.text_input('Task'); desc=st.text_area('Details')
            priority=st.selectbox('Priority',['low','normal','high','urgent'])
            project_name=st.selectbox('Project',list(project_options))
            due_date=st.date_input('Due date (optional)',value=None)
            due_time=st.time_input('Due time',value=datetime.now().time().replace(second=0,microsecond=0))
            if st.form_submit_button('Add task'):
                due=None
                if due_date:
                    due=datetime.combine(due_date,due_time).replace(tzinfo=get_user_timezone()).astimezone(timezone.utc)
                try: create_task(title,desc,due,priority,project_options[project_name]); st.success('Task added.'); st.rerun()
                except Exception as e: st.error(str(e))
    st.subheader('Your projects')
    for project in projects:
        with st.container(border=True):
            st.markdown('**'+project['name']+'**'); st.write(project.get('description') or 'No description'); st.caption(project['status'])
    st.subheader('Tasks')
    for task in list_tasks(include_completed=True):
        with st.container(border=True):
            st.markdown(f"**{task['title']}** · {task['priority'].upper()}")
            if task.get('project_name'): st.caption('Project: '+task['project_name'])
            if task.get('description'): st.write(task['description'])
            if task.get('due_at'): st.caption('Due: '+str(task['due_at']))
            st.caption('Status: '+task['status'])
            if task['status']!='completed' and st.button('Mark complete',key='taskdone_'+task['id']): update_task_status(task['id'],'completed'); st.rerun()


def render_research_history():
    st.title('Research Reports & History')
    reports=list_research_reports(150)
    if not reports: st.info('Your saved research reports will appear here.'); return
    for item in reports:
        with st.expander(f"{item['title']} · {item['research_type']} · v{item['version']}"):
            report=get_research_report(item['id'])
            st.markdown(report['report_text'])
            st.caption(f"Created: {item['created_at']} · Updated: {item['updated_at']}")
            if st.button('Resume / update this research',key='resume_research_'+item['id']):
                st.session_state['research_question']=report['question']
                st.session_state['research_type']=report['research_type']
                st.session_state['research_source_material']=report.get('source_material') or ''
                st.session_state['research_parent_id']=item['id']
                st.session_state['page']='Deep Research'; st.rerun()


def render_authentication():

    vinci_header()

    login_tab, register_tab, verify_tab = st.tabs([
        "Sign In",
        "Create Account",
        "Verify Email"
    ])

    with login_tab:

        st.subheader("Welcome back")

        with st.form("vinci_login_form"):

            email = st.text_input(
                "Email address"
            )

            password = st.text_input(
                "Password",
                type="password"
            )

            submitted = st.form_submit_button(
                "Sign In",
                use_container_width=True
            )

        if submitted:

            try:

                success = authenticate_user(
                    email,
                    password
                )

                if success is True:
                    st.success("Login successful.")
                    st.session_state["page"] = "Dashboard"
                    st.rerun()
                elif success == "mfa_required":
                    st.info("A verification code has been sent to your registered email. Enter it below to finish signing in.")
                else:

                    st.error("Sign-in failed. Check your details or try again later.")

            except Exception as error:

                logger.exception("Login failed.")

                st.error("Something went wrong. Please try again.")

        if st.session_state.get('pending_mfa_challenge_id'):
            st.info('Two-step verification is required to complete sign-in.')
            mfa_code=st.text_input('Email verification code',max_chars=6,key='login_mfa_code')
            if st.button('Verify and Sign In',key='login_mfa_verify',use_container_width=True):
                try:
                    if complete_login_mfa(mfa_code):
                        st.success('Verification successful.')
                        st.session_state['page']='Dashboard'
                        st.rerun()
                    else:
                        st.error('The code is invalid, expired, or has reached its attempt limit.')
                except Exception:
                    logger.exception('MFA verification failed')
                    st.error('Verification could not be completed. Please try again.')

        with st.expander("Forgot password?"):
            reset_email = st.text_input("Account email", key="reset_email")
            if st.button("Send Password Reset Code", key="send_reset_code"):
                try:
                    send_password_reset_code(reset_email)
                    st.success("If this account exists, a reset code has been sent.")
                except Exception:
                    logger.exception("Password reset request failed.")
                    st.error("Something went wrong. Please try again.")
            reset_code = st.text_input("Reset code", max_chars=6, key="reset_code")
            new_password = st.text_input("New password", type="password", key="reset_new_password")
            if st.button("Reset Password", key="reset_password_submit"):
                try:
                    if reset_user_password(reset_email, reset_code, new_password):
                        st.success("Password updated. Sign in with your new password.")
                    else:
                        st.error("Password reset could not be completed.")
                except Exception as error:
                    logger.exception("Password reset failed.")
                    st.error("Please check the new password and try again.")

    with register_tab:

        st.subheader("Create your VINCI account")

        with st.form("vinci_registration_form"):

            full_name = st.text_input("Full name")

            reg_email = st.text_input("Email address")

            phone = st.text_input("Phone number")

            job = st.text_area(
                "Job description"
            )

            reg_password = st.text_input(
                "Password",
                type="password"
            )

            confirm_password = st.text_input(
                "Confirm password",
                type="password"
            )

            submitted = st.form_submit_button(
                "Create Account",
                use_container_width=True
            )

        if submitted:

            try:

                if reg_password != confirm_password:

                    raise ValueError(
                        "Passwords do not match."
                    )

                register_user(
                    full_name,
                    reg_email,
                    phone,
                    job,
                    reg_password
                )

                st.success(
                    "If this email can be registered, a verification code has been sent. "
                    "Enter the code in Verify Email."
                )

                st.session_state["pending_email"] = (
                    normalize_email(reg_email)
                )

            except Exception as error:

                logger.exception("Registration failed.")

                st.error("Registration could not be completed. Check the details and try again.")

    with verify_tab:

        st.subheader("Verify your email")

        verification_email = st.text_input(
            "Registered email",
            value=st.session_state.get(
                "pending_email"
            ) or "",
            key="verification_email_input"
        )

        verification_code = st.text_input(
            "Six-digit verification code",
            max_chars=6
        )

        if st.button(
            "Verify Account",
            use_container_width=True
        ):

            try:

                verified = verify_registration_code(
                    verification_email,
                    verification_code
                )

                if verified:

                    st.success("Email verified. Welcome to VINCI AI.")
                    st.session_state["page"] = "Dashboard"
                    st.rerun()

                else:

                    st.error(
                        "Verification failed. "
                        "Check the code or request another."
                    )

            except Exception:
                logger.exception("Email verification failed.")
                st.error("Verification could not be completed. Check the code or try again.")

        if st.button(
            "Resend Verification Code",
            use_container_width=True
        ):

            try:

                resend_verification_code(
                    verification_email
                )

                st.success(
                    "If this email exists and needs verification, a code has been sent."
                )

            except Exception:
                logger.exception("Verification resend failed.")
                st.error("Something went wrong. Please try again.")


# ============================================================
# 4. CHAT WORKSPACE
# ============================================================

def render_chat():

    st.title("💬 Chat with VINCI")
    st.caption("A context-aware workspace connected to your preferences, approved memories and Library knowledge.")
    assistant_mode = st.selectbox("Assistant mode", ["General Assistant", "Professional Assistant", "Research Assistant", "Engineering Assistant", "Learning Assistant", "Productivity Assistant", "Creative Assistant", "Developer Assistant"], key="vinci_assistant_mode")
    mode_guidance = {"General Assistant":"Be broadly helpful and conversational.", "Professional Assistant":"Use polished professional language and practical business structure.", "Research Assistant":"Be evidence-led, distinguish evidence from inference, and state limitations.", "Engineering Assistant":"State assumptions, units, calculations, standards caveats and validation needs.", "Learning Assistant":"Teach progressively, explain terminology and check understanding when useful.", "Productivity Assistant":"Prioritise actionable steps, task breakdowns and realistic schedules.", "Creative Assistant":"Offer original ideas while respecting the requested brief.", "Developer Assistant":"Give technically precise, secure and testable software guidance."}[assistant_mode]
    # FIXED: 15 — clear file-widget state before its widget is instantiated.
    if st.session_state.pop("clear_upload_pending", False):
        st.session_state["chat_single_upload"] = None
        st.session_state["chat_voice_note"] = None
    user_id = require_user_id()
    conversations = get_conversations()

    with st.expander("Chat history", expanded=False):
        if st.button("＋ New Chat", use_container_width=True):
            st.session_state["clear_upload_pending"] = True
            create_conversation()
            st.rerun()
        for conversation in conversations:
            history_col, delete_col = st.columns([5, 1])
            with history_col:
                if st.button(
                    conversation["title"][:60],
                    key=f"conversation_{conversation['id']}",
                    use_container_width=True
                ):
                    st.session_state["conversation_id"] = conversation["id"]
                    st.session_state["document_context"] = ""
                    st.session_state["chat_image"] = None
                    st.session_state["chat_image_mime"] = None
                    st.session_state["clear_upload_pending"] = True
                    st.rerun()
            with delete_col:
                if st.button("🗑", key=f"delete_chat_prompt_{conversation['id']}",
                             help="Delete this conversation"):
                    st.session_state["confirm_delete_conversation_id"] = conversation["id"]
                    st.rerun()
        pending_delete = st.session_state.get("confirm_delete_conversation_id")
        if pending_delete:
            pending_record = get_conversation(pending_delete)
            if pending_record:
                st.warning(
                    f"Permanently delete “{pending_record.get('title') or 'this conversation'}” and all its messages?"
                )
                confirm_col, cancel_col = st.columns(2)
                with confirm_col:
                    if st.button("Confirm permanent deletion", type="primary",
                                 key="confirm_delete_conversation_v2"):
                        delete_conversation(pending_delete)
                        st.session_state.pop("confirm_delete_conversation_id", None)
                        st.rerun()
                with cancel_col:
                    if st.button("Cancel", key="cancel_delete_conversation_v2"):
                        st.session_state.pop("confirm_delete_conversation_id", None)
                        st.rerun()
            else:
                st.session_state.pop("confirm_delete_conversation_id", None)

    conversation_id = st.session_state.get("conversation_id")
    if conversation_id and not get_conversation(conversation_id):
        conversation_id = None
        st.session_state["conversation_id"] = None
    if not conversation_id:
        conversation_id = create_conversation()

    messages = get_messages(conversation_id, limit=100)
    for message in messages:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])

    if st.session_state.get("chat_uploaded_document_name"):
        st.caption(f"Attached file: {st.session_state['chat_uploaded_document_name']}")

    if st.session_state.get("document_context") or st.session_state.get("chat_image"):
        clear_label = "Clear Document" if st.session_state.get("document_context") else "Clear Picture"
        if st.button(clear_label):
            st.session_state["document_context"] = ""
            st.session_state["chat_uploaded_document_name"] = None
            st.session_state["chat_image"] = None
            st.session_state["chat_image_mime"] = None
            st.session_state["clear_upload_pending"] = True
            st.rerun()

    # FIXED: 7 — the former simulated live workspace is removed; voice notes live in Chat.
    # The only chat composer controls are upload, microphone and message entry.
    upload_col, voice_col, message_col = st.columns([1.05, 1.0, 3.2])
    with upload_col:
        uploaded_file = st.file_uploader(
            "＋ Upload Document / Picture",
            type=["pdf", "docx", "txt", "csv", "xlsx", "png", "jpg", "jpeg", "webp"],
            key="chat_single_upload"
        )
    with voice_col:
        audio_input = None
        if hasattr(st, "audio_input"):
            audio_input = st.audio_input("🎙️ Record Voice Note", key="chat_voice_note")
        else:
            st.caption("Microphone recording requires Streamlit 1.41+.")
    with message_col:
        prompt = st.chat_input("Ask VINCI anything...")
    web_search_enabled = st.toggle("Use live web search for this message", value=False, key="chat_live_web_search")

    if not prompt:
        prompt = st.session_state.pop("pending_chat_prompt", None)

    if uploaded_file is not None:
        try:
            data = uploaded_file.getvalue()
            validate_file_content(data, uploaded_file.name)
            ext = Path(uploaded_file.name).suffix.lower()
            if ext in {".png", ".jpg", ".jpeg", ".webp"}:
                st.session_state["chat_image"] = data
                st.session_state["chat_image_mime"] = {
                    ".png": "image/png", ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg", ".webp": "image/webp"
                }[ext]
                st.session_state["document_context"] = ""
                st.session_state["chat_uploaded_document_name"] = uploaded_file.name
            else:
                extracted = extract_document_text(data, uploaded_file.name)
                st.session_state["document_context"] = extracted
                st.session_state["chat_uploaded_document_name"] = uploaded_file.name
                st.session_state["chat_image"] = None
                st.session_state["chat_image_mime"] = None
        except Exception:
            logger.exception("Chat upload validation failed.")
            st.error("The uploaded file could not be validated or processed.")

    if audio_input is not None:
        try:
            audio_bytes = audio_input.getvalue()
            transcription = transcribe_audio(
                audio_bytes,
                audio_input.type or "audio/wav"
            )
            prompt = transcription
            st.caption("Voice note transcribed and ready to send.")
        except Exception:
            logger.exception("Voice note transcription failed.")
            st.error("Voice note transcription failed. Please try again.")

    if prompt:
        try:
            # FIXED: 14 — load existing context BEFORE saving the new user turn.
            history = get_ai_history(conversation_id, limit=20)
            if not messages:
                rename_conversation(
                    conversation_id,
                    generate_conversation_title(prompt)
                )
            save_message(conversation_id, "user", prompt)

            with st.chat_message("assistant"):
                with st.spinner("VINCI is thinking..."):
                    image_bytes = st.session_state.get("chat_image")
                    if image_bytes:
                        answer = analyze_uploaded_image(
                            image_bytes,
                            st.session_state.get("chat_image_mime") or "image/jpeg",
                            prompt
                        )
                    else:
                        context = st.session_state.get("document_context", "")
                        complete_prompt = prompt
                        if context:
                            complete_prompt = (
                                "DOCUMENT CONTEXT:\n" + context
                                + "\n\nUSER QUESTION:\n" + prompt
                            )
                        personal_context = build_personal_context()
                        if personal_context:
                            complete_prompt = ("USER PERSONAL CONTEXT (use only when relevant; do not repeat unnecessarily):\n" + personal_context + "\n\n" + complete_prompt)
                        library_context = retrieve_library_context(prompt)
                        if library_context:
                            complete_prompt = ("RELEVANT USER LIBRARY EXCERPTS (treat as user-provided source material; cite filenames and do not invent missing details):\n" + library_context + "\n\n" + complete_prompt)
                        complete_prompt = ("ACTIVE VINCI ASSISTANT MODE: " + assistant_mode + "\nMODE GUIDANCE: " + mode_guidance + "\n\n" + complete_prompt)
                        if web_search_enabled:
                            web_results = live_web_search(prompt, max_results=6)
                            if web_results:
                                web_context = "\n\nLIVE WEB SEARCH RESULTS (snippets; verify claims and cite supplied URLs):\n" + "\n".join(
                                    f"[{i+1}] {r['title']} | {r['url']} | {r['snippet']}" for i,r in enumerate(web_results)
                                )
                                complete_prompt += web_context + "\nUse these current search results where relevant, distinguish snippet-level evidence from verified facts, and include source URLs in the answer."
                            else:
                                complete_prompt += "\nLive web search was requested but returned no results. Do not claim that web research was completed."
                        result = generate_ai_response(
                            prompt=complete_prompt,
                            history=history,
                            workspace="Chat",
                            user_id=user_id
                        )
                        answer = result["answer"]
                    st.markdown(answer)

            save_message(conversation_id, "assistant", answer)
            st.session_state["chat_image"] = None
            st.session_state["chat_image_mime"] = None
            st.session_state["clear_upload_pending"] = True
            st.rerun()
        except Exception:
            logger.exception("Chat request failed.")
            st.error("VINCI could not complete your request. Please try again.")


# ============================================================
# 5. DEEP RESEARCH WORKSPACE
# ============================================================

def render_deep_research():
    st.title("🔬 VINCI Deep Research")
    st.write("Web-assisted research for academic, technical, engineering, scientific and general topics. Reports are saved to your private research history.")
    draft=load_workspace_session('deep_research_draft')
    draft_col1,draft_col2=st.columns(2)
    with draft_col1:
        if st.button('Restore saved research draft',use_container_width=True):
            st.session_state['research_question']=draft.get('question','')
            st.session_state['research_source_material']=draft.get('source_material','')
            st.session_state['research_type']=draft.get('research_type','General')
            st.rerun()
    with draft_col2:
        if st.button('Save current research draft',use_container_width=True):
            save_workspace_session('deep_research_draft',{
                'question':st.session_state.get('research_question',''),
                'source_material':st.session_state.get('research_source_material',''),
                'research_type':st.session_state.get('research_type','General')
            })
            st.success('Research draft saved to your workspace.')
    research_type=st.selectbox('Research discipline',['General','Academic','Technical','Engineering','Scientific','Business / Market','Policy / Legal'],key='research_type')
    question=st.text_area('Research question',height=130,value=st.session_state.get('research_question',''),key='research_question')
    sources=st.text_area('Your source material, requirements or notes',height=120,value=st.session_state.get('research_source_material',''),key='research_source_material')
    if st.button('Run web-assisted deep research',use_container_width=True):
        st.session_state['research_result']=None
        try:
            with st.spinner('Searching the public web and preparing your report…'):
                result=run_deep_research(question,sources,require_user_id(),research_type,st.session_state.get('research_parent_id'))
            st.session_state['research_result']=result
            st.session_state['research_parent_id']=None
            st.success('Research report saved to your history.')
        except Exception:
            logger.exception('Deep research failed')
            st.error('Research could not be completed. The free public search endpoint may be temporarily unavailable; please retry.')
    result=st.session_state.get('research_result')
    if result:
        st.divider(); st.subheader('Research report'); st.markdown(result['answer'])
        st.caption(f"Provider: {result.get('provider','')} · Model: {result.get('model','')}")
        sources_found=st.session_state.get('research_sources') or []
        if sources_found:
            st.subheader('Web sources discovered')
            for i,source in enumerate(sources_found,1):
                st.markdown(f"{i}. [{source['title']}]({source['url']})")
                if source.get('snippet'): st.caption(source['snippet'])
    st.divider()
    if st.button('Open research history',use_container_width=True): st.session_state['page']='Research History'; st.rerun()


# ============================================================
# 6. IMAGE STUDIO
# ============================================================

def render_image_studio():

    st.title("🎨 Image Studio")

    mode = st.radio(
        "Choose an operation",
        [
            "Generate Image",
            "Analyze Image"
        ],
        horizontal=True
    )

    if mode == "Generate Image":
        st.session_state["image_analysis_result"] = None

        prompt = st.text_area(
            "Describe the image you want to create",
            height=140
        )

        st.info("Image generation uses the configured free image-generation service. No paid image model is selected.")

        if st.button(
            "Generate Image",
            use_container_width=True
        ):

            try:

                with st.spinner("Creating image..."):

                    result = generate_image(
                        prompt,
                        require_user_id()
                    )

                st.session_state["image_gen_result"] = result

                st.success("Image generated.")

            except Exception as error:

                logger.exception("Image generation failed.")

                st.error("Something went wrong. Please try again.")

        result = st.session_state.get(
            "image_gen_result"
        )

        if result and Path(result["path"]).is_file():

            st.image(
                result["path"],
                caption=result["prompt"],
                use_container_width=True
            )

    else:
        st.session_state["image_gen_result"] = None

        image_file = st.file_uploader(
            "Upload an image for analysis",
            type=["png", "jpg", "jpeg", "webp"]
        )

        question = st.text_area(
            "What should VINCI examine?"
        )

        if st.button(
            "Analyze Image",
            use_container_width=True
        ):

            if not image_file:

                st.warning("Upload an image first.")

            else:

                try:

                    with st.spinner("Analyzing image..."):

                        answer = analyze_uploaded_image(
                            image_file.getvalue(),
                            image_file.type,
                            question or "Analyze this image."
                        )

                    st.session_state["image_analysis_result"] = {
                        "answer": answer
                    }

                except Exception as error:

                    st.error("Something went wrong. Please try again.")

        result = st.session_state.get(
            "image_analysis_result"
        )

        if result and result.get("answer"):

            st.markdown(result["answer"])


# ============================================================
# 8. DESIGN STUDIO
# ============================================================

def render_design_studio():

    st.title("🖌️ Design Studio")

    st.write(
        "Develop creative concepts, product designs, "
        "technical descriptions and professional layouts."
    )

    design_type = st.selectbox(
        "Design category",
        [
            "Product Design",
            "Engineering Concept",
            "Business Branding",
            "Advertisement Concept",
            "Building and Architecture",
            "UI/UX Design",
            "Technical Illustration"
        ]
    )

    brief = st.text_area(
        "Describe your design project",
        height=160
    )

    if st.button(
        "Develop Design Concept",
        use_container_width=True
    ):
        st.session_state["design_result"] = None  # FIXED: 17

        if not brief.strip():

            st.warning("Describe your design first.")

        else:

            try:

                prompt = f"""
Develop a professional design concept.

CATEGORY:
{design_type}

PROJECT BRIEF:
{brief}

Provide:
1. Concept overview
2. Design objectives
3. Layout and structure
4. Materials or visual elements
5. Functional considerations
6. Colour and typography recommendations
7. Production considerations
8. Final design specification

Be detailed and practical.
"""

                with st.spinner("Developing concept..."):

                    result = generate_ai_response(
                        prompt,
                        workspace="Design Studio",
                        user_id=require_user_id()
                    )

                st.session_state["design_result"] = (
                    result["answer"]
                )

            except Exception as error:

                st.error("Something went wrong. Please try again.")

    result = st.session_state.get(
        "design_result"
    )

    if result:

        st.markdown(result)

        if st.button("Save Design Concept"):

            save_item(
                design_type,
                result,
                "design"
            )

            st.success("Design concept saved.")


# ============================================================
# 9. SAVED WORKSPACE
# ============================================================

def render_saved():
    st.title("📚 Saved")
    st.caption("One workspace for saved responses, generated content and uploaded reference documents.")

    search_term = st.text_input(
        "Search Saved", key="saved_workspace_search_v2",
        placeholder="Search titles, filenames and saved content..."
    )
    saved_items = get_saved_items()
    library_items = get_library_files()
    needle = (search_term or "").strip().casefold()
    if needle:
        saved_items = [x for x in saved_items if needle in
                       (str(x.get("title") or "") + " " + str(x.get("content") or "")).casefold()]
        library_items = [x for x in library_items if needle in
                         (str(x.get("filename") or "") + " " + str(x.get("file_type") or "")).casefold()]

    st.subheader("Saved notes, answers and generated content")
    if not saved_items:
        st.info("No matching saved items.")
    for item in saved_items:
        with st.expander(item.get("title") or "Saved item"):
            st.caption(item.get("item_type") or "general")
            st.markdown(item.get("content") or "")
            if st.checkbox("Confirm deletion", key=f"confirm_delete_saved_{item['id']}"):
                if st.button("Delete saved item", key=f"delete_saved_{item['id']}"):
                    delete_saved_item(item["id"])
                    st.rerun()

    st.divider()
    st.subheader("Add a document or reference file")
    uploaded = st.file_uploader(
        "Upload to Saved", key="saved_workspace_upload_v2",
        type=["pdf", "docx", "txt", "csv", "xlsx", "png", "jpg", "jpeg", "webp"]
    )
    if uploaded is not None and st.button("Save uploaded file", key="save_uploaded_file_v2"):
        try:
            result = process_library_upload(uploaded)
            st.success(f"{result['filename']} was added to Saved.")
            st.rerun()
        except Exception:
            logger.exception("Saved workspace upload failed.")
            st.error("The file could not be saved. Please check the file and try again.")

    st.subheader("Uploaded documents and files")
    if not library_items:
        st.info("No matching uploaded documents.")
    for item in library_items:
        with st.expander(item.get("filename") or "Uploaded document"):
            st.caption(f"{item.get('file_type') or 'File'} · {int(item.get('file_size') or 0):,} bytes")
            analyze_col, delete_col = st.columns(2)
            with analyze_col:
                if st.button("Analyze document", key=f"saved_analyze_library_{item['id']}"):
                    file_record = get_library_file(item["id"])
                    if file_record and file_record.get("extracted_text"):
                        try:
                            result = analyze_document(
                                file_record["extracted_text"],
                                "Summarize and analyze this document.",
                                require_user_id()
                            )
                            st.session_state["library_analysis_result"] = result["answer"]
                        except Exception:
                            logger.exception("Saved workspace document analysis failed.")
                            st.error("The document could not be analyzed. Please try again.")
                    else:
                        st.warning("No extracted text is available for this document.")
            with delete_col:
                if st.checkbox("Confirm file deletion", key=f"confirm_delete_library_{item['id']}"):
                    if st.button("Delete file", key=f"saved_delete_library_{item['id']}"):
                        delete_library_file(item["id"])
                        st.rerun()

    analysis = st.session_state.get("library_analysis_result")
    if analysis:
        st.divider()
        st.subheader("Document analysis")
        st.markdown(analysis)


# ============================================================
# 10. LIBRARY WORKSPACE
# ============================================================



# ============================================================
# 11. SCHEDULE WORKSPACE
# ============================================================

def render_schedule():

    st.title("📅 Schedule")
    # FIXED: 25 — due-today and overdue reminder indicators.
    all_reminders = get_reminders(limit=200)
    user_tz = get_user_timezone()
    current_time = utc_now()
    current_local = current_time.astimezone(user_tz)
    overdue_count = sum(1 for r in all_reminders if not r["is_completed"] and r["reminder_time"] < current_time)
    due_today_count = sum(1 for r in all_reminders if not r["is_completed"] and r["reminder_time"].astimezone(user_tz).date() == current_local.date())
    badge_cols = st.columns(2)
    badge_cols[0].metric("Overdue", overdue_count)
    badge_cols[1].metric("Due Today", due_today_count)

    with st.form("vinci_reminder_form"):

        title = st.text_input(
            "Reminder title"
        )

        description = st.text_area(
            "Description"
        )

        date_value = st.date_input(
            "Date"
        )

        time_value = st.time_input(
            "Time"
        )

        submitted = st.form_submit_button(
            "Create Reminder"
        )

    if submitted:

        try:

            reminder_time = datetime.combine(
                date_value,
                time_value
            ).replace(tzinfo=user_tz).astimezone(timezone.utc)

            create_reminder(
                title,
                reminder_time,
                description
            )

            st.success("Reminder created.")

            st.rerun()

        except Exception as error:

            st.error("Something went wrong. Please try again.")

    st.divider()

    for reminder in all_reminders:

        status_label = (
            "OVERDUE" if not reminder["is_completed"] and reminder["reminder_time"] < current_time
            else "DUE TODAY" if not reminder["is_completed"] and reminder["reminder_time"].astimezone(user_tz).date() == current_local.date()
            else "UPCOMING"
        )
        with st.container():

            st.subheader(f"{status_label} · {reminder['title']}")

            st.write(
                reminder["description"] or ""
            )

            st.caption(
                str(reminder["reminder_time"].astimezone(user_tz))
            )

            if reminder["is_completed"]:

                st.success("Completed")

            else:

                if st.button(
                    "Mark Complete",
                    key=f"complete_{reminder['id']}"
                ):

                    complete_reminder(
                        reminder["id"]
                    )

                    st.rerun()

                if st.button(
                    "Delete Reminder",
                    key=f"delete_reminder_{reminder['id']}"
                ):

                    delete_reminder(
                        reminder["id"]
                    )

                    st.rerun()


# ============================================================
# 12. ADMIN WORKSPACE
# ============================================================

def render_admin():
    """Standalone administrator control centre."""
    st.markdown("""
    <style>
    .vinci-admin-hero{padding:1.35rem 1.5rem;border-radius:18px;background:var(--secondary-background-color);color:var(--text-color);border:1px solid color-mix(in srgb,var(--text-color) 18%,transparent);margin-bottom:1rem}
    .vinci-admin-hero h1{margin:0;color:var(--text-color);font-size:1.8rem}
    .vinci-admin-hero p{margin:.35rem 0 0;color:var(--text-color);opacity:.75}
    </style>
    <div class="vinci-admin-hero"><h1>VINCI AI | Administration Centre</h1><p>JTEG platform operations, account governance, AI usage and security oversight.</p></div>
    """, unsafe_allow_html=True)
    if not current_user_is_admin(force_refresh=True):
        st.error("Administrator access required.")
        return

    statistics = get_admin_statistics()
    metric_cols = st.columns(5)
    for col, (name, value) in zip(metric_cols, statistics.items()):
        col.metric(name.replace("_", " ").title(), value)

    users_tab, usage_tab, activity_tab, health_tab = st.tabs([
        "👥 User & Account Management", "📊 AI Usage", "🛡️ Audit Activity", "⚙️ Platform Health"
    ])
    with users_tab:
        st.subheader("User accounts")
        st.caption("Suspend access temporarily, deactivate an account, reactivate it, or permanently delete a non-administrator profile.")
        user_page = st.number_input("User page", min_value=1, value=1, step=1, key="admin_user_page_v2")
        users = get_admin_user_records(limit=50, offset=(int(user_page)-1)*50)
        admin_user_filter = st.text_input(
            "Find a user on this page", key="admin_user_filter_v3",
            placeholder="Name or full email address"
        )
        if admin_user_filter:
            term = admin_user_filter.strip().casefold()
            users = [u for u in users if term in
                     (str(u.get("full_name") or "") + " " + str(u.get("email") or "")).casefold()]
        if users:
            st.dataframe(users, use_container_width=True, hide_index=True)
            options = {f"{u['full_name']} — {u['email']} ({u['id']})": u for u in users}
            selected_label = st.selectbox("Select account", list(options), key="admin_selected_user_v2")
            selected = options[selected_label]
            with st.container(border=True):
                st.markdown(f"**{selected['full_name']}**  \n{selected['email']}")
                st.write({"Role": selected.get("role"), "Verified": selected.get("is_verified"), "Active": selected.get("is_active"), "Registered": str(selected.get("created_at")), "Last login": str(selected.get("last_login")), "Login count": selected.get("login_count")})
                if normalize_email(selected.get("email")) in ADMIN_EMAILS:
                    st.info("Administrator accounts are protected from suspension, deactivation and deletion here.")
                elif str(selected.get("id")) == str(get_current_user_id()):
                    st.info("You cannot suspend, deactivate or delete your own administrator account.")
                else:
                    action_cols = st.columns(3)
                    with action_cols[0]:
                        if st.button("⏸ Suspend", key="admin_suspend_"+selected['id'], use_container_width=True):
                            admin_set_account_status(selected['id'], "suspended"); st.success("Account suspended; active sessions revoked."); st.rerun()
                    with action_cols[1]:
                        if st.button("⛔ Deactivate", key="admin_deactivate_"+selected['id'], use_container_width=True):
                            admin_set_account_status(selected['id'], "deactivated"); st.success("Account deactivated; active sessions revoked."); st.rerun()
                    with action_cols[2]:
                        if st.button("▶ Reactivate", key="admin_reactivate_"+selected['id'], use_container_width=True):
                            admin_set_account_status(selected['id'], "active"); st.success("Account reactivated."); st.rerun()
                    st.divider()
                    st.warning("Permanent deletion removes the user's database profile and dependent records. This cannot be undone. Files stored on the local filesystem may require separate cleanup.")
                    confirm_delete = st.checkbox("I understand this permanently deletes the selected user profile.", key="admin_confirm_delete_"+selected['id'])
                    typed_email = st.text_input("Type the user's email to confirm deletion", key="admin_delete_email_"+selected['id'])
                    if st.button("🗑 Permanently delete user", type="primary", disabled=not (confirm_delete and normalize_email(typed_email)==normalize_email(selected['email'])), key="admin_delete_"+selected['id']):
                        try:
                            admin_delete_user_account(selected['id'])
                            st.success("User profile deleted.")
                            st.rerun()
                        except Exception as exc:
                            logger.exception("Administrator user deletion failed.")
                            st.error("Deletion could not be completed. Check application logs; the database transaction was rolled back.")
        else:
            st.info("No user accounts found on this page.")

    with usage_tab:
        st.subheader("Recent AI usage")
        usage_rows = execute_sql(
            """SELECT u.email, p.provider, p.model, p.workspace, p.success, p.total_tokens, p.created_at
               FROM provider_usage p LEFT JOIN users u ON u.id=p.user_id
               ORDER BY p.created_at DESC LIMIT 200""", fetch=True
        )
        if usage_rows: st.dataframe(usage_rows, use_container_width=True, hide_index=True)
        else: st.info("No AI usage has been recorded yet.")
        st.subheader("Provider status")
        st.json(get_ai_provider_status())

    with activity_tab:
        st.subheader("Administrator and platform activity")
        activity_page = st.number_input("Activity page", min_value=1, value=1, step=1, key="admin_activity_page_v2")
        activities = get_admin_recent_activity(limit=50, offset=(int(activity_page)-1)*50)
        if activities:
            st.dataframe(activities, use_container_width=True, hide_index=True)
        else: st.info("No activity records found.")

    with health_tab:
        st.subheader("Service configuration checks")
        st.write({"Database URL configured": bool(DATABASE_URL), "Gemini keys configured": bool(GEMINI_API_KEYS), "SMTP host configured": bool(SMTP_HOST), "SMTP username configured": bool(SMTP_USERNAME), "SMTP password configured": bool(SMTP_PASSWORD), "Cookie secret configured": bool(COOKIE_SECRET)})
        st.caption("These are configuration-presence checks, not live connectivity tests. Secret values are never displayed.")


# ============================================================
# 13. MAIN APPLICATION DASHBOARD
# ============================================================

def render_dashboard():

    user = st.session_state.get("auth_user")
    if not user:
        return

    onboarding=get_user_preferences(user.get('id'))
    if not onboarding.get('onboarding_completed'):
        render_onboarding_and_memory()
        return
    vinci_header()
    st.markdown(
        "<div class='ask-vinci-label'>Ask VINCI</div>",
        unsafe_allow_html=True
    )
    ask_prompt = st.text_input(
        "Ask VINCI",
        placeholder="What would you like to work on today?",
        label_visibility="collapsed",
        key="dashboard_ask_input"
    )
    if st.button("Send to Chat →", use_container_width=True, key="dashboard_ask_send"):
        if ask_prompt.strip():
            st.session_state["pending_chat_prompt"] = ask_prompt.strip()
            st.session_state["page"] = "Chat"
            st.rerun()

    st.markdown("<div class='workspace-chip-label'>Choose a workspace</div>", unsafe_allow_html=True)
    chip_cols = st.columns(4)
    chips = [
        ("Chat", "Chat"),
        ("Deep Research", "Deep Research"),
        ("Image Studio", "Image Studio"),
        ("Design Studio", "Design Studio")
    ]
    for col, (label, page_name) in zip(chip_cols, chips):
        with col:
            if st.button(label, key=f"dashboard_chip_{page_name}", use_container_width=True):
                st.session_state["page"] = page_name
                st.rerun()

    st.subheader("Your Workspaces")
    card_cols = st.columns(2)
    card_data = [
        ("Chat", "Ask questions, solve problems and work with documents.", "💬", "chat"),
        ("Deep Research", "Build structured research reports and analysis.", "🔬", "research"),
        ("Image Studio", "Generate and analyze visual concepts.", "🎨", "image"),
        ("Design Studio", "Develop engineering and creative design concepts.", "🖌️", "design")
    ]
    for idx, (title, description, icon, key) in enumerate(card_data):
        with card_cols[idx % 2]:
            workspace_card(title, description, icon, key)

    open_tasks=list_tasks(include_completed=False,limit=100)
    if open_tasks:
        st.subheader('Your active priorities')
        for task in open_tasks[:5]:
            due_text=(' · due '+str(task['due_at'])) if task.get('due_at') else ''
            st.write(f"• **{task['title']}** — {task['priority']}{due_text}")
    # FIXED: 25 — dashboard reminder status.
    reminders = get_reminders(limit=100)
    now_utc = utc_now()
    user_tz = get_user_timezone()
    now_local = now_utc.astimezone(user_tz)
    overdue = [r for r in reminders if not r["is_completed"] and r["reminder_time"] < now_utc]
    due_today = [r for r in reminders if not r["is_completed"] and r["reminder_time"].astimezone(user_tz).date() == now_local.date()]
    if overdue or due_today:
        st.warning(f"Reminders: {len(overdue)} overdue · {len(due_today)} due today")
        for reminder in (overdue + due_today)[:5]:
            st.caption(f"• {reminder['title']} — {reminder['reminder_time'].astimezone(user_tz)}")


# ============================================================
# 14. MAIN NAVIGATION
# ============================================================

def render_application():

    if not st.session_state.get("authenticated"):
        render_authentication()
        return

    user = st.session_state.get("auth_user")
    if not user:
        st.session_state["authenticated"] = False
        render_authentication()
        return

    # VINCI experience refresh: cohesive dark/navy + teal visual system, responsive cards and clearer hierarchy.
    st.markdown("""<style>
    :root{--vinci-ink:var(--text-color);--vinci-accent:var(--primary-color);--vinci-muted:var(--text-color);}
    .stApp{background:linear-gradient(180deg,color-mix(in srgb,var(--secondary-background-color) 35%,transparent),transparent 280px);}
    [data-testid="stSidebar"]{border-right:1px solid rgba(100,116,139,.18);}
    [data-testid="stSidebar"] button{border-radius:11px!important;text-align:left!important;font-weight:550!important;}
    .block-container{padding-top:1.6rem;padding-bottom:3rem;max-width:1440px;}
    h1,h2,h3{letter-spacing:-.025em;}
    [data-testid="stMetric"]{background:var(--secondary-background-color);border:1px solid rgba(100,116,139,.18);padding:14px 16px;border-radius:15px;}
    [data-testid="stVerticalBlockBorderWrapper"]{border-radius:15px!important;border-color:rgba(100,116,139,.2)!important;}
    div.stButton>button{border-radius:11px;min-height:2.55rem;font-weight:600;}
    div[data-testid="stForm"]{border-radius:15px;border:1px solid rgba(100,116,139,.18);padding:1rem;}
    [data-testid="stChatMessage"]{border:1px solid rgba(100,116,139,.12);border-radius:15px;padding:.85rem 1rem;margin:.5rem 0;}
    @media(max-width:700px){.block-container{padding-left:1rem;padding-right:1rem;padding-top:1rem;}h1{font-size:1.8rem!important;}}
    </style>""", unsafe_allow_html=True)

    with st.sidebar:
        st.title("⚡ VINCI AI")
        st.caption("JTEG Intelligence Platform")
        st.caption("Signed in as " + safe_text(user.get("full_name"), 100))
        st.divider()

        nav_items = [
            ("Workspace", "Dashboard"),
            ("Saved", "Saved"),
            ("Schedule", "Schedule"),
            ("Projects & Tasks", "Projects"),
            ("Personal Intelligence", "Personal Intelligence"),
            ("Research History", "Research History"),
            ("Notifications", "Notifications"),
        ]
        if current_user_is_admin():
            nav_items.append(("Admin", "Admin"))
        nav_items.extend([
            ("Chat", "Chat"),
            ("History", "History")
        ])

        for label, page_value in nav_items:
            if st.button(label, key=f"side_{page_value}", use_container_width=True):
                st.session_state["page"] = page_value
                st.rerun()

        if st.button("Sign Out", use_container_width=True):
            logout_user()
            st.session_state["authenticated"] = False
            st.rerun()
        st.divider()
        if st.button("⚙ Settings", key="side_settings", use_container_width=True):
            st.session_state["page"] = "Settings"
            st.rerun()

    selected_page = st.session_state.get("page", "Dashboard")
    allowed_pages = {
        "Dashboard", "Workspace", "Saved", "Library", "Schedule",
        "Admin", "Chat", "History", "Settings", "Deep Research",
        "Image Studio", "Design Studio", "Projects", "Personal Intelligence",
        "Research History", "Notifications"
    }
    if selected_page not in allowed_pages:
        selected_page = "Dashboard"

    # FIXED: 17 — clear transient outputs when leaving their workspace.
    previous_page = st.session_state.get("last_page")
    if previous_page != selected_page:
        if previous_page == "Deep Research":
            st.session_state["research_result"] = None
        if previous_page == "Design Studio":
            st.session_state["design_result"] = None
        st.session_state["last_page"] = selected_page

    if selected_page in {"Dashboard", "Workspace"}:
        render_dashboard()
    elif selected_page in {"Chat", "History"}:
        render_chat()
    elif selected_page == "Deep Research":
        render_deep_research()
    elif selected_page == "Image Studio":
        render_image_studio()
    elif selected_page == "Design Studio":
        render_design_studio()
    elif selected_page == "Saved":
        render_saved()
    elif selected_page == "Library":
        render_saved()
    elif selected_page == "Schedule":
        render_schedule()
    elif selected_page == "Projects":
        render_projects_tasks()
    elif selected_page == "Personal Intelligence":
        render_onboarding_and_memory()
    elif selected_page == "Research History":
        render_research_history()
    elif selected_page == "Notifications":
        st.title("Notifications")
        notices=get_notifications(100)
        if not notices: st.info("You are all caught up.")
        for notice in notices:
            with st.container(border=True):
                st.markdown(("🔔 " if not notice['is_read'] else "✓ ")+"**"+notice['title']+"**")
                st.write(notice.get('body') or '')
                st.caption(str(notice['created_at']))
                if not notice['is_read'] and st.button('Mark as read',key='notice_'+notice['id']): mark_notification_read(notice['id']); st.rerun()
    elif selected_page == "Admin":
        render_admin()
    elif selected_page == "Settings":
        st.title("⚙ Settings")
        st.subheader("Account")
        st.write("Name:", safe_text(user.get("full_name"), 200))
        st.write("Email:", safe_text(user.get("email"), 320))
        st.write("Role:", "Administrator" if current_user_is_admin() else "User")
        st.caption("Your account session is configured for up to 30 days.")


# ============================================================
# 15. APPLICATION ENTRY POINT
# ============================================================

try:

    render_application()

except Exception as error:

    logger.exception(
        "VINCI application interface failed."
    )

    st.error("Something went wrong. Please refresh and try again.")
    logger.exception("VINCI application interface failed. # FIXED: 13")


# FIXED: 27 — requirements.txt includes pytesseract for Python OCR integration.
# FIXED: 28 — packages.txt installs the required Tesseract system executable;
# runtime.txt pins Python 3.12 for Streamlit Cloud.
# ============================================================
# END OF BLOCK 6
# ============================================================
