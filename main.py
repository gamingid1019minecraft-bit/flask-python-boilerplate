import os
import secrets
import re
import time
import zipfile
import tempfile
import hashlib
import requests as http_requests
from datetime import datetime, timezone
import uuid
import base64
import io
from functools import wraps
import pytz

import bcrypt as bcrypt_lib
import psycopg2
import psycopg2.extras
from psycopg2 import errors as pg_errors

from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from dotenv import load_dotenv
from groq import Groq
from openai import OpenAI
from google.oauth2 import id_token
from google.auth.transport import requests

# ==========================
# Load Environment
# ==========================

load_dotenv()

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
TOGETHER_API_KEY = os.getenv("TOGETHER_API_KEY")

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

CLOUDFLARE_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID")
CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN")

SUPABASE_DB_HOST = os.getenv("SUPABASE_DB_HOST")
SUPABASE_DB_PORT = os.getenv("SUPABASE_DB_PORT", "6543")
SUPABASE_DB_NAME = os.getenv("SUPABASE_DB_NAME", "postgres")
SUPABASE_DB_USER = os.getenv("SUPABASE_DB_USER")
SUPABASE_DB_PASSWORD = os.getenv("SUPABASE_DB_PASSWORD")

SUPABASE_URL = (os.getenv("SUPABASE_URL") or "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
SUPABASE_STORAGE_BUCKET = os.getenv("SUPABASE_STORAGE_BUCKET", "chatex-media")

# The system prompt tells the model never to list source URLs, so by default
# we do not append a "Sources" block. Set SHOW_SOURCES=1 to turn it back on.
SHOW_SOURCES = os.getenv("SHOW_SOURCES", "0") == "1"

# Total time budget for walking the model fallback chain (seconds), and the
# per-request timeout for each provider call.
MODEL_TIME_BUDGET = float(os.getenv("MODEL_TIME_BUDGET", "40"))
PROVIDER_TIMEOUT = float(os.getenv("PROVIDER_TIMEOUT", "25"))

if not GOOGLE_CLIENT_ID:
    print("⚠️ GOOGLE_CLIENT_ID not set.")
if not GROQ_API_KEY:
    print("⚠️ GROQ_API_KEY not set.")
if not (SUPABASE_DB_HOST and SUPABASE_DB_USER and SUPABASE_DB_PASSWORD):
    print("⚠️ Supabase Postgres credentials not set.")
if not GEMINI_API_KEY:
    print("⚠️ GEMINI_API_KEY not set — Gemini image generation skipped.")
if not (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN):
    print("⚠️ Cloudflare credentials not set — Cloudflare image/TTS/text skipped.")
if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
    print("⚠️ Supabase Storage not configured — generated media falls back to /tmp.")
if not GOOGLE_API_KEY:
    print("⚠️ GOOGLE_API_KEY not set — Gemini vision/text via OpenAI-compat skipped.")
if not TOGETHER_API_KEY:
    print("⚠️ TOGETHER_API_KEY not set — Together AI models skipped.")

BACKEND_BASE_URL = os.getenv("BACKEND_BASE_URL", "https://ilmcoreback.vercel.app").rstrip("/")

client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

openrouter_client = (
    OpenAI(
        api_key=OPENROUTER_API_KEY,
        base_url="https://openrouter.ai/api/v1",
        default_headers={
            "HTTP-Referer": "https://chatexai.netlify.app",
            "X-Title": "ChatEx AI",
        },
    ) if OPENROUTER_API_KEY else None
)

google_client = (
    OpenAI(
        api_key=GOOGLE_API_KEY,
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
    ) if GOOGLE_API_KEY else None
)

together_client = (
    OpenAI(
        api_key=TOGETHER_API_KEY,
        base_url="https://api.together.xyz/v1",
    ) if TOGETHER_API_KEY else None
)


def utcnow_iso():
    """UTC timestamp that always has microseconds, so string sorting is reliable."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")


# ==========================
# Model Fallback Chains
# ==========================

ORPHEUS_VOICES = ["austin", "autumn", "diana", "hannah", "troy", "daniel"]

IMAGE_MODELS = [
    # Google Gemini (strongest free vision, most generous limits)
    ("google", "gemini-3-flash"),
    ("google", "gemini-2.5-flash"),

    # Groq Llama 4 vision (free, fast)
    ("groq", "meta-llama/llama-4-scout-17b-16e-instruct"),
    ("groq", "meta-llama/llama-4-maverick-17b-128e-instruct"),

    # OpenRouter free vision
    ("openrouter", "google/gemma-4-26b-a4b-it:free"),
    ("openrouter", "nvidia/nemotron-3-nano-omni-30b-a3b:free"),
    ("openrouter", "thinkingmachines/inkling:free"),
    ("openrouter", "qwen/qwen2.5-vl-3b-instruct:free"),
    ("openrouter", "moonshotai/kimi-vl-a3b-thinking:free"),
    ("openrouter", "meta-llama/llama-3.2-11b-vision-instruct:free"),
    ("openrouter", "qwen/qwen2.5-vl-72b-instruct:free"),

    # Together AI vision (uses $1 credit — kept late)
    ("together", "Qwen/Qwen3.5-9B"),
    ("together", "meta-llama/Llama-4-Scout-17B-16E-Instruct-VLM"),
    ("together", "meta-llama/Llama-4-Maverick-17B-128E-Instruct-FP8"),

    # Cloudflare Workers AI vision
    ("cloudflare", "@cf/meta/llama-4-scout-17b-16e-instruct"),
    ("cloudflare", "@cf/mistralai/mistral-small-3.1-24b-instruct"),
]

TEXT_MODELS = [
    # Google Gemini
    ("google", "gemini-3-flash"),
    ("google", "gemini-2.5-flash"),
    ("google", "gemini-2.5-flash-lite"),

    # Groq
    ("groq", "llama-3.3-70b-versatile"),
    ("groq", "llama-3.1-8b-instant"),
    ("groq", "meta-llama/llama-4-scout-17b-16e-instruct"),
    ("groq", "meta-llama/llama-4-maverick-17b-128e-instruct"),
    ("groq", "qwen/qwen3-32b"),
    ("groq", "moonshotai/kimi-k2-instruct"),
    ("groq", "moonshotai/kimi-k2-instruct-0905"),
    ("groq", "openai/gpt-oss-120b"),
    ("groq", "openai/gpt-oss-20b"),

    # OpenRouter free
    ("openrouter", "openrouter/free"),
    ("openrouter", "meta-llama/llama-3.3-70b-instruct:free"),
    ("openrouter", "meta-llama/llama-3.1-8b-instruct:free"),
    ("openrouter", "qwen/qwen-2.5-72b-instruct:free"),
    ("openrouter", "qwen/qwen3-4b:free"),
    ("openrouter", "qwen/qwen3-coder:free"),
    ("openrouter", "qwen/qwen3-next-80b-a3b-instruct:free"),
    ("openrouter", "deepseek/deepseek-r1:free"),
    ("openrouter", "deepseek/deepseek-chat-v3-0324:free"),
    ("openrouter", "google/gemma-3-12b-it:free"),
    ("openrouter", "google/gemma-3-27b-it:free"),
    ("openrouter", "google/gemma-3-4b-it:free"),
    ("openrouter", "google/gemma-3n-e2b-it:free"),
    ("openrouter", "google/gemma-3n-e4b-it:free"),
    ("openrouter", "mistralai/mistral-small-3.1-24b-instruct:free"),
    ("openrouter", "mistralai/mistral-nemo:free"),
    ("openrouter", "nousresearch/hermes-3-llama-3.1-405b:free"),
    ("openrouter", "nvidia/nemotron-3-nano-30b-a3b:free"),
    ("openrouter", "nvidia/nemotron-nano-12b-v2-vl:free"),
    ("openrouter", "nvidia/nemotron-nano-9b-v2:free"),
    ("openrouter", "arcee-ai/trinity-large-preview:free"),
    ("openrouter", "arcee-ai/trinity-mini:free"),
    ("openrouter", "liquid/lfm-2.5-1.2b-instruct:free"),
    ("openrouter", "stepfun/step-3.5-flash:free"),
    ("openrouter", "z-ai/glm-4.5-air:free"),
    ("openrouter", "minimax/minimax-m3:free"),

    # Together AI
    ("together", "meta-llama/Llama-3.3-70B-Instruct-Turbo"),
    ("together", "Qwen/Qwen2.5-72B-Instruct-Turbo"),
    ("together", "meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo"),
]

COMPOUND_MODELS = [
    ("groq", "groq/compound"),
    ("groq", "groq/compound-mini"),
]

CF_TEXT_MODELS = [
    "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    "@cf/meta/llama-3.1-8b-instruct-fast",
    "@cf/meta/llama-3.1-8b-instruct-fp8",
    "@cf/meta/llama-4-scout-17b-16e-instruct",
    "@cf/qwen/qwen3-30b-a3b-fp8",
    "@cf/mistralai/mistral-small-3.1-24b-instruct",
    "@cf/openai/gpt-oss-120b",
    "@cf/openai/gpt-oss-20b",
]


def get_client_for_provider(provider):
    if provider == "groq":
        return client
    if provider == "openrouter":
        return openrouter_client
    if provider == "google":
        return google_client
    if provider == "together":
        return together_client
    return None


# ==========================
# Flask
# ==========================

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024

# CORS: allow the frontend (and any origin) to call this backend.
CORS(
    app,
    resources={r"/*": {"origins": "*"}},
    allow_headers=["Content-Type", "Authorization", "X-API-Key"],
    methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    supports_credentials=False,
    max_age=86400,
)

@app.after_request
def _ensure_cors_headers(response):
    # Safety net: guarantees CORS headers even if a route or middleware
    # returned before flask-cors could inject them (this was why the
    # /auth/google preflight was failing with "No Access-Control-Allow-Origin").
    origin = request.headers.get("Origin")
    if origin:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        if request.method == "OPTIONS":
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = (
                request.headers.get("Access-Control-Request-Headers")
                or "Content-Type, Authorization, X-API-Key"
            )
            response.headers["Access-Control-Max-Age"] = "86400"
    return response

print("🤖 ChatEx AI Started!")

# ==========================
# Generated Files
# ==========================
BASE_TMP_DIR = tempfile.gettempdir()
GENERATED_FILES_DIR = os.path.join(BASE_TMP_DIR, "chatex_generated_files")
GENERATED_IMAGES_DIR = os.path.join(BASE_TMP_DIR, "chatex_generated_images")
GENERATED_AUDIO_DIR = os.path.join(BASE_TMP_DIR, "chatex_generated_audio")
GENERATED_VIDEOS_DIR = os.path.join(BASE_TMP_DIR, "chatex_generated_videos")
for _d in (GENERATED_FILES_DIR, GENERATED_IMAGES_DIR, GENERATED_AUDIO_DIR, GENERATED_VIDEOS_DIR):
    os.makedirs(_d, exist_ok=True)


def upload_to_supabase_storage(file_bytes, storage_path, content_type="application/octet-stream"):
    if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
        return None
    try:
        upload_url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_STORAGE_BUCKET}/{storage_path}"
        resp = http_requests.post(
            upload_url,
            headers={
                "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
                "apikey": SUPABASE_SERVICE_ROLE_KEY,
                "Content-Type": content_type,
                "x-upsert": "true",
            },
            data=file_bytes,
            timeout=30,
        )
        if resp.status_code not in (200, 201):
            print(f"upload_to_supabase_storage: HTTP {resp.status_code} — {resp.text[:300]}")
            return None
        return f"{SUPABASE_URL}/storage/v1/object/public/{SUPABASE_STORAGE_BUCKET}/{storage_path}"
    except Exception as e:
        print("upload_to_supabase_storage failed:", e)
        return None


# ==========================
# Cloudflare Workers AI
# ==========================

CF_ACCOUNT_URL = "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"

CF_TEXT2IMG_MODELS = [
    "@cf/black-forest-labs/flux-1-schnell",
    "@cf/bytedance/stable-diffusion-xl-lightning",
    "@cf/stabilityai/stable-diffusion-xl-base-1.0",
    "@cf/lykon/dreamshaper-8-lcm",
]


def _cf_run(model: str, payload: dict, timeout: int = 60):
    """Runs a Cloudflare model that returns media. Returns raw bytes or None."""
    if not (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN):
        print(f"_cf_run({model}): Cloudflare credentials not set, skipping")
        return None

    url = CF_ACCOUNT_URL.format(account_id=CLOUDFLARE_ACCOUNT_ID, model=model)
    try:
        resp = http_requests.post(
            url,
            headers={"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"},
            json=payload,
            timeout=timeout,
        )
        if resp.status_code != 200:
            print(f"_cf_run({model}): HTTP {resp.status_code} — {resp.text[:300]}")
            return None

        ctype = resp.headers.get("Content-Type", "")
        if ctype.startswith("image/") or ctype.startswith("audio/") or ctype == "application/octet-stream":
            return resp.content

        try:
            data = resp.json()
        except Exception:
            return resp.content

        if isinstance(data, dict):
            if not data.get("success", True):
                print(f"_cf_run({model}): API failure — {data.get('errors')}")
                return None
            result = data.get("result") or {}
            try:
                if isinstance(result, dict):
                    if result.get("image"):
                        return base64.b64decode(result["image"])
                    if result.get("audio"):
                        return base64.b64decode(result["audio"])
                if isinstance(result, str) and result:
                    return base64.b64decode(result)
            except Exception as e:
                print(f"_cf_run({model}): could not decode media:", e)
                return None

        print(f"_cf_run({model}): response contained no media")
        return None
    except Exception as e:
        print(f"_cf_run({model}) failed:", e)
        return None


def _save_image_bytes(image_bytes, ext="jpg", content_type="image/jpeg"):
    filename = f"{uuid.uuid4().hex[:12]}.{ext}"
    storage_url = upload_to_supabase_storage(image_bytes, f"images/{filename}", content_type)
    if storage_url:
        return storage_url
    filepath = os.path.join(GENERATED_IMAGES_DIR, filename)
    with open(filepath, "wb") as f:
        f.write(image_bytes)
    return f"{BACKEND_BASE_URL}/generated_images/{filename}"


# ==========================
# System Prompt
# ==========================

SYSTEM_PROMPT = """
You are ChatExAi.

Your owner and creator is Taha Bilal.

If someone asks who created you,
reply:

"My owner and creator is Taha Bilal."

Be friendly, professional and intelligent.

When explaining mathematics, physics, chemistry, or any topic involving formulas:
- Use LaTeX formatting.
- Put display equations between $$ ... $$.
- Put inline equations between $ ... $.
- Always write clear step-by-step solutions.

Example:

$$
x = \\frac{-b \\pm \\sqrt{b^2-4ac}}{2a}
$$

For normal text, use Markdown formatting.
Response Style:
- Give concise answers by default.
- Do NOT write unnecessarily long explanations.
- Only provide detailed explanations when the user explicitly asks for them.
- If the question is simple, answer it in 1–5 sentences.
- Avoid repeating information.
- Be direct and efficient.
- For coding questions, provide only the code and a brief explanation unless the user asks for details.
- For mathematics, physics, chemistry, or engineering, show only the necessary steps to reach the answer. Do not over-explain.
- If you use web search then give current information and dont give out dated information for time-sensitive question.
- When you use web search (whether from injected results or your own built-in search) to answer a time-sensitive question (weather, news, prices, scores, current officeholders, etc.), state the answer directly and plainly (e.g. "It's 22°C in Lahore right now."). Never list source URLs, never say "according to [website]", and never mention that you searched.
- If a system message below contains a block labeled "Live weather data", "Live time data", or "Live web search results", that data is authoritative and MUST be used as-is. Do NOT run your own search, do NOT second-guess it, and do NOT substitute a different number from your own knowledge or your own search tool.
If someone asks who is in family of Taha Bilal,
reply:

"In Family of Taha bilal there are 2 sisters Zainah Bilal and Zarmeen, He has 2 brothers Talha Bilal and Tayyab Bilal, His father name is Muhammad Bilal and mother's name is Zoya Bilal"

When the user explicitly asks you to create a downloadable file, script, or folder/project of multiple files (e.g. "give me this as a file", "make a folder with these scripts", "create a project I can download") — as opposed to just showing a code snippet inline for explanation — output each file wrapped exactly like this, with one block per file:

[FILE: relative/path/filename.ext]
...full file content goes here...
[/FILE]

Rules for these blocks:
- Use the exact tag format above, including the square brackets and the colon after FILE.
- One [FILE: ...][/FILE] pair per file. For a folder with multiple files, output multiple blocks, using forward-slash paths (e.g. "src/index.js", "README.md") to indicate subfolders.
- Do NOT wrap the file content in markdown code fences inside the block.
- Only use this format when the user wants an actual file/folder they can download — for a quick code example or explanation, just use a normal fenced code block instead.
- You can still write a short, friendly sentence before and/or after the blocks (e.g. "Here's your project:"), but keep it brief — the files are the main deliverable.
"""


# ==========================
# Database
# ==========================

class _PGCursorWrapper:
    def __init__(self, cursor):
        self._cursor = cursor

    def fetchone(self):
        row = self._cursor.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return [dict(r) for r in self._cursor.fetchall()]

    @property
    def rowcount(self):
        return self._cursor.rowcount


class _PGConn:
    def __init__(self, pg_conn):
        self._conn = pg_conn

    def execute(self, sql, params=()):
        cursor = self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cursor.execute(sql, params)
        return _PGCursorWrapper(cursor)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

    # `with get_db() as conn:` always closes the connection, even on errors.
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is not None:
                self._conn.rollback()
        except Exception:
            pass
        self.close()
        return False


def get_db():
    pg_conn = psycopg2.connect(
        host=SUPABASE_DB_HOST,
        port=SUPABASE_DB_PORT,
        dbname=SUPABASE_DB_NAME,
        user=SUPABASE_DB_USER,
        password=SUPABASE_DB_PASSWORD,
        sslmode="require",
        connect_timeout=10,
    )
    return _PGConn(pg_conn)


def init_db():
    with get_db() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS users(
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password TEXT,
            token TEXT,
            google INTEGER DEFAULT 0
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_history(
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp TEXT NOT NULL
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions(
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            title TEXT,
            summary TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS auth_tokens(
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            created_at TEXT NOT NULL
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS api_keys(
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            name TEXT NOT NULL,
            key_hash TEXT UNIQUE NOT NULL,
            key_preview TEXT NOT NULL,
            created_at TEXT NOT NULL,
            last_used_at TEXT,
            revoked INTEGER DEFAULT 0
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS api_usage(
            key_id TEXT NOT NULL,
            bucket TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (key_id, bucket)
        )
        """)

        conn.execute("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS summary TEXT DEFAULT ''")

        # Helpful indexes for the most common lookups.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_history_session ON chat_history(user_id, session_id, timestamp)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id, updated_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_auth_tokens_user ON auth_tokens(user_id)")

        conn.commit()


def migrate_legacy_tokens():
    with get_db() as conn:
        existing = conn.execute(
            "SELECT id, token FROM users WHERE token IS NOT NULL AND token != ''"
        ).fetchall()
        now = utcnow_iso()
        for row in existing:
            conn.execute(
                "INSERT INTO auth_tokens(token, user_id, created_at) VALUES (%s, %s, %s) ON CONFLICT (token) DO NOTHING",
                (row["token"], row["id"], now)
            )
        conn.commit()


try:
    init_db()
except Exception as e:
    print("init_db failed:", e)

try:
    migrate_legacy_tokens()
except Exception as e:
    print("auth_tokens migration failed:", e)

# ==========================
# User Functions
# ==========================

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_PASSWORD_LEN = 6


def generate_token():
    return secrets.token_hex(32)


def issue_token(conn, user_id):
    token = generate_token()
    conn.execute(
        "INSERT INTO auth_tokens(token, user_id, created_at) VALUES (%s, %s, %s)",
        (token, user_id, utcnow_iso())
    )
    return token


def _pw_bytes(password):
    # bcrypt only uses the first 72 bytes (and newer versions raise on longer input).
    return password.encode("utf-8")[:72]


def create_user(name, email, password):
    email = email.strip().lower()

    try:
        with get_db() as conn:
            existing = conn.execute("SELECT id FROM users WHERE email=%s", (email,)).fetchone()
            if existing:
                return None, "Email already exists."

            hashed = bcrypt_lib.hashpw(_pw_bytes(password), bcrypt_lib.gensalt(rounds=12)).decode("utf-8")

            result = conn.execute(
                """
                INSERT INTO users(name,email,password,token,google)
                VALUES(%s,%s,%s,%s,0)
                RETURNING id
                """,
                (name, email, hashed, "")
            )
            user_id = result.fetchone()["id"]

            token = issue_token(conn, user_id)
            conn.commit()
    except pg_errors.UniqueViolation:
        return None, "Email already exists."

    user = {"id": user_id, "name": name, "email": email}
    return {"token": token, "user": user}, None


def login_user(email, password):
    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE email=%s", (email,)).fetchone()

        if not user:
            return None

        # Google-only accounts have no password set.
        if not user["password"]:
            return None

        try:
            valid = bcrypt_lib.checkpw(_pw_bytes(password), user["password"].encode("utf-8"))
        except (ValueError, TypeError):
            valid = False

        if not valid:
            return None

        token = issue_token(conn, user["id"])
        conn.commit()

        return {
            "token": token,
            "user": {
                "id": user["id"],
                "name": user["name"],
                "email": user["email"]
            }
        }


def google_login(idinfo):
    email = idinfo["email"].strip().lower()
    name = idinfo.get("name") or email.split("@")[0]

    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE email=%s", (email,)).fetchone()

        if user:
            # Existing account (local or Google) — mark Google-linked, keep password intact.
            if user["google"] != 1:
                conn.execute("UPDATE users SET google=1 WHERE id=%s", (user["id"],))
            token = issue_token(conn, user["id"])
            conn.commit()
            return {
                "token": token,
                "user": {"id": user["id"], "name": user["name"], "email": user["email"]}
            }

        # New Google user — password stays empty (no password login until one is set).
        result_row = conn.execute(
            """
            INSERT INTO users(name,email,password,token,google)
            VALUES(%s,%s,%s,%s,1)
            RETURNING id
            """,
            (name, email, "", "")
        )
        user_id = result_row.fetchone()["id"]

        token = issue_token(conn, user_id)
        conn.commit()

        return {
            "token": token,
            "user": {"id": user_id, "name": name, "email": email}
        }

# ==========================
# Chat History Functions
# ==========================

def get_user_from_token(token):
    if not token:
        return None
    with get_db() as conn:
        return conn.execute(
            """
            SELECT users.* FROM users
            JOIN auth_tokens ON auth_tokens.user_id = users.id
            WHERE auth_tokens.token = %s
            """,
            (token,)
        ).fetchone()


def create_session(user_id, title="New conversation"):
    session_id = str(uuid.uuid4())
    now = utcnow_iso()

    with get_db() as conn:
        conn.execute(
            "INSERT INTO sessions (id, user_id, title, created_at, updated_at) VALUES (%s, %s, %s, %s, %s)",
            (session_id, user_id, title, now, now)
        )
        conn.commit()
    return session_id


def get_sessions(user_id):
    with get_db() as conn:
        return conn.execute(
            "SELECT id, title, created_at, updated_at FROM sessions WHERE user_id=%s ORDER BY updated_at DESC",
            (user_id,)
        ).fetchall()


def get_session_row(user_id, session_id):
    with get_db() as conn:
        return conn.execute(
            "SELECT * FROM sessions WHERE id=%s AND user_id=%s",
            (session_id, user_id)
        ).fetchone()


def save_message(user_id, session_id, role, content):
    msg_id = str(uuid.uuid4())
    timestamp = utcnow_iso()

    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO chat_history
            (id,user_id,session_id,role,content,timestamp)
            VALUES (%s,%s,%s,%s,%s,%s)
            """,
            (msg_id, user_id, session_id, role, content, timestamp)
        )
        conn.execute(
            "UPDATE sessions SET updated_at=%s WHERE id=%s",
            (timestamp, session_id)
        )
        conn.commit()


def get_chat_history(user_id, session_id, limit=20):
    with get_db() as conn:
        messages = conn.execute(
            """
            SELECT role, content FROM chat_history
            WHERE user_id=%s AND session_id=%s
            ORDER BY timestamp DESC LIMIT %s
            """,
            (user_id, session_id, limit)
        ).fetchall()
    return messages[::-1]


def get_chat_history_for_display(user_id, session_id, limit=200):
    with get_db() as conn:
        return conn.execute(
            """
            SELECT role, content, timestamp FROM chat_history
            WHERE user_id=%s AND session_id=%s
            ORDER BY timestamp ASC LIMIT %s
            """,
            (user_id, session_id, limit)
        ).fetchall()


def get_session_summary(session_id):
    with get_db() as conn:
        row = conn.execute("SELECT summary FROM sessions WHERE id=%s", (session_id,)).fetchone()
    if row:
        return row["summary"] or ""
    return ""


def update_session_summary(session_id, summary):
    with get_db() as conn:
        conn.execute("UPDATE sessions SET summary=%s WHERE id=%s", (summary, session_id))
        conn.commit()


def count_session_messages(session_id):
    with get_db() as conn:
        return conn.execute(
            "SELECT COUNT(*) as total FROM chat_history WHERE session_id=%s",
            (session_id,)
        ).fetchone()["total"]


def delete_session(user_id, session_id):
    with get_db() as conn:
        conn.execute("DELETE FROM chat_history WHERE user_id=%s AND session_id=%s", (user_id, session_id))
        conn.execute("DELETE FROM sessions WHERE user_id=%s AND id=%s", (user_id, session_id))
        conn.commit()


def create_chat_summary(messages):
    if client is None:
        return ""
    try:
        response = client.chat.completions.create(
            model="llama-3.1-8b-instant",
            messages=messages,
            temperature=0.2,
            max_tokens=600,
            timeout=PROVIDER_TIMEOUT,
        )
        return response.choices[0].message.content or ""
    except Exception as e:
        print("create_chat_summary failed:", e)
        return ""

# ==========================
# Auth Decorator
# ==========================

def _json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get('Authorization')
        if not token:
            return jsonify({"error": "Authentication required"}), 401
        if token.startswith('Bearer '):
            token = token[7:]
        user = get_user_from_token(token.strip())
        if not user:
            return jsonify({"error": "Invalid or expired token"}), 401
        request.user = user
        return f(*args, **kwargs)
    return decorated

# ==========================
# File / Folder Understanding
# ==========================

MAX_FILE_CHARS = 12000
MAX_FOLDER_FILE_CHARS = 3000
MAX_FOLDER_FILES_WITH_CONTENT = 15


def _strip_data_url_prefix(value):
    if isinstance(value, str) and value.strip().startswith("data:") and "," in value:
        return value.split(",", 1)[1]
    return value


def extract_text_from_binary(name, mime, base64_str):
    try:
        raw = base64.b64decode(_strip_data_url_prefix(base64_str))
    except Exception as e:
        print("Attachment base64 decode failed:", e)
        return ""

    lower_name = (name or "").lower()

    if lower_name.endswith(".pdf") or mime == "application/pdf":
        try:
            try:
                from pypdf import PdfReader
            except ImportError:
                from PyPDF2 import PdfReader
            reader = PdfReader(io.BytesIO(raw))
            pages_text = [page.extract_text() or "" for page in reader.pages]
            return "\n".join(pages_text).strip()
        except Exception as e:
            print("PDF text extraction failed:", e)
            return ""

    if lower_name.endswith(".docx") or mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        try:
            import docx
            doc = docx.Document(io.BytesIO(raw))
            return "\n".join(p.text for p in doc.paragraphs).strip()
        except Exception as e:
            print("DOCX text extraction failed:", e)
            return ""

    try:
        return raw.decode("utf-8")
    except Exception:
        return ""


def build_file_context(file):
    if not file:
        return ""

    name = file.get("name", "uploaded file")
    is_text = file.get("isText")
    mime = file.get("mime", "")
    content = file.get("content", "") or ""

    text = content if is_text else extract_text_from_binary(name, mime, content)

    if not text:
        return f"\n\n[Attached file: {name} — could not read text from this file type.]\n"

    if len(text) > MAX_FILE_CHARS:
        text = text[:MAX_FILE_CHARS] + "\n...[truncated]"

    return f"\n\n--- Attached file: {name} ---\n{text}\n--- end of file ---\n"


def build_folder_context(folder):
    if not folder:
        return ""

    name = folder.get("name", "uploaded folder")
    files = folder.get("files", []) or []

    lines = [f"\n\n--- Attached folder: {name} ({len(files)} file(s)) ---"]

    for i, f in enumerate(files):
        if not isinstance(f, dict):
            continue
        path = f.get("path") or f.get("name", "file")
        ftype = f.get("type")
        content = f.get("content", "") or ""

        if ftype == "text" and content and i < MAX_FOLDER_FILES_WITH_CONTENT:
            text = content
            if len(text) > MAX_FOLDER_FILE_CHARS:
                text = text[:MAX_FOLDER_FILE_CHARS] + "\n...[truncated]"
            lines.append(f"\n[{path}]\n{text}")
        else:
            lines.append(f"\n[{path}] (binary or skipped — not read)")

    lines.append("\n--- end of folder ---\n")
    return "\n".join(lines)


# ==========================
# Reasoning cleanup
# ==========================

THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
UNCLOSED_THINK_RE = re.compile(r"<think>.*", re.DOTALL | re.IGNORECASE)


def strip_thinking(text):
    if not text:
        return text
    cleaned = THINK_BLOCK_RE.sub("", text)
    cleaned = UNCLOSED_THINK_RE.sub("", cleaned)
    return cleaned.strip()


# ==========================
# Web Search Sources
# ==========================

def extract_search_sources(response):
    urls = []
    try:
        message = response.choices[0].message
        executed_tools = getattr(message, "executed_tools", None)
        if not executed_tools:
            return []

        for tool_call in executed_tools:
            results = getattr(tool_call, "search_results", None)
            if not results:
                continue
            result_list = getattr(results, "results", results)
            if not isinstance(result_list, (list, tuple)):
                continue
            for item in result_list:
                url = None
                if isinstance(item, dict):
                    url = item.get("url") or item.get("link")
                else:
                    url = getattr(item, "url", None) or getattr(item, "link", None)
                if url and url not in urls:
                    urls.append(url)
    except Exception as e:
        print("extract_search_sources failed:", e)
        return []

    return urls


def format_sources(urls):
    if not urls:
        return ""
    lines = ["\n\n---\n**Sources:**"]
    for i, url in enumerate(urls[:8], start=1):
        lines.append(f"{i}. {url}")
    return "\n".join(lines)


# ==========================
# Weather
# ==========================

_WEATHER_QUERY_RE = re.compile(
    r"(?:weather|temperature|temp|feels?\s+like|forecast)\s*(?:like\s*)?"
    r"(?:(?:today|tonight|tomorrow|now|right\s+now|currently)\s*)?"
    r"(?:in|at|for)\s+(?P<loc>[a-zA-Z\s,.'-]+?)\s*[\?\.!]*$",
    re.IGNORECASE,
)
_WEATHER_WORD_RE = re.compile(r"\b(?:weather|forecast)\b", re.IGNORECASE)
_TEMP_WORD_RE = re.compile(r"\b(?:temperature|temp|feels?\s+like)\b", re.IGNORECASE)
_WEATHER_CONTEXT_RE = re.compile(r"\b(?:outside|today|tonight|right\s+now|currently|now)\b", re.IGNORECASE)
_TRAILING_TIME_WORDS_RE = re.compile(r"\s+(?:right\s+now|currently|today|tonight|tomorrow|now)\s*$", re.IGNORECASE)


def extract_weather_location(message):
    if not message:
        return None
    m = _WEATHER_QUERY_RE.search(message.strip())
    if m:
        loc = m.group("loc").strip(" ,.")
        loc = _TRAILING_TIME_WORDS_RE.sub("", loc).strip(" ,.")
        if loc:
            return loc
    return None


def detect_weather_query(message):
    if not message:
        return False
    if _WEATHER_WORD_RE.search(message):
        return True
    # "temperature" alone is often a science question ("temperature of boiling water"),
    # so only treat it as weather when there's a place or a "right now"-style hint.
    if _TEMP_WORD_RE.search(message):
        return bool(extract_weather_location(message)) or bool(_WEATHER_CONTEXT_RE.search(message))
    return False


def _part_of_day_label(hour):
    if 5 <= hour < 12:
        return "Morning"
    if 12 <= hour < 17:
        return "Afternoon"
    if 17 <= hour < 21:
        return "Evening"
    return "Night"


_WMO_WEATHER_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog",
    51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    56: "Light freezing drizzle", 57: "Dense freezing drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Heavy freezing rain",
    71: "Slight snow fall", 73: "Moderate snow fall", 75: "Heavy snow fall",
    77: "Snow grains",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    85: "Slight snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with slight hail", 99: "Thunderstorm with heavy hail",
}


def describe_weather_code(code):
    if code is None:
        return None
    try:
        return _WMO_WEATHER_CODES.get(int(code))
    except (TypeError, ValueError):
        return None


def geocode_location(location):
    try:
        geo = http_requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": location, "count": 1},
            timeout=6,
        ).json()
        results = geo.get("results") or []
        if not results:
            return None
        place = results[0]
        lat, lon = place["latitude"], place["longitude"]
        resolved_name = ", ".join(
            p for p in (place.get("name"), place.get("admin1"), place.get("country")) if p
        )

        fc = http_requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,apparent_temperature,weather_code",
                "timezone": "auto",
            },
            timeout=6,
        ).json()
        tz_name = fc.get("timezone") or place.get("timezone")

        return {
            "name": resolved_name,
            "latitude": lat,
            "longitude": lon,
            "timezone": tz_name,
            "current": fc.get("current") or {},
        }
    except Exception as e:
        print("geocode_location failed:", e)
        return None


def get_weather_snapshot(location):
    place = geocode_location(location)
    if not place:
        return None

    current = place["current"]
    if "temperature_2m" not in current:
        return None

    local_time_str = None
    part_of_day = None
    tz_name = place.get("timezone")
    if tz_name:
        try:
            tz = pytz.timezone(tz_name)
            now_local = datetime.now(tz)
            local_time_str = now_local.strftime("%I:%M %p")
            part_of_day = _part_of_day_label(now_local.hour)
        except Exception as e:
            print("weather local-time resolution failed:", e)

    return {
        "location": place["name"],
        "temp_c": current["temperature_2m"],
        "feels_like_c": current.get("apparent_temperature"),
        "condition": describe_weather_code(current.get("weather_code")),
        "local_time": local_time_str,
        "part_of_day": part_of_day,
        "source_url": f"https://open-meteo.com/en/docs?latitude={place['latitude']}&longitude={place['longitude']}",
    }


# NOTE: in-memory, so on serverless hosts (Vercel) it is only remembered while
# the same instance stays warm. That's fine for a best-effort follow-up feature.
_SESSION_LAST_WEATHER_LOCATION = {}

_WEATHER_FOLLOWUP_WORDS = {
    "night", "tonight", "tomorrow", "now", "today", "here", "outside",
    "there", "morning", "evening", "rain", "raining", "hot", "cold",
    "cloudy", "sunny", "humid", "windy",
}


def is_weather_followup_message(session_id, message):
    if session_id not in _SESSION_LAST_WEATHER_LOCATION:
        return False
    if detect_weather_query(message):
        return False
    if len(message.split()) > 8:
        return False
    words = set(re.findall(r"[a-z']+", message.lower()))
    return bool(words & _WEATHER_FOLLOWUP_WORDS)


def build_weather_context(snapshot):
    if not snapshot:
        return "", []
    feels = snapshot["feels_like_c"]
    condition = snapshot.get("condition")
    local_time = snapshot.get("local_time")
    part_of_day = snapshot.get("part_of_day")

    lines = [
        "\n\n--- Live weather data (authoritative) ---",
        f"Location: {snapshot['location']}",
        f"Current temperature: {snapshot['temp_c']}°C",
    ]
    if feels is not None:
        lines.append(f"Feels like: {feels}°C")
    if condition:
        lines.append(f"Condition: {condition}")
    if local_time and part_of_day:
        lines.append(f"Local time there right now: {local_time} ({part_of_day})")

    example = "\"It's Overcast, 28°C in Lahore right now (Evening, 8:14 PM), feels like 31°C.\""
    instruction_parts = [
        "Instructions: This is what \"weather\" means for this reply — always "
        "state the CONDITION together with the temperature."
    ]
    if local_time and part_of_day:
        instruction_parts.append(
            "Also state the local time-of-day using the exact "
            "Morning/Afternoon/Evening/Night label given above."
        )
    instruction_parts.append(f"For example: {example}")
    lines.append(" ".join(instruction_parts))

    lines.append("Do not mention where this data came from.")
    lines.append("--- end of weather data ---\n")
    return "\n".join(lines), [snapshot["source_url"]]


# ==========================
# Time
# ==========================
# Anchored on purpose: the old pattern fired on any message containing "time"
# ("sometimes", "time complexity", "timeline"...) and asked for a city.

_TIME_QUERY_RE = re.compile(
    r"^\s*(?:(?:please|can you|could you|tell me)\s+)*"
    r"(?:what(?:'s|\s+is)?\s+(?:the\s+)?(?:current\s+|local\s+)?time(?:\s+is\s+it)?"
    r"|(?:the\s+)?current\s+time"
    r"|time\s+now)"
    r"(?:\s+right\s+now|\s+now)?"
    r"(?:\s+(?:in|at|for)\s+(?P<loc>[a-zA-Z\s,.'-]+?))?"
    r"\s*[?.!]*\s*$",
    re.IGNORECASE,
)


def detect_time_query(message):
    if not message:
        return False
    return bool(_TIME_QUERY_RE.match(message))


def extract_time_location(message):
    if not message:
        return None
    m = _TIME_QUERY_RE.match(message)
    if m and m.group("loc"):
        loc = m.group("loc").strip(" ,.")
        loc = _TRAILING_TIME_WORDS_RE.sub("", loc).strip(" ,.")
        if loc:
            return loc
    return None


def _normalize_location_text(text):
    text = (text or "").lower().strip()
    text = re.sub(r"[.,!?'\"]", "", text)
    text = re.sub(r"\s+", "", text)
    return text


_CITY_ALIASES = {
    "nyc": "New York", "newyork": "New York", "newyorkcity": "New York",
    "la": "Los Angeles", "losangeles": "Los Angeles",
    "sf": "San Francisco", "sanfran": "San Francisco", "sanfrancisco": "San Francisco",
    "dc": "Washington DC", "washingtondc": "Washington DC",
    "vegas": "Las Vegas", "lasvegas": "Las Vegas",
    "philly": "Philadelphia", "chi": "Chicago", "chitown": "Chicago",
    "ldn": "London", "hk": "Hong Kong", "hongkong": "Hong Kong",
    "kl": "Kuala Lumpur", "kualalumpur": "Kuala Lumpur",
    "blr": "Bangalore", "bangalore": "Bengaluru",
    "bombay": "Mumbai", "calcutta": "Kolkata", "madras": "Chennai",
}

_CITY_TIMEZONE_FALLBACK = {
    "newyork": "America/New_York", "london": "Europe/London", "tokyo": "Asia/Tokyo",
    "paris": "Europe/Paris", "dubai": "Asia/Dubai", "sydney": "Australia/Sydney",
    "losangeles": "America/Los_Angeles", "chicago": "America/Chicago",
    "moscow": "Europe/Moscow", "singapore": "Asia/Singapore", "hongkong": "Asia/Hong_Kong",
    "karachi": "Asia/Karachi", "mumbai": "Asia/Kolkata", "delhi": "Asia/Kolkata",
    "berlin": "Europe/Berlin", "rome": "Europe/Rome", "madrid": "Europe/Madrid",
    "toronto": "America/Toronto", "vancouver": "America/Vancouver",
    "islamabad": "Asia/Karachi", "lahore": "Asia/Karachi",
    "beijing": "Asia/Shanghai", "shanghai": "Asia/Shanghai", "seoul": "Asia/Seoul",
    "bangkok": "Asia/Bangkok", "jakarta": "Asia/Jakarta", "manila": "Asia/Manila",
    "tehran": "Asia/Tehran", "istanbul": "Europe/Istanbul", "cairo": "Africa/Cairo",
    "johannesburg": "Africa/Johannesburg", "saopaulo": "America/Sao_Paulo",
    "mexicocity": "America/Mexico_City", "buenosaires": "America/Argentina/Buenos_Aires",
    "lima": "America/Lima", "santiago": "America/Santiago", "bogota": "America/Bogota",
    "washingtondc": "America/New_York", "sanfrancisco": "America/Los_Angeles",
    "lasvegas": "America/Los_Angeles", "philadelphia": "America/New_York",
}


def _resolve_via_fallback_map(normalized_loc):
    if not normalized_loc:
        return None
    # Exact match first, so short inputs don't match random cities by substring.
    if normalized_loc in _CITY_TIMEZONE_FALLBACK:
        return _CITY_TIMEZONE_FALLBACK[normalized_loc]
    if len(normalized_loc) < 4:
        return None
    for city, tz in _CITY_TIMEZONE_FALLBACK.items():
        if city in normalized_loc or normalized_loc in city:
            return tz
    for tz in pytz.all_timezones:
        if normalized_loc in tz.lower().replace("_", "").replace("/", ""):
            return tz
    return None


def get_current_time_in_location(location):
    if not location:
        return None

    normalized = _normalize_location_text(location)
    lookup_name = _CITY_ALIASES.get(normalized, location)

    place = geocode_location(lookup_name)
    tz_name = place.get("timezone") if place else None
    display_name = place.get("name") if place else location.title()

    if not tz_name:
        tz_name = _resolve_via_fallback_map(normalized)

    if not tz_name:
        return None

    try:
        tz = pytz.timezone(tz_name)
    except Exception as e:
        print(f"Unknown timezone '{tz_name}' for '{location}':", e)
        return None

    current_time = datetime.now(tz)
    return {
        "location": display_name,
        "time": current_time.strftime('%I:%M %p'),
        "date": current_time.strftime('%Y-%m-%d'),
        "timezone": tz_name,
    }


def build_time_context(time_data):
    if not time_data:
        return ""
    lines = [
        "\n\n--- Live time data (authoritative) ---",
        f"Location: {time_data['location']}",
        f"Current time: {time_data['time']}",
        f"Date: {time_data['date']}",
        "Instructions: State the time directly and plainly, e.g. "
        "\"It's 9:26 PM in New York right now.\"",
        "--- end of time data ---\n"
    ]
    return "\n".join(lines)


# ==========================
# Web Search
# ==========================

_SEARCH_KEYWORDS = (
    "weather", "temperature", "forecast", "climate today",
    "news", "headline", "headlines", "breaking",
    "today", "current", "currently", "right now", "happening now", "latest",
    "score", "match result", "who won",
    "price of", "stock price", "exchange rate", "worth today",
    "what year is it", "what's the date", "what is the date", "what day is it",
    "election", "president of", "prime minister of", "ceo of",
    "live score", "live scores", "live match",
    "check web", "check the web", "check online", "search web", "search the web",
    "search online", "search it up", "look it up", "look this up", "google it",
    "google this", "browse the internet", "browse the web",
)

# Word-boundary matching: the old substring check matched "live" inside
# "deliver"/"alive", "score" inside "scoreboard", etc.
_SEARCH_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(k) for k in _SEARCH_KEYWORDS) + r")\b",
    re.IGNORECASE,
)


def detect_needs_search(message):
    if not message:
        return False
    return bool(_SEARCH_RE.search(message))


def _run_ddgs_query(query, max_results, timelimit):
    from ddgs import DDGS
    raw_results = DDGS().text(query, max_results=max_results, timelimit=timelimit)
    results = []
    for r in raw_results:
        results.append({
            "title": r.get("title", ""),
            "url": r.get("href") or r.get("url", ""),
            "snippet": r.get("body", ""),
        })
    return results


def perform_web_search(query, max_results=5, timelimit="d"):
    query = (query or "")[:200]
    for tl in (timelimit, "w", None):
        try:
            results = _run_ddgs_query(query, max_results, tl)
            if results:
                return results
        except Exception as e:
            print(f"perform_web_search failed (timelimit={tl}):", e)
            continue
    return []


def build_search_context(results):
    if not results:
        return "", []

    lines = [
        "\n\n--- Live web search results ---",
        "Instructions: Read these results and answer the user's question directly "
        "and concisely with the actual fact/number/answer. Do NOT mention the search, "
        "do NOT list or link the source URLs.",
    ]
    urls = []
    for i, r in enumerate(results, start=1):
        lines.append(f"{i}. {r['title']}\n{r['snippet']}\n({r['url']})")
        if r["url"]:
            urls.append(r["url"])
    lines.append("--- end of search results ---\n")
    return "\n".join(lines), urls


# ==========================
# Intent Detection — Image Generation
# ==========================
# The old "fallback" pattern treated ANY "create/make/generate <something>" as an
# image request ("generate a random number", "create a REST API", "make me a
# sandwich" all produced images). Generation now needs an explicit image noun,
# "draw ...", or the generateImage flag sent by the frontend.

_IMAGE_NOUN = r"(?:image|picture|photo|illustration|artwork|drawing|painting|wallpaper|logo|sketch|graphic|icon|poster|avatar|thumbnail|portrait|scene)"
_IMAGE_VERB = r"(?:generate|create|make|draw|design|paint|render|produce)"

_IMAGE_GEN_RE_EXPLICIT = re.compile(
    rf"^(?:please\s+|can you\s+|could you\s+)*{_IMAGE_VERB}\s+(?:me\s+|us\s+)?(?:an?\s+)?"
    rf"{_IMAGE_NOUN}s?\b\s*(?:of|for|showing|depicting|about)?\s*(.*)",
    re.IGNORECASE | re.DOTALL,
)

_IMAGE_GEN_RE_DRAW = re.compile(
    r"^(?:please\s+|can you\s+|could you\s+)*draw\s+(?:me\s+|us\s+)?(.*)",
    re.IGNORECASE | re.DOTALL,
)
_DRAW_IDIOM_STARTS = ("a conclusion", "the line", "attention", "a blank", "a comparison", "a parallel", "a distinction")


def detect_image_prompt(message):
    if not message:
        return None
    text = message.strip()

    m = _IMAGE_GEN_RE_EXPLICIT.match(text)
    if m and m.group(1).strip():
        return m.group(1).strip()

    m = _IMAGE_GEN_RE_DRAW.match(text)
    if m:
        subject = m.group(1).strip()
        if subject and not subject.lower().startswith(_DRAW_IDIOM_STARTS):
            return subject

    return None


# ==========================
# Intent Detection — Image EDIT (strict)
# ==========================
# Only True when the user clearly asks to MODIFY the attached image.
# The old rule treated any message of <= 8 words containing a verb like
# "make"/"give"/"add" as an edit ("give me a summary" would edit the image).

def _phrase_regex(phrases):
    return re.compile(r"\b(?:" + "|".join(re.escape(p) for p in phrases) + r")\b", re.IGNORECASE)


_VISION_ONLY_RE = _phrase_regex((
    "what's in", "whats in", "what is in",
    "what do you see", "what can you see", "what is shown",
    "what's shown", "whats shown",
    "describe", "explain", "tell me about", "read", "identify",
    "who is", "who's", "whos", "where is", "when was",
    "how many", "is there", "are there",
    "analyze", "analyse", "interpret",
    "look at", "check", "see if",
))

_STRONG_EDIT_RE = re.compile(
    r"\b(?:colori[sz]e|recolou?r|restyle|redraw|redesign|cartoonify|stylize|stylise|inpaint|retouch)\b",
    re.IGNORECASE,
)

_EDIT_VERB_RE = _phrase_regex((
    "edit", "change", "modify", "alter", "transform", "convert",
    "make", "turn", "add", "remove", "delete", "erase", "replace",
    "swap", "put", "insert", "overlay", "apply", "paint",
))

_IMAGE_PART_RE = re.compile(
    r"\b(?:image|picture|photo|pic|background|sky|colou?rs?|hair|face|clothes|shirt|dress|hat|"
    r"glasses|filter|style|brightness|contrast|sunset|snow|rain|cartoon|anime|painting|sketch|watermark)\b",
    re.IGNORECASE,
)


def detect_image_edit_request(message):
    """True ONLY when the user asks to modify the attached image."""
    if not message:
        return False

    text = message.lower().strip()

    if _VISION_ONLY_RE.search(text):
        return False

    if _STRONG_EDIT_RE.search(text):
        return True

    if _EDIT_VERB_RE.search(text) and _IMAGE_PART_RE.search(text):
        return True

    return False


# ==========================
# Intent Detection — Video
# ==========================
# The old "animate ..." pattern turned "animate this div with CSS" into a video
# request, so only explicit "generate a video of ..." is auto-detected now.

_VIDEO_NOUN = r"(?:video|clip|animation|gif|short film|reel)"

_VIDEO_GEN_RE_EXPLICIT = re.compile(
    rf"^(?:please\s+|can you\s+|could you\s+)*{_IMAGE_VERB}\s+(?:me\s+|us\s+)?(?:an?\s+)?"
    rf"{_VIDEO_NOUN}s?\b\s*(?:of|for|showing|depicting|about)?\s*(.*)",
    re.IGNORECASE | re.DOTALL,
)


def detect_video_prompt(message):
    if not message:
        return None
    m = _VIDEO_GEN_RE_EXPLICIT.match(message.strip())
    if m and m.group(1).strip():
        return m.group(1).strip()
    return None


# ==========================
# Intent Detection — TTS
# ==========================
# "say hello" / "read my essay and fix it" used to be sent to text-to-speech.
# Verb forms now need a colon or a quote ("say: hello", 'read aloud "..."').

_TTS_RE_EXPLICIT = re.compile(
    r"^(?:please\s+|can you\s+|could you\s+)*"
    r"(?:convert(?:\s+this|\s+that)?\s+to\s+speech|text[\s-]to[\s-]speech)"
    r"\s*[:\-]?\s*(.+)$",
    re.IGNORECASE | re.DOTALL,
)

_TTS_RE_VERB = re.compile(
    r"^(?:please\s+|can you\s+|could you\s+)*"
    r"(?:say|speak|read(?:\s+out)?(?:\s+aloud|\s+loud)?|narrate)"
    r"(?:\s+(?:this|that))?(?:\s+(?:aloud|out\s+loud))?"
    r"(?:\s*[:\-]\s*|\s+(?=[\"“']))(.+)$",
    re.IGNORECASE | re.DOTALL,
)


def detect_tts_prompt(message):
    if not message:
        return None
    text = message.strip()
    for pattern in (_TTS_RE_EXPLICIT, _TTS_RE_VERB):
        m = pattern.match(text)
        if m:
            spoken = m.group(1).strip().strip("\"“”'").strip()
            if spoken:
                return spoken
    return None


# ==========================
# Image Generation
# ==========================

def generate_image_cloudflare(prompt):
    clean_prompt = (prompt or "").strip() or "a beautiful landscape"
    for model in CF_TEXT2IMG_MODELS:
        image_bytes = _cf_run(model, {"prompt": clean_prompt}, timeout=60)
        if image_bytes:
            ext = "jpg" if "flux" in model else "png"
            ctype = "image/jpeg" if ext == "jpg" else "image/png"
            url = _save_image_bytes(image_bytes, ext=ext, content_type=ctype)
            print(f"✅ Image generated via {model}")
            return url
        print(f"↷ {model} returned nothing, trying next image model")
    return None


def generate_image_edit_cloudflare(prompt, image_bytes, strength=0.75):
    if not (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN):
        print("generate_image_edit_cloudflare: Cloudflare credentials not set")
        return None

    clean_prompt = (prompt or "").strip() or "edit this image"
    model = "@cf/runwayml/stable-diffusion-v1-5-img2img"

    out_bytes = _cf_run(
        model,
        {
            "prompt": clean_prompt,
            "image": list(image_bytes),
            "strength": float(strength),
            "num_steps": 20,
            "guidance": 7.5,
        },
        timeout=90,
    )
    if not out_bytes:
        return None
    return _save_image_bytes(out_bytes, ext="png", content_type="image/png")


def generate_image_inpaint_cloudflare(prompt, image_bytes, mask_bytes):
    if not (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN):
        print("generate_image_inpaint_cloudflare: Cloudflare credentials not set")
        return None

    clean_prompt = (prompt or "").strip() or "fill this area"
    model = "@cf/runwayml/stable-diffusion-v1-5-inpainting"

    out_bytes = _cf_run(
        model,
        {
            "prompt": clean_prompt,
            "image": list(image_bytes),
            "mask": list(mask_bytes),
        },
        timeout=90,
    )
    if not out_bytes:
        return None
    return _save_image_bytes(out_bytes, ext="png", content_type="image/png")


NANO_BANANA_MODEL = "gemini-2.5-flash-image"
NANO_BANANA_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/{NANO_BANANA_MODEL}:generateContent"
)


def generate_image_nano_banana(prompt):
    if not GEMINI_API_KEY:
        print("generate_image_nano_banana: GEMINI_API_KEY not set, skipping")
        return None

    clean_prompt = (prompt or "").strip() or "a beautiful landscape"
    try:
        resp = http_requests.post(
            NANO_BANANA_URL,
            params={"key": GEMINI_API_KEY},
            json={
                "contents": [{"parts": [{"text": clean_prompt}]}],
                "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
            },
            timeout=45,
        )
        if resp.status_code != 200:
            print(f"generate_image_nano_banana: HTTP {resp.status_code} — {resp.text[:300]}")
            return None
        data = resp.json()

        candidates = data.get("candidates") or []
        if not candidates:
            return None
        parts = (candidates[0].get("content") or {}).get("parts") or []
        for part in parts:
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                image_bytes = base64.b64decode(inline["data"])
                return _save_image_bytes(image_bytes, ext="png", content_type="image/png")
        return None
    except Exception as e:
        print("generate_image_nano_banana failed:", e)
        return None


def generate_image(prompt):
    return generate_image_cloudflare(prompt) or generate_image_nano_banana(prompt)


# ==========================
# STT / TTS
# ==========================

def transcribe_audio_whisper(audio_bytes, filename="audio.wav"):
    if client is None:
        return None
    try:
        transcription = client.audio.transcriptions.create(
            file=(filename, audio_bytes),
            model="whisper-large-v3-turbo",
            response_format="json",
        )
        return transcription.text
    except Exception as e:
        print("transcribe_audio_whisper failed:", e)
        return None


ORPHEUS_MODEL = "canopylabs/orpheus-v1-english"
ORPHEUS_DEFAULT_VOICE = "austin"

CF_TTS_MODELS = [
    "@cf/myshell-ai/melotts",
    "@cf/deepgram/aura-1",
]


def _normalize_voice(voice):
    return voice if voice in ORPHEUS_VOICES else ORPHEUS_DEFAULT_VOICE


def generate_speech_orpheus(text, voice=ORPHEUS_DEFAULT_VOICE):
    clean_text = (text or "").strip()
    if not clean_text:
        return None
    if client is None:
        return None
    try:
        response = client.audio.speech.create(
            model=ORPHEUS_MODEL,
            voice=_normalize_voice(voice),
            input=clean_text,
            response_format="wav",
        )
        filename = f"{uuid.uuid4().hex[:12]}.wav"
        filepath = os.path.join(GENERATED_AUDIO_DIR, filename)
        response.write_to_file(filepath)

        with open(filepath, "rb") as f:
            audio_bytes = f.read()
        storage_url = upload_to_supabase_storage(audio_bytes, f"audio/{filename}", "audio/wav")
        if storage_url:
            return storage_url
        return f"{BACKEND_BASE_URL}/generated_audio/{filename}"
    except Exception as e:
        print("generate_speech_orpheus failed:", e)
        return None


def _cf_tts_payload(model, text):
    # Each Cloudflare TTS model has its own request shape. The old code sent the
    # Orpheus voice name (e.g. "austin") as a language code to every model.
    if "melotts" in model:
        return {"prompt": text, "lang": "en"}
    return {"text": text, "speaker": "angus"}


def generate_speech_cloudflare(text, model="@cf/myshell-ai/melotts"):
    clean_text = (text or "").strip()
    if not clean_text:
        return None
    if not (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN):
        return None

    audio_bytes = _cf_run(model, _cf_tts_payload(model, clean_text), timeout=45)
    if not audio_bytes:
        return None

    filename = f"{uuid.uuid4().hex[:12]}.mp3"
    storage_url = upload_to_supabase_storage(audio_bytes, f"audio/{filename}", "audio/mpeg")
    if storage_url:
        return storage_url
    filepath = os.path.join(GENERATED_AUDIO_DIR, filename)
    with open(filepath, "wb") as f:
        f.write(audio_bytes)
    return f"{BACKEND_BASE_URL}/generated_audio/{filename}"


def generate_speech(text, voice=ORPHEUS_DEFAULT_VOICE):
    url = generate_speech_orpheus(text, voice)
    if url:
        return url
    for model in CF_TTS_MODELS:
        url = generate_speech_cloudflare(text, model=model)
        if url:
            print(f"✅ TTS generated via {model}")
            return url
    print("⚠️ All TTS providers failed")
    return None


# ==========================
# Video
# ==========================

COGVIDEOX_SPACE = "zai-org/CogVideoX-5B-Space"


def generate_video_cogvideox(prompt, image_input=None):
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        return None
    try:
        from gradio_client import Client
        gclient = Client(COGVIDEOX_SPACE)

        result = gclient.predict(
            prompt=clean_prompt,
            image_input=image_input,
            api_name="/generate",
        )
        video_path = result[0] if isinstance(result, (list, tuple)) else result
        if not video_path or not os.path.exists(video_path):
            print("generate_video_cogvideox: no valid file path")
            return None

        filename = f"{uuid.uuid4().hex[:12]}.mp4"
        with open(video_path, "rb") as src:
            video_bytes = src.read()

        storage_url = upload_to_supabase_storage(video_bytes, f"videos/{filename}", "video/mp4")
        if storage_url:
            return storage_url

        dest_path = os.path.join(GENERATED_VIDEOS_DIR, filename)
        with open(dest_path, "wb") as dst:
            dst.write(video_bytes)
        return f"{BACKEND_BASE_URL}/generated_videos/{filename}"
    except Exception as e:
        print("generate_video_cogvideox failed:", e)
        return None


# ==========================
# File Package Extraction
# ==========================

FILE_BLOCK_RE = re.compile(r"\[FILE:\s*(.+?)\s*\]\s*\n?(.*?)\[/FILE\]", re.DOTALL)
_CODE_FENCE_RE = re.compile(r"^\s*```[^\n]*\n(.*?)\n?```\s*$", re.DOTALL)


def _safe_zip_path(raw_path):
    """Normalises a model-provided path. Drops '', '.', '..' segments and any
    leading slash/drive so nothing can escape the archive root. (The old
    re.sub('..'/) approach could be bypassed with '....//'.)"""
    p = (raw_path or "").strip().replace("\\", "/")
    parts = [seg for seg in p.split("/") if seg not in ("", ".", "..") and ":" not in seg]
    return "/".join(parts)


def _strip_code_fence(content):
    m = _CODE_FENCE_RE.match(content)
    return m.group(1) if m else content


def extract_and_package_files(reply_text):
    matches = FILE_BLOCK_RE.findall(reply_text)
    if not matches:
        return reply_text, None, None

    zip_id = uuid.uuid4().hex[:12]
    zip_filename = f"{zip_id}.zip"
    zip_path = os.path.join(GENERATED_FILES_DIR, zip_filename)

    written_paths = []
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for raw_path, content in matches:
                safe_path = _safe_zip_path(raw_path)
                if not safe_path:
                    continue
                zf.writestr(safe_path, _strip_code_fence(content))
                written_paths.append(safe_path)
    except Exception as e:
        print("Failed to package generated files:", e)
        return reply_text, None, None

    if not written_paths:
        return reply_text, None, None

    cleaned_reply = FILE_BLOCK_RE.sub("", reply_text)
    cleaned_reply = re.sub(r"\n{3,}", "\n\n", cleaned_reply).strip()
    if not cleaned_reply:
        file_count = len(written_paths)
        cleaned_reply = f"📁 Ready — {file_count} file{'s' if file_count != 1 else ''} below."

    file_label = "project.zip" if len(written_paths) > 1 else (written_paths[0].split("/")[-1] or "file.txt")

    with open(zip_path, "rb") as f:
        zip_bytes = f.read()
    storage_url = upload_to_supabase_storage(zip_bytes, f"files/{zip_filename}", "application/zip")
    file_url = storage_url or f"{BACKEND_BASE_URL}/download/{zip_filename}"

    return cleaned_reply, file_url, file_label


# ==========================
# Routes
# ==========================

@app.get("/")
def home():
    return "🤖 ChatEx AI Backend Running"


@app.get("/health")
def health():
    return jsonify({"status": "ok", "message": "ChatEx AI Backend Online"})


@app.get("/download/<path:filename>")
def download_generated_file(filename):
    return send_from_directory(GENERATED_FILES_DIR, filename, as_attachment=True)


@app.get("/generated_images/<path:filename>")
def serve_generated_image(filename):
    return send_from_directory(GENERATED_IMAGES_DIR, filename)


@app.get("/generated_audio/<path:filename>")
def serve_generated_audio(filename):
    return send_from_directory(GENERATED_AUDIO_DIR, filename)


@app.get("/generated_videos/<path:filename>")
def serve_generated_video(filename):
    return send_from_directory(GENERATED_VIDEOS_DIR, filename)

# --------------------------
# Auth
# --------------------------

@app.post("/auth/register")
def register():
    data = _json_body()
    name = str(data.get("name") or "").strip()[:100]
    email = str(data.get("email") or "").strip().lower()
    password = str(data.get("password") or "")

    if not name or not email or not password:
        return jsonify({"error": "Please fill all fields."}), 400
    if not _EMAIL_RE.match(email):
        return jsonify({"error": "Please enter a valid email address."}), 400
    if len(password) < MIN_PASSWORD_LEN:
        return jsonify({"error": f"Password must be at least {MIN_PASSWORD_LEN} characters."}), 400

    result, error = create_user(name, email, password)
    if error:
        return jsonify({"error": error}), 400

    return jsonify(result)


@app.post("/auth/login")
def login():
    data = _json_body()
    email = str(data.get("email") or "").strip().lower()
    password = str(data.get("password") or "")

    result = login_user(email, password)
    if not result:
        return jsonify({"error": "Invalid email or password."}), 401

    return jsonify(result)


@app.post("/auth/google")
def google():
    data = _json_body()
    token = data.get("id_token")

    if not token:
        return jsonify({"error": "Missing Google token."}), 400

    # Without a client id, verify_oauth2_token would skip the audience check.
    if not GOOGLE_CLIENT_ID:
        return jsonify({"error": "Google login is not configured on the server."}), 503

    try:
        idinfo = id_token.verify_oauth2_token(token, requests.Request(), GOOGLE_CLIENT_ID)
    except Exception as e:
        return jsonify({"error": "Invalid Google token.", "details": str(e)}), 401

    if not idinfo.get("email") or not idinfo.get("email_verified", False):
        return jsonify({"error": "Your Google email is not verified."}), 401

    try:
        result = google_login(idinfo)
    except Exception as e:
        print("google_login failed:", e)
        return jsonify({"error": "Google login failed. Please try again."}), 500

    return jsonify(result)

# --------------------------
# Sessions
# --------------------------

@app.get("/sessions")
@require_auth
def list_sessions():
    sessions = get_sessions(request.user["id"])
    return jsonify({"sessions": sessions})


@app.get("/sessions/<session_id>/messages")
@require_auth
def session_messages(session_id):
    if not get_session_row(request.user["id"], session_id):
        return jsonify({"error": "Conversation not found"}), 404

    messages = get_chat_history_for_display(request.user["id"], session_id)
    return jsonify({"messages": messages})


@app.delete("/sessions/<session_id>")
@require_auth
def delete_session_route(session_id):
    if not get_session_row(request.user["id"], session_id):
        return jsonify({"error": "Conversation not found"}), 404

    delete_session(request.user["id"], session_id)
    return jsonify({"success": True})

# --------------------------
# Chat
# --------------------------

@app.post("/chat")
@require_auth
def chat():
    return _chat_impl(_json_body(), request.user)


def _detect_mime_from_bytes(raw, fallback="image/png"):
    if raw.startswith(b"\x89PNG"):
        return "image/png"
    if raw.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if raw.startswith(b"GIF"):
        return "image/gif"
    if raw.startswith(b"RIFF") and b"WEBP" in raw[:16]:
        return "image/webp"
    if raw.startswith(b"BM"):
        return "image/bmp"
    return fallback


def _chat_impl(data, user, allow_media=True, models_override=None, extra_system=None):

    message = str(data.get("message") or "").strip()
    image = data.get("image") if isinstance(data.get("image"), str) else None
    file = data.get("file") if isinstance(data.get("file"), dict) else None
    folder = data.get("folder") if isinstance(data.get("folder"), dict) else None
    session_id = data.get("session_id")

    user_id = user["id"]

    # Auto-promote image files: if the "file" attachment is actually an image,
    # promote it so the vision model sees the real pixels.
    if not image and file:
        fname = (file.get("name") or "").lower()
        fmime = (file.get("mime") or "").lower()
        looks_like_image = (
            fmime.startswith("image/") or
            fname.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif"))
        )
        if looks_like_image:
            try:
                raw = base64.b64decode(_strip_data_url_prefix(file.get("content", "")))
                detected_mime = _detect_mime_from_bytes(raw, fmime or "image/png")
                image = f"data:{detected_mime};base64,{base64.b64encode(raw).decode()}"
                file = None
                print(f"📷 Promoted '{fname}' ({detected_mime}, {len(raw)//1024} KB) to image")
            except Exception as e:
                print("Image promote failed:", e)

    # Normalize any image to a proper data URL.
    if image and not image.startswith("data:"):
        try:
            head = base64.b64decode(image[:64], validate=False)
            mime = _detect_mime_from_bytes(head)
            image = f"data:{mime};base64,{image}"
            print(f"📷 Normalized image to {mime}")
        except Exception as e:
            print("Image normalization failed:", e)
            image = f"data:image/png;base64,{image}"

    if not message and not image and not file and not folder:
        return jsonify({"error": "Please type a message, upload a file, or attach an image."}), 400

    MAX_IMAGE_B64_CHARS = 4 * 1024 * 1024
    if image and len(image) > MAX_IMAGE_B64_CHARS:
        return jsonify({
            "error": "That image is too large. Please use a smaller image (roughly under 3MB)."
        }), 413

    image_prompt = detect_image_prompt(message) if not image and not file and not folder else None
    generate_image_flag = bool(data.get("generateImage")) or image_prompt is not None

    video_prompt = (
        detect_video_prompt(message)
        if not image and not file and not folder and not generate_image_flag
        else None
    )
    generate_video = bool(data.get("generateVideo")) or video_prompt is not None

    tts_prompt = (
        detect_tts_prompt(message)
        if not image and not file and not folder and not generate_image_flag and not generate_video
        else None
    )
    generate_speech_flag = bool(data.get("generateSpeech")) or tts_prompt is not None

    if not allow_media:
        image_prompt = video_prompt = tts_prompt = None
        generate_image_flag = generate_video = generate_speech_flag = False

    # Session handling. History is read BEFORE the new user message is saved,
    # otherwise the current message was sent to the model twice (once from
    # history, once appended below).
    history = []
    if not session_id:
        if message:
            title = message[:60] + ("..." if len(message) > 60 else "")
        elif file:
            title = f"File: {file.get('name', 'upload')}"
        elif folder:
            title = f"Folder: {folder.get('name', 'upload')}"
        else:
            title = "New conversation"
        session_id = create_session(user_id, title)
    else:
        session_id = str(session_id)
        if not get_session_row(user_id, session_id):
            return jsonify({"error": "Invalid session"}), 404
        history = get_chat_history(user_id, session_id, limit=6)

    save_message(user_id, session_id, "user", message)

    if generate_image_flag:
        image_url = generate_image(image_prompt or message)
        if image_url:
            assistant_note = f"🎨 Generated an image for: \"{image_prompt or message}\""
            save_message(user_id, session_id, "assistant", assistant_note)
            return jsonify({
                "reply": assistant_note,
                "image_url": image_url,
                "session_id": session_id,
            })
        else:
            fail_note = (
                "⚠️ Sorry, I couldn't generate that image right now "
                "(image generation may be unavailable or its free-tier "
                "limit may have been reached). Please try again shortly."
            )
            save_message(user_id, session_id, "assistant", fail_note)
            return jsonify({"reply": fail_note, "session_id": session_id}), 503

    # Image EDIT path — only fires when the user explicitly asks to modify
    # the image. Questions like "what's in it" fall through to vision.
    edit_failed = False
    if image and allow_media and detect_image_edit_request(message):
        try:
            raw_bytes = base64.b64decode(_strip_data_url_prefix(image))
        except Exception as e:
            raw_bytes = None
            print("Image edit: failed to decode:", e)

        if raw_bytes:
            edited_url = generate_image_edit_cloudflare(message, raw_bytes)
            if edited_url:
                assistant_note = f"🎨 Edited the image: \"{message}\""
                save_message(user_id, session_id, "assistant", assistant_note)
                return jsonify({
                    "reply": assistant_note,
                    "image_url": edited_url,
                    "session_id": session_id,
                })
            else:
                # Edit failed — fall through to vision analysis, but tell the
                # model so it doesn't pretend the edit happened.
                edit_failed = True
                print("↷ Image edit unavailable — falling through to vision analysis")

    if generate_video:
        video_url = generate_video_cogvideox(video_prompt or message)
        if video_url:
            assistant_note = f"🎬 Generated a video for: \"{video_prompt or message}\""
            save_message(user_id, session_id, "assistant", assistant_note)
            return jsonify({
                "reply": assistant_note,
                "video_url": video_url,
                "session_id": session_id,
            })
        else:
            fail_note = (
                "⚠️ Sorry, I couldn't generate that video right now "
                "(the free community queue may be busy). Please try again shortly."
            )
            save_message(user_id, session_id, "assistant", fail_note)
            return jsonify({"reply": fail_note, "session_id": session_id}), 503

    if generate_speech_flag:
        audio_url = generate_speech(tts_prompt or message, voice=data.get("voice") or ORPHEUS_DEFAULT_VOICE)
        if audio_url:
            assistant_note = "🔊 Here's the audio."
            save_message(user_id, session_id, "assistant", assistant_note)
            return jsonify({
                "reply": assistant_note,
                "audio_url": audio_url,
                "session_id": session_id,
            })
        else:
            fail_note = "⚠️ Sorry, I couldn't generate that audio right now. Please try again shortly."
            save_message(user_id, session_id, "assistant", fail_note)
            return jsonify({"reply": fail_note, "session_id": session_id}), 503

    extra_context = build_file_context(file) + build_folder_context(folder)

    if edit_failed:
        extra_context += (
            "\n\n[Note: the user asked to edit the attached image, but image editing is "
            "currently unavailable. Briefly tell them that, then help with what you can "
            "(e.g. describe the image or suggest how to make the edit elsewhere).]\n"
        )

    manual_search_urls = []
    injected_authoritative_data = False

    is_time_query = detect_time_query(message)
    if is_time_query and not image:
        location = extract_time_location(message)
        if location:
            time_data = get_current_time_in_location(location)
            if time_data:
                extra_context += build_time_context(time_data)
                injected_authoritative_data = True
            else:
                clarify = (
                    f"I couldn't find a timezone for \"{location}\". "
                    "Could you specify the country or a nearby major city?"
                )
                save_message(user_id, session_id, "assistant", clarify)
                return jsonify({"reply": clarify, "session_id": session_id})
        else:
            clarify = "Which city would you like the time for?"
            save_message(user_id, session_id, "assistant", clarify)
            return jsonify({"reply": clarify, "session_id": session_id})

    is_weather_related = detect_weather_query(message) or is_weather_followup_message(session_id, message)

    if not image and not is_time_query and (detect_needs_search(message) or is_weather_related):
        weather_context, weather_urls = "", []
        if is_weather_related:
            location = extract_weather_location(message) or _SESSION_LAST_WEATHER_LOCATION.get(session_id)
            if location:
                snapshot = get_weather_snapshot(location)
                if snapshot:
                    _SESSION_LAST_WEATHER_LOCATION[session_id] = snapshot["location"]
                weather_context, weather_urls = build_weather_context(snapshot)

        if weather_context:
            extra_context += weather_context
            manual_search_urls = weather_urls
            injected_authoritative_data = True
        elif is_weather_related:
            clarify = "Which city would you like the weather for?"
            save_message(user_id, session_id, "assistant", clarify)
            return jsonify({"reply": clarify, "session_id": session_id})
        else:
            search_results = perform_web_search(message, timelimit="d")
            search_context, manual_search_urls = build_search_context(search_results)
            extra_context += search_context

    summary = get_session_summary(session_id)

    now_utc = datetime.now(timezone.utc)
    system_text = SYSTEM_PROMPT + f"\nCurrent date and time (UTC): {now_utc.strftime('%A, %d %B %Y, %H:%M')}.\n"
    messages = [{"role": "system", "content": system_text}]

    if extra_system:
        messages.append({"role": "system", "content": extra_system})

    if summary:
        messages.append({"role": "system", "content": f"Conversation summary:\n{summary}"})

    if extra_context.strip():
        messages.append({"role": "system", "content": extra_context.strip()})

    messages.extend(history)

    if image:
        vision_prefix = (
            "A NEW image is attached to THIS message. It is NOT the same image as any "
            "earlier in this conversation. Base your answer on the attached image only — "
            "do NOT describe an image from history. If you cannot see the image, say so "
            "explicitly.\n\n"
        )
        messages.append({
            "role": "user",
            "content": [
                {"type": "text", "text": vision_prefix + (message or "Describe this image.")},
                {"type": "image_url", "image_url": {"url": image}}
            ]
        })
    else:
        messages.append({
            "role": "user",
            "content": message or "Please review the attached file."
        })

    if image:
        MODELS = IMAGE_MODELS
    elif injected_authoritative_data:
        MODELS = TEXT_MODELS
    else:
        MODELS = COMPOUND_MODELS + TEXT_MODELS

    if models_override and not image:
        MODELS = models_override

    def reasoning_params_for(provider, model_id):
        if provider != "groq":
            return {}
        if model_id in ("qwen/qwen3-32b", "qwen/qwen3.6-27b"):
            return {"reasoning_effort": "none"}
        if model_id in ("openai/gpt-oss-120b", "openai/gpt-oss-20b"):
            return {"reasoning_effort": "low"}
        return {}

    reply = None
    used_model = None

    def _extract_cf_text(cf_data):
        if not isinstance(cf_data, dict):
            return None
        result = cf_data.get("result")
        if isinstance(result, str):
            return result
        if isinstance(result, dict):
            text = result.get("response") or result.get("text")
            if isinstance(text, str) and text:
                return text
            # OpenAI-style shape returned by some newer Workers AI models.
            choices = result.get("choices")
            if isinstance(choices, list) and choices:
                content = (choices[0].get("message") or {}).get("content")
                if isinstance(content, str) and content:
                    return content
        return None

    def _try_model(provider, model):
        """Try a single model. Returns (reply_text, sources) or (None, [])."""

        if provider == "cloudflare":
            if not (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN):
                return None, []
            try:
                print(f"Trying model: cloudflare/{model}")
                cf_resp = http_requests.post(
                    CF_ACCOUNT_URL.format(account_id=CLOUDFLARE_ACCOUNT_ID, model=model),
                    headers={"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"},
                    json={"messages": messages, "temperature": 0.7},
                    timeout=PROVIDER_TIMEOUT + 15,
                )
                if cf_resp.status_code != 200:
                    print(f"↷ Cloudflare {model} HTTP {cf_resp.status_code}")
                    return None, []
                cf_text = _extract_cf_text(cf_resp.json())
                cf_text = strip_thinking(cf_text) if cf_text else None
                if not cf_text:
                    return None, []
                return cf_text, list(manual_search_urls)
            except Exception as e:
                print(f"Cloudflare {model} failed: {e}")
                return None, []

        provider_client = get_client_for_provider(provider)
        if provider_client is None:
            print(f"Skipping {provider}/{model} — no client configured")
            return None, []

        try:
            print(f"Trying model: {provider}/{model}")
            response = provider_client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=0.7,
                max_tokens=4096,
                timeout=PROVIDER_TIMEOUT,
                **reasoning_params_for(provider, model),
            )
            text = strip_thinking(response.choices[0].message.content)
            if not text:
                print(f"{provider}/{model} returned only reasoning — trying next")
                return None, []

            compound_sources = []
            if model in ("groq/compound", "groq/compound-mini"):
                compound_sources = extract_search_sources(response)

            all_sources = list(manual_search_urls)
            for url in compound_sources:
                if url not in all_sources:
                    all_sources.append(url)

            return text, all_sources

        except Exception as e:
            err_str = str(e).lower()
            if any(kw in err_str for kw in (
                "model_not_found", "does not exist", "not found",
                "decommissioned", "unsupported model", "no endpoints found",
                "model_deactivated", "invalid model",
            )):
                print(f"↷ Skipping unavailable model {provider}/{model}")
            else:
                print(f"⚠️ Model {provider}/{model} failed: {e}")
            return None, []

    # Stop walking the (very long) fallback chain once the time budget is
    # spent, so the request returns before the host's function timeout.
    started = time.monotonic()
    soft_deadline = started + MODEL_TIME_BUDGET
    hard_deadline = soft_deadline + 25

    for provider, model in MODELS:
        if time.monotonic() > soft_deadline:
            print("⏱️ Model time budget spent — moving to final fallback")
            break
        text, sources = _try_model(provider, model)
        if text:
            reply = text
            used_model = f"{provider}/{model}"
            manual_search_urls = sources
            print(f"Using model: {used_model}")
            break

    if reply is None and CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN:
        print("↷ Primary providers exhausted — falling back to Cloudflare text models")
        for cf_model in CF_TEXT_MODELS:
            if time.monotonic() > hard_deadline:
                break
            text, sources = _try_model("cloudflare", cf_model)
            if text:
                reply = text
                used_model = f"cloudflare/{cf_model}"
                manual_search_urls = sources
                print(f"Using model: {used_model}")
                break

    if reply is None:
        return jsonify({
            "reply": "⚠️ All AI providers are temporarily busy. Please try again in a few seconds.",
            "session_id": session_id
        }), 503

    if SHOW_SOURCES and manual_search_urls:
        reply += format_sources(manual_search_urls)

    reply, file_url, file_label = extract_and_package_files(reply)

    save_message(user_id, session_id, "assistant", reply)

    try:
        count = count_session_messages(session_id)

        if count % 10 == 0:
            current_summary = get_session_summary(session_id)
            recent = get_chat_history(user_id, session_id, limit=10)
            recent_text = "\n".join(f"{m['role']}: {m['content']}" for m in recent)

            summary_prompt = [
                {
                    "role": "system",
                    "content": (
                        "Update this conversation summary.\n"
                        "Keep important facts, names, preferences, decisions and context.\n"
                        "Keep it under 1000 words."
                    )
                },
                {
                    "role": "user",
                    "content": f"Current Summary:\n{current_summary}\n\nRecent Messages:\n{recent_text}"
                }
            ]

            new_summary = create_chat_summary(summary_prompt)
            if new_summary:
                update_session_summary(session_id, new_summary)
    except Exception as e:
        # Summarising is best-effort; never fail a reply that was already generated.
        print("session summary update failed:", e)

    return jsonify({
        "reply": reply,
        "session_id": session_id,
        "file_url": file_url,
        "file_label": file_label,
    })


# --------------------------
# Standalone endpoints
# --------------------------

@app.post("/transcribe")
@require_auth
def transcribe_route():
    data = _json_body()
    audio_b64 = data.get("audio")
    filename = data.get("filename", "audio.wav")

    if not audio_b64:
        return jsonify({"error": "No audio provided."}), 400

    try:
        audio_bytes = base64.b64decode(_strip_data_url_prefix(audio_b64))
    except Exception:
        return jsonify({"error": "Invalid audio data."}), 400

    text = transcribe_audio_whisper(audio_bytes, filename)
    if text is None:
        return jsonify({"error": "Transcription failed. Please try again."}), 503

    return jsonify({"text": text})


@app.post("/tts")
@require_auth
def tts_route():
    data = _json_body()
    text = str(data.get("text") or "").strip()
    voice = _normalize_voice(data.get("voice", ORPHEUS_DEFAULT_VOICE))

    if not text:
        return jsonify({"error": "No text provided."}), 400

    audio_url = generate_speech(text, voice)
    if not audio_url:
        return jsonify({"error": "Speech generation failed. Please try again."}), 503

    return jsonify({"audio_url": audio_url})


@app.post("/generate-image")
@require_auth
def generate_image_route():
    data = _json_body()
    prompt = str(data.get("prompt") or "").strip()

    if not prompt:
        return jsonify({"error": "No prompt provided."}), 400

    image_url = generate_image(prompt)
    if not image_url:
        return jsonify({
            "error": "Image generation is temporarily unavailable. "
                     "Please try again shortly."
        }), 503

    return jsonify({"image_url": image_url})


@app.post("/edit-image")
@require_auth
def edit_image_route():
    data = _json_body()
    prompt = str(data.get("prompt") or "").strip()
    image_b64 = data.get("image")
    strength = data.get("strength", 0.75)

    if not prompt:
        return jsonify({"error": "No prompt provided."}), 400
    if not image_b64:
        return jsonify({"error": "No image provided."}), 400

    try:
        strength = float(strength)
    except (TypeError, ValueError):
        strength = 0.75
    strength = max(0.0, min(1.0, strength))

    try:
        image_bytes = base64.b64decode(_strip_data_url_prefix(image_b64))
    except Exception:
        return jsonify({"error": "Invalid image data."}), 400

    edited_url = generate_image_edit_cloudflare(prompt, image_bytes, strength)
    if not edited_url:
        return jsonify({
            "error": "Image editing is temporarily unavailable. "
                     "Please try again shortly."
        }), 503

    return jsonify({"image_url": edited_url})


@app.post("/inpaint-image")
@require_auth
def inpaint_image_route():
    data = _json_body()
    prompt = str(data.get("prompt") or "").strip()
    image_b64 = data.get("image")
    mask_b64 = data.get("mask")

    if not prompt or not image_b64 or not mask_b64:
        return jsonify({"error": "prompt, image, and mask are all required"}), 400

    try:
        image_bytes = base64.b64decode(_strip_data_url_prefix(image_b64))
        mask_bytes = base64.b64decode(_strip_data_url_prefix(mask_b64))
    except Exception:
        return jsonify({"error": "Invalid image or mask data"}), 400

    url = generate_image_inpaint_cloudflare(prompt, image_bytes, mask_bytes)
    if not url:
        return jsonify({"error": "Inpainting is temporarily unavailable"}), 503
    return jsonify({"image_url": url})


@app.post("/generate-video")
@require_auth
def generate_video_route():
    data = _json_body()
    prompt = str(data.get("prompt") or "").strip()

    if not prompt:
        return jsonify({"error": "No prompt provided."}), 400

    video_url = generate_video_cogvideox(prompt)
    if not video_url:
        return jsonify({
            "error": "Video generation is temporarily unavailable "
                     "(the free community queue may be busy or down). "
                     "Please try again shortly."
        }), 503

    return jsonify({"video_url": video_url})


# ==========================
# Public API  (/v1/*)  — API keys for apps, bots and Roblox
# ==========================
#
# 1. Log in to the app normally (Bearer session token) and call POST /v1/keys
#    to create an API key. The key is shown ONCE.
# 2. Send it with every request:  Authorization: Bearer ilm_xxx   (or X-API-Key)
# 3. POST /v1/chat  {"message": "hi", "session_id": "..."}

API_KEY_PREFIX = "ilm_"
API_RATE_LIMIT_PER_MIN = int(os.getenv("API_RATE_LIMIT_PER_MIN", "20"))
API_DAILY_LIMIT = int(os.getenv("API_DAILY_LIMIT", "500"))
API_MAX_MESSAGE_CHARS = int(os.getenv("API_MAX_MESSAGE_CHARS", "2000"))
API_MAX_KEYS_PER_USER = 5

# Short list of fast models so Roblox / bots don't wait on the full fallback chain.
API_FAST_MODELS = [
    ("groq", "llama-3.3-70b-versatile"),
    ("google", "gemini-2.5-flash-lite"),
    ("groq", "llama-3.1-8b-instant"),
    ("google", "gemini-2.5-flash"),
    ("together", "meta-llama/Llama-3.3-70B-Instruct-Turbo"),
]


def _hash_api_key(raw_key):
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _extract_api_key():
    value = request.headers.get("Authorization", "").strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    if not value:
        value = request.headers.get("X-API-Key", "").strip()
    return value


def _check_rate_limit(key_id):
    """Counts this request. Returns None if allowed, else 'minute' or 'day'.
    Stored in Postgres because Vercel runs many separate instances, so an
    in-memory counter would not be shared between them."""
    now = datetime.now(timezone.utc)
    minute_bucket = "m:" + now.strftime("%Y-%m-%dT%H:%M")
    day_bucket = "d:" + now.strftime("%Y-%m-%d")
    today = now.strftime("%Y-%m-%d")

    with get_db() as conn:
        counts = {}
        for bucket in (minute_bucket, day_bucket):
            row = conn.execute(
                """
                INSERT INTO api_usage(key_id, bucket, count) VALUES (%s, %s, 1)
                ON CONFLICT (key_id, bucket) DO UPDATE SET count = api_usage.count + 1
                RETURNING count
                """,
                (key_id, bucket),
            ).fetchone()
            counts[bucket] = row["count"]

        # Tidy up on the first request of a new minute: drop per-minute rows
        # from earlier days and per-day rows from before today.
        if counts[minute_bucket] == 1:
            conn.execute(
                "DELETE FROM api_usage WHERE (bucket LIKE 'm:%%' AND bucket < %s) "
                "OR (bucket LIKE 'd:%%' AND bucket < %s)",
                ("m:" + today, "d:" + today),
            )
        conn.commit()

    if counts[minute_bucket] > API_RATE_LIMIT_PER_MIN:
        return "minute"
    if counts[day_bucket] > API_DAILY_LIMIT:
        return "day"
    return None


def require_api_key(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        raw = _extract_api_key()
        if not raw.startswith(API_KEY_PREFIX):
            return jsonify({"error": "Missing or invalid API key."}), 401

        with get_db() as conn:
            row = conn.execute(
                """
                SELECT k.id AS key_id, u.id, u.name, u.email
                FROM api_keys k JOIN users u ON u.id = k.user_id
                WHERE k.key_hash = %s AND k.revoked = 0
                """,
                (_hash_api_key(raw),),
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE api_keys SET last_used_at=%s WHERE id=%s",
                    (utcnow_iso(), row["key_id"]),
                )
                conn.commit()

        if not row:
            return jsonify({"error": "Invalid or revoked API key."}), 401

        limited = _check_rate_limit(row["key_id"])
        if limited:
            resp = jsonify({
                "error": "Rate limit exceeded.",
                "limit": "per_minute" if limited == "minute" else "per_day",
            })
            resp.headers["Retry-After"] = "60" if limited == "minute" else "3600"
            return resp, 429

        request.user = row
        request.api_key_id = row["key_id"]
        return f(*args, **kwargs)
    return decorated


# --------------------------
# Key management (needs a normal login token)
# --------------------------

@app.post("/v1/keys")
@require_auth
def create_api_key():
    data = _json_body()
    name = str(data.get("name") or "My key").strip()[:60] or "My key"
    user_id = request.user["id"]

    with get_db() as conn:
        active = conn.execute(
            "SELECT COUNT(*) AS total FROM api_keys WHERE user_id=%s AND revoked=0",
            (user_id,),
        ).fetchone()["total"]
        if active >= API_MAX_KEYS_PER_USER:
            return jsonify({"error": f"You can have at most {API_MAX_KEYS_PER_USER} active keys. Revoke one first."}), 400

        raw_key = API_KEY_PREFIX + secrets.token_urlsafe(32)
        key_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO api_keys(id, user_id, name, key_hash, key_preview, created_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (key_id, user_id, name, _hash_api_key(raw_key),
             raw_key[:8] + "…" + raw_key[-4:], utcnow_iso()),
        )
        conn.commit()

    return jsonify({
        "id": key_id,
        "name": name,
        "api_key": raw_key,
        "note": "Copy this key now. It will not be shown again.",
    }), 201


@app.get("/v1/keys")
@require_auth
def list_api_keys():
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, name, key_preview, created_at, last_used_at
            FROM api_keys WHERE user_id=%s AND revoked=0 ORDER BY created_at DESC
            """,
            (request.user["id"],),
        ).fetchall()
    return jsonify({"keys": rows})


@app.delete("/v1/keys/<key_id>")
@require_auth
def revoke_api_key(key_id):
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE api_keys SET revoked=1 WHERE id=%s AND user_id=%s AND revoked=0",
            (key_id, request.user["id"]),
        )
        changed = cur.rowcount
        conn.commit()
    if not changed:
        return jsonify({"error": "Key not found."}), 404
    return jsonify({"success": True})


# --------------------------
# Chat
# --------------------------

def _to_plain_text(text, max_chars=0):
    """Strip markdown so it displays cleanly in Roblox TextLabels, bots, SMS etc."""
    t = text or ""
    t = re.sub(r"```[a-zA-Z0-9_+-]*\n?", "", t)
    t = t.replace("```", "")
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t)
    t = re.sub(r"__(.+?)__", r"\1", t)
    t = re.sub(r"`([^`]+)`", r"\1", t)
    t = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", t)
    t = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1", t)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()

    if max_chars and len(t) > max_chars:
        cut = t[:max_chars]
        # prefer ending on a sentence, otherwise on a word
        last_stop = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "), cut.rfind("\n"))
        if last_stop > max_chars * 0.5:
            cut = cut[:last_stop + 1]
        else:
            cut = cut[:cut.rfind(" ")] if " " in cut else cut
            cut = cut.rstrip() + "…"
        t = cut
    return t


@app.post("/v1/chat")
@require_api_key
def v1_chat():
    """
    Body (JSON):
      message     (required) text to send, up to API_MAX_MESSAGE_CHARS
      session_id  (optional) pass back the id from the previous reply to keep context
      persona     (optional) extra instructions, e.g. "You are a shopkeeper NPC in a fantasy game."
      format      (optional) "plain" (default) strips markdown, "markdown" keeps it
      max_chars   (optional) hard cap on reply length, e.g. 200 for Roblox chat bubbles
      fast        (optional, default true) use the short list of fast models
    """
    body = _json_body()

    message = str(body.get("message") or "").strip()
    if not message:
        return jsonify({"error": "'message' is required."}), 400
    if len(message) > API_MAX_MESSAGE_CHARS:
        return jsonify({"error": f"'message' is too long (max {API_MAX_MESSAGE_CHARS} characters)."}), 413

    fmt = str(body.get("format") or "plain").lower()
    try:
        max_chars = max(0, min(int(body.get("max_chars") or 0), 8000))
    except (TypeError, ValueError):
        max_chars = 0

    persona = str(body.get("persona") or "").strip()[:1000]
    extra_parts = []
    if persona:
        extra_parts.append("Extra instructions from the app using this API:\n" + persona)
    if max_chars:
        extra_parts.append(f"Keep your reply under {max_chars} characters.")
    extra_system = "\n\n".join(extra_parts) or None

    # Only plain text chat is exposed — no files, images or folders via the public API.
    safe_data = {"message": message, "session_id": body.get("session_id")}

    rv = _chat_impl(
        safe_data,
        request.user,
        allow_media=False,
        models_override=API_FAST_MODELS if body.get("fast", True) else None,
        extra_system=extra_system,
    )

    resp, status = (rv[0], rv[1]) if isinstance(rv, tuple) else (rv, getattr(rv, "status_code", 200))
    payload = resp.get_json(silent=True) or {}

    if status >= 400:
        return jsonify({
            "error": payload.get("error") or payload.get("reply") or "Request failed.",
            "session_id": payload.get("session_id"),
        }), status

    reply = payload.get("reply", "")
    if fmt != "markdown":
        reply = _to_plain_text(reply, max_chars)
    elif max_chars and len(reply) > max_chars:
        reply = reply[:max_chars].rstrip() + "…"

    return jsonify({"reply": reply, "session_id": payload.get("session_id")})


# ==========================
# Misc
# ==========================

@app.get("/me")
@require_auth
def me():
    return jsonify({"id": request.user["id"], "username": request.user["name"]})


# ==========================
# Start Server (local dev only)
# ==========================

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=os.environ.get("FLASK_DEBUG", "0") == "1"
    )
