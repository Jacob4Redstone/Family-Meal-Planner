import base64
import hashlib
import json
import re
import secrets
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from flask import Blueprint, abort, current_app, g, jsonify, redirect, request, session
import jwt
from jwt import PyJWKClient
from jwt.exceptions import InvalidTokenError, PyJWKClientError, PyJWTError

from security import (
    CaptchaServiceError,
    encrypt_smtp_settings,
    get_smtp_settings,
    hash_password,
    new_token,
    rate_limit,
    send_email,
    token_digest,
    verify_captcha,
    verify_password,
)


bp = Blueprint("accounts", __name__, url_prefix="/api")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")
PROVIDERS = ("google", "microsoft", "apple")


class ProviderAuthError(Exception):
    pass


def db():
    return current_app.extensions["get_db"]()


def _body():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400, "Invalid request.")
    return body


def _token(body):
    token = body.get("token")
    if not isinstance(token, str) or not 1 <= len(token) <= 256:
        abort(400, "Invalid token.")
    return token


def _set_login(user):
    connection = db()
    connection.execute(
        "UPDATE users SET last_login_at=NOW(), last_activity_at=NOW() WHERE id=?",
        (user["id"],),
    )
    connection.commit()
    session.clear()
    session.permanent = True
    session["user_id"] = user["id"]
    session["auth_version"] = user["auth_version"]
    session["csrf_token"] = new_token()


def _create_token(connection, kind, user_id, minutes):
    raw = new_token()
    connection.execute(
        "DELETE FROM auth_tokens WHERE user_id=? AND kind=?",
        (user_id, kind),
    )
    connection.execute(
        "INSERT INTO auth_tokens (token_hash, kind, user_id, expires_at) "
        "VALUES (?, ?, ?, NOW() + (? * INTERVAL '1 minute'))",
        (token_digest(raw), kind, user_id, minutes),
    )
    return raw


def _base_url():
    return current_app.config["PUBLIC_BASE_URL"].rstrip("/")


def _mail_link(action, token):
    return f"{_base_url()}/auth#{action}={token}"


def _provider_settings(provider):
    if provider == "google":
        settings = {
            "client_id": current_app.config["GOOGLE_CLIENT_ID"],
            "client_secret": current_app.config["GOOGLE_CLIENT_SECRET"],
        }
        return settings if all(settings.values()) else None
    if provider == "microsoft":
        settings = {
            "client_id": current_app.config["MICROSOFT_CLIENT_ID"],
            "client_secret": current_app.config["MICROSOFT_CLIENT_SECRET"],
        }
        return settings if all(settings.values()) else None
    if provider == "apple":
        settings = {
            "client_id": current_app.config["APPLE_CLIENT_ID"],
            "team_id": current_app.config["APPLE_TEAM_ID"],
            "key_id": current_app.config["APPLE_KEY_ID"],
            "private_key": current_app.config["APPLE_PRIVATE_KEY"],
        }
        return settings if all(settings.values()) else None
    return None


def _provider_callback_url(provider):
    return f"{_base_url()}/api/auth/{provider}/callback"


def _oauth_request(url, data=None):
    encoded = urllib.parse.urlencode(data).encode("ascii") if data is not None else None
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={"Accept": "application/json"},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            result = json.loads(response.read(65536).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ProviderAuthError("The identity provider rejected the sign-in request.") from exc
    except (urllib.error.URLError, TimeoutError, ValueError, UnicodeDecodeError) as exc:
        raise ProviderAuthError("The identity provider could not be reached.") from exc
    if not isinstance(result, dict):
        raise ProviderAuthError("The identity provider returned an invalid response.")
    return result


def _apple_client_secret(settings):
    issued_at = int(time.time())
    try:
        return jwt.encode(
            {
                "iss": settings["team_id"],
                "iat": issued_at,
                "exp": issued_at + 300,
                "aud": "https://appleid.apple.com",
                "sub": settings["client_id"],
            },
            settings["private_key"].replace("\\n", "\n"),
            algorithm="ES256",
            headers={"kid": settings["key_id"]},
        )
    except (PyJWTError, TypeError, ValueError) as exc:
        raise ProviderAuthError(
            "Apple sign-in is not configured correctly."
        ) from exc


def _exchange_provider_code(provider, settings, code, verifier):
    callback = _provider_callback_url(provider)
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": callback,
        "client_id": settings["client_id"],
    }
    if provider == "apple":
        data["client_secret"] = _apple_client_secret(settings)
        token_data = _oauth_request("https://appleid.apple.com/auth/token", data)
        issuer = "https://appleid.apple.com"
        jwks_url = "https://appleid.apple.com/auth/keys"
    elif provider == "google":
        data["client_secret"] = settings["client_secret"]
        data["code_verifier"] = verifier
        token_data = _oauth_request("https://oauth2.googleapis.com/token", data)
        issuer = "https://accounts.google.com"
        jwks_url = "https://www.googleapis.com/oauth2/v3/certs"
    elif provider == "microsoft":
        data["client_secret"] = settings["client_secret"]
        data["code_verifier"] = verifier
        token_data = _oauth_request(
            "https://login.microsoftonline.com/common/oauth2/v2.0/token",
            data,
        )
        issuer = None
        jwks_url = "https://login.microsoftonline.com/common/discovery/v2.0/keys"
    else:
        raise ProviderAuthError("Unsupported identity provider.")

    id_token = token_data.get("id_token")
    if not isinstance(id_token, str) or not id_token:
        raise ProviderAuthError("The identity provider did not return an ID token.")
    try:
        signing_key = PyJWKClient(jwks_url, timeout=10).get_signing_key_from_jwt(id_token)
        decode_options = {
            "algorithms": ["RS256"],
            "audience": settings["client_id"],
            "options": {"require": ["exp", "iat", "iss", "aud", "sub", "nonce"]},
        }
        if issuer:
            decode_options["issuer"] = issuer
        claims = jwt.decode(id_token, signing_key.key, **decode_options)
    except (InvalidTokenError, PyJWKClientError) as exc:
        raise ProviderAuthError("The identity provider returned an invalid ID token.") from exc
    expected_nonce = session.get("_oauth_nonce")
    audiences = claims.get("aud")
    if (
        not isinstance(expected_nonce, str)
        or not isinstance(claims.get("nonce"), str)
        or not secrets.compare_digest(claims["nonce"], expected_nonce)
        or (
            isinstance(audiences, list)
            and len(audiences) > 1
            and claims.get("azp") != settings["client_id"]
        )
        or (
            claims.get("azp") is not None
            and claims.get("azp") != settings["client_id"]
        )
    ):
        raise ProviderAuthError("The identity provider sign-in could not be verified.")
    if provider == "microsoft":
        tenant_id = claims.get("tid")
        if not isinstance(tenant_id, str):
            raise ProviderAuthError("Microsoft returned an invalid account.")
        try:
            uuid.UUID(tenant_id)
        except ValueError as exc:
            raise ProviderAuthError("Microsoft returned an invalid account.") from exc
        expected_issuer = f"https://login.microsoftonline.com/{tenant_id}/v2.0"
        if claims.get("iss") != expected_issuer:
            raise ProviderAuthError("Microsoft returned an invalid account.")
    subject = claims.get("sub")
    email = claims.get("email")
    email_verified = claims.get("email_verified") is True or claims.get("email_verified") == "true"
    if provider == "microsoft":
        email = email or claims.get("preferred_username")
        email_verified = False
    if not isinstance(subject, str) or not subject:
        raise ProviderAuthError("The identity provider returned an invalid account.")
    return subject, email, email_verified


def _provider_email(email):
    if not isinstance(email, str):
        return None
    normalized = email.strip().lower()
    return normalized if len(normalized) <= 254 and EMAIL_RE.fullmatch(normalized) else None


def _create_pending_provider_login(connection, provider, subject, email=None):
    raw_token = new_token()
    connection.execute(
        "INSERT INTO pending_provider_logins (token_hash, provider, subject, email, expires_at) "
        "VALUES (?, ?, ?, ?, NOW() + INTERVAL '30 minutes')",
        (token_digest(raw_token), provider, subject, email),
    )
    connection.commit()
    return raw_token


def _provider_email_form_url(raw_token, email=None, invite=None):
    values = {"provider_email": raw_token}
    if email:
        values["email"] = email
    if invite:
        values["invite"] = invite
    return "/auth#" + urllib.parse.urlencode(values)


def _send_provider_verification(connection, pending, email, invite=None):
    settings = get_smtp_settings(connection)
    if not settings:
        abort(503, "Email delivery is not configured.")
    raw_email_token = new_token()
    connection.execute(
        "UPDATE pending_provider_logins SET email=?, email_token_hash=? "
        "WHERE token_hash=?",
        (email, token_digest(raw_email_token), pending["token_hash"]),
    )
    connection.commit()
    verification_link = _base_url() + "/auth#" + urllib.parse.urlencode({
        "provider_verify": raw_email_token,
        **({"invite": invite} if invite else {}),
    })
    send_email(
        settings,
        email,
        "Verify your Meal Planner account",
        "Verify your email address using this link (valid for 30 minutes):\n\n"
        "If you don't see this message in your inbox, check your spam or junk folder.\n\n"
        + verification_link,
    )


def _link_provider_identity(connection, provider, subject, email, commit=True):
    matching = connection.execute(
        "SELECT id, email, auth_version, personal_workspace_id FROM users "
        "WHERE LOWER(email)=LOWER(?) ORDER BY id LIMIT 2 FOR UPDATE",
        (email,),
    ).fetchall()
    if len(matching) > 1:
        raise ProviderAuthError("This email matches multiple accounts. Contact the administrator.")
    user = matching[0] if matching else None
    if user:
        connection.execute("UPDATE users SET email_verified=TRUE WHERE id=?", (user["id"],))
    else:
        user = connection.execute(
            "INSERT INTO users (email, password_hash, email_verified, family_setup_completed) "
            "VALUES (?, NULL, TRUE, FALSE) ON CONFLICT (email) DO NOTHING "
            "RETURNING id, email, auth_version, personal_workspace_id",
            (email,),
        ).fetchone()
        if not user:
            user = connection.execute(
                "SELECT id, email, auth_version, personal_workspace_id FROM users "
                "WHERE LOWER(email)=LOWER(?) ORDER BY id LIMIT 2 FOR UPDATE",
                (email,),
            ).fetchall()
            if len(user) != 1:
                raise ProviderAuthError("This email could not be linked to an account.")
            user = user[0]
            connection.execute("UPDATE users SET email_verified=TRUE WHERE id=?", (user["id"],))
    if not user["personal_workspace_id"]:
        workspace = connection.execute(
            "INSERT INTO workspaces (kind, name) VALUES ('personal', ?) RETURNING id",
            (email.split("@", 1)[0][:80],),
        ).fetchone()
        connection.execute(
            "UPDATE users SET personal_workspace_id=? WHERE id=?",
            (workspace["id"], user["id"]),
        )
        user["personal_workspace_id"] = workspace["id"]
    linked = connection.execute(
        "INSERT INTO provider_identities (provider, subject, user_id) VALUES (?, ?, ?) "
        "ON CONFLICT (provider, subject) DO NOTHING RETURNING user_id",
        (provider, subject, user["id"]),
    ).fetchone()
    if not linked:
        linked = connection.execute(
            "SELECT user_id FROM provider_identities WHERE provider=? AND subject=?",
            (provider, subject),
        ).fetchone()
        if not linked or linked["user_id"] != user["id"]:
            raise ProviderAuthError("This identity is already linked to another account.")
    if commit:
        connection.commit()
    return user


def _provider_callback(provider):
    settings = _provider_settings(provider)
    oauth_provider = session.pop("_oauth_provider", None)
    oauth_state = session.pop("_oauth_state", None)
    invite = session.pop("_oauth_invite", None)
    nonce = session.pop("_oauth_nonce", None)
    verifier = session.pop("_oauth_verifier", "")
    supplied_state = request.args.get("state", "")
    if (
        not settings
        or oauth_provider != provider
        or not isinstance(oauth_state, str)
        or not supplied_state
        or not secrets.compare_digest(oauth_state, supplied_state)
    ):
        return redirect("/auth#provider_error=signin")
    if request.args.get("error"):
        return redirect("/auth#provider_error=signin")
    code = request.args.get("code")
    if not code or len(code) > 4096:
        return redirect("/auth#provider_error=signin")
    try:
        if nonce:
            session["_oauth_nonce"] = nonce
        subject, email, email_verified = _exchange_provider_code(
            provider,
            settings,
            code,
            verifier,
        )
        connection = db()
        identity = connection.execute(
            "SELECT u.id, u.email, u.email_verified, u.auth_version, "
            "u.personal_workspace_id FROM provider_identities p "
            "JOIN users u ON u.id=p.user_id WHERE p.provider=? AND p.subject=?",
            (provider, subject),
        ).fetchone()
        if identity:
            if not identity["email_verified"]:
                return redirect("/auth#provider_error=verify")
            _set_login(identity)
            return redirect(
                "/auth#" + urllib.parse.urlencode({"invite": invite})
                if invite else "/"
            )
        normalized_email = _provider_email(email)
        if email_verified and normalized_email:
            user = _link_provider_identity(connection, provider, subject, normalized_email)
            _set_login(user)
            return redirect(
                "/auth#" + urllib.parse.urlencode({"invite": invite})
                if invite else "/"
            )
        raw_pending = _create_pending_provider_login(
            connection,
            provider,
            subject,
            normalized_email,
        )
        if normalized_email:
            if not get_smtp_settings(connection):
                return redirect(_provider_email_form_url(raw_pending, normalized_email, invite))
            pending = {"token_hash": token_digest(raw_pending)}
            try:
                _send_provider_verification(connection, pending, normalized_email, invite)
            except (OSError, smtplib.SMTPException):
                current_app.logger.exception("Provider verification email could not be sent.")
                return redirect(_provider_email_form_url(raw_pending, normalized_email, invite))
            return redirect(
                "/auth#" + urllib.parse.urlencode({
                    "provider_pending": 1,
                    **({"invite": invite} if invite else {}),
                })
            )
        return redirect(_provider_email_form_url(raw_pending, invite=invite))
    except ProviderAuthError:
        current_app.logger.warning("Sign-in with %s could not be verified.", provider)
        return redirect("/auth#provider_error=signin")


@bp.get("/auth/providers")
def auth_providers():
    return jsonify(providers=[
        provider for provider in PROVIDERS if _provider_settings(provider)
    ])


@bp.get("/auth/<provider>/start")
def provider_start(provider):
    settings = _provider_settings(provider)
    if not settings:
        return redirect("/auth#provider_error=unavailable")

    state = new_token()
    session["_oauth_provider"] = provider
    session["_oauth_state"] = state
    invite = request.args.get("invite")
    if invite and len(invite) <= 256:
        session["_oauth_invite"] = invite
    else:
        session.pop("_oauth_invite", None)
    callback = _provider_callback_url(provider)
    params = {
        "client_id": settings["client_id"],
        "redirect_uri": callback,
        "response_type": "code",
        "state": state,
    }
    nonce = new_token()
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    session["_oauth_nonce"] = nonce
    params.update({
        "scope": "openid email" if provider == "apple" else "openid email profile",
        "nonce": nonce,
    })
    if provider == "google":
        authorization_url = "https://accounts.google.com/o/oauth2/v2/auth"
    elif provider == "microsoft":
        authorization_url = (
            "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        )
    elif provider == "apple":
        authorization_url = "https://appleid.apple.com/auth/authorize"
        params["response_mode"] = "query"
    else:
        return redirect("/auth#provider_error=unavailable")
    if provider != "apple":
        session["_oauth_verifier"] = verifier
        params["code_challenge"] = challenge
        params["code_challenge_method"] = "S256"
    else:
        session.pop("_oauth_verifier", None)
    return redirect(authorization_url + "?" + urllib.parse.urlencode(params))


@bp.get("/auth/<provider>/callback")
def provider_callback(provider):
    if provider not in PROVIDERS:
        return redirect("/auth#provider_error=signin")
    return _provider_callback(provider)


def _send_verification(connection, user, invite=None):
    settings = get_smtp_settings(connection)
    if not settings:
        abort(503, "Email delivery is not configured.")
    token = _create_token(connection, "verify", user["id"], 60 * 24)
    connection.commit()
    link = _mail_link("verify", token)
    if invite:
        link += "&invite=" + urllib.parse.quote(invite, safe="")
    send_email(
        settings,
        user["email"],
        "Verify your Meal Planner account",
        "Verify your email address using this link (valid for 24 hours):\n\n"
        "If you don't see this message in your inbox, check your spam or junk folder.\n\n"
        + link,
    )


def _verification_invite(connection, email, raw_token):
    if raw_token is None:
        return None
    if not isinstance(raw_token, str) or not 1 <= len(raw_token) <= 256:
        abort(400, "Invalid family invitation.")
    invite = connection.execute(
        "SELECT 1 FROM family_invites WHERE token_hash=? AND LOWER(email)=? "
        "AND accepted_at IS NULL AND expires_at > NOW()",
        (token_digest(raw_token), email),
    ).fetchone()
    if not invite:
        abort(400, "Invalid family invitation.")
    return raw_token


def _family_workspace(connection, user_id, workspace_id):
    row = connection.execute(
        """
        SELECT w.id, f.id AS family_id, f.created_by
        FROM workspaces w
        JOIN families f ON f.workspace_id=w.id
        JOIN family_memberships fm ON fm.family_id=f.id
        WHERE w.id=? AND fm.user_id=?
        """,
        (workspace_id, user_id),
    ).fetchone()
    if not row:
        abort(403, "You are not a member of this family.")
    return row


@bp.get("/auth/config")
def auth_config():
    return jsonify(
        turnstile_site_key=current_app.config["TURNSTILE_SITE_KEY"],
        signup_enabled=bool(
            current_app.config["TURNSTILE_SITE_KEY"]
            and current_app.config["TURNSTILE_SECRET_KEY"]
        )
        and get_smtp_settings(db()) is not None,
    )


@bp.post("/auth/provider/email")
def request_provider_email_verification():
    body = _body()
    raw_token = _token(body)
    email = _provider_email(body.get("email"))
    if not email:
        abort(400, "Enter a valid email address.")
    invite = body.get("invite")
    if invite is not None and (not isinstance(invite, str) or len(invite) > 256):
        abort(400, "Invalid family invitation.")
    connection = db()
    rate_limit(connection, f"provider-email-ip:{request.remote_addr}", 10)
    rate_limit(connection, f"provider-email-token:{token_digest(raw_token)}", 4)
    pending = connection.execute(
        "SELECT token_hash FROM pending_provider_logins "
        "WHERE token_hash=? AND expires_at > NOW() FOR UPDATE",
        (token_digest(raw_token),),
    ).fetchone()
    if not pending:
        abort(400, "This sign-in request is invalid or expired.")
    try:
        _send_provider_verification(connection, pending, email, invite)
    except (OSError, smtplib.SMTPException):
        current_app.logger.exception("Provider verification email could not be sent.")
        abort(503, "Could not send verification email. Please try again.")
    return jsonify(ok=True)


@bp.post("/auth/provider/verify")
def verify_provider_email():
    body = _body()
    raw_token = _token(body)
    connection = db()
    rate_limit(connection, f"provider-verify-ip:{request.remote_addr}", 20)
    pending = connection.execute(
        "SELECT token_hash, provider, subject, email FROM pending_provider_logins "
        "WHERE email_token_hash=? AND email IS NOT NULL AND expires_at > NOW() FOR UPDATE",
        (token_digest(raw_token),),
    ).fetchone()
    if not pending:
        abort(400, "This verification link is invalid or expired.")
    if pending["provider"] not in PROVIDERS:
        abort(400, "This verification link is invalid or expired.")
    try:
        user = _link_provider_identity(
            connection,
            pending["provider"],
            pending["subject"],
            pending["email"],
            commit=False,
        )
    except ProviderAuthError as exc:
        abort(409, str(exc))
    connection.execute(
        "DELETE FROM pending_provider_logins WHERE token_hash=?",
        (pending["token_hash"],),
    )
    connection.commit()
    _set_login(user)
    return jsonify(ok=True)


@bp.get("/auth/csrf")
def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = new_token()
    return jsonify(token=session["csrf_token"])


@bp.post("/auth/register")
def register():
    body = _body()
    email = str(body.get("email") or "").strip().lower()
    password = body.get("password")
    connection = db()
    if len(email) > 254 or not EMAIL_RE.fullmatch(email):
        abort(400, "Enter a valid email address.")
    invite = _verification_invite(connection, email, body.get("invite"))
    if (
        not current_app.config["TURNSTILE_SITE_KEY"]
        or not current_app.config["TURNSTILE_SECRET_KEY"]
        or not get_smtp_settings(connection)
    ):
        abort(503, "Registration is not configured yet.")
    rate_limit(connection, f"register-ip:{request.remote_addr}", 10)
    rate_limit(connection, f"register-email:{email}", 4)
    try:
        captcha_valid = verify_captcha(body.get("captcha_token"))
    except CaptchaServiceError:
        current_app.logger.exception("Turnstile verification request failed.")
        abort(503, "CAPTCHA verification is unavailable. Try again later.")
    if not captcha_valid:
        abort(400, "CAPTCHA verification failed.")
    password_hash = hash_password(password)
    user = connection.execute(
        "INSERT INTO users (email, password_hash, family_setup_completed) VALUES (?, ?, FALSE) "
        "ON CONFLICT (email) DO NOTHING RETURNING id, email",
        (email, password_hash),
    ).fetchone()
    if not user:
        connection.commit()
        return jsonify(ok=True), 201
    workspace = connection.execute(
        "INSERT INTO workspaces (kind, name) VALUES ('personal', ?) RETURNING id",
        (email.split("@", 1)[0][:80],),
    ).fetchone()
    connection.execute(
        "UPDATE users SET personal_workspace_id=? WHERE id=?",
        (workspace["id"], user["id"]),
    )
    try:
        _send_verification(connection, user, invite)
    except (OSError, smtplib.SMTPException):
        current_app.logger.exception("Account verification email could not be sent.")
        connection.rollback()
        abort(503, "Could not send verification email. Please try again.")
    return jsonify(ok=True), 201


@bp.post("/auth/resend-verification")
def resend_verification():
    body = _body()
    email = str(body.get("email") or "").strip().lower()
    connection = db()
    invite = _verification_invite(connection, email, body.get("invite"))
    rate_limit(connection, f"resend-ip:{request.remote_addr}", 6)
    rate_limit(connection, f"resend-email:{email}", 3)
    user = connection.execute(
        "SELECT id, email, email_verified FROM users WHERE email=?",
        (email,),
    ).fetchone()
    if user and not user["email_verified"]:
        try:
            _send_verification(connection, user, invite)
        except (OSError, smtplib.SMTPException):
            current_app.logger.exception("Verification resend email could not be sent.")
            abort(503, "Could not send verification email. Please try again.")
    return jsonify(ok=True)


@bp.post("/auth/verify")
def verify_email():
    body = _body()
    connection = db()
    rate_limit(connection, f"verify-ip:{request.remote_addr}", 20)
    token = _token(body)
    row = connection.execute(
        "SELECT user_id FROM auth_tokens WHERE token_hash=? AND kind='verify' "
        "AND expires_at > NOW() FOR UPDATE",
        (token_digest(token),),
    ).fetchone()
    if not row:
        abort(400, "This verification link is invalid or expired.")
    connection.execute("UPDATE users SET email_verified=TRUE WHERE id=?", (row["user_id"],))
    connection.execute("DELETE FROM auth_tokens WHERE token_hash=?", (token_digest(token),))
    connection.commit()
    return jsonify(ok=True)


@bp.post("/auth/login")
def login():
    body = _body()
    email = str(body.get("email") or "").strip().lower()
    password = body.get("password")
    connection = db()
    rate_limit(connection, f"login-ip:{request.remote_addr}", 30)
    rate_limit(connection, f"login-email:{email}", 10)
    if not isinstance(password, str) or len(password) > 1024:
        abort(401, "Email or password is incorrect.")
    user = connection.execute(
        "SELECT id, email, password_hash, email_verified, auth_version "
        "FROM users WHERE email=?",
        (email,),
    ).fetchone()
    password_hash = (
        user["password_hash"]
        if user and user["password_hash"]
        else current_app.config["DUMMY_PASSWORD_HASH"]
    )
    password_matches = verify_password(
        password_hash,
        password,
    )
    if not user or not user["password_hash"] or not password_matches:
        abort(401, "Email or password is incorrect.")
    if not user["email_verified"]:
        abort(403, "Verify your email before signing in.")
    _set_login(user)
    return jsonify(ok=True)


@bp.post("/auth/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@bp.get("/auth/me")
def me():
    user = g.user
    connection = db()
    personal = connection.execute(
        "SELECT id, name, kind FROM workspaces WHERE id=?",
        (user["personal_workspace_id"],),
    ).fetchone()
    workspaces = [dict(personal)]
    family = connection.execute(
        """
        SELECT w.id, w.name, w.kind, f.id AS family_id
        FROM family_memberships fm
        JOIN families f ON f.id=fm.family_id
        JOIN workspaces w ON w.id=f.workspace_id
        WHERE fm.user_id=?
        """,
        (user["id"],),
    ).fetchone()
    if family:
        workspaces.append(dict(family))
    return jsonify(
        user={
            "id": user["id"],
            "email": user["email"],
            "is_admin": user["is_admin"],
            "family_setup_completed": user["family_setup_completed"],
        },
        workspaces=workspaces,
    )


@bp.post("/auth/password-reset/request")
def request_password_reset():
    body = _body()
    email = str(body.get("email") or "").strip().lower()
    connection = db()
    rate_limit(connection, f"reset-request-ip:{request.remote_addr}", 8)
    rate_limit(connection, f"reset-request-email:{email}", 4)
    user = connection.execute(
        "SELECT id, email, email_verified FROM users WHERE email=?",
        (email,),
    ).fetchone()
    settings = get_smtp_settings(connection)
    if user and user["email_verified"] and settings:
        token = _create_token(connection, "reset", user["id"], 30)
        connection.commit()
        try:
            send_email(
                settings,
                email,
                "Reset your Meal Planner password",
                "Reset your password using this link (valid for 30 minutes):\n\n"
                + _mail_link("reset", token),
            )
        except (OSError, smtplib.SMTPException):
            current_app.logger.exception("Password reset email could not be sent.")
            abort(503, "Could not send password reset email. Please try again.")
    return jsonify(ok=True)


@bp.post("/auth/password-reset/complete")
def complete_password_reset():
    body = _body()
    token = _token(body)
    connection = db()
    rate_limit(connection, f"reset-complete-ip:{request.remote_addr}", 10)
    row = connection.execute(
        "SELECT user_id FROM auth_tokens WHERE token_hash=? AND kind='reset' "
        "AND expires_at > NOW() FOR UPDATE",
        (token_digest(token),),
    ).fetchone()
    if not row:
        abort(400, "This password reset link is invalid or expired.")
    password_hash = hash_password(body.get("password"))
    connection.execute(
        "UPDATE users SET password_hash=?, auth_version=auth_version+1 WHERE id=?",
        (password_hash, row["user_id"]),
    )
    connection.execute(
        "DELETE FROM auth_tokens WHERE user_id=? AND kind='reset'",
        (row["user_id"],),
    )
    connection.commit()
    session.clear()
    return jsonify(ok=True)


@bp.post("/families")
def create_family():
    body = _body()
    name = str(body.get("name") or "").strip()[:80]
    if not name:
        abort(400, "Enter a family name.")
    connection = db()
    if connection.execute(
        "SELECT 1 FROM family_memberships WHERE user_id=?",
        (g.user["id"],),
    ).fetchone():
        abort(409, "You already belong to a family.")
    workspace = connection.execute(
        "INSERT INTO workspaces (kind, name) VALUES ('family', ?) RETURNING id",
        (name,),
    ).fetchone()
    family = connection.execute(
        "INSERT INTO families (workspace_id, created_by) VALUES (?, ?) RETURNING id",
        (workspace["id"], g.user["id"]),
    ).fetchone()
    connection.execute(
        "INSERT INTO family_memberships (user_id, family_id, role) VALUES (?, ?, 'owner')",
        (g.user["id"], family["id"]),
    )
    connection.execute(
        "UPDATE users SET family_setup_completed=TRUE WHERE id=?",
        (g.user["id"],),
    )
    connection.commit()
    return jsonify(workspace_id=workspace["id"], family_id=family["id"]), 201


@bp.post("/families/convert")
def convert_personal_planner():
    body = _body()
    name = str(body.get("name") or "").strip()[:80]
    private_name = str(body.get("private_name") or "Personal").strip()[:80]
    if not private_name:
        private_name = "Personal"
    if not name:
        abort(400, "Enter a family name.")

    connection = db()
    user = connection.execute(
        "SELECT id, email, personal_workspace_id FROM users WHERE id=? FOR UPDATE",
        (g.user["id"],),
    ).fetchone()
    if connection.execute(
        "SELECT 1 FROM family_memberships WHERE user_id=?",
        (g.user["id"],),
    ).fetchone():
        abort(409, "You already belong to a family.")
    if not user or not user["personal_workspace_id"]:
        abort(409, "A private planner is required for conversion.")
    private_workspace = connection.execute(
        "SELECT id FROM workspaces WHERE id=? AND kind='personal' FOR UPDATE",
        (user["personal_workspace_id"],),
    ).fetchone()
    if not private_workspace:
        abort(409, "A private planner is required for conversion.")

    new_private = connection.execute(
        "INSERT INTO workspaces (kind, name) VALUES ('personal', ?) RETURNING id",
        (private_name,),
    ).fetchone()
    connection.execute(
        "UPDATE users SET personal_workspace_id=?, family_setup_completed=TRUE WHERE id=?",
        (new_private["id"], user["id"]),
    )
    connection.execute(
        "UPDATE workspaces SET kind='family', name=? WHERE id=?",
        (name, private_workspace["id"]),
    )
    family = connection.execute(
        "INSERT INTO families (workspace_id, created_by) VALUES (?, ?) RETURNING id",
        (private_workspace["id"], user["id"]),
    ).fetchone()
    connection.execute(
        "INSERT INTO family_memberships (user_id, family_id, role) "
        "VALUES (?, ?, 'owner')",
        (user["id"], family["id"]),
    )
    connection.commit()
    return jsonify(
        workspace_id=private_workspace["id"],
        family_id=family["id"],
        personal_workspace_id=new_private["id"],
    ), 201


@bp.post("/family-setup/complete")
def complete_family_setup():
    connection = db()
    connection.execute(
        "UPDATE users SET family_setup_completed=TRUE WHERE id=?",
        (g.user["id"],),
    )
    connection.commit()
    return jsonify(ok=True)


@bp.get("/families/members")
def family_members():
    connection = db()
    family = _family_workspace(connection, g.user["id"], g.workspace_id)
    rows = connection.execute(
        """
        SELECT u.id, u.email, fm.role, fm.joined_at
        FROM family_memberships fm
        JOIN users u ON u.id=fm.user_id
        WHERE fm.family_id=? ORDER BY fm.joined_at, u.email
        """,
        (family["family_id"],),
    ).fetchall()
    return jsonify([dict(row) for row in rows])


@bp.post("/families/invites")
def invite_family_member():
    body = _body()
    email = str(body.get("email") or "").strip().lower()
    if len(email) > 254 or not EMAIL_RE.fullmatch(email):
        abort(400, "Enter a valid email address.")
    connection = db()
    family = _family_workspace(connection, g.user["id"], g.workspace_id)
    rate_limit(connection, f"invite-ip:{request.remote_addr}", 20)
    rate_limit(connection, f"invite-family:{family['family_id']}", 30, 60)
    if email == g.user["email"]:
        abort(400, "You are already a family member.")
    existing = connection.execute(
        """
        SELECT fm.user_id, fm.family_id FROM users u
        LEFT JOIN family_memberships fm ON fm.user_id=u.id
        WHERE u.email=?
        """,
        (email,),
    ).fetchone()
    if existing and existing["family_id"]:
        abort(409, "This account already belongs to a family.")
    settings = get_smtp_settings(connection)
    if not settings:
        abort(503, "Email delivery is not configured.")
    token = new_token()
    connection.execute(
        "DELETE FROM family_invites WHERE family_id=? AND LOWER(email)=LOWER(?) "
        "AND accepted_at IS NULL",
        (family["family_id"], email),
    )
    connection.execute(
        "INSERT INTO family_invites (family_id, email, token_hash, invited_by, expires_at) "
        "VALUES (?, ?, ?, ?, NOW() + INTERVAL '7 days')",
        (family["family_id"], email, token_digest(token), g.user["id"]),
    )
    connection.commit()
    try:
        send_email(
            settings,
            email,
            "You are invited to a Family Meal Planner",
            "Accept the family invitation within 7 days:\n\n"
            + f"{_base_url()}/auth#invite={token}",
        )
    except (OSError, smtplib.SMTPException):
        current_app.logger.exception("Family invitation email could not be sent.")
        abort(503, "Could not send the invitation email. Please try again.")
    return jsonify(ok=True), 201


@bp.post("/families/invites/accept")
def accept_family_invite():
    body = _body()
    token = _token(body)
    connection = db()
    rate_limit(connection, f"invite-accept-ip:{request.remote_addr}", 20)
    invite = connection.execute(
        """
        SELECT fi.id, fi.family_id, fi.email, f.workspace_id
        FROM family_invites fi JOIN families f ON f.id=fi.family_id
        WHERE fi.token_hash=? AND fi.accepted_at IS NULL AND fi.expires_at > NOW()
        FOR UPDATE OF fi
        """,
        (token_digest(token),),
    ).fetchone()
    if not invite or invite["email"] != g.user["email"]:
        abort(400, "This invitation is invalid, expired, or for another email address.")
    membership = connection.execute(
        "SELECT family_id FROM family_memberships WHERE user_id=?",
        (g.user["id"],),
    ).fetchone()
    if membership:
        abort(409, "You already belong to a family.")
    connection.execute(
        "INSERT INTO family_memberships (user_id, family_id, role) VALUES (?, ?, 'member')",
        (g.user["id"], invite["family_id"]),
    )
    connection.execute(
        "UPDATE users SET family_setup_completed=TRUE WHERE id=?",
        (g.user["id"],),
    )
    connection.execute(
        "UPDATE family_invites SET accepted_at=NOW() WHERE id=?",
        (invite["id"],),
    )
    connection.commit()
    return jsonify(workspace_id=invite["workspace_id"])


@bp.delete("/families/members/<int:user_id>")
def remove_family_member(user_id):
    connection = db()
    family = _family_workspace(connection, g.user["id"], g.workspace_id)
    member = connection.execute(
        "SELECT role FROM family_memberships WHERE user_id=? AND family_id=?",
        (user_id, family["family_id"]),
    ).fetchone()
    if not member:
        abort(404, "Family member not found.")
    if member["role"] == "owner":
        abort(400, "The family owner cannot be removed.")
    connection.execute(
        "DELETE FROM family_memberships WHERE user_id=? AND family_id=?",
        (user_id, family["family_id"]),
    )
    connection.commit()
    return jsonify(ok=True)


def _require_admin():
    if not g.user["is_admin"]:
        abort(403, "Administrator access required.")


@bp.get("/admin/users")
def admin_users():
    _require_admin()
    rows = db().execute(
        "SELECT id, email, is_admin, created_at, last_login_at, last_activity_at "
        "FROM users ORDER BY email"
    ).fetchall()
    return jsonify([dict(row) for row in rows])


@bp.delete("/admin/users/<int:user_id>")
def admin_delete_user(user_id):
    _require_admin()
    if user_id == g.user["id"]:
        abort(400, "You cannot delete your own administrator account.")

    connection = db()
    user = connection.execute(
        "SELECT id, personal_workspace_id, is_admin FROM users WHERE id=?",
        (user_id,),
    ).fetchone()
    if not user:
        abort(404, "User not found.")
    if user["is_admin"]:
        admin_count = connection.execute(
            "SELECT COUNT(*) AS count FROM users WHERE is_admin=TRUE"
        ).fetchone()["count"]
        if admin_count <= 1:
            abort(409, "The last administrator account cannot be deleted.")

    family = connection.execute(
        """
        SELECT f.id, f.workspace_id, fm.role,
               (SELECT COUNT(*) FROM family_memberships WHERE family_id=f.id) AS member_count
        FROM family_memberships fm
        JOIN families f ON f.id=fm.family_id
        WHERE fm.user_id=?
        """,
        (user_id,),
    ).fetchone()
    if family and family["role"] == "owner":
        if family["member_count"] > 1:
            abort(409, "Transfer family ownership or delete the family before deleting this user.")
        connection.execute("DELETE FROM workspaces WHERE id=?", (family["workspace_id"],))

    connection.execute("DELETE FROM family_invites WHERE invited_by=?", (user_id,))
    connection.execute(
        "UPDATE families SET created_by=? WHERE created_by=?",
        (g.user["id"], user_id),
    )
    if user["personal_workspace_id"]:
        connection.execute(
            "UPDATE users SET personal_workspace_id=NULL WHERE id=?",
            (user_id,),
        )
        connection.execute(
            "DELETE FROM workspaces WHERE id=?",
            (user["personal_workspace_id"],),
        )
    connection.execute("DELETE FROM users WHERE id=?", (user_id,))
    connection.commit()
    return jsonify(ok=True)


@bp.get("/admin/families")
def admin_families():
    _require_admin()
    rows = db().execute(
        """
        SELECT f.id, f.workspace_id, w.name, f.created_at,
               COUNT(fm.user_id) AS member_count,
               COALESCE(
                   json_agg(
                       json_build_object('id', u.id, 'email', u.email, 'role', fm.role)
                       ORDER BY u.email
                   ) FILTER (WHERE u.id IS NOT NULL),
                   '[]'::json
               ) AS members
        FROM families f
        JOIN workspaces w ON w.id=f.workspace_id
        LEFT JOIN family_memberships fm ON fm.family_id=f.id
        LEFT JOIN users u ON u.id=fm.user_id
        GROUP BY f.id, f.workspace_id, w.name, f.created_at
        ORDER BY w.name, f.id
        """
    ).fetchall()
    return jsonify([dict(row) for row in rows])


@bp.put("/admin/families/<int:family_id>/owner")
def admin_transfer_family_owner(family_id):
    _require_admin()
    body = _body()
    new_owner_id = body.get("user_id")
    if isinstance(new_owner_id, bool) or not isinstance(new_owner_id, int) or new_owner_id < 1:
        abort(400, "Choose a family member as the new owner.")

    connection = db()
    family = connection.execute(
        "SELECT id FROM families WHERE id=? FOR UPDATE",
        (family_id,),
    ).fetchone()
    if not family:
        abort(404, "Family not found.")
    member = connection.execute(
        "SELECT role FROM family_memberships WHERE family_id=? AND user_id=?",
        (family_id, new_owner_id),
    ).fetchone()
    if not member:
        abort(400, "The new owner must already be a member of this family.")
    if member["role"] != "owner":
        connection.execute(
            "UPDATE family_memberships SET role='member' "
            "WHERE family_id=? AND role='owner'",
            (family_id,),
        )
        connection.execute(
            "UPDATE family_memberships SET role='owner' WHERE family_id=? AND user_id=?",
            (family_id, new_owner_id),
        )
        connection.commit()
    return jsonify(ok=True)


@bp.delete("/admin/families/<int:family_id>")
def admin_delete_family(family_id):
    _require_admin()
    connection = db()
    family = connection.execute(
        "SELECT workspace_id FROM families WHERE id=?",
        (family_id,),
    ).fetchone()
    if not family:
        abort(404, "Family not found.")
    connection.execute("DELETE FROM workspaces WHERE id=?", (family["workspace_id"],))
    connection.commit()
    return jsonify(ok=True)


@bp.get("/admin/smtp")
def smtp_settings():
    _require_admin()
    settings = get_smtp_settings(db())
    if not settings:
        return jsonify(configured=False)
    return jsonify(
        configured=True,
        host=settings["host"],
        port=settings["port"],
        username=settings.get("username", ""),
        from_email=settings["from_email"],
        has_password=bool(settings.get("password")),
        tls_mode=settings.get("tls_mode", "starttls"),
    )


@bp.put("/admin/smtp")
def save_smtp_settings():
    _require_admin()
    body = _body()
    if not all(isinstance(body.get(field), str) for field in ("host", "from_email", "username")):
        abort(400, "Enter valid SMTP settings.")
    if body.get("password") is not None and not isinstance(body["password"], str):
        abort(400, "Enter valid SMTP settings.")
    try:
        port = int(body.get("port"))
    except (TypeError, ValueError):
        abort(400, "Enter a valid SMTP port.")
    tls_mode = body.get("tls_mode", "starttls")
    if tls_mode not in ("none", "starttls", "ssl"):
        abort(400, "Choose a valid SMTP security mode.")
    host = body["host"].strip()
    from_email = body["from_email"].strip()
    username = body["username"].strip()
    password = body.get("password") or ""
    if not host or not EMAIL_RE.fullmatch(from_email) or not 1 <= port <= 65535:
        abort(400, "Enter valid SMTP settings.")
    connection = db()
    previous = get_smtp_settings(connection)
    if not password and previous:
        password = previous.get("password", "")
    if username and not password:
        abort(400, "A password is required when SMTP authentication is enabled.")
    settings = {
        "host": host[:255],
        "port": port,
        "tls_mode": tls_mode,
        "username": username[:255],
        "password": password[:1024],
        "from_email": from_email[:254],
    }
    encrypted = encrypt_smtp_settings(settings)
    connection.execute(
        "INSERT INTO app_settings (key, encrypted_value) VALUES ('smtp', ?) "
        "ON CONFLICT (key) DO UPDATE SET encrypted_value=EXCLUDED.encrypted_value",
        (encrypted,),
    )
    connection.commit()
    return jsonify(configured=True)


@bp.post("/admin/smtp/test")
def test_smtp_settings():
    _require_admin()
    settings = get_smtp_settings(db())
    if not settings:
        abort(400, "Save SMTP settings before sending a test.")
    try:
        send_email(
            settings,
            g.user["email"],
            "Meal Planner SMTP test",
            "SMTP settings are working.",
        )
    except (OSError, smtplib.SMTPException):
        current_app.logger.exception("SMTP test message could not be sent.")
        abort(502, "SMTP test failed. Check the server settings.")
    return jsonify(ok=True)
