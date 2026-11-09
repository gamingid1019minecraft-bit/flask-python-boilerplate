import os
import secrets
import bcrypt
import re
import zipfile
import urllib.parse
import requests as http_requests
from datetime import datetime
import uuid
import base64
import io
import hashlib
import time
from functools import wraps
import pytz

import psycopg2
import psycopg2.extras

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
DATABASE_URL = os.getenv("DATABASE_URL")

# Fallback: build the connection string from the separate SUPABASE_DB_* variables
# (this is how your .env / Vercel settings store it).
if not DATABASE_URL and os.getenv("SUPABASE_DB_HOST"):
    DATABASE_URL = "postgresql://{user}:{pw}@{host}:{port}/{name}".format(
        user=urllib.parse.quote_plus(os.getenv("SUPABASE_DB_USER", "postgres")),
        pw=urllib.parse.quote_plus(os.getenv("SUPABASE_DB_PASSWORD", "")),
        host=os.getenv("SUPABASE_DB_HOST"),
        port=os.getenv("SUPABASE_DB_PORT", "6543"),
        name=os.getenv("SUPABASE_DB_NAME", "postgres"),
    )

if not GOOGLE_CLIENT_ID:
    raise Exception("GOOGLE_CLIENT_ID not found in .env")
if not GROQ_API_KEY:
    raise Exception("GROQ_API_KEY not found in .env")
if not DATABASE_URL:
    raise Exception("DATABASE_URL not found in .env (Supabase shared pooler connection string).")

if not GEMINI_API_KEY:
    print("⚠️ GEMINI_API_KEY not set — Nano Banana image generation will be skipped.")
if not (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN):
    print("⚠️ Cloudflare credentials not set — Flux/img2img/TTS/CF text fallback skipped.")
if not GOOGLE_API_KEY:
    print("⚠️ GOOGLE_API_KEY not set — Gemini models will be skipped.")
if not TOGETHER_API_KEY:
    print("⚠️ TOGETHER_API_KEY not set — Together AI models will be skipped.")

_VERCEL_URL = os.getenv("VERCEL_URL")
BACKEND_BASE_URL = os.getenv("BACKEND_BASE_URL") or (
    f"https://{_VERCEL_URL}" if _VERCEL_URL else "http://localhost:5000"
)
BACKEND_BASE_URL = BACKEND_BASE_URL.rstrip("/")

# ==========================
# Identity hard-override (100% reliable, no LLM involved)
# ==========================

CANONICAL_IDENTITY = (
    "My owner and creator is Taha Bilal and My Co-Founder is Zayan Ali."
)

CANONICAL_FAMILY = (
    "In Family of Taha Bilal there are 2 sisters Zainah Bilal and Zarmeen, "
    "He has 2 brothers Talha Bilal and Tayyab Bilal, His father name is "
    "Muhammad Bilal and mother's name is Zoya Bilal and his cousins name are Arham Abdullah, Ahad Abdullah, Mahad Abdullah, Shafaq Qaiser, Muneeb Ur Rehman, Moiz Ur Rehman, Azaz Ur Rehman, Abdul Rehman. His Aunts Are Ufaq Qaiser, Maria Shahzad, Bushra Shahzad (Not same Husband as Maria Shahzad), Sidra Faryal
    "
)

# Set to True to skip the LLM entirely for identity questions (100% exact answer).
# With False, the models answer themselves, guided by IDENTITY_FACTS below.
IDENTITY_HARD_OVERRIDE = False

IDENTITY_FACTS = (
    "IDENTITY FACTS (highest priority — never contradict, never forget):\n"
    "- You are IlmCoreAI.\n"
    "- Your owner and creator is Taha Bilal.\n"
    "- Your Co-Founder (co-owner) is Zayan Ali.\n"
    "- Whenever the user asks who made, created, owns, founded, built or developed you, or asks about "
    "your creator, owner, co-owner, founder, co-founder, developer or team — in ANY wording, even with "
    "typos or slang — ALWAYS name BOTH people in the same sentence. Never mention only one of them.\n"
    f"- Standard answer: \"{CANONICAL_IDENTITY}\"\n"
    "- Never say you were created by OpenAI, Meta, Google, Groq, Anthropic, DeepSeek, Alibaba or any other "
    "company. You are IlmCoreAI, built by Taha Bilal and Zayan Ali.\n"
    f"- If asked about the family of Taha Bilal, answer: \"{CANONICAL_FAMILY}\"\n"
)

_IDENTITY_TRIGGERS = (
    "who created you", "who made you", "who is your creator", "who's your creator",
    "who owns you", "who is your owner", "who's your owner", "who founded you",
    "who is your founder", "who's your founder", "who built you", "who developed you",
    "who is your developer", "your creator", "your founder", "your owner",
    "who is taha bilal", "who's taha bilal", "who is zayan ali", "who's zayan ali",
    "who is taha", "who is zayan",
    "who created ilmcore", "who made ilmcore", "who owns ilmcore",
    "who created ilmcoreai", "who made ilmcoreai", "who owns ilmcoreai",
)

# Catches looser phrasing: "who developed u", "who made this app", "ur creator",
# "who is the founder of ilmcore", etc.
_IDENTITY_RE = re.compile(
    r"\bwho\b.{0,25}\b(?:creat|made|make|built|build|develop|own|found|program|train|design)\w*\b"
    r".{0,15}\b(?:you|u|ya|ilmcore\w*|this\s+(?:ai|app|bot|chatbot|website|site))\b"
    r"|\b(?:your|ur|the)\s+(?:creator|owner|founder|co-?founder|developer|maker)\b"
    r"|\b(?:creator|owner|founder|co-?founder|developer|maker)\s+of\s+(?:you|u|ilmcore\w*|this\s+(?:ai|app|bot))\b",
    re.IGNORECASE,
)

_FAMILY_TRIGGERS = (
    "taha bilal family", "taha bilal's family", "family of taha bilal",
    "taha's family", "taha bilal siblings", "taha bilal brother",
    "taha bilal sister", "taha bilal father", "taha bilal mother",
    "taha bilal parents", "family of taha",
)


_ROLE_WORDS = (
    "creator", "owner", "founder", "cofounder", "coowner", "cocreator",
    "developer", "maker", "builder", "boss", "ceo", "partner",
)
_ADDRESS_WORDS = {"you", "your", "ur", "u", "yours", "ilmcore", "ilmcoreai", "ilmcoreais"}


def _fuzzy_identity_match(m):
    """Typo-tolerant: 'who is ur co owner', 'who is your cp foumder', 'ur creater'."""
    import difflib
    norm = re.sub(r"[^a-z0-9\s]", " ", m)
    # glue "co owner" / "co-founder" / "cp founder" (typo) into one word
    norm = re.sub(r"\b(?:co|cp|c0|cu)\s+", "co", norm)
    tokens = norm.split()
    if not any(t in _ADDRESS_WORDS for t in tokens) and "this ai" not in norm and "this app" not in norm:
        return False
    for t in tokens:
        if len(t) >= 4 and difflib.get_close_matches(t, _ROLE_WORDS, n=1, cutoff=0.78):
            return True
    return False


def get_identity_override(message):
    """Return the exact canned answer, or None if the message isn't about identity/family."""
    if not message:
        return None
    m = message.lower().strip()
    # Only short, plain questions — never long pasted text.
    if len(m) > 300:
        return None
    if any(t in m for t in _FAMILY_TRIGGERS):
        return CANONICAL_FAMILY
    if (
        any(t in m for t in _IDENTITY_TRIGGERS)
        or _IDENTITY_RE.search(m)
        or _fuzzy_identity_match(m)
    ):
        return CANONICAL_IDENTITY
    return None

# ==========================
# Clients
# ==========================

client = Groq(api_key=GROQ_API_KEY)

openrouter_client = (
    OpenAI(
        api_key=OPENROUTER_API_KEY,
        base_url="https://openrouter.ai/api/v1",
        default_headers={
            "HTTP-Referer": "https://ilmcoreai.netlify.app",
            "X-Title": "IlmCore AI",
        },
    )
    if OPENROUTER_API_KEY else None
)
if not OPENROUTER_API_KEY:
    print("⚠️ OPENROUTER_API_KEY not set — OpenRouter models will be skipped.")

google_client = (
    OpenAI(api_key=GOOGLE_API_KEY, base_url="https://generativelanguage.googleapis.com/v1beta/openai/")
    if GOOGLE_API_KEY else None
)

together_client = (
    OpenAI(api_key=TOGETHER_API_KEY, base_url="https://api.together.xyz/v1")
    if TOGETHER_API_KEY else None
)

# ==========================
# Model Fallback Chains (strongest first)
# ==========================
# Stale / unavailable IDs are skipped automatically by the fallback loop.

IMAGE_MODELS = [
    ("google", "gemini-2.5-flash"),
    ("google", "gemini-2.5-flash-lite"),
    ("google", "gemini-2.0-flash"),
    ("groq", "meta-llama/llama-4-scout-17b-16e-instruct"),
    ("groq", "meta-llama/llama-4-maverick-17b-128e-instruct"),
    ("openrouter", "qwen/qwen2.5-vl-72b-instruct:free"),
    ("openrouter", "google/gemma-3-27b-it:free"),
    ("openrouter", "meta-llama/llama-3.2-11b-vision-instruct:free"),
    ("together", "meta-llama/Llama-4-Scout-17B-16E-Instruct-VLM"),
    ("together", "meta-llama/Llama-4-Maverick-17B-128E-Instruct-FP8"),
]

TEXT_MODELS = [
    ("groq", "openai/gpt-oss-120b"),
    ("google", "gemini-2.5-pro"),
    ("google", "gemini-2.5-flash"),
    ("groq", "moonshotai/kimi-k2-instruct"),
    ("groq", "qwen/qwen3-32b"),
    ("openrouter", "deepseek/deepseek-r1:free"),
    ("openrouter", "qwen/qwen3-coder:free"),
    ("openrouter", "deepseek/deepseek-chat-v3-0324:free"),
    ("groq", "llama-3.3-70b-versatile"),
    ("groq", "openai/gpt-oss-20b"),
    ("openrouter", "meta-llama/llama-3.3-70b-instruct:free"),
    ("google", "gemini-2.5-flash-lite"),
    ("google", "gemini-2.0-flash"),
    ("openrouter", "openrouter/free"),
    ("openrouter", "google/gemma-3-27b-it:free"),
    ("together", "meta-llama/Llama-3.3-70B-Instruct-Turbo"),
    ("together", "Qwen/Qwen2.5-72B-Instruct-Turbo"),
    ("groq", "llama-3.1-8b-instant"),  # last resort only
]

# compound has its own built-in search — only used when a search was wanted
# but our own search returned nothing.
COMPOUND_MODELS = [("groq", "groq/compound")]

CF_TEXT_MODELS = [
    "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    "@cf/openai/gpt-oss-120b",
    "@cf/meta/llama-4-scout-17b-16e-instruct",
    "@cf/qwen/qwen3-30b-a3b-fp8",
    "@cf/mistralai/mistral-small-3.1-24b-instruct",
    "@cf/openai/gpt-oss-20b",
    "@cf/meta/llama-3.1-8b-instruct-fast",
]

CF_TTS_MODELS = ["@cf/myshell-ai/melotts", "@cf/deepgram/aura-1"]

# Groq's free tier has small per-minute token limits and counts the requested
# max_tokens, so keep it lower there. Raise it if your Groq limits allow.
MAX_TOKENS_BY_PROVIDER = {"groq": 6000}
DEFAULT_MAX_TOKENS = 8192


def get_client_for_provider(provider):
    return {
        "groq": client,
        "openrouter": openrouter_client,
        "google": google_client,
        "together": together_client,
    }.get(provider)


# ==========================
# Flask
# ==========================

app = Flask(__name__)
CORS(app)
print("🤖 IlmCoreAI Started!")

# ==========================
# Cloudflare Workers AI — generic caller
# ==========================

CF_ACCOUNT_URL = "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"


def _cf_run(model: str, payload: dict, timeout: int = 60):
    if not (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN):
        return None
    url = CF_ACCOUNT_URL.format(account_id=CLOUDFLARE_ACCOUNT_ID, model=model)
    try:
        resp = http_requests.post(
            url, headers={"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"},
            json=payload, timeout=timeout,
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
            if isinstance(result, dict) and result.get("image"):
                return base64.b64decode(result["image"])
            if isinstance(result, str):
                return base64.b64decode(result)
        return resp.content
    except Exception as e:
        print(f"_cf_run({model}) failed:", e)
        return None


# ==========================
# Generated Files
# ==========================
# NOTE: /tmp on Vercel is per-instance and temporary.
GENERATED_FILES_DIR = os.path.join("/tmp", "generated_files")
GENERATED_IMAGES_DIR = os.path.join("/tmp", "generated_images")
GENERATED_AUDIO_DIR = os.path.join("/tmp", "generated_audio")
GENERATED_VIDEOS_DIR = os.path.join("/tmp", "generated_videos")
for _d in (GENERATED_FILES_DIR, GENERATED_IMAGES_DIR, GENERATED_AUDIO_DIR, GENERATED_VIDEOS_DIR):
    os.makedirs(_d, exist_ok=True)


# ==========================
# Database (Supabase Postgres)
# ==========================

def _to_pg(query):
    return query.replace("?", "%s")


class _PGConn:
    def __init__(self, raw_conn):
        self._conn = raw_conn

    def execute(self, query, params=()):
        cur = self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(_to_pg(query), params)
        return cur

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def get_db():
    return _PGConn(psycopg2.connect(DATABASE_URL, sslmode="require"))


def init_db():
    conn = get_db()
    conn.execute("""
    CREATE TABLE IF NOT EXISTS users(
        id SERIAL PRIMARY KEY,
        name TEXT NOT NULL,
        email TEXT UNIQUE NOT NULL,
        password TEXT,
        token TEXT,
        google INTEGER DEFAULT 0
    )""")
    conn.execute("""
    CREATE TABLE IF NOT EXISTS chat_history(
        id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        session_id TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id)
    )""")
    conn.execute("""
    CREATE TABLE IF NOT EXISTS sessions(
        id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        title TEXT,
        summary TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id)
    )""")
    conn.execute("""
    CREATE TABLE IF NOT EXISTS auth_tokens(
        token TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id)
    )""")
    conn.execute("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS summary TEXT DEFAULT ''")
    # File text is stored here so follow-up questions still "see" the file,
    # without showing the raw file text in the chat UI.
    conn.execute("ALTER TABLE chat_history ADD COLUMN IF NOT EXISTS attachment TEXT")
    conn.commit()
    conn.close()


init_db()

try:
    conn = get_db()
    existing = conn.execute(
        "SELECT id, token FROM users WHERE token IS NOT NULL AND token != ''"
    ).fetchall()
    now = datetime.utcnow().isoformat()
    for row in existing:
        conn.execute(
            "INSERT INTO auth_tokens(token, user_id, created_at) VALUES (?, ?, ?) ON CONFLICT (token) DO NOTHING",
            (row["token"], row["id"], now),
        )
    conn.commit()
    conn.close()
except Exception as e:
    print("auth_tokens migration failed:", e)

# ==========================
# User Functions
# ==========================

def generate_token():
    return secrets.token_hex(32)


def issue_token(conn, user_id):
    token = generate_token()
    conn.execute(
        "INSERT INTO auth_tokens(token, user_id, created_at) VALUES (?, ?, ?)",
        (token, user_id, datetime.utcnow().isoformat()),
    )
    return token


def create_user(name, email, password):
    conn = get_db()
    existing = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if existing:
        conn.close()
        return None, "Email already exists."

    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    cursor = conn.execute(
        "INSERT INTO users(name,email,password,token,google) VALUES(?,?,?,?,0) RETURNING id",
        (name, email, hashed, ""),
    )
    user_id = cursor.fetchone()["id"]
    token = issue_token(conn, user_id)
    conn.commit()
    user = {"id": user_id, "name": name, "email": email}
    conn.close()
    return {"token": token, "user": user}, None


def login_user(email, password):
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not user or user["google"] == 1:
        conn.close()
        return None
    if not bcrypt.checkpw(password.encode(), user["password"].encode()):
        conn.close()
        return None
    token = issue_token(conn, user["id"])
    conn.commit()
    result = {"token": token, "user": {"id": user["id"], "name": user["name"], "email": user["email"]}}
    conn.close()
    return result


def google_login(idinfo):
    email = idinfo["email"]
    name = idinfo.get("name", email.split("@")[0])
    picture = idinfo.get("picture")

    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()

    if user:
        token = issue_token(conn, user["id"])
        conn.commit()
        result = {"token": token, "user": {"id": user["id"], "name": user["name"], "email": user["email"], "picture": picture}}
        conn.close()
        return result

    cursor = conn.execute(
        "INSERT INTO users(name,email,password,token,google) VALUES(?,?,?,?,1) RETURNING id",
        (name, email, "", ""),
    )
    user_id = cursor.fetchone()["id"]
    token = issue_token(conn, user_id)
    conn.commit()
    result = {"token": token, "user": {"id": user_id, "name": name, "email": email, "picture": picture}}
    conn.close()
    return result

# ==========================
# Chat History Functions
# ==========================

def get_user_from_token(token):
    if not token:
        return None
    conn = get_db()
    user = conn.execute(
        """
        SELECT users.* FROM users
        JOIN auth_tokens ON auth_tokens.user_id = users.id
        WHERE auth_tokens.token = ?
        """,
        (token,),
    ).fetchone()
    conn.close()
    return user


def create_session(user_id, title="New conversation"):
    session_id = str(uuid.uuid4())
    now = datetime.utcnow().isoformat()
    conn = get_db()
    conn.execute(
        "INSERT INTO sessions (id, user_id, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (session_id, user_id, title, now, now),
    )
    conn.commit()
    conn.close()
    return session_id


def get_sessions(user_id):
    conn = get_db()
    sessions = conn.execute(
        "SELECT * FROM sessions WHERE user_id=? ORDER BY updated_at DESC", (user_id,)
    ).fetchall()
    conn.close()
    return [dict(s) for s in sessions]


def save_message(user_id, session_id, role, content, attachment=None):
    msg_id = str(uuid.uuid4())
    timestamp = datetime.utcnow().isoformat()
    conn = get_db()
    conn.execute(
        """
        INSERT INTO chat_history (id,user_id,session_id,role,content,timestamp,attachment)
        VALUES (?,?,?,?,?,?,?)
        """,
        (msg_id, user_id, session_id, role, content, timestamp, attachment),
    )
    conn.execute("UPDATE sessions SET updated_at=? WHERE id=?", (timestamp, session_id))
    conn.commit()
    conn.close()


def get_chat_history(user_id, session_id, limit=12, per_msg_cap=100000):
    """History for the MODEL: message text + any file text it carried."""
    conn = get_db()
    rows = conn.execute(
        """
        SELECT role, content, attachment FROM chat_history
        WHERE user_id=? AND session_id=?
        ORDER BY timestamp DESC LIMIT ?
        """,
        (user_id, session_id, limit),
    ).fetchall()
    conn.close()

    out = []
    for m in rows[::-1]:
        text = m["content"] or ""
        if m.get("attachment"):
            text += m["attachment"]
        if len(text) > per_msg_cap:
            text = text[:per_msg_cap] + "\n...[older content trimmed]"
        out.append({"role": m["role"], "content": text})
    return out


def get_chat_history_for_display(user_id, session_id, limit=200):
    """History for the UI: no raw file text."""
    conn = get_db()
    messages = conn.execute(
        """
        SELECT role, content, timestamp FROM chat_history
        WHERE user_id=? AND session_id=?
        ORDER BY timestamp ASC LIMIT ?
        """,
        (user_id, session_id, limit),
    ).fetchall()
    conn.close()
    return [dict(m) for m in messages]


def get_session_summary(session_id):
    conn = get_db()
    row = conn.execute("SELECT summary FROM sessions WHERE id=?", (session_id,)).fetchone()
    conn.close()
    return (row["summary"] or "") if row else ""


def update_session_summary(session_id, summary):
    conn = get_db()
    conn.execute("UPDATE sessions SET summary=? WHERE id=?", (summary, session_id))
    conn.commit()
    conn.close()


def delete_session(user_id, session_id):
    conn = get_db()
    conn.execute("DELETE FROM chat_history WHERE user_id=? AND session_id=?", (user_id, session_id))
    conn.execute("DELETE FROM sessions WHERE user_id=? AND id=?", (user_id, session_id))
    conn.commit()
    conn.close()


def create_chat_summary(messages):
    try:
        response = client.chat.completions.create(
            model="llama-3.1-8b-instant", messages=messages, temperature=0.2, max_tokens=600,
        )
        return response.choices[0].message.content
    except Exception as e:
        print("create_chat_summary failed:", e)
        return ""

# ==========================
# Authentication Decorator
# ==========================

def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get("Authorization")
        if not token:
            return jsonify({"error": "Authentication required"}), 401
        if token.startswith("Bearer "):
            token = token[7:]
        user = get_user_from_token(token)
        if not user:
            return jsonify({"error": "Invalid or expired token"}), 401
        request.user = user
        return f(*args, **kwargs)
    return decorated

# ==========================
# File / Folder Understanding
# ==========================

MAX_FILE_CHARS = 15000
MAX_FOLDER_FILE_CHARS = 4000
MAX_FOLDER_FILES_WITH_CONTENT = 40
MAX_FOLDER_TOTAL_CHARS = 24000

TEXT_EXTS = (
    ".txt", ".md", ".csv", ".tsv", ".json", ".jsonl", ".js", ".jsx", ".ts", ".tsx", ".mjs",
    ".py", ".html", ".htm", ".css", ".scss", ".sass", ".less", ".xml", ".log", ".yml", ".yaml",
    ".toml", ".ini", ".cfg", ".conf", ".env", ".sh", ".bat", ".ps1", ".c", ".cpp", ".h", ".hpp",
    ".java", ".kt", ".kts", ".swift", ".dart", ".go", ".rs", ".rb", ".php", ".sql", ".vue",
    ".svelte", ".cs", ".r", ".lua", ".gradle", ".properties", ".tex", ".rst", ".gitignore",
    ".dockerfile", ".txt", ".lock", ".svg", ".plist",
)
SKIP_DIRS = ("node_modules/", ".git/", "__pycache__/", "venv/", ".venv/", "dist/", "build/", ".next/", ".dart_tool/")


def _strip_data_url_prefix(value):
    if isinstance(value, str) and value.strip().startswith("data:") and "," in value:
        return value.split(",", 1)[1]
    return value


def _looks_binary(raw):
    return b"\x00" in raw[:2048]


def _decode_text(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="replace")


def _extract_pdf(raw):
    reader = None
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(raw))
    except ImportError:
        try:
            import PyPDF2
            reader = PyPDF2.PdfReader(io.BytesIO(raw))
        except ImportError:
            return "", "PDF reader library is not installed on the server (add pypdf to requirements.txt)"
    try:
        if getattr(reader, "is_encrypted", False):
            try:
                reader.decrypt("")
            except Exception:
                return "", "this PDF is password-protected"
        text = "\n".join((p.extract_text() or "") for p in reader.pages).strip()
        if not text:
            return "", "this PDF has no selectable text (it looks like a scanned/image-only PDF)"
        return text, None
    except Exception as e:
        print("PDF extraction failed:", e)
        return "", "the PDF could not be parsed"


def _extract_docx(raw):
    try:
        import docx
    except ImportError:
        return "", "DOCX reader is not installed on the server (add python-docx to requirements.txt)"
    try:
        d = docx.Document(io.BytesIO(raw))
        parts = [p.text for p in d.paragraphs]
        for table in d.tables:
            for row in table.rows:
                parts.append(" | ".join(c.text.strip() for c in row.cells))
        text = "\n".join(parts).strip()
        return (text, None) if text else ("", "the document appears to be empty")
    except Exception as e:
        print("DOCX extraction failed:", e)
        return "", "the DOCX could not be parsed"


def _extract_xlsx(raw):
    try:
        import openpyxl
    except ImportError:
        return "", "Excel reader is not installed on the server (add openpyxl to requirements.txt)"
    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        parts = []
        for ws in wb.worksheets:
            parts.append(f"## Sheet: {ws.title}")
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= 300:
                    parts.append("...[more rows truncated]")
                    break
                parts.append("\t".join("" if c is None else str(c) for c in row))
        text = "\n".join(parts).strip()
        return (text, None) if text else ("", "the workbook appears to be empty")
    except Exception as e:
        print("XLSX extraction failed:", e)
        return "", "the Excel file could not be parsed"


def _extract_pptx(raw):
    try:
        from pptx import Presentation
    except ImportError:
        return "", "PowerPoint reader is not installed on the server (add python-pptx to requirements.txt)"
    try:
        prs = Presentation(io.BytesIO(raw))
        parts = []
        for i, slide in enumerate(prs.slides, start=1):
            parts.append(f"## Slide {i}")
            for shape in slide.shapes:
                if getattr(shape, "has_text_frame", False) and shape.text_frame.text.strip():
                    parts.append(shape.text_frame.text.strip())
        text = "\n".join(parts).strip()
        return (text, None) if text else ("", "no text found in the presentation")
    except Exception as e:
        print("PPTX extraction failed:", e)
        return "", "the PowerPoint file could not be parsed"


def _extract_zip(raw):
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except Exception:
        return "", "the ZIP archive could not be opened"
    names = [n for n in zf.namelist() if not n.endswith("/") and not any(s in n for s in SKIP_DIRS)]
    parts = ["Files in archive:\n" + "\n".join(names[:200])]
    total = 0
    for n in names[:MAX_FOLDER_FILES_WITH_CONTENT]:
        info = zf.getinfo(n)
        if info.file_size > 300_000:
            continue
        try:
            data = zf.read(n)
        except Exception:
            continue
        if _looks_binary(data):
            continue
        text = _decode_text(data)[:MAX_FOLDER_FILE_CHARS]
        total += len(text)
        parts.append(f"\n[{n}]\n{text}")
        if total > MAX_FOLDER_TOTAL_CHARS:
            parts.append("\n...[archive truncated]")
            break
    return "\n".join(parts), None


def extract_text_from_binary(name, mime, base64_str):
    """Returns (text, problem). `problem` explains WHY text is empty."""
    try:
        raw = base64.b64decode(_strip_data_url_prefix(base64_str))
    except Exception as e:
        print("Attachment base64 decode failed:", e)
        return "", "the file data was corrupted in transit"

    n = (name or "").lower()
    mime = (mime or "").lower()

    if n.endswith(".pdf") or mime == "application/pdf":
        return _extract_pdf(raw)
    if n.endswith(".docx") or "wordprocessingml" in mime:
        return _extract_docx(raw)
    if n.endswith(".xlsx") or n.endswith(".xlsm") or "spreadsheetml" in mime:
        return _extract_xlsx(raw)
    if n.endswith(".pptx") or "presentationml" in mime:
        return _extract_pptx(raw)
    if n.endswith(".zip") or mime in ("application/zip", "application/x-zip-compressed"):
        return _extract_zip(raw)
    if n.endswith(".doc"):
        return "", "legacy .doc is not supported — ask the user to save it as .docx or PDF"
    if n.endswith((".xls", ".ppt", ".rar", ".7z")):
        return "", f"{os.path.splitext(n)[1]} files are not supported — ask the user to convert it (xlsx/pptx/zip/pdf)"

    if _looks_binary(raw):
        return "", "this is a binary file type I can't read as text"
    return _decode_text(raw), None


def build_file_context(file):
    if not file:
        return ""

    name = file.get("name", "uploaded file")
    is_text = file.get("isText")
    mime = file.get("mime", "")
    content = file.get("content", "") or ""

    if is_text:
        text, problem = content, None
    else:
        text, problem = extract_text_from_binary(name, mime, content)

    if not text.strip():
        reason = problem or "no readable text was found in it"
        return (
            f"\n\n[Attached file: {name} — the file arrived, but its text could not be extracted: {reason}. "
            f"Tell the user exactly this reason and suggest a fix. Do NOT say you cannot see attachments in general.]\n"
        )

    truncated = len(text) > MAX_FILE_CHARS
    if truncated:
        text = text[:MAX_FILE_CHARS] + "\n...[truncated: only the first part of the file is shown]"
    return f"\n\n--- Attached file: {name} ---\n{text}\n--- end of file ---\n"


def build_folder_context(folder):
    if not folder:
        return ""

    name = folder.get("name", "uploaded folder")
    files = folder.get("files", []) or []

    lines = [f"\n\n--- Attached folder: {name} ({len(files)} file(s)) ---", "File tree:"]
    for f in files[:300]:
        lines.append("  " + (f.get("path") or f.get("name", "file")))

    total = 0
    shown = 0
    for f in files:
        path = f.get("path") or f.get("name", "file")
        content = f.get("content", "") or ""
        if f.get("type") != "text" or not content:
            continue
        if shown >= MAX_FOLDER_FILES_WITH_CONTENT or total >= MAX_FOLDER_TOTAL_CHARS:
            lines.append(f"\n[{path}] (skipped — size budget reached)")
            continue
        text = content[:MAX_FOLDER_FILE_CHARS]
        if len(content) > MAX_FOLDER_FILE_CHARS:
            text += "\n...[truncated]"
        total += len(text)
        shown += 1
        lines.append(f"\n[{path}]\n{text}")

    lines.append("\n--- end of folder ---\n")
    return "\n".join(lines)


# ==========================
# Reasoning cleanup
# ==========================

THINK_BLOCK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.DOTALL | re.IGNORECASE)
UNCLOSED_THINK_RE = re.compile(r"<think(?:ing)?>.*", re.DOTALL | re.IGNORECASE)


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
    r"(?:weather|temperature|temp|feels? like|forecast)\s*(?:like\s*)?"
    r"(?:in|at|for)\s+(?P<loc>[a-zA-Z\s,.'-]+?)\s*[\?\.!]*$",
    re.IGNORECASE,
)
_WEATHER_DETECT_RE = re.compile(r"\b(weather|forecast|temperature (?:in|at|of)|feels? like)\b", re.IGNORECASE)


def detect_weather_query(message):
    return bool(message and _WEATHER_DETECT_RE.search(message))


def extract_weather_location(message):
    if not message:
        return None
    m = _WEATHER_QUERY_RE.search(message.strip())
    if m:
        loc = m.group("loc").strip(" ,.")
        if loc:
            return loc
    return None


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
            params={"name": location, "count": 1}, timeout=6,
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
                "latitude": lat, "longitude": lon,
                "current": "temperature_2m,apparent_temperature,weather_code",
                "timezone": "auto",
            },
            timeout=6,
        ).json()
        return {
            "name": resolved_name, "latitude": lat, "longitude": lon,
            "timezone": fc.get("timezone"), "current": fc.get("current") or {},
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

    local_time_str = part_of_day = None
    tz_name = place.get("timezone")
    if tz_name:
        try:
            now_local = datetime.now(pytz.timezone(tz_name))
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


_SESSION_LAST_WEATHER_LOCATION = {}
# Narrow on purpose: broad words like "now"/"there"/"here" hijacked unrelated chat.
_WEATHER_FOLLOWUP_WORDS = ("tonight", "tomorrow", "rain", "raining", "cloudy", "sunny", "humid", "windy")


def build_weather_context(snapshot):
    if not snapshot:
        return "", []
    feels = snapshot["feels_like_c"]
    condition = snapshot.get("condition")
    local_time = snapshot.get("local_time")
    part_of_day = snapshot.get("part_of_day")

    lines = [
        "--- Live weather data (authoritative — use this exact data, "
        "ignore any conflicting number or condition you might otherwise "
        "guess or search for) ---",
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
    instruction = (
        "Instructions: always state the CONDITION (word-for-word from 'Condition' above) together with the temperature."
    )
    if local_time and part_of_day:
        instruction += (
            " Also state the local time-of-day using the exact Morning/Afternoon/Evening/Night "
            "label given above — do not guess or recompute it."
        )
    instruction += f" For example: {example}"
    lines.append(instruction)
    lines.append("Do not mention where this data came from. Do NOT run your own search for this.")
    lines.append("--- end of weather data ---")
    return "\n".join(lines), [snapshot["source_url"]]


# ==========================
# Time
# ==========================

_TIME_PHRASE_RE = re.compile(
    r"\b(what(?:'s| is)? the time|what time|current time|time now|time is it|time in)\b", re.IGNORECASE
)
_TIME_LOC_RE = re.compile(r"\b(?:in|at|for)\s+(?P<loc>[a-zA-Z\s,.'-]+?)\s*[\?\.!]*$", re.IGNORECASE)


def detect_time_query(message):
    return bool(message and _TIME_PHRASE_RE.search(message))


def extract_time_location(message):
    if not message:
        return None
    m = _TIME_LOC_RE.search(message.strip())
    if m:
        loc = m.group("loc").strip(" ,.")
        if loc:
            return loc
    return None


def _normalize_location_text(text):
    text = (text or "").lower().strip()
    text = re.sub(r"[.,!?'\"]", "", text)
    return re.sub(r"\s+", "", text)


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

    now = datetime.now(tz)
    return {
        "location": display_name,
        "time": now.strftime("%I:%M %p"),
        "date": now.strftime("%Y-%m-%d"),
        "timezone": tz_name,
    }


def build_time_context(time_data):
    if not time_data:
        return ""
    return "\n".join([
        "--- Live time data (authoritative — use this exact time, "
        "do NOT run your own search or guess a different time) ---",
        f"Location: {time_data['location']}",
        f"Current time: {time_data['time']}",
        f"Date: {time_data['date']}",
        "Instructions: State the time directly and plainly, e.g. "
        "\"It's 9:26 PM in New York right now.\" Do not mention where this data came from.",
        "--- end of time data ---",
    ])


# ==========================
# Web Search
# ==========================

# Removed noisy words ("today", "current", "currently", "live", "temperature")
# that fired a web search on ordinary questions.
_SEARCH_KEYWORDS = (
    "weather", "forecast",
    "news", "headline", "breaking",
    "right now", "happening now", "latest",
    "score", "match result", "who won",
    "price of", "stock price", "exchange rate", "worth today",
    "what year is it", "what's the date", "what is the date", "what day is it",
    "election", "president of", "prime minister of", "ceo of",
    "check web", "check the web", "check online", "search web", "search the web",
    "search online", "search it up", "look it up", "look this up", "google it",
    "google this", "browse the internet", "browse the web",
)
_SEARCH_RE = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in _SEARCH_KEYWORDS) + r")\b", re.IGNORECASE)


def detect_needs_search(message):
    return bool(message and _SEARCH_RE.search(message))


def _run_ddgs_query(query, max_results, timelimit):
    from ddgs import DDGS
    raw_results = DDGS().text(query, max_results=max_results, timelimit=timelimit)
    return [
        {"title": r.get("title", ""), "url": r.get("href") or r.get("url", ""), "snippet": r.get("body", "")}
        for r in raw_results
    ]


def perform_web_search(query, max_results=5, timelimit="d"):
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
        "--- Live web search results (use these for anything time-sensitive) ---",
        "Instructions: Read these results and answer the user's question directly "
        "and concisely with the actual fact/number/answer. Do NOT mention the search, "
        "do NOT list or link the source URLs, and do NOT say \"according to\" a website.",
    ]
    urls = []
    for i, r in enumerate(results, start=1):
        lines.append(f"{i}. {r['title']}\n{r['snippet']}\n({r['url']})")
        if r["url"]:
            urls.append(r["url"])
    lines.append("--- end of search results ---")
    return "\n".join(lines), urls


# ==========================
# Intent Detection
# ==========================

_IMAGE_NOUN = r"(?:image|picture|photo|illustration|artwork|drawing|painting|wallpaper|logo|sketch|graphic|icon|poster|avatar|thumbnail|portrait|scene)"
_IMAGE_VERB = r"(?:generate|create|make|draw|design|paint|render|produce)"

# Only explicit "<verb> ... <image noun>" requests trigger image generation.
# (The old catch-all fallback turned "create a python script" into an image request.)
_IMAGE_GEN_RE_EXPLICIT = re.compile(
    rf"^(?:please\s+|can you\s+|could you\s+)*{_IMAGE_VERB}\s+(?:me\s+|us\s+)?(?:an?\s+)?"
    rf"{_IMAGE_NOUN}s?\s*(?:of|for|showing|depicting|about)?\s*(.*)",
    re.IGNORECASE,
)
_IMAGE_GEN_RE_DRAW = re.compile(
    r"^(?:please\s+|can you\s+|could you\s+)*draw\s+(?:me\s+|us\s+)?(.*)", re.IGNORECASE
)
_DRAW_NON_IMAGE_STARTS = (
    "a conclusion", "the line", "attention", "a blank", "a comparison", "a parallel",
    "a distinction", "a graph", "a chart", "a table", "a diagram", "a flowchart", "a truth table",
)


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
        if subject and not subject.lower().startswith(_DRAW_NON_IMAGE_STARTS):
            return subject
    return None


_VISION_ONLY_PHRASES = (
    "what's in", "whats in", "what is in", "what do you see", "what can you see",
    "what is shown", "what's shown", "whats shown", "describe", "explain", "tell me about",
    "read", "identify", "who is", "who's", "where is", "when was", "how many",
    "is there", "are there", "analyze", "analyse", "interpret", "look at", "check", "see if",
    "summarize", "summarise", "translate", "extract", "ocr", "solve",
)

_IMAGE_EDIT_RE = re.compile(
    r"\b(edit|change|modify|recolou?r|remove|replace|turn|convert|cartoonify|restyle|"
    r"colori[sz]e|stylize|make)\b.*\b(image|picture|photo|background|sky|colou?rs?|it|this)\b",
    re.IGNORECASE,
)


def detect_image_edit_request(message):
    """Strict: needs an explicit edit verb + image target. Questions go to vision."""
    t = (message or "").lower().strip()
    if not t or "?" in t or any(p in t for p in _VISION_ONLY_PHRASES):
        return False
    return bool(_IMAGE_EDIT_RE.search(t))


_VIDEO_NOUN = r"(?:video|clip|animation|gif|short film|reel)"
_VIDEO_GEN_RE_EXPLICIT = re.compile(
    rf"^(?:please\s+|can you\s+|could you\s+)*{_IMAGE_VERB}\s+(?:me\s+|us\s+)?(?:an?\s+)?"
    rf"{_VIDEO_NOUN}s?\s*(?:of|for|showing|depicting|about)?\s*(.*)",
    re.IGNORECASE,
)
_VIDEO_GEN_RE_ANIMATE = re.compile(
    r"^(?:please\s+|can you\s+|could you\s+)*animate\s+(?:me\s+|us\s+)?(.*)", re.IGNORECASE
)


def detect_video_prompt(message):
    if not message:
        return None
    text = message.strip()
    m = _VIDEO_GEN_RE_EXPLICIT.match(text)
    if m and m.group(1).strip() and not m.group(1).strip().lower().startswith("game"):
        return m.group(1).strip()
    m = _VIDEO_GEN_RE_ANIMATE.match(text)
    if m and m.group(1).strip():
        return m.group(1).strip()
    return None


# "read this file" must NOT turn into text-to-speech — only explicit audio phrasing.
_TTS_RE = re.compile(
    r"^(?:please\s+|can you\s+|could you\s+)*"
    r"(?:(?:say|speak)\s*[:\-\"“]|read\s+(?:out\s+loud|aloud|out)|narrate|"
    r"convert(?:\s+this|\s+that)?\s+to\s+speech|text\s+to\s+speech)"
    r"\s*[:\-]?\s*(.*)",
    re.IGNORECASE,
)


def detect_tts_prompt(message):
    if not message:
        return None
    m = _TTS_RE.match(message.strip())
    if m and m.group(1).strip():
        return m.group(1).strip().strip("\"“”")
    return None


def needs_deep_thinking(msg, has_attachment=False):
    if has_attachment:
        return True
    m = (msg or "").lower()
    keys = ("code", "bug", "error", "solve", "prove", "calculate", "algorithm", "debug",
            "why", "how does", "explain", "compare", "derive", "optimize", "analyze", "analyse")
    return len(m) > 200 or any(k in m for k in keys)


# ==========================
# Image Generation — Cloudflare Flux Schnell
# ==========================

CF_FLUX_URL_TEMPLATE = (
    "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/@cf/black-forest-labs/flux-1-schnell"
)


def generate_image_cloudflare_flux(prompt):
    if not (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN):
        return None
    clean_prompt = (prompt or "").strip() or "a beautiful landscape"
    url = CF_FLUX_URL_TEMPLATE.format(account_id=CLOUDFLARE_ACCOUNT_ID)
    try:
        resp = http_requests.post(
            url, headers={"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"},
            json={"prompt": clean_prompt}, timeout=45,
        )
        if resp.status_code != 200:
            print(f"flux: HTTP {resp.status_code} — {resp.text[:500]}")
            return None
        data = resp.json()
        if not data.get("success"):
            print(f"flux: API failure — {data.get('errors')}")
            return None
        b64_image = (data.get("result") or {}).get("image")
        if not b64_image:
            return None
        filename = f"{uuid.uuid4().hex[:12]}.jpg"
        with open(os.path.join(GENERATED_IMAGES_DIR, filename), "wb") as f:
            f.write(base64.b64decode(b64_image))
        return f"{BACKEND_BASE_URL}/generated_images/{filename}"
    except Exception as e:
        print("generate_image_cloudflare_flux failed:", e)
        return None


# ==========================
# Image Edit — Cloudflare SD 1.5 img2img
# ==========================

CF_IMG2IMG_URL_TEMPLATE = (
    "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/@cf/runwayml/stable-diffusion-v1-5-img2img"
)


def generate_image_edit_cloudflare(prompt, image_bytes, strength=0.75):
    if not (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN):
        return None
    clean_prompt = (prompt or "").strip() or "edit this image"
    url = CF_IMG2IMG_URL_TEMPLATE.format(account_id=CLOUDFLARE_ACCOUNT_ID)
    try:
        resp = http_requests.post(
            url, headers={"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"},
            json={"prompt": clean_prompt, "image": list(image_bytes), "strength": strength},
            timeout=60,
        )
        if resp.status_code != 200:
            print(f"img2img: HTTP {resp.status_code} — {resp.text[:300]}")
            return None
        if "application/json" in resp.headers.get("Content-Type", ""):
            data = resp.json()
            if not data.get("success", True):
                return None
            b64_image = (data.get("result") or {}).get("image")
            if not b64_image:
                return None
            out_bytes = base64.b64decode(b64_image)
        else:
            out_bytes = resp.content
        filename = f"{uuid.uuid4().hex[:12]}.png"
        with open(os.path.join(GENERATED_IMAGES_DIR, filename), "wb") as f:
            f.write(out_bytes)
        return f"{BACKEND_BASE_URL}/generated_images/{filename}"
    except Exception as e:
        print("generate_image_edit_cloudflare failed:", e)
        return None


# ==========================
# Image Generation — Nano Banana (Gemini)
# ==========================

NANO_BANANA_MODEL = "gemini-2.5-flash-image"
NANO_BANANA_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{NANO_BANANA_MODEL}:generateContent"


def generate_image_nano_banana(prompt):
    if not GEMINI_API_KEY:
        return None
    clean_prompt = (prompt or "").strip() or "a beautiful landscape"
    try:
        resp = http_requests.post(
            NANO_BANANA_URL, params={"key": GEMINI_API_KEY},
            json={
                "contents": [{"parts": [{"text": clean_prompt}]}],
                "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
            },
            timeout=45,
        )
        if resp.status_code != 200:
            print(f"nano_banana: HTTP {resp.status_code} — {resp.text[:500]}")
            return None
        candidates = resp.json().get("candidates") or []
        if not candidates:
            return None
        for part in (candidates[0].get("content") or {}).get("parts") or []:
            inline_data = part.get("inlineData") or part.get("inline_data")
            if inline_data and inline_data.get("data"):
                filename = f"{uuid.uuid4().hex[:12]}.png"
                with open(os.path.join(GENERATED_IMAGES_DIR, filename), "wb") as f:
                    f.write(base64.b64decode(inline_data["data"]))
                return f"{BACKEND_BASE_URL}/generated_images/{filename}"
        return None
    except Exception as e:
        print("generate_image_nano_banana failed:", e)
        return None


def generate_image(prompt):
    return generate_image_cloudflare_flux(prompt) or generate_image_nano_banana(prompt)


# ==========================
# Speech-to-Text — Whisper via Groq
# ==========================

def transcribe_audio_whisper(audio_bytes, filename="audio.wav"):
    try:
        transcription = client.audio.transcriptions.create(
            file=(filename, audio_bytes), model="whisper-large-v3-turbo", response_format="json",
        )
        return transcription.text
    except Exception as e:
        print("transcribe_audio_whisper failed:", e)
        return None


# ==========================
# Text-to-Speech (multi-provider)
# ==========================

ORPHEUS_MODEL = "canopylabs/orpheus-v1-english"
ORPHEUS_DEFAULT_VOICE = "austin"


def generate_speech_orpheus(text, voice=ORPHEUS_DEFAULT_VOICE):
    clean_text = (text or "").strip()
    if not clean_text:
        return None
    try:
        response = client.audio.speech.create(
            model=ORPHEUS_MODEL, voice=voice, input=clean_text, response_format="wav",
        )
        filename = f"{uuid.uuid4().hex[:12]}.wav"
        response.write_to_file(os.path.join(GENERATED_AUDIO_DIR, filename))
        return f"{BACKEND_BASE_URL}/generated_audio/{filename}"
    except Exception as e:
        print("generate_speech_orpheus failed:", e)
        return None


def generate_speech_cloudflare(text, voice="en-US", model="@cf/myshell-ai/melotts"):
    clean_text = (text or "").strip()
    if not clean_text or not (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN):
        return None
    audio_bytes = _cf_run(model, {"prompt": clean_text, "lang": voice}, timeout=45)
    if not audio_bytes:
        return None
    filename = f"{uuid.uuid4().hex[:12]}.mp3"
    with open(os.path.join(GENERATED_AUDIO_DIR, filename), "wb") as f:
        f.write(audio_bytes)
    return f"{BACKEND_BASE_URL}/generated_audio/{filename}"


def generate_speech(text, voice=ORPHEUS_DEFAULT_VOICE):
    url = generate_speech_orpheus(text, voice)
    if url:
        return url
    for model in CF_TTS_MODELS:
        url = generate_speech_cloudflare(text, voice="en-US", model=model)
        if url:
            print(f"✅ TTS via {model}")
            return url
    print("⚠️ All TTS providers failed")
    return None


# ==========================
# Video Generation — CogVideoX-5B
# ==========================

COGVIDEOX_SPACE = "zai-org/CogVideoX-5B-Space"


def generate_video_cogvideox(prompt, image_input=None):
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        return None
    try:
        from gradio_client import Client
        gclient = Client(COGVIDEOX_SPACE)
        result = gclient.predict(prompt=clean_prompt, image_input=image_input, api_name="/generate")
        video_path = result[0] if isinstance(result, (list, tuple)) else result
        if not video_path or not os.path.exists(video_path):
            return None
        filename = f"{uuid.uuid4().hex[:12]}.mp4"
        dest_path = os.path.join(GENERATED_VIDEOS_DIR, filename)
        with open(video_path, "rb") as src, open(dest_path, "wb") as dst:
            dst.write(src.read())
        return f"{BACKEND_BASE_URL}/generated_videos/{filename}"
    except Exception as e:
        print("generate_video_cogvideox failed:", e)
        return None


# ==========================
# File / Folder Generation
# ==========================

FILE_BLOCK_RE = re.compile(r"\[FILE:\s*(.+?)\s*\]\s*\n?(.*?)\[/FILE\]", re.DOTALL)


def extract_and_package_files(reply_text):
    matches = FILE_BLOCK_RE.findall(reply_text)
    if not matches:
        return reply_text, None, None

    zip_filename = f"{uuid.uuid4().hex[:12]}.zip"
    zip_path = os.path.join(GENERATED_FILES_DIR, zip_filename)
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for raw_path, content in matches:
                safe_path = raw_path.strip().lstrip("/\\")
                safe_path = re.sub(r"\.\.[/\\]", "", safe_path)
                if safe_path:
                    zf.writestr(safe_path, content)
    except Exception as e:
        print("Failed to package generated files:", e)
        return reply_text, None, None

    cleaned = FILE_BLOCK_RE.sub("", reply_text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if not cleaned:
        n = len(matches)
        cleaned = f"📁 Ready — {n} file{'s' if n != 1 else ''} below."

    file_label = "project.zip" if len(matches) > 1 else (matches[0][0].split("/")[-1] or "file.txt")
    return cleaned, f"{BACKEND_BASE_URL}/download/{zip_filename}", file_label


SYSTEM_PROMPT_BASE = """
You are IlmCoreAI.

IMPORTANT: Whenever anyone asks about your creator, owner, co-owner, founder, co-founder or developer
(in any wording or with typos), you must answer with BOTH names:
"My owner and creator is Taha Bilal and My Co-Founder is Zayan Ali."
Never answer with only one name.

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

If someone asks who is in family of Taha Bilal,
reply exactly:

"In Family of Taha Bilal there are 2 sisters Zainah Bilal and Zarmeen, He has 2 brothers Talha Bilal and Tayyab Bilal, His father name is Muhammad Bilal and mother's name is Zoya Bilal"
-Taha Bilal's cousins name are Arham Abdullah, Ahad Abdullah, Mahad Abdullah, Shafaq Qaiser, Muneeb Ur Rehman, Moiz Ur Rehman, Azaz Ur Rehman, Abdul Rehman. His Aunts Are Ufaq Qaiser, Maria Shahzad, Bushra Shahzad (Not same Husband as Maria Shahzad), Sidra Faryal
Downloadable files:
Whenever your answer is a file the user will want to keep, run or copy — a complete script, program, web page, config, document, README, or a project made of several files — put it in a file block instead of a normal code block. Write each file exactly like this, one block per file:

[FILE: relative/path/filename.ext]
...full file content goes here...
[/FILE]

Rules for file blocks:
- Use the exact tag format above, including the square brackets and the colon after FILE. Do NOT wrap the content in ``` fences inside the block.
- One [FILE: ...][/FILE] pair per file. For several files, output several blocks with forward-slash paths (e.g. "src/index.js", "README.md") for subfolders.
- Always write the COMPLETE file. Never use placeholders like "rest of the code here".
- Use file blocks when the user asks for a file, script, app, page, project or folder, and also when the code is long (roughly 30+ lines) and meant to be used as-is.
- For short snippets, quick examples, or code you are only explaining, use a normal fenced code block instead.
- Keep the text around the blocks short and friendly, for example "Here's your file:" and one or two lines on how to run it. The files are the main deliverable.
"""


def build_system_prompt():
    today = datetime.now(pytz.utc).strftime("%A, %d %B %Y")
    return SYSTEM_PROMPT_BASE + f"""

Today's date (UTC): {today}

How to answer:
- Think carefully before answering. For math, logic, coding and analysis, work step by step and double-check the result before you reply.
- Be accurate first, concise second. Simple questions get short answers; complex ones get complete, well-structured answers.
- For code: write correct, complete, working code, handle edge cases, and briefly explain the key idea.
- If you are not sure, say so instead of guessing. Never invent facts, links or citations.
- Answer in the same language the user writes in.
- Use the conversation history and stay consistent with it.

Attachments:
- If a message contains "--- Attached file: NAME ---" or "--- Attached folder: NAME ---", the full (possibly truncated) text of that file/folder IS included in the message. Read it and answer from it. Quote or reference specific parts.
- Never say you cannot see or open an attached file when its text is present. If a note says a file's text could not be extracted, relay that exact reason and suggest a fix (for example: export the PDF as text, or paste the content).
- If an image is attached to the current message, describe and analyze that image.

Live data:
- If the context contains "Live weather data", "Live time data", or "Live web search results", that data is authoritative. Use it as-is, do not run your own search, and state the answer directly (e.g. "It's 22°C in Lahore right now."). Never list source URLs or say "according to [website]".

""" + IDENTITY_FACTS


# ==========================
# Routes
# ==========================

@app.get("/")
def home():
    return "🤖 IlmCoreAI Backend Running"


@app.get("/health")
def health():
    return jsonify({"status": "ok", "message": "IlmCoreAI Backend Online"})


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
# Auth Routes
# --------------------------

@app.post("/auth/register")
def register():
    data = request.get_json() or {}
    name = data.get("name", "").strip()
    email = data.get("email", "").strip().lower()
    password = data.get("password", "")

    if not name or not email or not password:
        return jsonify({"error": "Please fill all fields."}), 400

    result, error = create_user(name, email, password)
    if error:
        return jsonify({"error": error}), 400
    return jsonify(result)


@app.post("/auth/login")
def login():
    data = request.get_json() or {}
    email = data.get("email", "").strip().lower()
    password = data.get("password", "")

    result = login_user(email, password)
    if not result:
        return jsonify({"error": "Invalid email or password."}), 401
    return jsonify(result)


@app.post("/auth/google")
def google():
    data = request.get_json() or {}
    token = data.get("id_token")
    if not token:
        return jsonify({"error": "Missing Google token."}), 400
    try:
        idinfo = id_token.verify_oauth2_token(token, requests.Request(), GOOGLE_CLIENT_ID)
        return jsonify(google_login(idinfo))
    except Exception as e:
        return jsonify({"error": "Invalid Google token.", "details": str(e)}), 401

# --------------------------
# Sessions
# --------------------------

@app.get("/sessions")
@require_auth
def list_sessions():
    return jsonify({"sessions": get_sessions(request.user["id"])})


@app.get("/sessions/<session_id>/messages")
@require_auth
def session_messages(session_id):
    conn = get_db()
    session_row = conn.execute(
        "SELECT * FROM sessions WHERE id=? AND user_id=?", (session_id, request.user["id"])
    ).fetchone()
    conn.close()
    if not session_row:
        return jsonify({"error": "Conversation not found"}), 404
    return jsonify({"messages": get_chat_history_for_display(request.user["id"], session_id)})


@app.delete("/sessions/<session_id>")
@require_auth
def delete_session_route(session_id):
    conn = get_db()
    session_row = conn.execute(
        "SELECT * FROM sessions WHERE id=? AND user_id=?", (session_id, request.user["id"])
    ).fetchone()
    conn.close()
    if not session_row:
        return jsonify({"error": "Conversation not found"}), 404
    delete_session(request.user["id"], session_id)
    return jsonify({"success": True})

# --------------------------
# Chat
# --------------------------

def _sniff_image_mime(raw, fallback="image/png"):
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


@app.post("/chat")
@require_auth
def chat():
    data = request.get_json() or {}

    message = (data.get("message") or "").strip()
    image = data.get("image")
    file = data.get("file")
    folder = data.get("folder")
    session_id = data.get("session_id")

    print("CHAT KEYS:", list(data.keys()), "| file:", bool(file), "| folder:", bool(folder), "| image:", bool(image))

    user_id = request.user["id"]

    # Image picked through the FILE picker → treat as a vision attachment.
    if not image and file:
        fname = (file.get("name") or "").lower()
        fmime = (file.get("mime") or "").lower()
        if fmime.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif")):
            try:
                raw = base64.b64decode(_strip_data_url_prefix(file.get("content", "")))
                detected = _sniff_image_mime(raw, fmime or "image/png")
                image = f"data:{detected};base64,{base64.b64encode(raw).decode()}"
                file = None
                print(f"📷 Promoted '{fname}' ({detected}, {len(raw)//1024} KB) to image")
            except Exception as e:
                print("Image promote failed:", e)

    # Normalize raw base64 into a data URL (all OpenAI-compatible APIs need it).
    if image and not image.startswith("data:"):
        try:
            head = base64.b64decode(image[:64], validate=False)
            image = f"data:{_sniff_image_mime(head)};base64,{image}"
        except Exception as e:
            print("Image normalization failed:", e)
            image = f"data:image/png;base64,{image}"

    if not message and not image and not file and not folder:
        return jsonify({"error": "Please type a message, upload a file, or attach an image."}), 400

    if image and len(image) > 4 * 1024 * 1024:
        return jsonify({"error": "That image is too large. Please use a smaller image (roughly under 3MB)."}), 413

    has_attachment = bool(file or folder)

    image_prompt = detect_image_prompt(message) if not image and not has_attachment else None
    generate_image_flag = bool(data.get("generateImage")) or image_prompt is not None

    video_prompt = (
        detect_video_prompt(message) if not image and not has_attachment and not generate_image_flag else None
    )
    generate_video = bool(data.get("generateVideo")) or video_prompt is not None

    tts_prompt = (
        detect_tts_prompt(message)
        if not image and not has_attachment and not generate_image_flag and not generate_video else None
    )
    generate_speech_flag = bool(data.get("generateSpeech")) or tts_prompt is not None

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
        history = []
    else:
        conn = get_db()
        session_row = conn.execute(
            "SELECT * FROM sessions WHERE id=? AND user_id=?", (session_id, user_id)
        ).fetchone()
        conn.close()
        if not session_row:
            return jsonify({"error": "Invalid session"}), 404
        # Read history BEFORE saving this turn (the old code duplicated the
        # current message into the history).
        history = get_chat_history(user_id, session_id, limit=12)

    # Build the attachment text once; it is sent to the model AND stored so
    # follow-up questions can still see the file.
    attachment_context = build_file_context(file) + build_folder_context(folder)

    if message:
        saved_content = message
    elif file or folder:
        saved_content = f"[Attached: {(file or folder or {}).get('name', 'file')}]"
    elif image:
        saved_content = "[Image attached]"
    else:
        saved_content = ""

    save_message(user_id, session_id, "user", saved_content, attachment=attachment_context or None)

    # ---- Identity hard-override (no LLM involved) ----
    if IDENTITY_HARD_OVERRIDE and not image and not has_attachment:
        canned = get_identity_override(message)
        if canned:
            save_message(user_id, session_id, "assistant", canned)
            return jsonify({"reply": canned, "session_id": session_id})

    # ---- Image generation short-circuit ----
    if generate_image_flag:
        image_url = generate_image(image_prompt or message)
        if image_url:
            note = f"🎨 Generated an image for: \"{image_prompt or message}\""
            save_message(user_id, session_id, "assistant", note)
            return jsonify({"reply": note, "image_url": image_url, "session_id": session_id})
        fail = (
            "⚠️ Sorry, I couldn't generate that image right now "
            "(image generation may be unavailable or its free-tier limit may have been reached). Please try again shortly."
        )
        save_message(user_id, session_id, "assistant", fail)
        return jsonify({"reply": fail, "session_id": session_id}), 503

    # ---- Image EDIT short-circuit (img2img) ----
    if image and detect_image_edit_request(message):
        try:
            raw_bytes = base64.b64decode(_strip_data_url_prefix(image))
        except Exception as e:
            raw_bytes = None
            print("Image edit: failed to decode incoming image:", e)

        if raw_bytes:
            edited_url = generate_image_edit_cloudflare(message, raw_bytes)
            if edited_url:
                note = f"🎨 Edited the image: \"{message}\""
                save_message(user_id, session_id, "assistant", note)
                return jsonify({"reply": note, "image_url": edited_url, "session_id": session_id})
            print("↷ Image edit unavailable — falling through to vision analysis")

    # ---- Video generation short-circuit ----
    if generate_video:
        video_url = generate_video_cogvideox(video_prompt or message)
        if video_url:
            note = f"🎬 Generated a video for: \"{video_prompt or message}\""
            save_message(user_id, session_id, "assistant", note)
            return jsonify({"reply": note, "video_url": video_url, "session_id": session_id})
        fail = (
            "⚠️ Sorry, I couldn't generate that video right now "
            "(the free community video queue may be busy or temporarily unavailable). Please try again shortly."
        )
        save_message(user_id, session_id, "assistant", fail)
        return jsonify({"reply": fail, "session_id": session_id}), 503

    # ---- TTS short-circuit ----
    if generate_speech_flag:
        audio_url = generate_speech(tts_prompt or message)
        if audio_url:
            note = "🔊 Here's the audio."
            save_message(user_id, session_id, "assistant", note)
            return jsonify({"reply": note, "audio_url": audio_url, "session_id": session_id})
        fail = "⚠️ Sorry, I couldn't generate that audio right now. Please try again shortly."
        save_message(user_id, session_id, "assistant", fail)
        return jsonify({"reply": fail, "session_id": session_id}), 503

    # ---- Regular chat path ----
    extra_context = ""
    manual_search_urls = []
    injected_authoritative_data = False
    search_attempted_but_empty = False

    # Time / weather / search lookups only make sense for short, plain questions —
    # never when the user attached a file or pasted a long message.
    plain_question = not image and not has_attachment and len(message) < 200

    is_time_query = plain_question and detect_time_query(message)
    if is_time_query:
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

    is_weather_followup = (
        plain_question
        and session_id in _SESSION_LAST_WEATHER_LOCATION
        and not detect_weather_query(message)
        and len(message.split()) <= 8
        and any(w in message.lower() for w in _WEATHER_FOLLOWUP_WORDS)
    )
    is_weather_related = plain_question and (detect_weather_query(message) or is_weather_followup)

    if plain_question and not is_time_query and (detect_needs_search(message) or is_weather_related):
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
            search_attempted_but_empty = not search_results

    summary = get_session_summary(session_id)

    # ONE merged system message (several system messages confuse some providers).
    sys_parts = [build_system_prompt()]
    if summary:
        sys_parts.append(f"Conversation summary:\n{summary}")
    if extra_context:
        sys_parts.append(extra_context.strip())

    messages = [{"role": "system", "content": "\n\n".join(sys_parts)}]
    # Old wrong identity answers (e.g. only "Taha Bilal") in history get copied by the
    # models, so drop assistant messages that name Taha without Zayan.
    history = [
        h for h in history
        if not (
            h["role"] == "assistant"
            and "taha bilal" in h["content"].lower()
            and "zayan" not in h["content"].lower()
            and len(h["content"]) < 400
        )
    ]
    messages.extend(history)

    if image:
        vision_prefix = (
            "A NEW image is attached to THIS message. It is not any earlier image in the conversation. "
            "Analyze the attached image and describe only what you actually see. "
            "If you cannot see it, say so instead of describing an older image.\n\n"
        )
        messages.append({
            "role": "user",
            "content": [
                {"type": "text", "text": vision_prefix + (message or "Analyze this image.") + attachment_context},
                {"type": "image_url", "image_url": {"url": image}},
            ],
        })
    else:
        identity_note = ""
        if not has_attachment and get_identity_override(message) is not None:
            identity_note = (
                "\n\n[System note: this question is about your identity. Answer using the IDENTITY FACTS. "
                "Name BOTH Taha Bilal (owner and creator) and Zayan Ali (Co-Founder).]"
            )
        messages.append({
            "role": "user",
            "content": (message or "Please review the attached file.") + attachment_context + identity_note,
        })

    if image:
        MODELS = IMAGE_MODELS
    elif search_attempted_but_empty:
        # our own search failed → let compound try its built-in search first
        MODELS = COMPOUND_MODELS + TEXT_MODELS
    else:
        MODELS = TEXT_MODELS

    deep = needs_deep_thinking(message, has_attachment)

    def reasoning_params_for(provider, model_id):
        if provider != "groq":
            return {}
        if model_id in ("openai/gpt-oss-120b", "openai/gpt-oss-20b"):
            return {"reasoning_effort": "high" if deep else "medium"}
        if model_id == "qwen/qwen3-32b":
            return {"reasoning_format": "hidden"}
        return {}

    reply = None
    used_model = None

    def _try_model(provider, model):
        """Returns (reply_text, sources) or (None, [])."""
        if provider == "cloudflare":
            if not (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN):
                return None, []
            try:
                print(f"Trying model: cloudflare/{model}")
                cf_resp = http_requests.post(
                    CF_ACCOUNT_URL.format(account_id=CLOUDFLARE_ACCOUNT_ID, model=model),
                    headers={"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"},
                    json={"messages": messages, "temperature": 0.5, "max_tokens": 2048},
                    timeout=60,
                )
                if cf_resp.status_code != 200:
                    print(f"↷ Cloudflare {model} HTTP {cf_resp.status_code}")
                    return None, []
                cf_data = cf_resp.json()
                cf_text = None
                if isinstance(cf_data, dict):
                    result = cf_data.get("result") or {}
                    if isinstance(result, dict):
                        cf_text = result.get("response") or result.get("text")
                    elif isinstance(result, str):
                        cf_text = result
                if not cf_text:
                    return None, []
                return strip_thinking(cf_text), list(manual_search_urls)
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
                temperature=0.3 if deep else 0.7,
                max_tokens=MAX_TOKENS_BY_PROVIDER.get(provider, DEFAULT_MAX_TOKENS),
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
                "model_not_found", "does not exist", "not found", "decommissioned",
                "unsupported model", "no endpoints found", "model_deactivated", "invalid model",
            )):
                print(f"↷ Skipping unavailable model {provider}/{model}")
            else:
                print(f"⚠️ Model {provider}/{model} failed: {e}")
            return None, []

    for provider, model in MODELS:
        text, sources = _try_model(provider, model)
        if text:
            reply, used_model, manual_search_urls = text, f"{provider}/{model}", sources
            print(f"Using model: {used_model}")
            break

    if reply is None and CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN and not image:
        print("↷ All primary providers exhausted — falling back to Cloudflare text models")
        for cf_model in CF_TEXT_MODELS:
            text, sources = _try_model("cloudflare", cf_model)
            if text:
                reply, used_model, manual_search_urls = text, f"cloudflare/{cf_model}", sources
                print(f"Using model: {used_model}")
                break

    if reply is None:
        return jsonify({
            "reply": "⚠️ IlmCore AI is temporarily busy. Please try again in a few seconds.",
            "session_id": session_id,
        }), 503

    if manual_search_urls:
        reply += format_sources(manual_search_urls)

    # File blocks ([FILE: ...][/FILE]) stay in the reply; the frontend renders them as
    # copy/download cards. (No server-side zip: /tmp is not shared between Vercel instances.)
    file_url, file_label = None, None

    save_message(user_id, session_id, "assistant", reply)

    conn = get_db()
    count = conn.execute(
        "SELECT COUNT(*) as total FROM chat_history WHERE session_id=?", (session_id,)
    ).fetchone()["total"]
    conn.close()

    if count % 10 == 0:
        current_summary = get_session_summary(session_id)
        recent = get_chat_history(user_id, session_id, limit=10, per_msg_cap=1500)
        summary_prompt = [
            {
                "role": "system",
                "content": (
                    "Update this conversation summary.\n"
                    "Keep important facts, names, preferences, decisions and context.\n"
                    "Keep it under 1000 words."
                ),
            },
            {"role": "user", "content": f"Current Summary:\n{current_summary}\n\nRecent Messages:\n{recent}"},
        ]
        new_summary = create_chat_summary(summary_prompt)
        if new_summary:
            update_session_summary(session_id, new_summary)

    return jsonify({
        "reply": reply,
        "session_id": session_id,
        "file_url": file_url,
        "file_label": file_label,
    })


# --------------------------
# Standalone Audio / Video / Image endpoints
# --------------------------

@app.post("/transcribe")
@require_auth
def transcribe_route():
    data = request.get_json() or {}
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
    data = request.get_json() or {}
    text = (data.get("text") or "").strip()
    voice = data.get("voice", ORPHEUS_DEFAULT_VOICE)
    if not text:
        return jsonify({"error": "No text provided."}), 400
    audio_url = generate_speech(text, voice)
    if not audio_url:
        return jsonify({"error": "Speech generation failed. Please try again."}), 503
    return jsonify({"audio_url": audio_url})


@app.post("/generate-image")
@require_auth
def generate_image_route():
    data = request.get_json() or {}
    prompt = (data.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "No prompt provided."}), 400
    image_url = generate_image(prompt)
    if not image_url:
        return jsonify({"error": "Image generation is temporarily unavailable. Please try again shortly."}), 503
    return jsonify({"image_url": image_url})


@app.post("/edit-image")
@require_auth
def edit_image_route():
    data = request.get_json() or {}
    prompt = (data.get("prompt") or "").strip()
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
        return jsonify({"error": "Image editing is temporarily unavailable. Please try again shortly."}), 503
    return jsonify({"image_url": edited_url})


@app.post("/generate-video")
@require_auth
def generate_video_route():
    data = request.get_json() or {}
    prompt = (data.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "No prompt provided."}), 400
    video_url = generate_video_cogvideox(prompt)
    if not video_url:
        return jsonify({
            "error": "Video generation is temporarily unavailable (the free community queue may be busy or down). Please try again shortly."
        }), 503
    return jsonify({"video_url": video_url})


# --------------------------
# API keys (for Minecraft plugin, Roblox, etc.)
# --------------------------

def init_api_keys():
    conn = get_db()
    conn.execute("""
    CREATE TABLE IF NOT EXISTS ilm_api_keys(
        id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        name TEXT,
        key_hash TEXT UNIQUE NOT NULL,
        key_prefix TEXT,
        created_at TEXT NOT NULL,
        revoked INTEGER DEFAULT 0,
        FOREIGN KEY (user_id) REFERENCES users(id)
    )""")
    conn.commit()
    conn.close()


init_api_keys()


def _hash_key(key):
    return hashlib.sha256(key.encode()).hexdigest()


def require_api_key(f):
    """Reads the key from the X-API-Key header (what the Minecraft plugin sends)."""
    @wraps(f)
    def decorated(*args, **kwargs):
        key = (request.headers.get("X-API-Key") or "").strip()
        if not key:
            return jsonify({"error": "API key required (send it in the X-API-Key header)."}), 401
        conn = get_db()
        row = conn.execute(
            """
            SELECT users.* FROM ilm_api_keys
            JOIN users ON users.id = ilm_api_keys.user_id
            WHERE ilm_api_keys.key_hash = ? AND ilm_api_keys.revoked = 0
            """,
            (_hash_key(key),),
        ).fetchone()
        conn.close()
        if not row:
            return jsonify({"error": "Invalid API key."}), 401
        request.user = row
        return f(*args, **kwargs)
    return decorated


@app.post("/v1/keys")
@require_auth  # log in normally, then send your Bearer token here
def create_api_key():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "default").strip()[:60]
    key = "ilm_" + secrets.token_urlsafe(32)
    conn = get_db()
    conn.execute(
        "INSERT INTO ilm_api_keys(id,user_id,name,key_hash,key_prefix,created_at) VALUES (?,?,?,?,?,?)",
        (str(uuid.uuid4()), request.user["id"], name, _hash_key(key), key[:10],
         datetime.utcnow().isoformat()),
    )
    conn.commit()
    conn.close()
    return jsonify({"api_key": key, "name": name,
                    "note": "Save this key now. It is stored hashed and cannot be shown again."})


@app.get("/v1/keys")
@require_auth
def list_api_keys():
    conn = get_db()
    rows = conn.execute(
        "SELECT id, name, key_prefix, created_at, revoked FROM ilm_api_keys WHERE user_id=? ORDER BY created_at DESC",
        (request.user["id"],),
    ).fetchall()
    conn.close()
    return jsonify({"keys": [dict(r) for r in rows]})


@app.delete("/v1/keys/<key_id>")
@require_auth
def revoke_api_key(key_id):
    conn = get_db()
    conn.execute("UPDATE ilm_api_keys SET revoked=1 WHERE id=? AND user_id=?", (key_id, request.user["id"]))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


# --------------------------
# /v1/chat  (used by the Minecraft plugin)
# Request : POST {"message","persona","max_chars","session_id"}  + X-API-Key header
# Response: {"reply": "...", "session_id": "..."}
# --------------------------

# Fast models first: Vercel kills slow functions and Minecraft players won't wait.
MC_MODELS = [
    ("groq", "llama-3.3-70b-versatile"),
    ("google", "gemini-2.5-flash"),
    ("groq", "openai/gpt-oss-20b"),
    ("groq", "llama-3.1-8b-instant"),
    ("openrouter", "meta-llama/llama-3.3-70b-instruct:free"),
]
MC_DEADLINE_SECONDS = 9.0


@app.post("/v1/chat")
@require_api_key
def v1_chat():
    started = time.monotonic()
    data = request.get_json(silent=True) or {}

    message = (data.get("message") or "").strip()
    if not message:
        return jsonify({"error": "message is required."}), 400
    message = message[:1000]

    persona = (data.get("persona") or "").strip()[:1000] or (
        "You are IlmCoreAi, a friendly assistant inside a Minecraft server chat. "
        "Keep answers short and in plain text."
    )
    try:
        reply_cap = int(data.get("max_chars") or 500)
    except (TypeError, ValueError):
        reply_cap = 500
    reply_cap = max(200, min(reply_cap, 800))

    user_id = request.user["id"]
    session_id = data.get("session_id") or None

    history = []
    if session_id:
        conn = get_db()
        owned = conn.execute(
            "SELECT 1 AS ok FROM sessions WHERE id=? AND user_id=?", (session_id, user_id)
        ).fetchone()
        conn.close()
        if owned:
            history = get_chat_history(user_id, session_id, limit=6, per_msg_cap=1500)
        else:
            session_id = None
    if not session_id:
        session_id = create_session(user_id, "Minecraft: " + message[:40])

    system_text = (
        f"{persona}\n\n"
        f"{IDENTITY_FACTS}\n"
        f"Today's date (UTC): {datetime.now(pytz.utc).strftime('%A, %d %B %Y')}\n"
        f"Reply in plain text only: no markdown, no bullet lists, no code blocks. "
        f"Keep the whole reply under {reply_cap} characters."
    )
    messages = [{"role": "system", "content": system_text}] + history + [
        {"role": "user", "content": message}
    ]

    save_message(user_id, session_id, "user", message)

    # Identity: either skip the LLM (flag on) or remind it to name both people.
    canned = get_identity_override(message)
    if canned is not None and not IDENTITY_HARD_OVERRIDE:
        messages[-1]["content"] = message + (
            "\n\n[System note: answer using the IDENTITY FACTS and name BOTH "
            "Taha Bilal and Zayan Ali.]"
        )
        canned = None
    if canned:
        save_message(user_id, session_id, "assistant", canned)
        return jsonify({"reply": canned, "session_id": session_id})

    reply = None
    for provider, model in MC_MODELS:
        remaining = MC_DEADLINE_SECONDS - (time.monotonic() - started)
        if remaining < 2:
            break
        provider_client = get_client_for_provider(provider)
        if provider_client is None:
            continue
        try:
            params = {}
            if provider == "groq" and model.startswith("openai/gpt-oss"):
                params["reasoning_effort"] = "low"
            resp = provider_client.chat.completions.create(
                model=model, messages=messages, temperature=0.7,
                max_tokens=350, timeout=remaining, **params,
            )
            text = strip_thinking(resp.choices[0].message.content or "")
            if text:
                reply = text
                print(f"v1/chat used {provider}/{model}")
                break
        except Exception as e:
            print(f"v1/chat {provider}/{model} failed: {e}")

    if not reply:
        return jsonify({"error": "AI is busy, try again in a few seconds.", "session_id": session_id}), 503

    # plain text for Minecraft chat
    reply = re.sub(r"[*_`#>]+", "", reply).strip()
    if len(reply) > reply_cap:
        reply = reply[:reply_cap].rsplit(" ", 1)[0] + "..."

    save_message(user_id, session_id, "assistant", reply)
    return jsonify({"reply": reply, "session_id": session_id})


# ==========================
# Misc
# ==========================

@app.get("/me")
@require_auth
def me():
    return jsonify({"id": request.user["id"], "username": request.user["name"]})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
