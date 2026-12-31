"""Daily model catalogue refresh for IlmCoreAI (Vercel cron, see vercel.json).

Once a day /cron/update-models:
  1. asks each provider which models it serves right now,
  2. hides built-in models that are no longer listed,
  3. adds new free chat models from every provider we have a key for.

How "free" is decided:
  openrouter, together  the price in the model list is zero
  zai                   marked Free on Z.ai's official pricing page
  groq, nvidia, mistral, cloudflare   every chat model, ASSUMING the account is on the free plan
  google                Flash, Flash-Lite and Gemma only, assuming billing is off
Except on OpenRouter, a new model must also answer a test request with our key.

Vercel's filesystem is read-only, so results are stored in Postgres instead of editing
main.py. A provider that fails or returns a suspicious answer keeps its previous state.
"""
import hmac
import json
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor

import requests
from flask import jsonify, request

TABLE = "public.ilm_model_catalog"       # new free models
LIVE_TABLE = "public.ilm_model_live"     # per provider: every model id it currently lists

# provider -> (model list URL, API key env names). Only these lists are trusted to HIDE models.
PROVIDERS = {
    "openrouter": ("https://openrouter.ai/api/v1/models", ()),
    "groq": ("https://api.groq.com/openai/v1/models", ("GROQ_API_KEY",)),
    "google": ("https://generativelanguage.googleapis.com/v1beta/openai/models", ("GOOGLE_API_KEY", "GEMINI_API_KEY")),
    "nvidia": ("https://integrate.api.nvidia.com/v1/models", ("NVIDIA_API_KEY", "NVIDIA_NIM_API_KEY")),
    "mistral": ("https://api.mistral.ai/v1/models", ("MISTRAL_API_KEY",)),
}

# Not general chat models.
NOT_CHAT = re.compile(
    r"guard|safe|moderat|embed|rerank|retriev|reward|toolcall|decider|clef|clairic|whisper|tts|orpheus|audio|speech|"
    r"voice|voxtral|transcri|translat|ocr|parse|image|flux|diffusion|video|music|lyria|veo|clip|pii|"
    r"live|robotics|computer-use|banana", re.IGNORECASE)

ZAI_PRICING_URL = "https://docs.z.ai/guides/overview/pricing.md"
MAX_TESTS_PER_RUN = 40  # keeps the run well inside the 300 s limit; the rest are tested on later days


def _key(*names):
    value = next((os.getenv(n) for n in names if os.getenv(n)), None)
    return value.strip() if value else None


def _get_json(url, key=None):
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    response = requests.get(url, headers=headers, timeout=20)
    response.raise_for_status()
    return response.json()


def _fetch(url, key_names):
    """Return the provider's model records, or None when no key is configured."""
    key = _key(*key_names)
    if key_names and not key:
        return None
    return _get_json(url, key).get("data") or []


def _model_id(item):
    return str(item.get("id") or "").strip().removeprefix("models/")


def _is_zero(price):
    try:
        return float(price) == 0
    except (TypeError, ValueError):
        return False


def free_chat_models(records):
    """[(model_id, supports_vision)] for OpenRouter free text chat models."""
    found = []
    for item in records:
        model_id = _model_id(item)
        price = item.get("pricing") or {}
        free = model_id.endswith(":free") or (_is_zero(price.get("prompt")) and _is_zero(price.get("completion")))
        if not free or model_id.startswith("~") or NOT_CHAT.search(model_id):
            continue
        arch = item.get("architecture") or {}
        inputs = arch.get("input_modalities") or []
        outputs = arch.get("output_modalities") or []
        if "text" not in inputs or outputs != ["text"]:
            continue
        found.append((model_id, "image" in inputs))
    return found


def zai_free_models():
    """Text/vision model ids whose input and output are both "Free" on Z.ai's pricing page."""
    response = requests.get(ZAI_PRICING_URL, timeout=20)
    response.raise_for_status()
    found = []
    for line in response.text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 5 and cells[0].upper().startswith("GLM") and cells[1] == "Free" and cells[4] == "Free":
            found.append(cells[0].lower())
    if not found:
        raise RuntimeError("no free models found on the pricing page")
    return [m for m in found if not NOT_CHAT.search(m)]


def together_free_models(key):
    records = _get_json("https://api.together.xyz/v1/models", key)
    records = records if isinstance(records, list) else records.get("data") or []
    return [
        _model_id(r) for r in records
        if r.get("type") == "chat" and _is_zero((r.get("pricing") or {}).get("input"))
        and _is_zero((r.get("pricing") or {}).get("output")) and not NOT_CHAT.search(_model_id(r))
    ]


def cloudflare_models(account, token):
    url = (f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/models/search"
           "?task=Text%20Generation&per_page=100")
    names = [str(r.get("name") or "") for r in _get_json(url, token).get("result") or []]
    return [n for n in names if n and not NOT_CHAT.search(n)]


def answers(base_url, key, model_id):
    """True only if the model really replies to our key."""
    try:
        response = requests.post(
            base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": model_id, "messages": [{"role": "user", "content": "Say OK"}], "max_tokens": 16},
            timeout=20,
        )
        return response.status_code == 200 and bool(response.json().get("choices"))
    except Exception:
        return False


def chat_endpoints():
    """provider -> (OpenAI-compatible base URL, key) for providers that need a test request."""
    account = _key("CLOUDFLARE_ACCOUNT_ID")
    found = {
        "groq": ("https://api.groq.com/openai/v1", _key("GROQ_API_KEY")),
        "google": ("https://generativelanguage.googleapis.com/v1beta/openai", _key("GOOGLE_API_KEY")),
        "nvidia": ("https://integrate.api.nvidia.com/v1", _key("NVIDIA_API_KEY", "NVIDIA_NIM_API_KEY")),
        "mistral": ("https://api.mistral.ai/v1", _key("MISTRAL_API_KEY")),
        "zai": ("https://api.z.ai/api/paas/v4", _key("ZAI_API_KEY", "ZHIPU_API_KEY", "GLM_API_KEY")),
        "together": ("https://api.together.xyz/v1", _key("TOGETHER_API_KEY")),
        "cloudflare": (f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1",
                       _key("CLOUDFLARE_API_TOKEN") if account else None),
    }
    return {p: (url, key) for p, (url, key) in found.items() if key}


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
        live, free, report, candidates = {}, [], {}, {}
        endpoints = chat_endpoints()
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
                if provider in endpoints:
                    candidates[provider] = [
                        m for m in ids if not NOT_CHAT.search(m)
                        and (provider != "google" or re.search(r"flash|gemma", m))
                    ]
            except Exception as exc:
                app.logger.exception("Model list refresh failed for %s", provider)
                report[provider] = f"failed, previous list kept: {type(exc).__name__}"

        extra_sources = {
            "zai": lambda: zai_free_models(),
            "together": lambda: together_free_models(endpoints["together"][1]),
            "cloudflare": lambda: cloudflare_models(_key("CLOUDFLARE_ACCOUNT_ID"), endpoints["cloudflare"][1]),
        }
        for provider, source in extra_sources.items():
            if provider not in endpoints:
                report[provider] = "skipped: no API key"
                continue
            try:
                candidates[provider] = source()
                report[provider] = f"{len(candidates[provider])} free candidates"
            except Exception as exc:
                app.logger.exception("Model list refresh failed for %s", provider)
                report[provider] = f"failed, previous list kept: {type(exc).__name__}"

        if not live and not candidates:
            raise RuntimeError(f"No provider could be checked: {report}")

        with get_db() as conn:
            ensure_tables(conn)
            for provider, ids in live.items():
                conn.execute(
                    f"""INSERT INTO {LIVE_TABLE} (provider, model_ids, updated_at) VALUES (?, ?, now())
                        ON CONFLICT (provider) DO UPDATE SET model_ids = EXCLUDED.model_ids, updated_at = now()""",
                    (provider, json.dumps(ids)),
                )
            saved = {(r["provider"], r["model_id"]) for r in
                     conn.execute(f"SELECT provider, model_id FROM {TABLE}").fetchall()}
            conn.commit()

        built_in = {tuple(item) for name in ("TEXT_MODELS", "IMAGE_MODELS")
                    for item in (base.get(name) or g.get(name) or [])}
        untested = [(p, m) for p, ids in candidates.items() for m in ids
                    if (p, m) not in saved and (p, m) not in built_in]
        batch = random.sample(untested, min(len(untested), MAX_TESTS_PER_RUN))
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda pm: answers(*endpoints[pm[0]], pm[1]), batch))
        passed = [pm for pm, ok in zip(batch, results) if ok]

        with get_db() as conn:
            rows = [("openrouter", m, vision, "openrouter_free_api") for m, vision in free]
            for provider, ids in candidates.items():
                keep = {m for p, m in saved if p == provider and m in ids}
                keep |= {m for p, m in passed if p == provider}
                conn.execute(f"DELETE FROM {TABLE} WHERE provider = ?", (provider,))
                vision = provider == "zai"
                rows += [(provider, m, vision and bool(re.search(r"\dv", m)), "tested") for m in sorted(keep)]
            if free:
                conn.execute(f"DELETE FROM {TABLE} WHERE provider = ?", ("openrouter",))
            for row in rows:
                conn.execute(
                    f"""INSERT INTO {TABLE} (provider, model_id, supports_vision, source, updated_at)
                        VALUES (?, ?, ?, ?, now())""", row)
            conn.commit()

        removed = {}
        for name in ("TEXT_MODELS", "IMAGE_MODELS", "MC_MODELS"):
            chain = base.get(name) or g.get(name) or []
            kept = set(filter_chain(chain, {p: set(ids) for p, ids in live.items()}))
            removed.update({f"{p}/{m}": True for p, m in chain if (p, m) not in kept})
        cache["expires"] = 0
        return {"providers": report, "free_models": len(rows), "newly_added": sorted(f"{p}/{m}" for p, m in passed),
                "waiting_for_test": len(untested) - len(batch), "hidden": sorted(removed)}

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
                    free = conn.execute(f"SELECT provider, model_id, supports_vision FROM {TABLE}").fetchall()
                    live = conn.execute(f"SELECT provider, model_ids FROM {LIVE_TABLE}").fetchall()
                    conn.commit()
                cache["free"] = sorted((row["provider"], row["model_id"], bool(row["supports_vision"])) for row in free)
                cache["live"] = {row["provider"]: set(json.loads(row["model_ids"])) for row in live}
            except Exception:
                app.logger.exception("Could not load saved model catalogue; using what is already loaded")
            cache["expires"] = now + 300

        usable = [(p, m, v) for p, m, v in cache["free"] if g["get_client_for_provider"](p) is not None]
        text_new = [(p, m) for p, m, _ in usable]
        extra = {
            "TEXT_MODELS": text_new,
            "IMAGE_MODELS": [(p, m) for p, m, vision in usable if vision],
            "MC_MODELS": [item for item in text_new if item[0] == "openrouter"][:6],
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

    @app.get("/models/catalog")
    def model_catalog():
        """Model ids only (no secrets); scripts/sync_models.py writes them into the code."""
        apply_saved_models()
        return jsonify({"models": [{"provider": p, "model_id": m, "vision": v} for p, m, v in cache["free"]]})
