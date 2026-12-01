import os

import psycopg
from psycopg.rows import dict_row


SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS workspaces (
        id BIGSERIAL PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('personal', 'family')),
        name TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS users (
        id BIGSERIAL PRIMARY KEY,
        email TEXT NOT NULL UNIQUE,
        password_hash TEXT,
        email_verified BOOLEAN NOT NULL DEFAULT FALSE,
        is_admin BOOLEAN NOT NULL DEFAULT FALSE,
        auth_version INTEGER NOT NULL DEFAULT 0,
        personal_workspace_id BIGINT REFERENCES workspaces(id),
        family_setup_completed BOOLEAN NOT NULL DEFAULT TRUE,
        last_login_at TIMESTAMPTZ,
        last_activity_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "ALTER TABLE users ALTER COLUMN password_hash DROP NOT NULL",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS family_setup_completed BOOLEAN NOT NULL DEFAULT TRUE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMPTZ",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_activity_at TIMESTAMPTZ",
    """
    CREATE TABLE IF NOT EXISTS provider_identities (
        provider TEXT NOT NULL CHECK (
            provider IN ('google', 'microsoft', 'apple')
        ),
        subject TEXT NOT NULL,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (provider, subject)
    )
    """,
    "DELETE FROM provider_identities WHERE provider='facebook'",
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid='provider_identities'::regclass
              AND conname='provider_identities_provider_check'
              AND position('apple' IN pg_get_constraintdef(oid)) > 0
              AND position('facebook' IN pg_get_constraintdef(oid)) = 0
        ) THEN
            ALTER TABLE provider_identities
                DROP CONSTRAINT IF EXISTS provider_identities_provider_check;
            ALTER TABLE provider_identities
                ADD CONSTRAINT provider_identities_provider_check
                CHECK (provider IN ('google', 'microsoft', 'apple'));
        END IF;
    END;
    $$
    """,
    """
    CREATE INDEX IF NOT EXISTS provider_identities_by_user
    ON provider_identities (user_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS pending_provider_logins (
        token_hash TEXT PRIMARY KEY,
        provider TEXT NOT NULL CHECK (
            provider IN ('google', 'microsoft', 'apple')
        ),
        subject TEXT NOT NULL,
        email TEXT,
        email_token_hash TEXT UNIQUE,
        expires_at TIMESTAMPTZ NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "DELETE FROM pending_provider_logins WHERE provider='facebook'",
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid='pending_provider_logins'::regclass
              AND conname='pending_provider_logins_provider_check'
              AND position('apple' IN pg_get_constraintdef(oid)) > 0
              AND position('facebook' IN pg_get_constraintdef(oid)) = 0
        ) THEN
            ALTER TABLE pending_provider_logins
                DROP CONSTRAINT IF EXISTS pending_provider_logins_provider_check;
            ALTER TABLE pending_provider_logins
                ADD CONSTRAINT pending_provider_logins_provider_check
                CHECK (provider IN ('google', 'microsoft', 'apple'));
        END IF;
    END;
    $$
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS users_personal_workspace
    ON users (personal_workspace_id)
    WHERE personal_workspace_id IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS families (
        id BIGSERIAL PRIMARY KEY,
        workspace_id BIGINT NOT NULL UNIQUE REFERENCES workspaces(id) ON DELETE CASCADE,
        created_by BIGINT NOT NULL REFERENCES users(id),
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS family_memberships (
        user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        family_id BIGINT NOT NULL REFERENCES families(id) ON DELETE CASCADE,
        role TEXT NOT NULL CHECK (role IN ('owner', 'member')),
        joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS family_membership_by_family
    ON family_memberships (family_id)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS family_single_owner
    ON family_memberships (family_id)
    WHERE role='owner'
    """,
    """
    CREATE TABLE IF NOT EXISTS meals (
        id BIGSERIAL PRIMARY KEY,
        workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        category TEXT NOT NULL DEFAULT '',
        leftovers INTEGER NOT NULL DEFAULT 0,
        ingredients TEXT NOT NULL DEFAULT '',
        UNIQUE (workspace_id, id)
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS meals_workspace_name
    ON meals (workspace_id, LOWER(name))
    """,
    """
    CREATE TABLE IF NOT EXISTS shared_meals (
        id BIGSERIAL PRIMARY KEY,
        workspace_id BIGINT NOT NULL,
        meal_id BIGINT NOT NULL,
        shared_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (workspace_id, meal_id),
        FOREIGN KEY (workspace_id, meal_id)
            REFERENCES meals (workspace_id, id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS shared_meal_imports (
        source_workspace_id BIGINT NOT NULL,
        source_meal_id BIGINT NOT NULL,
        workspace_id BIGINT NOT NULL,
        meal_id BIGINT NOT NULL,
        imported_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (source_workspace_id, source_meal_id, workspace_id),
        FOREIGN KEY (source_workspace_id, source_meal_id)
            REFERENCES meals (workspace_id, id) ON DELETE CASCADE,
        FOREIGN KEY (workspace_id, meal_id)
            REFERENCES meals (workspace_id, id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS plan (
        workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
        day TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('meal', 'leftover', 'custom')),
        meal_id BIGINT,
        label TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (workspace_id, day)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_tokens (
        token_hash TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('verify', 'reset')),
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        expires_at TIMESTAMPTZ NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS family_invites (
        id BIGSERIAL PRIMARY KEY,
        family_id BIGINT NOT NULL REFERENCES families(id) ON DELETE CASCADE,
        email TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE,
        invited_by BIGINT NOT NULL REFERENCES users(id),
        expires_at TIMESTAMPTZ NOT NULL,
        accepted_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS family_invites_pending
    ON family_invites (family_id, LOWER(email))
    WHERE accepted_at IS NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS app_settings (
        key TEXT PRIMARY KEY,
        encrypted_value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rate_limits (
        key TEXT PRIMARY KEY,
        window_started TIMESTAMPTZ NOT NULL,
        hits INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS shopping_checks (
        workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
        week_start TEXT NOT NULL,
        item_key TEXT NOT NULL,
        checked BOOLEAN NOT NULL DEFAULT TRUE,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (workspace_id, week_start, item_key)
    )
    """,
)


class Database:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, params=()):
        return self.connection.execute(query.replace("?", "%s"), params)

    def executemany(self, query, params):
        return self.connection.cursor().executemany(query.replace("?", "%s"), params)

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def close(self):
        self.connection.close()


def connect():
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL must be configured before starting the app.")
    return Database(psycopg.connect(url, row_factory=dict_row))


def initialize():
    db = connect()
    try:
        for statement in SCHEMA:
            db.execute(statement)
        db.execute(
            "DELETE FROM auth_tokens WHERE expires_at < NOW() - INTERVAL '1 day'"
        )
        db.execute(
            "DELETE FROM pending_provider_logins WHERE expires_at < NOW() - INTERVAL '1 day'"
        )
        db.execute(
            "DELETE FROM rate_limits WHERE window_started < NOW() - INTERVAL '1 day'"
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
