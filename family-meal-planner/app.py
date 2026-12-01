"""Family meal planner: meals -> automatic planning -> leftovers -> weekly shopping lists."""
import os
import random
import re
import secrets
import sqlite3
from datetime import date, timedelta

from argon2 import PasswordHasher
import click
from flask import Flask, Response, abort, g, jsonify, redirect, request, session
from psycopg import IntegrityError
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from accounts import EMAIL_RE, bp as accounts_bp
from database import connect, initialize
from security import hash_password, require_cloudflare_access

GAP_DAYS = int(os.environ.get("GAP_DAYS", "21"))  # a meal may not repeat within this many days
app = Flask(__name__, static_folder="static", static_url_path="/static")
secret_key = os.environ.get("APP_SECRET_KEY")
if not secret_key or len(secret_key) < 32 or secret_key.startswith("replace-"):
    raise RuntimeError("Set APP_SECRET_KEY to a random secret of at least 32 characters.")
app.config.update(
    SECRET_KEY=secret_key,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "true").lower() == "true",
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=14),
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    TURNSTILE_SITE_KEY=os.environ.get("TURNSTILE_SITE_KEY", ""),
    TURNSTILE_SECRET_KEY=os.environ.get("TURNSTILE_SECRET_KEY", ""),
    GOOGLE_CLIENT_ID=os.environ.get("GOOGLE_CLIENT_ID", ""),
    GOOGLE_CLIENT_SECRET=os.environ.get("GOOGLE_CLIENT_SECRET", ""),
    MICROSOFT_CLIENT_ID=os.environ.get("MICROSOFT_CLIENT_ID", ""),
    MICROSOFT_CLIENT_SECRET=os.environ.get("MICROSOFT_CLIENT_SECRET", ""),
    APPLE_CLIENT_ID=os.environ.get("APPLE_CLIENT_ID", ""),
    APPLE_TEAM_ID=os.environ.get("APPLE_TEAM_ID", ""),
    APPLE_KEY_ID=os.environ.get("APPLE_KEY_ID", ""),
    APPLE_PRIVATE_KEY=os.environ.get("APPLE_PRIVATE_KEY", ""),
    PUBLIC_BASE_URL=os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    or "https://" + os.environ.get("APP_HOST", "localhost"),
    DUMMY_PASSWORD_HASH=PasswordHasher().hash(secrets.token_urlsafe(24)),
)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
initialize()
app.register_blueprint(accounts_bp)


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


app.extensions["get_db"] = db


@app.teardown_appcontext
def _close(_exc):
    conn = g.pop("db", None)
    if conn:
        conn.close()


@app.errorhandler(HTTPException)
def _err(e):
    return jsonify(error=e.description), e.code


@app.after_request
def security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; "
        "form-action 'self'; "
        "script-src 'self' 'unsafe-inline' https://challenges.cloudflare.com; "
        "style-src 'self' 'unsafe-inline'; frame-src https://challenges.cloudflare.com; "
        "connect-src 'self' https://challenges.cloudflare.com; img-src 'self' data:"
    )
    if request.path.startswith(("/auth", "/admin", "/api/auth")):
        response.headers["Cache-Control"] = "no-store"
    if request.is_secure:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


@app.before_request
def authenticate_api_request():
    if request.path == "/admin" or request.path.startswith("/api/admin/"):
        require_cloudflare_access()
    if not request.path.startswith("/api/"):
        return
    unsafe = request.method not in ("GET", "HEAD", "OPTIONS")
    if unsafe:
        supplied = request.headers.get("X-CSRF-Token", "")
        expected = session.get("csrf_token", "")
        if not supplied or not expected or not secrets.compare_digest(supplied, expected):
            abort(400, "Invalid or missing CSRF token.")

    public = (
        request.path in {
            "/api/auth/config",
            "/api/auth/csrf",
            "/api/auth/providers",
            "/api/auth/google/start",
            "/api/auth/google/callback",
            "/api/auth/microsoft/start",
            "/api/auth/microsoft/callback",
            "/api/auth/register",
            "/api/auth/resend-verification",
            "/api/auth/verify",
            "/api/auth/provider/email",
            "/api/auth/provider/verify",
            "/api/auth/login",
            "/api/auth/password-reset/request",
            "/api/auth/password-reset/complete",
        }
    )
    if public:
        return

    user_id = session.get("user_id")
    if not user_id:
        abort(401, "Please sign in.")
    user = db().execute(
        "SELECT id, email, email_verified, is_admin, auth_version, personal_workspace_id, "
        "family_setup_completed "
        "FROM users WHERE id=?",
        (user_id,),
    ).fetchone()
    if (
        not user
        or not user["email_verified"]
        or user["auth_version"] != session.get("auth_version")
    ):
        session.clear()
        abort(401, "Please sign in again.")
    g.user = user
    db().execute(
        "UPDATE users SET last_activity_at=NOW() WHERE id=? "
        "AND (last_activity_at IS NULL OR last_activity_at < NOW() - INTERVAL '5 minutes')",
        (user_id,),
    )
    db().commit()

    workspace_exempt = {
        "/api/auth/logout",
        "/api/auth/me",
        "/api/families",
        "/api/families/convert",
        "/api/family-setup/complete",
        "/api/families/invites/accept",
        "/api/admin/users",
        "/api/admin/families",
        "/api/admin/smtp",
        "/api/admin/smtp/test",
    }
    if request.path in workspace_exempt or request.path.startswith(
        ("/api/admin/users/", "/api/admin/families/")
    ):
        return
    raw_workspace_id = request.headers.get("X-Workspace-ID") or request.args.get("workspace_id")
    try:
        workspace_id = int(raw_workspace_id)
    except (TypeError, ValueError):
        abort(400, "Select a planner workspace.")
    allowed = db().execute(
        """
        SELECT w.id FROM workspaces w
        LEFT JOIN users u ON u.personal_workspace_id=w.id AND u.id=?
        LEFT JOIN families f ON f.workspace_id=w.id
        LEFT JOIN family_memberships fm ON fm.family_id=f.id AND fm.user_id=?
        WHERE w.id=? AND (u.id IS NOT NULL OR fm.user_id IS NOT NULL)
        """,
        (user_id, user_id, workspace_id),
    ).fetchone()
    if not allowed:
        abort(403, "You cannot access that planner workspace.")
    g.workspace_id = workspace_id


# ---------------------------------------------------------------- meals

def meal_dict(r):
    return {
        "id": r["id"],
        "name": r["name"],
        "category": r["category"],
        "leftovers": bool(r["leftovers"]),
        "ingredients": [i for i in r["ingredients"].split("\n") if i],
        "shared": bool(r["shared"]),
    }


def clean_ingredient(s):
    return re.sub(r"\s+", " ", s).strip().lstrip("-•* ").strip()


def clean_meal(d):
    if not isinstance(d, dict):
        abort(400, "Invalid meal.")
    raw_name = d.get("name") or ""
    category = d.get("category") or ""
    leftovers = d.get("leftovers", False)
    if not isinstance(raw_name, str) or not isinstance(category, str):
        abort(400, "Invalid meal.")
    if not isinstance(leftovers, (bool, int)) or leftovers not in (False, True, 0, 1):
        abort(400, "Invalid meal.")
    name = raw_name.strip()
    if not name:
        abort(400, "A meal needs a name.")
    ing = d.get("ingredients") or []
    if isinstance(ing, str):
        ing = ing.split("\n")
    if not isinstance(ing, list) or any(not isinstance(item, str) for item in ing):
        abort(400, "Invalid ingredients.")
    ing = [i for i in (clean_ingredient(x) for x in ing) if i]
    return name[:120], category.strip()[:60], int(bool(leftovers)), "\n".join(ing)


@app.get("/api/meals")
def list_meals():
    rows = db().execute(
        """
        SELECT m.*, (sm.id IS NOT NULL) AS shared
        FROM meals m
        LEFT JOIN shared_meals sm ON sm.workspace_id=m.workspace_id AND sm.meal_id=m.id
        WHERE m.workspace_id=? ORDER BY m.name
        """,
        (g.workspace_id,),
    ).fetchall()
    return jsonify([meal_dict(r) for r in rows])


def _set_meal_sharing(body, meal_id):
    if "shared" not in body:
        return
    if not isinstance(body["shared"], bool):
        abort(400, "Invalid sharing setting.")
    workspace = db().execute(
        "SELECT kind FROM workspaces WHERE id=?",
        (g.workspace_id,),
    ).fetchone()
    if not workspace or workspace["kind"] != "family":
        abort(403, "Only family meals can be shared.")
    if body["shared"]:
        db().execute(
            "INSERT INTO shared_meals (workspace_id, meal_id) VALUES (?, ?) "
            "ON CONFLICT (workspace_id, meal_id) DO NOTHING",
            (g.workspace_id, meal_id),
        )
    else:
        db().execute(
            "DELETE FROM shared_meals WHERE workspace_id=? AND meal_id=?",
            (g.workspace_id, meal_id),
        )


@app.post("/api/meals")
def add_meal():
    body = request.get_json(silent=True) or {}
    vals = clean_meal(body)
    try:
        cur = db().execute(
            "INSERT INTO meals(workspace_id,name,category,leftovers,ingredients) "
            "VALUES (?,?,?,?,?) RETURNING id",
            (g.workspace_id, *vals),
        )
        meal_id = cur.fetchone()["id"]
        _set_meal_sharing(body, meal_id)
        db().commit()
    except IntegrityError:
        db().rollback()
        abort(409, "A meal with this name already exists.")
    return jsonify(id=meal_id), 201


@app.put("/api/meals/<int:mid>")
def edit_meal(mid):
    body = request.get_json(silent=True) or {}
    vals = clean_meal(body)
    try:
        cursor = db().execute(
            "UPDATE meals SET name=?,category=?,leftovers=?,ingredients=? "
            "WHERE workspace_id=? AND id=?",
            (*vals, g.workspace_id, mid),
        )
        if not cursor.rowcount:
            abort(404, "Meal not found.")
        _set_meal_sharing(body, mid)
        db().commit()
    except IntegrityError:
        db().rollback()
        abort(409, "A meal with this name already exists.")
    return jsonify(ok=True)


@app.delete("/api/meals/<int:mid>")
def delete_meal(mid):
    db().execute(
        "DELETE FROM meals WHERE workspace_id=? AND id=?",
        (g.workspace_id, mid),
    )
    db().commit()
    return jsonify(ok=True)


def _require_family_workspace():
    family = db().execute(
        "SELECT 1 FROM workspaces WHERE id=? AND kind='family'",
        (g.workspace_id,),
    ).fetchone()
    if not family:
        abort(403, "Shared dishes are available only in a family planner.")


@app.get("/api/shared-meals")
def list_shared_meals():
    _require_family_workspace()
    rows = db().execute(
        """
        SELECT sm.id, source.name AS source_family, m.name, m.category,
               m.leftovers, m.ingredients,
               EXISTS (
                   SELECT 1 FROM shared_meal_imports imports
                   WHERE imports.source_workspace_id=sm.workspace_id
                     AND imports.source_meal_id=sm.meal_id
                     AND imports.workspace_id=?
               ) AS imported
        FROM shared_meals sm
        JOIN meals m ON m.workspace_id=sm.workspace_id AND m.id=sm.meal_id
        JOIN workspaces source ON source.id=sm.workspace_id
        WHERE sm.workspace_id<>?
        ORDER BY source.name, m.name
        """,
        (g.workspace_id, g.workspace_id),
    ).fetchall()
    return jsonify(
        [
            {
                "id": row["id"],
                "source_family": row["source_family"],
                "name": row["name"],
                "category": row["category"],
                "leftovers": bool(row["leftovers"]),
                "ingredients": [item for item in row["ingredients"].split("\n") if item],
                "imported": bool(row["imported"]),
            }
            for row in rows
        ]
    )


@app.post("/api/shared-meals/<int:shared_meal_id>/import")
def import_shared_meal(shared_meal_id):
    _require_family_workspace()
    connection = db()
    source = connection.execute(
        """
        SELECT sm.workspace_id AS source_workspace_id, sm.meal_id AS source_meal_id,
               m.name, m.category, m.leftovers, m.ingredients
        FROM shared_meals sm
        JOIN meals m ON m.workspace_id=sm.workspace_id AND m.id=sm.meal_id
        WHERE sm.id=? AND sm.workspace_id<>?
        FOR SHARE OF sm
        """,
        (shared_meal_id, g.workspace_id),
    ).fetchone()
    if not source:
        abort(404, "Shared dish not found.")
    imported = connection.execute(
        "SELECT meal_id FROM shared_meal_imports "
        "WHERE source_workspace_id=? AND source_meal_id=? AND workspace_id=?",
        (source["source_workspace_id"], source["source_meal_id"], g.workspace_id),
    ).fetchone()
    if imported:
        abort(409, "This dish has already been added to your meals.")

    try:
        meal = connection.execute(
            "INSERT INTO meals (workspace_id, name, category, leftovers, ingredients) "
            "VALUES (?, ?, ?, ?, ?) RETURNING id",
            (
                g.workspace_id,
                source["name"],
                source["category"],
                source["leftovers"],
                source["ingredients"],
            ),
        ).fetchone()
        connection.execute(
            "INSERT INTO shared_meal_imports "
            "(source_workspace_id, source_meal_id, workspace_id, meal_id) "
            "VALUES (?, ?, ?, ?)",
            (
                source["source_workspace_id"],
                source["source_meal_id"],
                g.workspace_id,
                meal["id"],
            ),
        )
        connection.commit()
    except IntegrityError:
        connection.rollback()
        already_imported = connection.execute(
            "SELECT 1 FROM shared_meal_imports "
            "WHERE source_workspace_id=? AND source_meal_id=? AND workspace_id=?",
            (source["source_workspace_id"], source["source_meal_id"], g.workspace_id),
        ).fetchone()
        if already_imported:
            abort(409, "This dish has already been added to your meals.")
        abort(409, "A meal with this name already exists.")
    return jsonify(id=meal["id"]), 201


def truthy(s):
    return str(s).strip().lower() in ("yes", "y", "true", "1", "x")


def parse_import(text):
    """Blocks separated by blank lines. Either
         Name | Category | yes        followed by '- ingredient' lines
       or
         Name / Category: .. / Leftovers: .. / Ingredients: (list or comma separated)"""
    out = []
    for block in re.split(r"\n\s*\n", text.replace("\r", "").strip()):
        lines = [l.strip() for l in block.split("\n") if l.strip()]
        if not lines:
            continue
        name, cat, lo, ings = lines[0], "", False, []
        if "|" in name:
            p = [x.strip() for x in name.split("|")]
            name, cat, lo = p[0], (p[1] if len(p) > 1 else ""), (len(p) > 2 and truthy(p[2]))
        for l in lines[1:]:
            low = l.lower()
            if low.startswith("category:"):
                cat = l.split(":", 1)[1].strip()
            elif low.startswith("leftovers:"):
                lo = truthy(l.split(":", 1)[1])
            elif low.startswith("ingredients:"):
                rest = l.split(":", 1)[1]
                ings += [x for x in rest.split(",") if x.strip()]
            else:
                ings.append(l)
        if name:
            out.append({"name": name, "category": cat, "leftovers": lo, "ingredients": ings})
    return out


@app.get("/api/meals/export")
def export_meals():
    rows = db().execute(
        "SELECT * FROM meals WHERE workspace_id=? ORDER BY name",
        (g.workspace_id,),
    ).fetchall()
    blocks = []
    for r in rows:
        head = f"{r['name']} | {r['category']} | {'yes' if r['leftovers'] else 'no'}"
        blocks.append("\n".join([head] + [f"- {i}" for i in r["ingredients"].split("\n") if i]))
    return Response("\n\n".join(blocks) + "\n", mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=meals.txt"})


@app.post("/api/meals/import")
def import_meals():
    added = skipped = 0
    for m in parse_import(request.get_data(as_text=True)):
        inserted = db().execute(
            "INSERT INTO meals(workspace_id,name,category,leftovers,ingredients) "
            "VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING RETURNING id",
            (g.workspace_id, *clean_meal(m)),
        ).fetchone()
        if inserted:
            added += 1
        else:
            skipped += 1
    db().commit()
    return jsonify(added=added, skipped=skipped)


# ---------------------------------------------------------------- plan

def parse_day(s):
    try:
        return date.fromisoformat(s)
    except (TypeError, ValueError):
        abort(400, "Invalid date.")


@app.get("/api/plan")
def get_plan():
    start, end = parse_day(request.args.get("start")), parse_day(request.args.get("end"))
    rows = db().execute(
        "SELECT p.day, p.kind, p.meal_id, COALESCE(m.name, p.label) AS name, m.category AS category "
        "FROM plan p LEFT JOIN meals m ON m.workspace_id=p.workspace_id AND m.id=p.meal_id "
        "WHERE p.workspace_id=? AND p.day BETWEEN ? AND ? ORDER BY p.day",
        (g.workspace_id, start.isoformat(), end.isoformat()),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/plan/clear")
def clear_plan():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        abort(400, "Invalid calendar update.")
    c = db()
    if "month" in body:
        if "days" in body or "all" in body:
            abort(400, "Choose either the viewed month or specific days to clear.")
        month = body.get("month")
        if not isinstance(month, str):
            abort(400, "Invalid date.")
        start = parse_day(f"{month}-01")
        if start.strftime("%Y-%m") != month:
            abort(400, "Invalid date.")
        if start.year == 9999 and start.month == 12:
            abort(400, "Invalid date.")
        next_year = start.year + (1 if start.month == 12 else 0)
        end = date(next_year, start.month % 12 + 1, 1)
        cleared = c.execute(
            "DELETE FROM plan WHERE workspace_id=? AND day>=? AND day<?",
            (g.workspace_id, start.isoformat(), end.isoformat()),
        ).rowcount
        c.commit()
        return jsonify(cleared=cleared)
    if body.get("all") is True:
        abort(400, "Choose either the viewed month or specific days to clear.")

    days = body.get("days")
    if not isinstance(days, list) or not days or len(days) > 62:
        abort(400, "Choose between 1 and 62 calendar days to clear.")
    if any(not isinstance(day, str) for day in days):
        abort(400, "Invalid date.")
    selected = {parse_day(day).isoformat() for day in days}

    placeholders = ",".join("?" for _ in selected)
    meals = c.execute(
        f"SELECT day, meal_id FROM plan WHERE workspace_id=? AND kind='meal' "
        f"AND day IN ({placeholders})",
        (g.workspace_id, *selected),
    ).fetchall()
    for meal in meals:
        next_day = (parse_day(meal["day"]) + timedelta(days=1)).isoformat()
        if next_day not in selected:
            leftover = c.execute(
                "SELECT kind, meal_id FROM plan WHERE workspace_id=? AND day=?",
                (g.workspace_id, next_day),
            ).fetchone()
            if leftover and leftover["kind"] == "leftover" and leftover["meal_id"] == meal["meal_id"]:
                selected.add(next_day)

    placeholders = ",".join("?" for _ in selected)
    cleared = c.execute(
        f"DELETE FROM plan WHERE workspace_id=? AND day IN ({placeholders})",
        (g.workspace_id, *selected),
    ).rowcount
    c.commit()
    return jsonify(cleared=cleared)


def apply_plan_day(c, workspace_id, day, kind, meal=None, label=""):
    next_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    old = c.execute(
        "SELECT kind, meal_id FROM plan WHERE workspace_id=? AND day=?",
        (workspace_id, day),
    ).fetchone()
    if old and old["kind"] == "meal":
        next_entry = c.execute(
            "SELECT kind, meal_id FROM plan WHERE workspace_id=? AND day=?",
            (workspace_id, next_day),
        ).fetchone()
        if next_entry and next_entry["kind"] == "leftover" and next_entry["meal_id"] == old["meal_id"]:
            c.execute(
                "DELETE FROM plan WHERE workspace_id=? AND day=?",
                (workspace_id, next_day),
            )

    if kind == "custom" and label.strip():
        c.execute(
            "INSERT INTO plan (workspace_id, day, kind, meal_id, label) "
            "VALUES (?,?,?,?,?) ON CONFLICT (workspace_id, day) DO UPDATE SET "
            "kind=EXCLUDED.kind, meal_id=EXCLUDED.meal_id, label=EXCLUDED.label",
            (workspace_id, day, "custom", None, label.strip()[:80]),
        )
    elif kind in ("meal", "leftover"):
        c.execute(
            "INSERT INTO plan (workspace_id, day, kind, meal_id, label) "
            "VALUES (?,?,?,?,?) ON CONFLICT (workspace_id, day) DO UPDATE SET "
            "kind=EXCLUDED.kind, meal_id=EXCLUDED.meal_id, label=EXCLUDED.label",
            (workspace_id, day, kind, meal["id"], meal["name"]),
        )
        if kind == "meal" and meal["leftovers"]:
            c.execute(
                "INSERT INTO plan (workspace_id, day, kind, meal_id, label) "
                "VALUES (?,?,?,?,?) ON CONFLICT (workspace_id, day) DO UPDATE SET "
                "kind=EXCLUDED.kind, meal_id=EXCLUDED.meal_id, label=EXCLUDED.label",
                (workspace_id, next_day, "leftover", meal["id"], meal["name"]),
            )
    else:
        c.execute(
            "DELETE FROM plan WHERE workspace_id=? AND day=?",
            (workspace_id, day),
        )


@app.post("/api/plan/bulk")
def bulk_plan():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        abort(400, "Invalid calendar update.")
    days = body.get("days")
    if not isinstance(days, list) or not days or len(days) > 62:
        abort(400, "Choose between 1 and 62 calendar days to update.")
    if any(not isinstance(day, str) for day in days):
        abort(400, "Invalid date.")
    days = sorted({parse_day(day).isoformat() for day in days})

    kind = body.get("kind")
    if kind not in ("meal", "leftover", "custom", "clear"):
        abort(400, "Choose a plan option.")
    c = db()
    meal = None
    if kind in ("meal", "leftover"):
        meal = c.execute(
            "SELECT * FROM meals WHERE workspace_id=? AND id=?",
            (g.workspace_id, body.get("meal_id")),
        ).fetchone()
        if not meal:
            abort(400, "Unknown meal.")
    label = body.get("label") or ""
    if not isinstance(label, str):
        abort(400, "Invalid note.")
    if kind == "custom" and not label.strip():
        abort(400, "Enter a note, or choose Nothing.")

    for day in days:
        apply_plan_day(c, g.workspace_id, day, kind, meal, label)
    c.commit()
    return jsonify(updated=len(days))


@app.put("/api/plan/<day>")
def put_day(day):
    d = parse_day(day)
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        abort(400, "Invalid calendar update.")
    kind = body.get("kind")
    if kind not in ("meal", "leftover", "custom", "clear"):
        abort(400, "Choose a plan option.")
    label = body.get("label") or ""
    if not isinstance(label, str):
        abort(400, "Invalid note.")
    c = db()
    meal = None
    if kind in ("meal", "leftover"):
        meal = c.execute(
            "SELECT * FROM meals WHERE workspace_id=? AND id=?",
            (g.workspace_id, body.get("meal_id")),
        ).fetchone()
        if not meal:
            abort(400, "Unknown meal.")
    if kind == "custom" and not label.strip():
        abort(400, "Enter a note, or choose Nothing.")
    apply_plan_day(c, g.workspace_id, day, kind, meal, label)
    c.commit()
    return jsonify(ok=True)


def pick(d, cur, meals):
    """Choose a meal for day d. Returns (meal, was_forced_repeat)."""
    used, near = {}, []
    for k, e in cur.items():
        gap = abs((k - d).days)
        if e["kind"] == "meal" and e["meal_id"] in meals and gap < GAP_DAYS:
            used[e["meal_id"]] = min(gap, used.get(e["meal_id"], gap))
        if 0 < gap <= 2 and e["meal_id"] in meals:
            near.append(meals[e["meal_id"]]["category"].lower())
    free = [m for m in meals.values() if m["id"] not in used]
    if free:  # prefer a category that hasn't just been served
        varied = [m for m in free if not m["category"] or m["category"].lower() not in near]
        return random.choice(varied or free), 0
    # Pool too small: reuse whichever meal was served longest ago.
    best = max(used.values())
    return random.choice([meals[i] for i, g_ in used.items() if g_ == best]), 1


def generate(start, end, replace):
    c = db()
    meals = {
        r["id"]: dict(r)
        for r in c.execute("SELECT * FROM meals WHERE workspace_id=?", (g.workspace_id,))
    }
    if not meals:
        abort(400, "Add some meals first.")
    lo, hi = start - timedelta(GAP_DAYS), end + timedelta(GAP_DAYS + 1)
    cur = {
        date.fromisoformat(r["day"]): dict(r)
        for r in c.execute(
            "SELECT * FROM plan WHERE workspace_id=? AND day BETWEEN ? AND ?",
            (g.workspace_id, lo.isoformat(), hi.isoformat()),
        )
    }
    after = end + timedelta(1)
    old_last = cur.get(end)
    if replace:
        for k in [k for k in cur if start <= k <= end]:
            del cur[k]

    written, reused = {}, 0
    d = start
    while d <= end:
        if d not in cur:
            prev = cur.get(d - timedelta(1))
            pm = meals.get(prev["meal_id"]) if prev and prev["kind"] == "meal" else None
            if pm and pm["leftovers"]:
                e = {"kind": "leftover", "meal_id": pm["id"], "label": pm["name"]}
            else:
                m, again = pick(d, cur, meals)
                reused += again
                e = {"kind": "meal", "meal_id": m["id"], "label": m["name"]}
            cur[d] = written[d] = e
        d += timedelta(1)

    # Leftovers from the last planned day spill into the day after the range.
    stale = None
    if replace and old_last and old_last["kind"] == "meal":
        n = cur.get(after)
        if n and n["kind"] == "leftover" and n["meal_id"] == old_last["meal_id"]:
            stale = after
            del cur[after]
    last = cur.get(end)
    if last and last["kind"] == "meal" and after not in cur:
        m = meals.get(last["meal_id"])
        if m and m["leftovers"]:
            cur[after] = written[after] = {"kind": "leftover", "meal_id": m["id"], "label": m["name"]}
    if stale and stale not in written:
        c.execute(
            "DELETE FROM plan WHERE workspace_id=? AND day=?",
            (g.workspace_id, stale.isoformat()),
        )

    c.executemany(
        "INSERT INTO plan (workspace_id, day, kind, meal_id, label) VALUES (?,?,?,?,?) "
        "ON CONFLICT (workspace_id, day) DO UPDATE SET kind=EXCLUDED.kind, "
        "meal_id=EXCLUDED.meal_id, label=EXCLUDED.label",
        [(g.workspace_id, k.isoformat(), e["kind"], e["meal_id"], e["label"]) for k, e in written.items()],
    )
    c.commit()
    return len([k for k in written if start <= k <= end]), reused


@app.post("/api/generate")
def api_generate():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        abort(400, "Invalid calendar update.")
    start, end = parse_day(body.get("start")), parse_day(body.get("end"))
    if end < start or (end - start).days > 62:
        abort(400, "Choose a range of up to two months.")
    replace = body.get("replace", False)
    if not isinstance(replace, bool):
        abort(400, "Invalid calendar update.")
    planned, reused = generate(start, end, replace)
    return jsonify(planned=planned, reused=reused)


# ---------------------------------------------------------------- shopping list

UNITS = {"g", "kg", "ml", "cl", "dl", "l", "tsp", "tbsp", "cup", "cups", "oz", "lb", "stk", "spsk", "tsk",
         "pcs", "can", "cans", "pack", "packs"}
QTY = re.compile(r"^(\d+(?:[.,]\d+)?)\s*(?:[x×]\s+)?(.*)$", re.I)


def singular(name):
    words = name.lower().split()
    w = words[-1]
    if w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith("oes"):
        w = w[:-2]
    elif w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        w = w[:-1]
    words[-1] = w
    return " ".join(words)


def parse_ingredient(line):
    """'500 g minced beef' -> (key, 'minced beef', 500.0, 'g'); 'Onion' -> ('onion', 'Onion', None, '')."""
    line = clean_ingredient(line)
    qty, unit, name = None, "", line
    m = QTY.match(line)
    if m and m.group(2).strip():
        qty, name = float(m.group(1).replace(",", ".")), m.group(2).strip()
        first, _, rest = name.partition(" ")
        if first.lower().rstrip(".") in UNITS and rest:
            unit, name = first.lower().rstrip("."), rest.strip()
    return singular(name), name[:1].upper() + name[1:], qty, unit


def fmt_qty(q, unit):
    s = f"{q:g}"
    return f"{s} {unit}" if unit else s


@app.get("/api/shopping")
def shopping():
    ws = parse_day(request.args.get("week"))
    ws -= timedelta(ws.weekday())  # Monday
    we = ws + timedelta(6)
    rows = db().execute(
        "SELECT m.name, m.ingredients FROM plan p JOIN meals m ON m.id = p.meal_id "
        "WHERE p.workspace_id=? AND m.workspace_id=p.workspace_id AND p.kind='meal' "
        "AND p.day BETWEEN ? AND ? ORDER BY p.day",
        (g.workspace_id, ws.isoformat(), we.isoformat()),
    ).fetchall()  # leftover days are kind='leftover' and never contribute
    items, names = {}, []
    for r in rows:
        if r["name"] not in names:
            names.append(r["name"])
        for line in r["ingredients"].split("\n"):
            if not line:
                continue
            key, name, qty, unit = parse_ingredient(line)
            it = items.setdefault(key, {"key": key, "name": name, "qty": {}, "plain": 0})
            if qty is None:
                it["plain"] += 1
            else:
                it["qty"][unit] = it["qty"].get(unit, 0) + qty
    out = []
    for it in items.values():
        parts = [fmt_qty(q, u) for u, q in it["qty"].items()]
        if parts and it["plain"]:
            parts.append(f"+ {it['plain']} more")
        elif it["plain"] > 1:
            parts.append(f"×{it['plain']}")
        out.append({"key": it["key"], "name": it["name"], "amount": " + ".join(parts).replace("+ + ", "+ ")})
    out.sort(key=lambda i: i["name"].lower())
    checked = {
        row["item_key"]
        for row in db().execute(
            "SELECT item_key FROM shopping_checks WHERE workspace_id=? AND week_start=? AND checked=TRUE",
            (g.workspace_id, ws.isoformat()),
        )
    }
    for item in out:
        item["checked"] = item["key"] in checked
    return jsonify(start=ws.isoformat(), end=we.isoformat(), meals=names, items=out)


@app.put("/api/shopping/checks")
def update_shopping_check():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        abort(400, "Invalid shopping check.")
    week_start = parse_day(body.get("week"))
    week_start -= timedelta(week_start.weekday())
    item_key = body.get("key")
    checked = body.get("checked")
    if not isinstance(item_key, str) or not item_key or len(item_key) > 200:
        abort(400, "Invalid shopping item.")
    if not isinstance(checked, bool):
        abort(400, "Invalid shopping check.")
    if checked:
        db().execute(
            "INSERT INTO shopping_checks (workspace_id, week_start, item_key, checked) "
            "VALUES (?, ?, ?, TRUE) ON CONFLICT (workspace_id, week_start, item_key) "
            "DO UPDATE SET checked=TRUE, updated_at=NOW()",
            (g.workspace_id, week_start.isoformat(), item_key),
        )
    else:
        db().execute(
            "DELETE FROM shopping_checks WHERE workspace_id=? AND week_start=? AND item_key=?",
            (g.workspace_id, week_start.isoformat(), item_key),
        )
    db().commit()
    return jsonify(ok=True)


@app.get("/")
def index():
    if not session.get("user_id"):
        return redirect("/auth")
    return app.send_static_file("index.html")


@app.get("/auth")
def auth_page():
    return app.send_static_file("auth.html")


@app.get("/privacy")
def privacy_page():
    return app.send_static_file("privacy.html")


@app.get("/data-deletion")
def data_deletion_page():
    return app.send_static_file("data-deletion.html")


@app.get("/admin")
def admin_page():
    user_id = session.get("user_id")
    if not user_id:
        return redirect("/auth")
    user = db().execute("SELECT is_admin FROM users WHERE id=?", (user_id,)).fetchone()
    if not user or not user["is_admin"]:
        abort(403, "Administrator access required.")
    return app.send_static_file("admin.html")


@app.cli.command("create-admin")
@click.option("--email", prompt=True)
def create_admin(email):
    """Create the initial verified application administrator."""
    email = email.strip().lower()
    if not EMAIL_RE.fullmatch(email):
        raise click.ClickException("Enter a valid email address.")
    password = click.prompt("Password", hide_input=True, confirmation_prompt=True)
    password_hash = hash_password(password)
    connection = db()
    try:
        user = connection.execute(
            "INSERT INTO users (email, password_hash, email_verified, is_admin) "
            "VALUES (?, ?, TRUE, TRUE) RETURNING id",
            (email, password_hash),
        ).fetchone()
        workspace = connection.execute(
            "INSERT INTO workspaces (kind, name) VALUES ('personal', ?) RETURNING id",
            (email.split("@", 1)[0][:80],),
        ).fetchone()
        connection.execute(
            "UPDATE users SET personal_workspace_id=? WHERE id=?",
            (workspace["id"], user["id"]),
        )
        connection.commit()
    except IntegrityError as exc:
        connection.rollback()
        raise click.ClickException("An account with that email already exists.") from exc
    click.echo(f"Administrator account created for {email}.")


@app.cli.command("import-sqlite")
@click.argument("sqlite_path", type=click.Path(exists=True, dir_okay=False))
@click.option("--email", required=True, help="Verified administrator to receive the legacy data.")
def import_sqlite(sqlite_path, email):
    """Import the legacy SQLite planner into an administrator's personal workspace."""
    email = email.strip().lower()
    connection = db()
    admin = connection.execute(
        "SELECT id, personal_workspace_id FROM users WHERE email=? AND is_admin=TRUE",
        (email,),
    ).fetchone()
    if not admin:
        raise click.ClickException("Create the administrator account before importing data.")
    if connection.execute(
        "SELECT EXISTS (SELECT 1 FROM users WHERE id<>?)",
        (admin["id"],),
    ).fetchone()["exists"]:
        raise click.ClickException("Import legacy data before allowing other accounts to register.")
    if connection.execute(
        "SELECT EXISTS (SELECT 1 FROM meals WHERE workspace_id=?) "
        "OR EXISTS (SELECT 1 FROM plan WHERE workspace_id=?) AS has_data",
        (admin["personal_workspace_id"], admin["personal_workspace_id"]),
    ).fetchone()["has_data"]:
        raise click.ClickException("The administrator's personal planner is not empty.")
    legacy = sqlite3.connect(sqlite_path)
    legacy.row_factory = sqlite3.Row
    try:
        meals = legacy.execute(
            "SELECT id, name, category, leftovers, ingredients FROM meals ORDER BY id"
        ).fetchall()
        plans = legacy.execute(
            "SELECT day, kind, meal_id, label FROM plan ORDER BY day"
        ).fetchall()
    except sqlite3.Error as exc:
        raise click.ClickException(f"Could not read the legacy SQLite database: {exc}") from exc
    finally:
        legacy.close()
    workspace_id = admin["personal_workspace_id"]
    try:
        connection.executemany(
            "INSERT INTO meals (id, workspace_id, name, category, leftovers, ingredients) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (row["id"], workspace_id, row["name"], row["category"],
                 row["leftovers"], row["ingredients"])
                for row in meals
            ],
        )
        connection.executemany(
            "INSERT INTO plan (workspace_id, day, kind, meal_id, label) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (workspace_id, row["day"], row["kind"], row["meal_id"], row["label"])
                for row in plans
            ],
        )
        connection.execute(
            "SELECT setval(pg_get_serial_sequence('meals', 'id'), "
            "COALESCE(MAX(id), 1), MAX(id) IS NOT NULL) FROM meals"
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    click.echo(f"Imported {len(meals)} meals and {len(plans)} calendar entries.")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "8080")))
