import hashlib
import json
import os
import secrets
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from urllib.parse import urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from cryptography.fernet import Fernet, InvalidToken
from flask import abort, request
import jwt
from jwt import PyJWKClient
from jwt.exceptions import InvalidTokenError, PyJWKClientError


_password_hasher = PasswordHasher()
_cloudflare_jwks = None


class CaptchaServiceError(Exception):
    pass


def hash_password(password):
    if not isinstance(password, str) or len(password) < 12 or len(password) > 1024:
        abort(400, "Use a password between 12 and 1024 characters.")
    return _password_hasher.hash(password)


def verify_password(password_hash, password):
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def new_token():
    return secrets.token_urlsafe(32)


def token_digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_captcha(token):
    secret = os.environ.get("TURNSTILE_SECRET_KEY")
    if (
        not secret
        or not os.environ.get("TURNSTILE_SITE_KEY")
        or not isinstance(token, str)
        or not 1 <= len(token) <= 2048
    ):
        return False
    data = urllib.parse.urlencode({
        "secret": secret,
        "response": token,
        "remoteip": request.remote_addr or "",
    }).encode()
    req = urllib.request.Request(
        "https://challenges.cloudflare.com/turnstile/v0/siteverify",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            result = json.loads(response.read())
        if not isinstance(result, dict):
            raise ValueError("Turnstile returned an invalid response.")
        expected_host = urlsplit(os.environ.get("PUBLIC_BASE_URL", "")).hostname
        return (
            result.get("success") is True
            and result.get("hostname") == expected_host
            and result.get("action") == "signup"
        )
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise CaptchaServiceError("Turnstile verification is unavailable.") from exc


def rate_limit(db, bucket, limit, window_minutes=15):
    digest = hashlib.sha256(bucket.encode("utf-8")).hexdigest()
    row = db.execute(
        """
        INSERT INTO rate_limits (key, window_started, hits)
        VALUES (?, NOW(), 1)
        ON CONFLICT (key) DO UPDATE SET
            hits = CASE
                WHEN rate_limits.window_started < NOW() - (? * INTERVAL '1 minute') THEN 1
                ELSE rate_limits.hits + 1
            END,
            window_started = CASE
                WHEN rate_limits.window_started < NOW() - (? * INTERVAL '1 minute') THEN NOW()
                ELSE rate_limits.window_started
            END
        RETURNING hits
        """,
        (digest, window_minutes, window_minutes),
    ).fetchone()
    db.commit()
    if row["hits"] > limit:
        abort(429, "Too many attempts. Try again later.")


def _fernet():
    key = os.environ.get("SMTP_SETTINGS_KEY")
    if not key:
        raise RuntimeError("SMTP_SETTINGS_KEY must be configured to store SMTP settings.")
    return Fernet(key.encode("ascii"))


def encrypt_smtp_settings(settings):
    return _fernet().encrypt(json.dumps(settings).encode("utf-8")).decode("ascii")


def decrypt_smtp_settings(value):
    try:
        return json.loads(_fernet().decrypt(value.encode("ascii")))
    except (InvalidToken, ValueError) as exc:
        raise RuntimeError("SMTP settings cannot be decrypted; check SMTP_SETTINGS_KEY.") from exc


def get_smtp_settings(db):
    row = db.execute(
        "SELECT encrypted_value FROM app_settings WHERE key='smtp'"
    ).fetchone()
    if not row:
        return None
    return decrypt_smtp_settings(row["encrypted_value"])


def send_email(settings, recipient, subject, body):
    message = EmailMessage()
    message["From"] = settings["from_email"]
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)

    host, port = settings["host"], int(settings["port"])
    tls_mode = settings.get("tls_mode", "starttls")
    if tls_mode not in ("none", "starttls", "ssl"):
        raise RuntimeError("Invalid SMTP TLS mode.")
    context = ssl.create_default_context()
    if tls_mode == "ssl":
        with smtplib.SMTP_SSL(host, port, context=context, timeout=15) as server:
            if settings.get("username"):
                server.login(settings["username"], settings["password"])
            server.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.ehlo()
            if tls_mode == "starttls":
                server.starttls(context=context)
                server.ehlo()
            if settings.get("username"):
                server.login(settings["username"], settings["password"])
            server.send_message(message)


def require_cloudflare_access():
    team = os.environ.get("CF_ACCESS_TEAM_DOMAIN", "").strip()
    audience = os.environ.get("CF_ACCESS_AUD", "").strip()
    if not team or not audience:
        abort(503, "Cloudflare Access is not configured for administrator routes.")
    team = team.removeprefix("https://").rstrip("/")
    issuer = f"https://{team}"
    token = request.headers.get("Cf-Access-Jwt-Assertion")
    if not token:
        abort(403, "Cloudflare Access authorization is required.")

    global _cloudflare_jwks
    if _cloudflare_jwks is None:
        _cloudflare_jwks = PyJWKClient(
            f"{issuer}/cdn-cgi/access/certs",
            cache_keys=True,
            timeout=5,
        )
    try:
        signing_key = _cloudflare_jwks.get_signing_key_from_jwt(token)
        jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=audience,
            issuer=issuer,
            options={"require": ["exp", "iat", "aud", "iss"]},
        )
    except InvalidTokenError:
        abort(403, "Cloudflare Access authorization is invalid.")
    except PyJWKClientError:
        abort(503, "Could not validate Cloudflare Access authorization.")
