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
APP_VERSION = "4.0"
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
        "ALTER TABLE provider_usage ADD COLUMN IF NOT EXISTS final_model VARCHAR(200)"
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

    if not all([
        SMTP_HOST,
        SMTP_USERNAME,
        SMTP_PASSWORD,
        SMTP_FROM_EMAIL
    ]):

        raise RuntimeError(
            "SMTP configuration is incomplete."
        )

    message = EmailMessage()

    message["Subject"] = subject
    message["From"] = SMTP_FROM_EMAIL
    message["To"] = to_email

    message.set_content(body)

    with smtplib.SMTP(
        SMTP_HOST,
        SMTP_PORT,
        timeout=20
    ) as server:

        server.starttls()

        server.login(
            SMTP_USERNAME,
            SMTP_PASSWORD
        )

        server.send_message(message)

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
            try:
                existing_code = create_verification_code(existing_user["id"])
                send_verification_email(email, existing_code)
            except Exception:
                logger.exception("Existing-account verification resend failed.")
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
        try:
            send_verification_email(email, code)
        except Exception:
            logger.exception("Verification resend delivery failed.")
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

    expires_at = utc_now() + timedelta(
        days=SESSION_DAYS
    )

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

def authenticate_user(email, password):

    email = normalize_email(email)
    if not check_rate_limit("login", email):
        return False

    user = get_user_by_email(email)
    valid = bool(
        user
        and user.get("is_active")
        and user.get("is_verified")
        and verify_password(password, user["password_hash"])
    )
    if not valid:
        record_failed_attempt("login", email, f"Failed login for {email[:3]}***")
        return False

    clear_rate_limit("login", email)
    sync_user_role(user["id"])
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
        SELECT id, full_name, email, role, is_verified, is_active,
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


def run_deep_research(
    research_question,
    source_material="",
    user_id=None
):

    research_question = safe_text(
        research_question,
        10000
    )

    source_material = safe_text(
        source_material,
        MAX_DOCUMENT_CHARS
    )

    if not research_question:
        raise ValueError(
            "Enter a research question."
        )

    research_prompt = f"""
You are VINCI AI's Deep Research analyst.

RESEARCH QUESTION:
{research_question}

USER-PROVIDED SOURCE MATERIAL:
{source_material or "No source material supplied."}

Produce a professional research report.

Use this structure:

1. Executive Summary
2. Background and Context
3. Main Findings
4. Technical or Scientific Explanation
5. Opportunities
6. Challenges and Limitations
7. Practical Recommendations
8. Conclusion
9. Further Research Questions

IMPORTANT:
- Never invent citations or claim to have searched the internet.
- Identify which conclusions are based on supplied material.
- Clearly distinguish established facts from estimates.
- Explain uncertainty.
- Use tables where useful.
- Be comprehensive and analytical.
"""

    result = cached_research_response(research_prompt, str(user_id or ""))

    st.session_state["research_result"] = result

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
    /* FIXED: 23 — responsive layout for narrow phone browsers. */
    .stApp {
        background: linear-gradient(
            135deg,
            #081526 0%,
            #101d35 55%,
            #17233e 100%
        );
    }

    h1, h2, h3, p, label {
        color: #f4f7ff;
    }

    .vinci-header {
        padding: 22px;
        border-radius: 18px;
        background: linear-gradient(
            120deg,
            #123b67,
            #252a59
        );
        border: 1px solid #355b91;
        margin-bottom: 20px;
    }

    .vinci-card {
        padding: 20px;
        border-radius: 16px;
        background: rgba(31, 48, 78, 0.88);
        border: 1px solid #344f75;
        min-height: 120px;
        margin-bottom: 12px;
    }

    .vinci-muted {
        color: #aab9d2;
    }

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
        color: #f4f7ff;
    }
    .workspace-chip-label {
        text-align: center;
        color: #aab9d2;
        margin: 0.6rem 0 0.8rem;
    }
    .vinci-card {
        transition: transform .15s ease, border-color .15s ease;
    }
    @media (max-width: 768px) {
        section[data-testid="stSidebar"] {
            min-width: 0 !important;
        }
        .stHorizontalBlock {
            flex-wrap: wrap !important;
            gap: 0.5rem !important;
        }
        .stHorizontalBlock > div[data-testid="column"] {
            min-width: min(100%, 220px) !important;
            flex: 1 1 100% !important;
        }
        .vinci-header {
            padding: 15px;
            border-radius: 14px;
        }
        .vinci-card {
            min-height: 95px;
            padding: 15px;
        }
        .stChatInput {
            width: 100% !important;
        }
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

                if success:

                    st.success("Login successful.")

                    st.session_state["page"] = "Dashboard"

                    st.rerun()

                else:

                    st.error("Sign-in failed. Check your details or try again later.")

            except Exception as error:

                logger.exception("Login failed.")

                st.error("Something went wrong. Please try again.")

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
            if st.button(
                conversation["title"][:45],
                key=f"conversation_{conversation['id']}",
                use_container_width=True
            ):
                st.session_state["conversation_id"] = conversation["id"]
                st.session_state["document_context"] = ""
                st.session_state["chat_image"] = None
                st.session_state["chat_image_mime"] = None
                st.session_state["clear_upload_pending"] = True
                st.rerun()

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

    st.title("🔬 Deep Research")

    st.write(
        "Conduct structured AI-assisted research and "
        "produce professional research reports."
    )

    question = st.text_area(
        "What would you like VINCI to research?",
        height=130
    )

    sources = st.text_area(
        "Optional source material or notes",
        height=160
    )

    if st.button(
        "Start Deep Research",
        use_container_width=True
    ):
        st.session_state["research_result"] = None  # FIXED: 17

        try:

            with st.spinner(
                "VINCI is analyzing your research question..."
            ):

                result = run_deep_research(
                    question,
                    sources,
                    require_user_id()
                )

            st.session_state["research_result"] = result

        except Exception as error:

            logger.exception("Research failed.")

            st.error("Something went wrong. Please try again.")

    result = st.session_state.get(
        "research_result"
    )

    if result:

        st.divider()

        st.subheader("Research Report")

        st.markdown(result["answer"])

        st.caption(
            f"Provider: {result['provider']} | "
            f"Model: {result['model']}"
        )

        if st.button("Save Research Report"):

            save_item(
                "Deep Research Report",
                result["answer"],
                "research"
            )

            st.success("Report saved.")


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

    st.title("📚 Saved Items")

    items = get_saved_items()

    if not items:

        st.info("You have not saved anything yet.")

    for item in items:

        with st.expander(
            item["title"] or "Saved item"
        ):

            st.caption(item["item_type"])

            st.markdown(item["content"] or "")

            if st.button(
                "Delete",
                key=f"delete_saved_{item['id']}"
            ):

                delete_saved_item(item["id"])

                st.rerun()


# ============================================================
# 10. LIBRARY WORKSPACE
# ============================================================

def render_library():

    st.title("🗂️ Library")

    uploaded = st.file_uploader(
        "Upload a document",
        type=[
            "pdf", "docx", "txt",
            "csv", "xlsx", "png",
            "jpg", "jpeg", "webp"
        ]
    )

    if uploaded:

        if st.button("Add to Library"):

            try:

                result = process_library_upload(
                    uploaded
                )

                st.success(
                    f"{result['filename']} added to Library."
                )

            except Exception as error:

                st.error("Something went wrong. Please try again.")

    st.divider()

    for item in get_library_files():

        with st.expander(item["filename"]):

            st.write(
                f"File size: {item['file_size']} bytes"
            )

            st.write(
                f"Type: {item['file_type']}"
            )

            if st.button(
                "Analyze Document",
                key=f"analyze_library_{item['id']}"
            ):

                file_record = get_library_file(
                    item["id"]
                )

                if file_record and file_record.get(
                    "extracted_text"
                ):

                    try:

                        result = analyze_document(
                            file_record["extracted_text"],
                            "Summarize and analyze this document.",
                            require_user_id()
                        )

                        st.session_state[
                            "library_analysis_result"
                        ] = result["answer"]

                    except Exception as error:

                        st.error("Something went wrong. Please try again.")

                else:

                    st.warning(
                        "No extracted text is available."
                    )

            if st.button(
                "Delete File",
                key=f"delete_library_{item['id']}"
            ):

                delete_library_file(item["id"])

                st.rerun()

    analysis = st.session_state.get(
        "library_analysis_result"
    )

    if analysis:

        st.subheader("Document Analysis")

        st.markdown(analysis)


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

    st.title("🛡️ Administration")

    if not current_user_is_admin():

        st.error("Administrator access required.")

        return

    statistics = get_admin_statistics()

    cols = st.columns(5)

    for column, (name, value) in zip(
        cols,
        statistics.items()
    ):

        column.metric(
            name.replace("_", " ").title(),
            value
        )

    st.divider()

    st.subheader("User Management")

    user_page = st.number_input("User page", min_value=1, value=1, step=1)
    users = get_admin_user_records(limit=25, offset=(int(user_page) - 1) * 25)

    for user in users:

        with st.expander(
            f"{user['full_name']} — {user['email']}"
        ):

            st.write("Role:", user["role"])

            st.write(
                "Verified:",
                user["is_verified"]
            )

            st.write(
                "Active:",
                user["is_active"]
            )

            st.write(
                "Login count:",
                user["login_count"]
            )

            if user["is_active"]:

                if st.button(
                    "Deactivate Account",
                    key=f"deactivate_{user['id']}"
                ):

                    if user["id"] == get_current_user_id():

                        st.warning(
                            "You cannot deactivate your own account here."
                        )

                    else:

                        admin_update_user_status(
                            user["id"],
                            False
                        )

                        st.rerun()

            else:

                if st.button(
                    "Activate Account",
                    key=f"activate_{user['id']}"
                ):

                    admin_update_user_status(
                        user["id"],
                        True
                    )

                    st.rerun()

    st.divider()

    st.subheader("Provider Status")

    st.json(
        get_ai_provider_status()
    )

    st.subheader("Recent AI Usage")
    usage_rows = execute_sql(
        """SELECT u.email, p.provider, p.model, p.workspace, p.success,
                  p.total_tokens, p.created_at
           FROM provider_usage p LEFT JOIN users u ON u.id = p.user_id
           ORDER BY p.created_at DESC LIMIT 100""", fetch=True
    )
    if usage_rows:
        st.dataframe(usage_rows, use_container_width=True, hide_index=True)
    else:
        st.caption("No AI usage has been recorded yet.")

    st.subheader("Recent Activity")

    activity_page = st.number_input("Activity page", min_value=1, value=1, step=1)
    activities = get_admin_recent_activity(limit=25, offset=(int(activity_page) - 1) * 25)

    for activity in activities:

        st.write(
            f"{activity['created_at']} — "
            f"{activity.get('email') or 'System / unknown user'} — "
            f"{activity['action']} — "
            f"{activity['details'] or ''}"
        )


# ============================================================
# 13. MAIN APPLICATION DASHBOARD
# ============================================================

def render_dashboard():

    user = st.session_state.get("auth_user")
    if not user:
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

    with st.sidebar:
        st.title("⚡ VINCI AI")
        st.caption("JTEG Intelligence Platform")
        st.caption("Signed in as " + safe_text(user.get("full_name"), 100))
        st.divider()

        nav_items = [
            ("Workspace", "Dashboard"),
            ("Saved", "Saved"),
            ("Library", "Library"),
            ("Schedule", "Schedule"),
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
        "Image Studio", "Design Studio"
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
        render_library()
    elif selected_page == "Schedule":
        render_schedule()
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
