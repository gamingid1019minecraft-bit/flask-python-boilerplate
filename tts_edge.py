"""
IlmCore AI - studio voices (Microsoft Edge neural voices via `edge-tts`, no API key).

Routes / helpers used by main.py:
  GET  /tts/voices          -> {"voices": [{id, gender, locale, name}, ...]}  (registered here)
  POST /tts                 -> lives in main.py; when "voice" is an Edge voice id
                               (e.g. "en-US-AriaNeural") main.py calls edge_synthesize()
                               and returns audio/mpeg. Other voices keep the old flow.

edge-tts is an unofficial client of a Microsoft service; it can be slowed or blocked
at any time. The frontend falls back to the device's own voices.
"""
import asyncio
import re
import time

from flask import Blueprint, jsonify

from doc_image import doc_image_bp

try:
    import edge_tts
except ImportError:  # package missing -> studio voices disabled, app still starts
    edge_tts = None

tts_bp = Blueprint("tts_edge", __name__)
tts_bp.register_blueprint(doc_image_bp)  # adds GET /doc-image

VOICE_RE = re.compile(r"^[A-Za-z]{2,3}-[A-Za-z0-9-]+Neural$")
DEFAULT_EDGE_VOICE = "en-US-AriaNeural"
EDGE_MAX_CHARS = 700
_voices_cache = {"t": 0.0, "data": None}


def edge_available():
    return edge_tts is not None


def is_edge_voice(voice):
    return bool(voice) and bool(VOICE_RE.match(str(voice)))


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _pretty_name(short_name):
    # "en-US-AriaNeural" -> "Aria", "en-US-AvaMultilingualNeural" -> "Ava Multilingual"
    tail = "-".join(short_name.split("-")[2:]).replace("Neural", "")
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", tail).strip() or short_name


def _rate_str(rate):
    try:
        rate = max(0.5, min(2.0, float(rate)))
    except (TypeError, ValueError):
        rate = 1.0
    return f"{round((rate - 1) * 100):+d}%"


def edge_synthesize(text, voice=DEFAULT_EDGE_VOICE, rate=1.0):
    """Return MP3 bytes, or raise on failure."""
    if edge_tts is None:
        raise RuntimeError("edge-tts is not installed")
    text = (text or "").strip()[:EDGE_MAX_CHARS]
    if not text:
        raise ValueError("No text")
    if not is_edge_voice(voice):
        raise ValueError("Bad voice")

    async def synth():
        buf = bytearray()
        async for chunk in edge_tts.Communicate(text, voice, rate=_rate_str(rate)).stream():
            if chunk["type"] == "audio":
                buf.extend(chunk["data"])
        return bytes(buf)

    audio = _run(synth())
    if not audio:
        raise RuntimeError("empty audio")
    return audio


@tts_bp.route("/tts/voices", methods=["GET"])
def tts_voices():
    if edge_tts is None:
        return jsonify({"error": "voice list unavailable", "detail": "edge-tts not installed"}), 503
    now = time.time()
    if _voices_cache["data"] and now - _voices_cache["t"] < 6 * 3600:
        return jsonify({"voices": _voices_cache["data"]})
    try:
        raw = _run(edge_tts.list_voices())
    except Exception as exc:
        return jsonify({"error": "voice list unavailable", "detail": str(exc)[:200]}), 502
    voices = [
        {
            "id": v["ShortName"],
            "gender": str(v.get("Gender", "")).lower(),
            "locale": v.get("Locale", ""),
            "name": _pretty_name(v["ShortName"]),
        }
        for v in raw
        if v.get("ShortName")
    ]
    _voices_cache.update(t=now, data=voices)
    return jsonify({"voices": voices})


def register_tts(app, require_auth=None):
    """Attach /tts/voices to the Flask app (optionally behind a login decorator)."""
    app.register_blueprint(tts_bp)
    if require_auth:
        name = "tts_edge.tts_voices"
        app.view_functions[name] = require_auth(app.view_functions[name])
