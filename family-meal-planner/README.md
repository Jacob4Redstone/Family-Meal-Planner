# Family Meal Planner

Meals → automatic planning → leftovers → shared weekly shopping lists.

## Features

- Danish and English interface, with the language preference saved in the browser.
- Monthly and weekly planning, manual edits, bulk edits, leftovers, and shopping lists.
- Email/password accounts with verified email, password reset, and Cloudflare Turnstile signup checks.
- Private personal planners and a shared family planner. A user can join one family; its members share meals, calendar, shopping list, and checked-off grocery items. Members can invite and remove other members; the family owner cannot be removed.
- Google and Facebook sign-in are not included yet.

## Deployment and security

PostgreSQL runs on the same host as the app. It is not published to the host or Cloudflare Tunnel. Do not expose port `5432` or forward the app's origin port from your router. Cloudflare Access is an additional MFA gate for administrator pages; ordinary users sign in with their planner account.

### Docker Compose

1. Copy `.env.example` to `.env`. Fill in long random values for `POSTGRES_PASSWORD` and `APP_SECRET_KEY`, generate a Fernet key for `SMTP_SETTINGS_KEY`, set `PUBLIC_BASE_URL`, and add Cloudflare Access team-domain and audience values.
2. Keep the Turnstile keys blank for now. Add them only after the administrator is created and any existing SQLite data has been imported. Keep `.env` private; it is ignored by Git.
3. Start the app and PostgreSQL:

       docker compose up -d --build

   PostgreSQL is only reachable on Compose's private network. The app port is bound to host loopback for a host-based Cloudflare Tunnel.
4. Configure a Cloudflare Access application with MFA required for `/admin` and `/api/admin/*`. The app validates Cloudflare's signed Access JWT as well as requiring an app administrator account.
5. Create the initial administrator from the app container:

       docker compose exec mealplanner flask --app app create-admin --email admin@example.com

   The command prompts for a password. Do this before enabling public registration.
6. Sign in, visit `/admin`, and configure SMTP. SMTP settings are encrypted in PostgreSQL using `SMTP_SETTINGS_KEY`; the key itself stays outside the database.
7. After initial setup and any migration, add the Turnstile site and secret keys to `.env`, then apply the environment change with `docker compose up -d --force-recreate mealplanner`. Public signup is enabled only when both SMTP and Turnstile are configured. Verification, reset, and family-invitation emails use the configured SMTP server.

`SMTP_SETTINGS_KEY` can be generated with Python after installing the app dependencies:

    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

### Proxmox LXC

The installers provision PostgreSQL locally and write database and cryptographic secrets to `/etc/mealplanner.env`. The app service and PostgreSQL remain on the LXC. Set `PUBLIC_BASE_URL`, `CF_ACCESS_TEAM_DOMAIN`, and `CF_ACCESS_AUD` in that file, configure the Cloudflare Access MFA application, then restart `mealplanner`.

Create the initial admin by loading the environment and running Flask as the service user:

    set -a
    . /etc/mealplanner.env
    set +a
    cd /opt/mealplanner
    runuser --preserve-environment -u mealplanner -- /opt/mealplanner/venv/bin/flask --app app create-admin --email admin@example.com

Sign in at the app, open `/admin`, configure SMTP, and then add Turnstile site and secret keys to `/etc/mealplanner.env` and restart the service. The installer binds the app to the LXC network interface on port `8080`; route the Cloudflare Tunnel to the LXC, and do not forward that port from the public Internet.

### Migrating the existing SQLite planner

The previous SQLite file is not deleted or modified. Back it up first. After creating the administrator and before allowing public signup, import it into that administrator's personal workspace:

    flask --app app import-sqlite /path/to/mealplanner.db --email admin@example.com

For the existing Proxmox installation, the file is normally `/var/lib/mealplanner/mealplanner.db`. Run the command as the `mealplanner` service user with `/etc/mealplanner.env` loaded, as in the bootstrap example above. For Docker, copy the old database file into the app container or mount it read-only, then use its container path.

The import refuses to run after another account exists or if the administrator's personal planner already contains data. It preserves meal IDs and calendar entries, including installations where `plan` has extra columns. Keep the SQLite backup until the PostgreSQL data has been checked.

For Docker, leave the Turnstile keys blank until this import is complete. Then add the keys to `.env` and run `docker compose up -d --force-recreate mealplanner` to enable public registration.

### Backups

Back up PostgreSQL and keep the encryption key separately:

    pg_dump --format=custom --file=mealplanner.dump "$DATABASE_URL"

Also back up `SMTP_SETTINGS_KEY`, `APP_SECRET_KEY`, and the Cloudflare/Turnstile configuration securely. Losing `SMTP_SETTINGS_KEY` prevents the app from decrypting saved SMTP credentials.

## Import format

Meals → Import accepts blocks separated by a blank line:

    Lasagne | Pasta | yes
    - Minced beef
    - Onion

    Fish and chips
    Category: Fish
    Leftovers: No
    Ingredients:
    Cod
    Potatoes

The import format's field names remain English, regardless of the interface language.

## Planning behavior

- Meals avoid repeats within 21 days where possible; leftovers reserve the next day.
- Shopping lists run Monday–Sunday, merge matching ingredients, and exclude leftover days.
- Shopping-list checkmarks are stored per workspace and week, so family members see the same checked items.
- On mobile, each calendar week is displayed as a list of days.
