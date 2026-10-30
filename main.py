import os
import secrets
import bcrypt as bcrypt_lib
import re
import zipfile
import random
import tempfile
import urllib.parse
import sqlite3
import requests as http_requests
from datetime import datetime
import uuid
import base64
import io
from functools import wraps
import pytz

import psycopg2
import psycopg2.extras

from flask import Flask, request, jsonify, g, send_from_directory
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

if not GOOGLE_CLIENT_ID:
    print("⚠️ GOOGLE_CLIENT_ID not set.")
if not GROQ_API_KEY:
    print("⚠️ GROQ_API_KEY not set.")
if not (SUPABASE_DB_HOST and SUPABASE_DB_USER and SUPABASE_DB_PASSWORD):
    print("⚠️ Supabase Postgres credentials not set — falling back to local SQLite.")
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
            if isinstance(result, dict) and result.get("image"):
                return base64.b64decode(result["image"])
            if isinstance(result, str):
                return base64.b64decode(result)

        return resp.content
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
# Flask
# ==========================

app = Flask(__name__)
CORS(app)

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
- When you use web search (whether from injected results or your own built-in search) to answer a time-sensitive question (weather, news, prices, scores, current officeholders, etc.), state the answer[...] 
- If a system message below contains a block labeled "Live weather data", "Live time data", or "Live web search results", that data is authoritative and MUST be used as-is. Do NOT run your own search,[...]
If someone asks who is in family of Taha Bilal,
reply:

 "In Family of Taha bilal there are 2 sisters Zainah Bilal and Zarmeen, He has 2 brothers Talha Bilal and Tayyab Bilal, His father name is Muhammad Bilal and mother's name is Zoya Bilal

When the user explicitly asks you to create a downloadable file, script, or folder/project of multiple files (e.g. "give me this as a file", "make a folder with these scripts", "create a project I can[...]

[FILE: relative/path/filename.ext]
...full file content goes here...
[/FILE]

Rules for these blocks:
- Use the exact tag format above, including the square brackets and the colon after FILE.
- One [FILE: ...][/FILE] pair per file. For a folder with multiple files, output multiple blocks, using forward-slash paths (e.g. "src/index.js", "README.md") to indicate subfolders.
- Only use this format when the user wants an actual file/folder they can download — for a quick code example or explanation, just use a normal fenced code block instead.
- You can still write a short, friendly sentence before and/or after the blocks (e.g. "Here's your project:"), but keep it brief — the files are the main deliverable.
"""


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


class _SQLiteCursorWrapper:
    def __init__(self, cursor):
        self._cursor = cursor

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is None:
            return None
        if isinstance(row, sqlite3.Row):
            return dict(row)
        cols = [d[0] for d in self._cursor.description] if self._cursor.description else []
        return dict(zip(cols, row)) if cols and row else {}

    def fetchall(self):
        rows = self._cursor.fetchall()
        if not rows:
            return []
        if isinstance(rows[0], sqlite3.Row):
            return [dict(r) for r in rows]
        cols = [d[0] for d in self._cursor.description] if self._cursor.description else []
        return [dict(zip(cols, r)) for r in rows] if cols else []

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

    def close(self):
        self._conn.close()


class _SQLiteConn:
    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        sql2 = sql.replace("%s", "?")
        cursor = self._conn.cursor()
        cursor.execute(sql2, params)
        return _SQLiteCursorWrapper(cursor)

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()


def get_db():
    if not (SUPABASE_DB_HOST and SUPABASE_DB_USER and SUPABASE_DB_PASSWORD):
        sqlite_path = os.path.join(tempfile.gettempdir(), "chatex_sqlite.db")
        print("⚠️ No Supabase Postgres creds found; using local SQLite fallback at:", sqlite_path)
        conn = sqlite3.connect(sqlite_path)
        conn.row_factory = sqlite3.Row
        return _SQLiteConn(conn)

    try:
        pg_conn = psycopg2.connect(
            host=SUPABASE_DB_HOST,
            port=SUPABASE_DB_PORT,
            dbname=SUPABASE_DB_NAME,
            user=SUPABASE_DB_USER,
            password=SUPABASE_DB_PASSWORD,
            sslmode="require",
        )
        return _PGConn(pg_conn)
    except Exception as exc:
        print(f"⚠️ Postgres connect failed: {exc}. Falling back to local SQLite.")
        sqlite_path = os.path.join(tempfile.gettempdir(), "chatex_sqlite.db")
        conn = sqlite3.connect(sqlite_path)
        conn.row_factory = sqlite3.Row
        return _SQLiteConn(conn)


def _sqlite_table_columns(conn, table_name):
    try:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        return {r["name"] for r in rows}
    except Exception:
        return set()


def init_db():
    conn = get_db()

    try:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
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
            user_id INTEGER NOT NULL,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp TEXT NOT NULL
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions(
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            title TEXT,
            summary TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS auth_tokens(
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS api_keys(
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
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

        if hasattr(conn, "_conn") and isinstance(conn._conn, sqlite3.Connection):
            cols = _sqlite_table_columns(conn, "sessions")
            if "summary" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN summary TEXT DEFAULT ''")

        conn.commit()
        return True
    except Exception as exc:
        print("init_db failed:", exc)
        return False
    finally:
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
            "INSERT INTO auth_tokens(token, user_id, created_at) VALUES (%s, %s, %s) ON CONFLICT (token) DO NOTHING",
            (row["token"], row["id"], now)
        )
    conn.commit()
    conn.close()
except Exception as e:
    print("auth_tokens migration failed:", e)

# ==========================
# User Functions
# ==========================
