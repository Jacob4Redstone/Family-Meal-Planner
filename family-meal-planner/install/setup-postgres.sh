#!/usr/bin/env bash
set -Eeuo pipefail

ENV_FILE="/etc/mealplanner.env"
PYTHON="/opt/mealplanner/venv/bin/python"

if [[ -f "$ENV_FILE" ]] && grep -q '^DATABASE_URL=' "$ENV_FILE"; then
  exit 0
fi

apt-get update -qq
apt-get install -y -qq postgresql openssl
systemctl enable --now postgresql

DB_PASSWORD="$(openssl rand -hex 32)"
runuser -u postgres -- psql -v ON_ERROR_STOP=1 <<SQL
DO \$\$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='mealplanner') THEN
    CREATE ROLE mealplanner LOGIN PASSWORD '$DB_PASSWORD';
  ELSE
    ALTER ROLE mealplanner WITH LOGIN PASSWORD '$DB_PASSWORD';
  END IF;
END
\$\$;
SELECT 'CREATE DATABASE mealplanner OWNER mealplanner'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname='mealplanner')\gexec
ALTER DATABASE mealplanner OWNER TO mealplanner;
SQL

APP_SECRET_KEY="$(openssl rand -hex 32)"
SMTP_SETTINGS_KEY="$("$PYTHON" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
cat >"$ENV_FILE" <<EOF
DATABASE_URL=postgresql://mealplanner:${DB_PASSWORD}@127.0.0.1/mealplanner
APP_SECRET_KEY=${APP_SECRET_KEY}
SMTP_SETTINGS_KEY=${SMTP_SETTINGS_KEY}
PUBLIC_BASE_URL=https://replace-with-your-hostname.example
SESSION_COOKIE_SECURE=true
TURNSTILE_SITE_KEY=
TURNSTILE_SECRET_KEY=
CF_ACCESS_TEAM_DOMAIN=
CF_ACCESS_AUD=
GUNICORN_CMD_ARGS=--bind=0.0.0.0:8080
EOF
chown root:mealplanner "$ENV_FILE"
chmod 0640 "$ENV_FILE"
