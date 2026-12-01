# Family Meal Planner

Meals → automatic planning → leftovers → shared weekly shopping lists.

## Features

- Danish and English interface, with the language preference saved in the browser.
- Monthly and weekly planning, manual edits, bulk edits, leftovers, and shopping lists.
- Danish public holidays and familiar dates, including Easter, Christmas, and New Year's Eve, are marked automatically in the calendar.
- Email/password accounts with verified email, password reset, and Cloudflare Turnstile signup checks. Google, Microsoft, and Apple sign-in are supported when configured.
- Private personal planners and a shared family planner. A user can join one family; its members share meals, calendar, shopping list, and checked-off grocery items. Members can invite and remove other members; the family owner cannot be removed.
- A user who does not already belong to a family can convert their private planner into a family planner. Its meals, calendar, and shopping-list checks stay with the workspace and become visible to family members; the owner receives a new empty private planner and can invite someone during conversion or later. The app asks for confirmation before sharing the existing planner data.
- Family members can opt a dish into the shared-dishes catalogue. Another family can add it as an independent copy; later edits or unsharing by the source family do not change or remove that copy.
- New accounts start with a personal planner and are prompted once to create an optional family. Members can be invited immediately or later from Family settings.
- Administrators can review users' last sign-in and approximate last activity, transfer family ownership, delete users and families, and manage SMTP from `/admin`. Deleting a family removes its planner data and detaches its members while preserving their accounts and personal planners. Deleting a family owner with other members is blocked until ownership is transferred or the family is deleted.

### External identity providers

Provider credentials are optional. Set them in `/etc/mealplanner.env` (Proxmox) or `.env` (Docker); never add client secrets to Git or paste them into support requests. Use the exact callback URL for the host in `PUBLIC_BASE_URL`:

- Google: `https://your-domain.example/api/auth/google/callback`
- Microsoft: `https://your-domain.example/api/auth/microsoft/callback`
- Apple: `https://your-domain.example/api/auth/apple/callback`

#### Google setup

1. In [Google Cloud Console](https://console.cloud.google.com/), create or select a project.
2. Open **Google Auth Platform** and configure the app's branding and audience. Choose **External** for normal Google accounts. Add your own Google account as a test user if the consent screen is still in testing.
3. Under **Data Access**, request only the basic sign-in scopes: `openid`, `email`, and `profile`.
4. Under **Clients**, create an OAuth client with application type **Web application**.
5. Add the exact Google callback URL above under **Authorized redirect URIs**. It must match exactly, including HTTPS, path, and hostname; the app's origin URL alone is not enough.
6. Copy the generated client ID and client secret to `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in the private environment file.

#### Microsoft setup (Outlook.com/Hotmail/Live and work or school accounts)

1. Open the [Microsoft Entra admin center](https://entra.microsoft.com/) and go to **App registrations** → **New registration**.
2. Choose **Accounts in any organizational directory and personal Microsoft accounts** as the supported account types. This allows both organization/school tenants and personal Microsoft accounts.
3. Add a **Web** platform redirect URI using the exact Microsoft callback URL above.
4. Register the app, then copy its **Application (client) ID** to `MICROSOFT_CLIENT_ID`.
5. Under **Certificates & secrets**, create a new client secret. Copy its **Value** (not the secret's ID) to `MICROSOFT_CLIENT_SECRET` immediately; Microsoft displays the value only once.
6. No API permissions beyond basic OpenID Connect sign-in are needed. The app uses Microsoft's `common` authority so the same setup accepts both selected account types.

#### Apple setup

1. In [Apple Developer](https://developer.apple.com/account/), enable Sign in with Apple on a primary App ID.
2. Create a **Services ID** for the website, enable Sign in with Apple for it, and associate it with the primary App ID.
3. Configure the Services ID's website domain and return URL using the exact Apple callback URL above.
4. Create a Sign in with Apple private key and download its `.p8` file. Set `APPLE_CLIENT_ID` to the Services ID identifier, `APPLE_TEAM_ID` to your team ID, `APPLE_KEY_ID` to the key ID, and `APPLE_PRIVATE_KEY` to the `.p8` contents. Store line breaks in the environment value as `\n`; never commit or share the private key.
5. The app generates a short-lived client secret from the private key for each token exchange. Keep the key secure and rotate it if it may have been exposed.

After adding credentials, restart the app (for Docker, recreate the app container so it receives the environment changes). A provider button appears only when all required settings for that provider are set. Google identities are linked to an existing account by matching email only when Google asserts that the email is verified. Microsoft does not provide a sufficiently trustworthy verified-email assertion for this purpose, so a Microsoft identity must complete the planner's email-verification step before it can be linked or used to create an account. Apple identities use Apple's verified email assertion, including private relay addresses. Linking preserves the existing planner user and personal/family workspaces. Apple support here is for account sign-in only; it does not sync iCloud calendars.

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
- Calendar holiday markers use Danish dates, follow the selected interface language, and do not alter meal plans or shopping lists.
- On mobile, each calendar week is displayed as a list of days.
