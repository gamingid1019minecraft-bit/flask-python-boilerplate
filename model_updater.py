"""Daily model catalogue refresh for IlmCoreAI.

Only adds OpenRouter chat models with IDs ending in :free. This is deliberately
conservative: provider model-list APIs usually do not prove that a model is free.
"""
import hmac
import os
import requests
from flask import jsonify, request

TABLE = "public.ilm_model_catalog"


def install_model_updater(g):
    app = g["app"]
    get_db = g["get_db"]

    def ensure_table(conn):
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
        conn.execute(f"GRANT ALL ON {TABLE} TO service_role")
        conn.execute(f"REVOKE ALL ON {TABLE} FROM anon, authenticated")
        conn.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")

    def refresh_openrouter():
        response = requests.get(
            "https://openrouter.ai/api/v1/models",
            headers={"Accept": "application/json"},
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        records = payload.get("data") or []
        discovered = []
        for item in records:
            model_id = str(item.get("id") or "").strip()
            if not model_id.endswith(":free"):
                continue
            arch = item.get("architecture") or {}
            inputs = arch.get("input_modalities") or []
            outputs = arch.get("output_modalities") or []
            modality = str(arch.get("modality") or "").lower()
            if inputs and "text" not in inputs:
                continue
            if outputs and "text" not in outputs:
                continue
            if not inputs and "text" not in modality:
                continue
            supports_vision = "image" in inputs or "image" in modality
            discovered.append((model_id, supports_vision))

        # Never erase the last good catalogue because an upstream API returned an empty list.
        if not discovered:
            raise RuntimeError("OpenRouter returned no verified free chat models; keeping previous catalogue.")

        with get_db() as conn:
            ensure_table(conn)
            conn.execute(f"DELETE FROM {TABLE} WHERE provider = ? AND source = ?", ("openrouter", "openrouter_free_api"))
            for model_id, supports_vision in discovered:
                conn.execute(
                    f"""INSERT INTO {TABLE} (provider, model_id, supports_vision, source, updated_at)
                        VALUES (?, ?, ?, ?, now())
                        ON CONFLICT (provider, model_id) DO UPDATE SET
                            supports_vision = EXCLUDED.supports_vision,
                            source = EXCLUDED.source,
                            updated_at = now()""",
                    ("openrouter", model_id, supports_vision, "openrouter_free_api"),
                )
            conn.commit()
        return {"provider": "openrouter", "models_found": len(discovered),
                "vision_models": sum(1 for _, vision in discovered if vision)}

    @app.get("/cron/update-models")
    def update_models_cron():
        secret = os.getenv("CRON_SECRET", "")
        auth = request.headers.get("Authorization", "")
        supplied = auth[7:] if auth.lower().startswith("bearer ") else ""
        if not secret or not hmac.compare_digest(supplied, secret):
            return jsonify({"error": "Unauthorized"}), 401
        try:
            result = refresh_openrouter()
            return jsonify({"success": True, **result})
        except Exception as exc:
            app.logger.exception("Model catalogue refresh failed")
            return jsonify({"success": False, "error": str(exc)[:240]}), 502

    cache = {"expires": 0, "text": [], "vision": []}

    def apply_saved_models():
        import time
        now = time.time()
        if now < cache["expires"]:
            text_models, vision_models = cache["text"], cache["vision"]
        else:
            text_models, vision_models = [], []
            try:
                with get_db() as conn:
                    ensure_table(conn)
                    rows = conn.execute(
                        f"""SELECT model_id, supports_vision FROM {TABLE}
                            WHERE provider = ? AND source = ?
                            ORDER BY model_id""",
                        ("openrouter", "openrouter_free_api"),
                    ).fetchall()
                text_models = [("openrouter", row["model_id"]) for row in rows]
                vision_models = [("openrouter", row["model_id"]) for row in rows if row["supports_vision"]]
            except Exception:
                app.logger.exception("Could not load saved model catalogue; using built-in model lists")
            cache.update({"expires": now + 300, "text": text_models, "vision": vision_models})

        # Keep built-in fallback order intact; refreshed models are appended after it.
        for item in text_models:
            if item not in g["TEXT_MODELS"]:
                g["TEXT_MODELS"].append(item)
        for item in vision_models:
            if item not in g["IMAGE_MODELS"]:
                g["IMAGE_MODELS"].append(item)
        for item in text_models[:6]:
            if item not in g["MC_MODELS"]:
                g["MC_MODELS"].append(item)

    g["apply_saved_models"] = apply_saved_models
