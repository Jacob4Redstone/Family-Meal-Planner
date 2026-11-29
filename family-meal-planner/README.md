# Family Meal Planner

Meals → automatic planning → leftovers → shared weekly shopping lists.

## Features

- Danish and English interface, with the language preference saved in the browser.
- Monthly and weekly planning, manual edits, bulk edits, leftovers, and shopping lists.
- Email/password accounts with verified email, password reset, and Cloudflare Turnstile signup checks. Google, Apple, and Facebook sign-in are supported when configured.
- Private personal planners and a shared family planner. A user can join one family; its members share meals, calendar, shopping list, and checked-off grocery items. Members can invite and remove other members; the family owner cannot be removed.

### External identity providers

Provider credentials are optional. Set the relevant variables in `/etc/mealplanner.env` (Proxmox) or `.env` (Docker); never add credentials or private keys to Git or paste them into support requests. The callback URLs use the exact `PUBLIC_BASE_URL` host:

- Google: `https://your-domain.example/api/auth/google/callback`
- Apple: `https://your-domain.example/api/auth/apple/callback`
- Facebook: `https://your-domain.example/api/auth/facebook/callback`

In the Google Cloud console, configure an OAuth web client, add the callback URL as an authorized redirect URI, and set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`.

For Apple, create a Sign in with Apple Services ID and configure the domain and return URL above. Set `APPLE_CLIENT_ID` to the Services ID, plus the Apple Team ID and Key ID. Copy the generated `.p8` key to a protected file on the app host, for example `/etc/mealplanner/apple-signin-key.p8`, readable by the `mealplanner` service account but not other users; set `APPLE_PRIVATE_KEY_FILE` to that absolute path. Do not put the private key contents in `.env`.

For Facebook, create an app, add the Facebook Login product, configure the callback URL as a valid OAuth redirect URI, and set `FACEBOOK_CLIENT_ID` and `FACEBOOK_CLIENT_SECRET`. Request only the standard `email` and `public_profile` permissions; follow Meta's app review and publishing requirements before making the app available to people outside its development roles.

For Meta's publishing settings, use `https://madplan.dr4chmann.com/privacy` as the Privacy Policy URL and `https://madplan.dr4chmann.com/data-deletion` as the Data Deletion Instructions URL. The deletion page is an instruction page, not a signed-request callback: Facebook sign-in data deletion requests are handled manually by email and remove the Facebook identity link, while planner and shared family data remain. Select Meta's instructions-URL option; if the dashboard requires a callback instead, this app does not currently provide one.

After configuring a provider, restart the app (for Docker, recreate the app container so it receives the updated environment). The sign-in page displays only providers with the required configuration. Google/Apple accounts are linked to an existing planner account only when the provider asserts that the matching email is verified. Facebook does not provide a verified-email assertion to this flow, so it always requires a verification link sent by the planner. If a provider omits an email, the user is asked to enter one and verify it. Linking preserves the existing planner user and its personal/family workspaces. Provider-only accounts can also set a password later through the normal password-reset flow.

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

SMTP connections are made by the app on the LXC/host, not by Cloudflare or the browser. The admin page supports no TLS, STARTTLS, and implicit TLS. Use the mode specified by your mail provider. Plain SMTP sends email without transport encryption; only select it when the provider explicitly requires it and no SMTP credentials are sent.

`SMTP_SETTINGS_KEY` can be generated with Python after installing the app dependencies:

    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

### Proxmox LXC

The installers provision PostgreSQL locally and write database and cryptographic secrets to `/etc/mealplanner.env`. The app service and PostgreSQL remain on the LXC. Set `PUBLIC_BASE_URL` to the public app URL, such as `https://madplan.example.com`. Set `CF_ACCESS_TEAM_DOMAIN` to the team domain shown in Cloudflare Access, such as `your-team.cloudflareaccess.com` (without `https://`). Set `CF_ACCESS_AUD` to the application’s **Audience (AUD) tag** from Cloudflare Zero Trust → Access → Applications → your app. Both Access values are required for `/admin` and `/api/admin/*`; the app returns a configuration error until they are set. Configure the Cloudflare Access application to protect those routes and require MFA, then restart `mealplanner`.

Before creating the admin, make sure systemd loads that environment file:

    systemctl show mealplanner -p EnvironmentFiles --value

If this prints no path, add a service drop-in inside the LXC as root:

    install -d -m 0755 /etc/systemd/system/mealplanner.service.d
    printf '%s\n' '[Unit]' 'After=network.target postgresql.service' 'Requires=postgresql.service' '' '[Service]' 'EnvironmentFile=/etc/mealplanner.env' 'RuntimeDirectory=mealplanner' 'RuntimeDirectoryMode=0750' 'Environment=XDG_RUNTIME_DIR=/run/mealplanner' >/etc/systemd/system/mealplanner.service.d/runtime.conf
    systemctl daemon-reload
    systemctl reset-failed mealplanner
    systemctl restart mealplanner

Verify that the service is active and responds locally before continuing:

    systemctl is-active mealplanner
    curl -sS -D- --max-time 5 http://127.0.0.1:8080/auth -o /dev/null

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
