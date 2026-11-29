import re
import smtplib

from flask import Blueprint, abort, current_app, g, jsonify, request, session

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


def _send_verification(connection, user):
    settings = get_smtp_settings(connection)
    if not settings:
        abort(503, "Email delivery is not configured.")
    token = _create_token(connection, "verify", user["id"], 60 * 24)
    connection.commit()
    send_email(
        settings,
        user["email"],
        "Verify your Meal Planner account",
        "Verify your email address using this link (valid for 24 hours):\n\n"
        + _mail_link("verify", token),
    )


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
        "INSERT INTO users (email, password_hash) VALUES (?, ?) "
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
        _send_verification(connection, user)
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
    rate_limit(connection, f"resend-ip:{request.remote_addr}", 6)
    rate_limit(connection, f"resend-email:{email}", 3)
    user = connection.execute(
        "SELECT id, email, email_verified FROM users WHERE email=?",
        (email,),
    ).fetchone()
    if user and not user["email_verified"]:
        try:
            _send_verification(connection, user)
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
    password_hash = user["password_hash"] if user else current_app.config["DUMMY_PASSWORD_HASH"]
    password_matches = verify_password(
        password_hash,
        password,
    )
    if not user or not password_matches:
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
        user={"id": user["id"], "email": user["email"], "is_admin": user["is_admin"]},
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
    connection.commit()
    return jsonify(workspace_id=workspace["id"], family_id=family["id"]), 201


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
