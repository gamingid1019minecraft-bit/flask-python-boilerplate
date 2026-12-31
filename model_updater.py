"""Daily model catalogue refresh for IlmCoreAI (Vercel cron, see vercel.json).

Once a day /cron/update-models:
  1. asks each provider which models it serves right now,
  2. hides built-in models that are no longer listed,
  3. adds new OpenRouter ":free" chat models (the only list that proves a model is free).

Vercel's filesystem is read-only, so results are stored in Postgres instead of editing
main.py. A provider that fails or returns a suspicious answer keeps its previous state.
"""
import hmac
import json
import os
import re
import time

import requests
from flask import jsonify, request

TABLE = "public.ilm_model_catalog"       # new free models
LIVE_TABLE = "public.ilm_model_live"     # per provider: every model id it currently lists

# provider -> (model list URL, API key env names). Z.ai, Together and Cloudflare are not
# checked: their lists are not a reliable record of what our key can call.
PROVIDERS = {
    "openrouter": ("https://openrouter.ai/api/v1/models", ()),
    "groq": ("https://api.groq.com/openai/v1/models", ("GROQ_API_KEY",)),
    "google": ("https://generativelanguage.googleapis.com/v1beta/openai/models", ("GOOGLE_API_KEY", "GEMINI_API_KEY")),
    "nvidia": ("https://integrate.api.nvidia.com/v1/models", ("NVIDIA_API_KEY", "NVIDIA_NIM_API_KEY")),
    "mistral": ("https://api.mistral.ai/v1/models", ("MISTRAL_API_KEY",)),
}

# Free, but not general chat models.
NOT_CHAT = re.compile(r"guard|safe|moderat|embed|rerank|toolcall|decider|clef|clairic", re.IGNORECASE)


def _fetch(url, key_names):
    """Return the provider's model records, or None when no key is configured."""
    headers = {"Accept": "application/json"}
    if key_names:
        key = next((os.getenv(n) for n in key_names if os.getenv(n)), None)
        if not key:
            return None
        headers["Authorization"] = f"Bearer {key.strip()}"
    response = requests.get(url, headers=headers, timeout=20)
    response.raise_for_status()
    return response.json().get("data") or []


def _model_id(item):
    return str(item.get("id") or "").strip().removeprefix("models/")


def free_chat_models(records):
    """[(model_id, supports_vision)] for OpenRouter free text chat models."""
    found = []
    for item in records:
        model_id = _model_id(item)
        if not model_id.endswith(":free") or model_id.startswith("~") or NOT_CHAT.search(model_id):
            continue
        arch = item.get("architecture") or {}
        inputs = arch.get("input_modalities") or []
        outputs = arch.get("output_modalities") or []
        if "text" not in inputs or "text" not in outputs:
            continue
        found.append((model_id, "image" in inputs))
    return found


def filter_chain(chain, live):
    """Drop entries their provider no longer lists. Providers without a snapshot are kept.
    A snapshot sharing no id with our list is treated as a format change and ignored."""
    trusted = {p for p, ids in live.items() if any(m in ids for prov, m in chain if prov == p)}
    return [(p, m) for p, m in chain if p not in trusted or m in live[p]]


def install_model_updater(g):
    app = g["app"]

    def get_db():
        return g["get_db"]()  # defined later in main.py, so look it up at call time

    def ensure_tables(conn):
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {TABLE} (
                provider TEXT NOT NULL,
                model_id TEXT NOT NULL,
                supports_vision BOOLEAN NOT NULL DEFAULT FALSE,
                source TEXT NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (provider, model_id)
            )
        """)
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {LIVE_TABLE} (
                provider TEXT PRIMARY KEY,
                model_ids TEXT NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        for table in (TABLE, LIVE_TABLE):
            conn.execute(f"GRANT ALL ON {table} TO service_role")
            conn.execute(f"REVOKE ALL ON {table} FROM anon, authenticated")
            conn.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")

    def refresh():
        live, free, report = {}, [], {}
        for provider, (url, key_names) in PROVIDERS.items():
            try:
                records = _fetch(url, key_names)
                if records is None:
                    report[provider] = "skipped: no API key"
                    continue
                ids = sorted({_model_id(item) for item in records} - {""})
                if not ids:
                    raise RuntimeError("empty model list")
                if provider == "openrouter":
                    free = free_chat_models(records)
                    if not free:
                        raise RuntimeError("no free chat models in list")
                live[provider] = ids
                report[provider] = f"{len(ids)} models listed"
            except Exception as exc:
                app.logger.exception("Model list refresh failed for %s", provider)
                report[provider] = f"failed, previous list kept: {type(exc).__name__}"

        if not live:
            raise RuntimeError(f"No provider could be checked: {report}")

        with get_db() as conn:
            ensure_tables(conn)
            for provider, ids in live.items():
                conn.execute(
                    f"""INSERT INTO {LIVE_TABLE} (provider, model_ids, updated_at) VALUES (?, ?, now())
                        ON CONFLICT (provider) DO UPDATE SET model_ids = EXCLUDED.model_ids, updated_at = now()""",
                    (provider, json.dumps(ids)),
                )
            if free:
                conn.execute(f"DELETE FROM {TABLE} WHERE provider = ?", ("openrouter",))
                for model_id, vision in free:
                    conn.execute(
                        f"""INSERT INTO {TABLE} (provider, model_id, supports_vision, source, updated_at)
                            VALUES (?, ?, ?, ?, now())""",
                        ("openrouter", model_id, vision, "openrouter_free_api"),
                    )
            conn.commit()

        removed = {}
        for name in ("TEXT_MODELS", "IMAGE_MODELS", "MC_MODELS"):
            chain = base.get(name) or g.get(name) or []
            kept = set(filter_chain(chain, {p: set(ids) for p, ids in live.items()}))
            removed.update({f"{p}/{m}": True for p, m in chain if (p, m) not in kept})
        cache["expires"] = 0
        return {"providers": report, "free_models": len(free), "hidden": sorted(removed)}

    @app.get("/cron/update-models")
    def update_models_cron():
        secret = os.getenv("CRON_SECRET", "")
        auth = request.headers.get("Authorization", "")
        supplied = auth[7:] if auth.lower().startswith("bearer ") else ""
        if not secret or not hmac.compare_digest(supplied.encode(), secret.encode()):
            return jsonify({"error": "Unauthorized"}), 401
        try:
            result = refresh()
            app.logger.warning("Model catalogue refresh: %s", result)
            return jsonify({"success": True, **result})
        except Exception as exc:
            app.logger.exception("Model catalogue refresh failed")
            return jsonify({"success": False, "error": str(exc)[:240]}), 502

    cache = {"expires": 0, "free": [], "live": {}}
    base = {}  # the built-in lists as written in the code

    def apply_saved_models():
        now = time.time()
        if now >= cache["expires"]:
            try:
                with get_db() as conn:
                    ensure_tables(conn)
                    free = conn.execute(f"SELECT model_id, supports_vision FROM {TABLE} WHERE provider = ?",
                                        ("openrouter",)).fetchall()
                    live = conn.execute(f"SELECT provider, model_ids FROM {LIVE_TABLE}").fetchall()
                    conn.commit()
                cache["free"] = sorted((row["model_id"], row["supports_vision"]) for row in free)
                cache["live"] = {row["provider"]: set(json.loads(row["model_ids"])) for row in live}
            except Exception:
                app.logger.exception("Could not load saved model catalogue; using what is already loaded")
            cache["expires"] = now + 300

        text_new = [("openrouter", m) for m, _ in cache["free"]]
        extra = {
            "TEXT_MODELS": text_new,
            "IMAGE_MODELS": [("openrouter", m) for m, vision in cache["free"] if vision],
            "MC_MODELS": text_new[:6],
        }
        for name, new_models in extra.items():
            if name not in g:
                continue
            original = base.setdefault(name, list(g[name]))
            chain = filter_chain(original, cache["live"])
            chain += [m for m in new_models if m not in original]
            if chain:
                g[name][:] = chain

    g["apply_saved_models"] = apply_saved_models
