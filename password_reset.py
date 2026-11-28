"""Secure, database-backed password reset flow for IlmCore AI.

Only HMAC-SHA256 token digests are stored. Raw reset tokens exist only in the
email link and the request that consumes them.
"""

import hashlib
import hmac
import html
import secrets
import time
import urllib.parse

import bcrypt

PASSWORD_RESET_TTL_SECONDS = 60 * 60
PASSWORD_RESET_RESEND_SECONDS = 60
GENERIC_RESET_MESSAGE = (
    "If an account exists for that email, a password reset link has been sent."
)
INVALID_RESET_MESSAGE = "This reset link is invalid or has expired. Please request a new one."


def hash_reset_token(token, pepper):
    return hmac.new(
        pepper, f"password-reset:{token}".encode("utf-8"), hashlib.sha256
    ).hexdigest()


def validate_new_password(password):
    if not isinstance(password, str) or len(password) < 8:
        return "Password must be at least 8 characters."
    if len(password.encode("utf-8")) > 72:
        return "Password is too long (max 72 bytes)."
    return None


def build_reset_url(frontend_base_url, token):
    base = frontend_base_url.rstrip("/") + "/reset-password"
    return base + "?" + urllib.parse.urlencode({"token": token})


def build_password_reset_email(name, reset_url):
    safe_name = html.escape(name or "there")[:80]
    safe_url = html.escape(reset_url, quote=True)
    subject = "Reset your IlmCore AI password"
    text = (
        f"Hi {name or 'there'},\n\n"
        "We received a request to reset your IlmCore AI password.\n"
        f"Open this link to choose a new password: {reset_url}\n\n"
        "This link expires in 1 hour and can only be used once. "
        "If you did not request a password reset, you can ignore this email; "
        "your password will not change.\n"
    )
    html_body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;background:#05070d;padding:28px;color:#eef1f8">'
        '<div style="max-width:480px;margin:0 auto;background:#0f1424;border:1px solid #232b45;border-radius:18px;padding:28px;text-align:center">'
        '<div style="font-size:20px;font-weight:700;margin-bottom:6px">IlmCore <span style="color:#a78bfa">AI</span></div>'
        f'<p style="color:#aab2c8;font-size:15px;margin:18px 0">Hi {safe_name}, we received a request to reset your password.</p>'
        f'<a href="{safe_url}" style="display:inline-block;background:#6d5ce7;color:#fff;text-decoration:none;font-weight:700;padding:13px 22px;border-radius:10px">Choose a new password</a>'
        '<p style="color:#aab2c8;font-size:13px;margin:22px 0 8px">This link expires in 1 hour and can only be used once.</p>'
        '<p style="color:#6b7390;font-size:12px;margin:18px 0">If you did not request this, ignore this email. Your password will not change.</p>'
        f'<p style="color:#6b7390;font-size:11px;word-break:break-all">Button not working? Copy this link:<br>{safe_url}</p>'
        '</div></div>'
    )
    return subject, text, html_body


def request_password_reset(
    conn,
    email,
    *,
    mailer,
    frontend_base_url,
    pepper,
    now=None,
):
    """Create a reset request and send email only for an existing local account.

    The response is identical for known and unknown addresses. The per-email
    cooldown row is also written for unknown addresses, so cooldown behavior
    does not reveal which addresses have accounts.
    """
    now = time.time() if now is None else now
    user = conn.execute(
        "SELECT id, name, google, password FROM users WHERE email=?", (email,)
    ).fetchone()
    previous = conn.execute(
        "SELECT last_sent_ts FROM password_resets WHERE email=?", (email,)
    ).fetchone()
    if previous and now - float(previous["last_sent_ts"]) < PASSWORD_RESET_RESEND_SECONDS:
        return {"message": GENERIC_RESET_MESSAGE}

    # Google-only accounts have no local password to reset. Treat them exactly
    # like unknown addresses and never send a link that cannot work.
    can_reset = bool(user and user["google"] != 1 and user["password"])
    raw_token = secrets.token_urlsafe(32) if can_reset else None
    token_hash = hash_reset_token(raw_token, pepper) if raw_token else None
    expires_ts = now + PASSWORD_RESET_TTL_SECONDS if raw_token else None
    user_id = user["id"] if can_reset else None

    conn.execute(
        """
        INSERT INTO password_resets(email, user_id, token_hash, expires_ts, last_sent_ts)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (email) DO UPDATE SET user_id=EXCLUDED.user_id,
            token_hash=EXCLUDED.token_hash, expires_ts=EXCLUDED.expires_ts,
            last_sent_ts=EXCLUDED.last_sent_ts
        """,
        (email, user_id, token_hash, expires_ts, now),
    )
    conn.execute("DELETE FROM password_resets WHERE last_sent_ts < ?", (now - 86400,))
    conn.commit()

    if can_reset:
        reset_url = build_reset_url(frontend_base_url, raw_token)
        ok, why = mailer(email, user["name"], reset_url)
        if not ok:
            # Do not leak whether the address exists through a different status
            # or message. The configured mailer logs the detailed reason.
            print("password reset email failed:", why)
            conn.execute(
                "UPDATE password_resets SET token_hash=NULL, expires_ts=NULL WHERE email=?",
                (email,),
            )
            conn.commit()

    return {"message": GENERIC_RESET_MESSAGE}


def reset_account_password(conn, token, password, *, pepper, now=None):
    """Consume a valid token once, update the password, and revoke all sessions."""
    now = time.time() if now is None else now
    password_error = validate_new_password(password)
    if password_error:
        return None, password_error, 400
    if not isinstance(token, str) or not 20 <= len(token) <= 512:
        return None, INVALID_RESET_MESSAGE, 400

    token_hash = hash_reset_token(token, pepper)
    # Row lock prevents two simultaneous requests from consuming one token.
    row = conn.execute(
        "SELECT user_id, expires_ts FROM password_resets WHERE token_hash=? FOR UPDATE",
        (token_hash,),
    ).fetchone()
    if not row or not row["user_id"] or not row["expires_ts"]:
        return None, INVALID_RESET_MESSAGE, 400
    if now > float(row["expires_ts"]):
        conn.execute("DELETE FROM password_resets WHERE token_hash=?", (token_hash,))
        conn.commit()
        return None, INVALID_RESET_MESSAGE, 400

    password_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode()
    user_id = row["user_id"]
    conn.execute("UPDATE users SET password=?, token='' WHERE id=?", (password_hash, user_id))
    conn.execute("DELETE FROM auth_tokens WHERE user_id=?", (user_id,))
    conn.execute("DELETE FROM password_resets WHERE user_id=?", (user_id,))
    conn.commit()
    return {"message": "Password updated. You can now log in with your new password."}, None, 200
