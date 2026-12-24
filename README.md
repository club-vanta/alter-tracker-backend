# Alter Event Tracker Backend

[![codecov](https://codecov.io/github/club-vanta/alter-tracker-backend/branch/main/graph/badge.svg?token=CDC5NNOY2K)](https://codecov.io/github/club-vanta/alter-tracker-backend)

Door tracker API for Alter meetups. Integrates with Mazmo to sync guest lists
and track check-ins at events.

**Tech Stack:** FastAPI, PostgreSQL, SQLModel, JWT auth, structlog

**API Documentation:** Once running, visit [`/docs`](http://localhost:8000/docs)
(Swagger UI) or [`/redoc`](http://localhost:8000/redoc) (ReDoc). All endpoints
are documented there with examples.

**Frontend:** The `velvet` repo consumes this API. After any endpoint change,
regenerate the frontend types from the `velvet` directory:

```bash
npm run generate:api   # reads from ../alter-tracker-backend/openapi.json
# or if the server is running:
npx openapi-typescript http://localhost:8000/openapi.json -o src/api/types.ts
```

## Documentation

- [docs.club-vanta.com](https://docs.club-vanta.com) - staff and admin guide, database schema, API reference

---

## Quick Start

```bash
# 1. Enter dev environment (sets up Python, env vars, scripts)
direnv allow  # or: source shell.sh

# 2. Start PostgreSQL database
db-start

# 3. Run database migrations
db-migrate

# 4. Create initial admin user
seed-admin
#    - username: admin
#    - password: insecure-changeme-123

# 5. Start server with hot-reload
dev-backend
```

Server runs at http://localhost:8000/docs

---

## Configuration

### Environment Variables

| Variable                      | Required | Default                     | Description                                                                                                                        |
| ----------------------------- | -------- | --------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `DATABASE_URL`                | Yes      | -                           | PostgreSQL connection string (e.g., `postgresql+psycopg://user:pass@host:5432/db`)                                                 |
| `JWT_SIGNING_KEY`             | Yes      | -                           | JWT signing key. Generate with: `openssl rand -hex 32`                                                                             |
| `ADMIN_USERNAME`              | Yes*     | -                           | Initial admin username. Used by `seed-admin` only. Set automatically by `deploy.sh` from OCI Vault (local: `devenv.nix`)        |
| `ADMIN_PASSWORD`              | Yes*     | -                           | Initial admin password. Used by `seed-admin` only. Set automatically by `deploy.sh` from OCI Vault (local: `devenv.nix`)        |
| `DB_USER`                     | Yes*     | -                           | PostgreSQL username. Used by docker-compose. Set automatically by `deploy.sh` from OCI Vault (local: `devenv.nix`)              |
| `DB_PASSWORD`                 | Yes*     | -                           | PostgreSQL password. Used by docker-compose. Set automatically by `deploy.sh` from OCI Vault (local: `devenv.nix`)              |
| `ALGORITHM`                   | No       | `HS256`                     | JWT signing algorithm                                                                                                              |
| `PUBLIC_ALTERS_ORG_SLUG`      | No       | -                           | Slug of the one org exposed by the public `GET /public/alters`. Unset means that endpoint answers 404. Set to `club-vanta` in production |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | No       | `720`                       | JWT token lifetime (12 hours)                                                                                                      |
| `JSON_LOGS`                   | No       | `false`                     | Set `true` for JSON output (production)                                                                                            |
| `LOG_LEVEL`                   | No       | `INFO`                      | Minimum log level: DEBUG, INFO, WARNING, ERROR                                                                                     |
| `BACKEND_PORT`                | No       | `8000`                      | Port uvicorn listens on                                                                                                            |
| `DEBUG`                       | No       | `false`                     | Enable SQLAlchemy SQL logging (never in prod)                                                                                      |
| `MAZMO_BASE_URL`              | No       | `https://api.mazmo.net`     | Mazmo API base URL                                                                                                                 |
| `MAZMO_USER_BATCH_SIZE`       | No       | `30`                        | Max user IDs per Mazmo request                                                                                                     |
| `MAZMO_REQUEST_TIMEOUT`       | No       | `15.0`                      | Mazmo API timeout in seconds                                                                                                       |
| `CLIENT_IP_HEADER`            | No       | -                           | Header with the client IP, for the IP filter of API tokens. `CF-Connecting-IP` in production (set in `docker-compose.yml`). Unset means the TCP peer; unset with `JSON_LOGS=true`, tokens with an IP filter are rejected |
| `API_TOKEN_RATE_GENERAL`      | No       | `1200`                      | Requests per API token every 5 minutes                                                                                             |
| `API_TOKEN_RATE_EXTERNAL`     | No       | `30`                        | Units per API token every 5 minutes on routes that call Mazmo, weather or geocoding                                                |
| `API_TOKEN_RATE_VERIFY`       | No       | `30`                        | Calls to `GET /api-tokens/verify` per API token every 5 minutes                                                                    |

> \* Required at deploy time only (`seed-admin` / docker-compose), not by the
> running API. In production, `deploy.sh` sets these automatically from OCI
> Vault, so you never need to set them manually.

### Local Development (devenv.nix)

The `devenv.nix` file automatically sets all required environment variables for
local development.

Override any variable by creating a `.env` file (gitignored):

```bash
# .env
LOG_LEVEL=DEBUG
JWT_SIGNING_KEY=your-custom-key
```

### Production secrets (OCI Vault)

All secrets live in one OCI Vault secret, `alter-tracker-backend-secrets`, as
JSON. `scripts/deploy.sh` reads it on every deploy with the instance principal
(no keys on the server); the app itself never talks to Vault:

| Field             | Used by                              |
| ----------------- | ------------------------------------ |
| `admin_username`  | `seed` service                       |
| `admin_password`  | `seed` service                       |
| `jwt_signing_key` | app, worker, migrations              |
| `db_user`         | Postgres and every service using it  |
| `db_password`     | Postgres and every service using it  |

`infra/oci` creates the secret with `{}`. Set the real value outside tofu, so it
never reaches the state:

```bash
SECRET_ID=$(tofu -chdir=infra/oci output -raw app_secret_id)
oci vault secret update-base64 --secret-id "$SECRET_ID" \
  --secret-content-content "$(jq -nc \
    --arg admin_username admin \
    --arg admin_password 'your-secure-password' \
    --arg jwt_signing_key "$(openssl rand -hex 32)" \
    --arg db_user alter_tracker \
    --arg db_password "$(openssl rand -hex 16)" \
    '$ARGS.named' | base64 -w0)"
```

The migration from AWS copied the existing JSON instead (see
`docs/runbooks/oci-migration.md`, step 6). A second secret,
`alter-tracker-backend-tunnel-token`, holds the Cloudflare Tunnel token and is
managed by tofu.

A third secret, `alter-tracker-backend-vapid`, holds the web push key pair as
JSON (`public_key`, `private_key`) and only the `app` service gets it. Tofu
creates it with `{}`, which leaves web push off. To load or rotate the keys,
run the script below and redeploy. Rotating invalidates every subscription:
Velvet subscribes again on its next load, and the old ones are deleted when
the push service answers 404 or 410.

```bash
infra/oci/scripts/set-vapid-secret.sh "$(tofu -chdir=infra/oci output -raw vapid_secret_id)"
```

To turn web push off, set the secret back to `{}` and redeploy:
`oci vault secret update-base64 --secret-id <id> --secret-content-content "$(printf '{}' | base64 -w0)"`.

**Local dev:** `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `JWT_SIGNING_KEY`, `DB_USER`,
and `DB_PASSWORD` are all set in `devenv.nix`, so no cloud access is needed.
Web push is off without VAPID keys. To try it, generate a pair with the block
in `infra/oci/scripts/set-vapid-secret.sh` and export it only in the shell
that runs the server (`VAPID_PUBLIC_KEY=... VAPID_PRIVATE_KEY=... dev-backend`),
never in `.env` (the tests read it) or in `devenv.nix`.

---

## Available Commands

All commands are defined in `devenv.nix` and available in the dev shell:

| Command                  | Description                                                 |
| ------------------------ | ----------------------------------------------------------- |
| `db-start`               | Start PostgreSQL Docker container                           |
| `db-stop`                | Stop PostgreSQL container                                   |
| `db-teardown`            | Remove PostgreSQL container and volume (destructive)        |
| `db-migrate`             | Run Alembic migrations (`alembic upgrade head`)             |
| `db-revision "message"`  | Generate new migration (`alembic revision --autogenerate`)  |
| `dev-backend`            | Start FastAPI with hot-reload on port 8000                  |
| `seed-admin`             | Create initial admin user (idempotent)                      |
| `run-tests`              | Run pytest test suite                                       |
| `coverage`               | Run tests with coverage, generate HTML report in `htmlcov/` |
| `lint`                   | Run ruff linter                                             |
| `format`                 | Run ruff formatter                                          |

---

## Database

For the current database schema see [docs.club-vanta.com](https://docs.club-vanta.com).

### Migrations

```bash
# Create a new migration after modifying models
db-revision "add new_field to guests"

# Review the generated migration
cat alembic/versions/XXXX_add_new_field_to_guests.py

# Apply migrations
db-migrate
```

Migration files live in `alembic/versions/` with sequential prefixes (0001_,
0002_, etc.).

---

## Logging

### Development (default)

Pretty console output with colors:

```
2024-01-15T10:30:00 [info     ] Checking in guest    guest_id=12345 meetup_id=abc-123 request_id=a1b2c3d4
```

Enable verbose logging:

```bash
LOG_LEVEL=DEBUG dev-backend
```

### Production

Set `JSON_LOGS=true` for JSON output (production; shipped to OCI Logging):

```json
{
  "timestamp": "2024-01-15T10:30:00",
  "level": "info",
  "event": "Checking in guest",
  "guest_id": 12345,
  "request_id": "a1b2c3d4"
}
```

**Request tracing:**

- Every log includes `request_id` for correlation
- Pass `X-Request-ID` header for distributed tracing
- Response includes `X-Request-ID` header

---

## Infrastructure (OCI)

Production runs on one Oracle Cloud Always Free A1 instance (1 OCPU, 4 GB,
Oracle Linux 9, `sa-valparaiso-1`), defined in `infra/oci/`. It replaced the
AWS EC2 setup on 2026-11-29; AWS was destroyed the same day. The migration and
the cutover are in
[`docs/runbooks/oci-migration.md`](docs/runbooks/oci-migration.md); the design
is in `docs/superpowers/specs/2026-11-27-oci-migration-design.md`.

| File                       | Purpose                                                              |
| -------------------------- | -------------------------------------------------------------------- |
| `compartment.tf`           | Compartment and Always Free quotas                                   |
| `budget.tf`                | Tenancy budget and cost alerts                                       |
| `network.tf`               | VCN and subnet with no public ingress                                |
| `compute.tf`               | Instance, data volume at `/var/lib/docker`, weekly volume backups    |
| `cloud-init.sh`            | First boot: Docker, data volume, OCI CLI, `alter-deploy`             |
| `vault.tf`                 | Vault, key, app secret, tunnel token secret                          |
| `identity.tf`              | Instance dynamic group and policies, GitHub deployer user            |
| `storage.tf`               | Database dump bucket (90-day lifecycle)                              |
| `logging.tf`               | OCI Logging: container and host logs                                 |
| `monitoring.tf`            | Email notifications and alarms                                       |
| `bastion.tf`               | OCI Bastion for admin SSH                                            |
| `cloudflare.tf`            | Cloudflare Tunnel, its ingress rules and DNS                         |
| `scripts/admin-ssh.sh`     | Shell or one command on the server through Bastion                   |
| `scripts/apply-with-retry.sh` | Retries the instance on "Out of host capacity"                    |

There are no open ports. Public traffic arrives through the Cloudflare Tunnel
(`cloudflared` runs in the compose stack), deploys through OCI Run Command, and
admin shells through OCI Bastion.

### Continuous deployment

Every push to `main` builds the images (`cd.yml`) and then deploys them
(`deploy.yml`):

1. GitHub Actions creates a Run Command on the instance:
   `sudo /usr/local/bin/alter-deploy <sha>`. The deployer API key may only
   create these commands, and the agent user may only run `alter-deploy`.
2. `alter-deploy` downloads the repo at that commit and runs its
   `scripts/deploy.sh`, so the compose file and deploy logic on the server are
   always the ones from the deployed commit.
3. `deploy.sh` reads the secrets from Vault, runs the `sha-<short sha>` images,
   waits for `/health`, and installs the host files in `deploy/host/`.
4. The workflow checks the public `/health`.

Roll back by deploying an older commit of `main`: **Actions > Deploy > Run
workflow** with its full sha, or `gh workflow run deploy.yml -f sha=<sha>`.
This only works between commits with the same Alembic head: an older commit
cannot run against a database that already has a newer migration, so fix
forward instead. Only commits in `main`'s history are accepted, checked both
in the workflow and on the server.

The deploy job only runs when the repository variable `OCI_DEPLOY_ENABLED` is
`true`. The `production` environment holds `OCI_CLI_USER`, `OCI_CLI_TENANCY`,
`OCI_CLI_FINGERPRINT`, `OCI_CLI_KEY_CONTENT` (secrets) and `OCI_CLI_REGION`,
`OCI_COMPARTMENT_ID`, `OCI_INSTANCE_ID` (variables); the runbook, step 7,
sets them all. The workflow does not call the public URL, because Cloudflare
answers 403 to GitHub runner IPs: `scripts/deploy.sh` checks the app on
`127.0.0.1:8000` and waits for the `cloudflared` health check instead.

### Monitoring and logs

- **Logs**: OCI Logging, log group `alter-tracker-backend`, log `server`
  (containers plus `/var/log/alter-tracker/*.log`), 30 days. On the server,
  `docker logs` still works.
- **Alarms** to `infra-alerts@club-vanta.com`: CPU, memory, disk, error and
  warning log lines, instance stopped reporting, and custom metrics stopped
  arriving. Disk and log counts come from `deploy/host/push-metrics.sh` (cron,
  every 5 minutes).
- **Budget** (`budget.tf`), for the whole tenancy, so other projects in the
  account are covered too: emails on the first cent of actual spend, on a
  monthly forecast over 1 USD, and again at 5 and 20 USD. Everything here is
  Always Free, so spend means something is wrong. Oracle updates spend a few
  times a day, so an alert can arrive hours after the paid resource appeared.
- **UptimeRobot** on `/health`, as before.

### Backups

- The `backup` service dumps the database every 2 hours to the
  `alter-tracker-backend-db-backups` bucket (kept 90 days).
- The data volume has weekly backups, kept 3 weeks.
- Restore with `scripts/restore_backup.sh` on the server (see the runbook,
  step 9).

### Credentials

- **OCI**: `~/.oci/config`, profile `DEFAULT`, API key auth.
- **Tofu state**: S3-compatible backend on OCI Object Storage, bucket
  `alter-tracker-tofu-state`, with a Customer Secret Key in
  `~/.oci/tofu-state-credentials` (runbook, steps 1 and 2).
- **Cloudflare**: `infra/oci/terraform.tfvars` (gitignored). The token needs
  Zone / DNS Edit and Account / Cloudflare Tunnel Edit.

### Idle reclamation and capacity

Oracle may reclaim an idle Always Free instance (CPU, network and memory
under 20% for 7 days) on Free Tier accounts. This account is Pay As You Go
since 2026-11-29, which avoids that and keeps Always Free resources free; the
quotas and the budget catch anything that would cost money. If the instance disappears, the `instance-absent` alarm fires and the
runbook section "Si Oracle reclama o pierde la instancia" rebuilds it. If OCI
answers "Out of host capacity", use `infra/oci/scripts/apply-with-retry.sh`.

---

## Integrations (API tokens)

An organization can give an external program (a website, a bot, a spreadsheet,
a door app) its own API token instead of a user account. The design is in
`docs/superpowers/specs/2026-12-22-api-token-scopes-design.md`.

### Create a token

An organization admin creates it in Velvet, on the organization page, or with
`POST /organizations/{org_id}/api-tokens`. The secret starts with `vnt_` and is
shown only once: the backend keeps a hash. A token belongs to one organization
and never sees another.

- **Permissions**: one or more keys of the form `resource:read` or
  `resource:edit` (`GET /organizations/{org_id}/api-tokens/catalog` lists them,
  with their requirements). An `:edit` includes the `:read` of its resource.
  `registrations:create` (the club-vanta.com sign-up form) cannot be combined
  with any other key.
- **Templates**: the catalog also lists ready sets, such as
  `website_registrations`, `door_app`, `cashier`, `read_only`, `analytics`,
  `audit_export`, `mazmo_sync_cron` and `registrations_bot`.
- **Contact data**: phone, Instagram and Telegram need `contact:read` to be
  seen and `contact:edit` to be written. Without them the fields come back
  `null`. A token with contact access expires in at most 365 days.
- **Creator cap**: nobody can give a token a permission their own role lacks.
- **Restrictions**: an optional IP filter (`ip_filter` with `in` and `not_in`,
  up to 20 addresses or CIDR ranges each) and a validity window (`not_before`,
  `expires_at`). The client IP comes from `CF-Connecting-IP` behind the
  Cloudflare Tunnel (`CLIENT_IP_HEADER`).
- **Limits**: at most 50 tokens per organization.

Rotate a token with `POST .../api-tokens/{id}/roll` and a grace period, so the
old secret keeps working until the program has the new one. Every create, edit,
roll and delete is in the audit log.

### Use a token

Send the secret as a bearer token:

```bash
read -rs T && curl -s -H "Authorization: Bearer $T" \
  https://api-alter-tracker.club-vanta.com/organizations/<org_id>/meetups/; unset T
```

- Only the organization routes that the spec opens to tokens accept one, each
  with its permission; `tests/test_route_permissions.py` (`TOKEN_ROUTES`) is
  the full list. Account, push, staff, member writes, roles and token
  management routes stay user-only and answer a token with 401.
- A missing permission or another organization answers 403. A token outside
  its validity window answers 401, like an unknown one; an IP its filter
  denies answers 403.
- `GET /api-tokens/verify` answers `{"status": "active"}` for a valid token and
  does not update `last_used_at`.
- What a token does is recorded under its name (`*_by_token` in the responses,
  `actor_token_id` in the audit log), never under a user.

### Rate limits

Each token has fixed 5-minute windows: a general quota (`API_TOKEN_RATE_GENERAL`,
1200 requests), an external quota for routes that call Mazmo, the weather
service or geocoding (`API_TOKEN_RATE_EXTERNAL`, 30 units; a sync weighs 5),
and a quota for verify (`API_TOKEN_RATE_VERIFY`, 30). Responses carry
`Ratelimit` and `Ratelimit-Policy`; past a quota the API answers 429 with
`Retry-After`. All visitors of the club-vanta.com form share the site token's
general quota, so the Worker limits each visitor on its own.

### Roll back

Migrations `0036`, `0038` and `0039` add the token columns and their checks.
To go back to an image before one of them, run its `downgrade` first with the
image that is deployed (for example
`infra/oci/scripts/admin-ssh.sh 'sudo docker exec alter-tracker-app-1 alembic downgrade 0038'`),
then `gh workflow run deploy.yml -f sha=<old sha>`. The downgrade of `0036`
refuses while tokens use the new permissions or restrictions: delete them first.

---

## Common Tasks

### Add a New Endpoint

1. Create or edit router in `app/routers/`
2. Add request/response schemas in `app/schemas/`
3. Add OpenAPI examples in `app/openapi_examples/`
4. If new router, include in `app/main.py`:
   ```python
   from app.routers import new_router
   app.include_router(new_router.router)
   ```

### Add a New Database Field

1. Edit model in `app/models/models.py`
2. Generate migration: `db-revision "add field_name to table_name"`
3. Review generated migration in `alembic/versions/`
4. Apply: `db-migrate`

### Promote a User to SITE_ADMIN

`seed-admin` creates the initial admin already as `SITE_ADMIN`. For any other
user, connect to the database and run:

```sql
UPDATE users
SET role_id = (SELECT id FROM user_roles WHERE name = 'SITE_ADMIN')
WHERE username = 'their_username';
```

The user must re-login after the change — the role is embedded in the JWT at
login time and won't update until a new token is issued.

To verify:

```sql
SELECT u.username, r.name AS role
FROM users u
JOIN user_roles r ON u.role_id = r.id
WHERE u.username = 'their_username';
```

### Add a New Configuration Variable

1. Add field to `app/core/config.py`
2. Set in `devenv.nix` for local dev
3. Document in this README

---

## Troubleshooting

### "database_url is required" / "jwt_signing_key is required"

You're not in the devenv shell. Run:

```bash
direnv allow  # or: source shell.sh
```

### "Admin role not found - run migrations first"

Run migrations:

```bash
db-migrate
```

### Logs not appearing

Check log level:

```bash
LOG_LEVEL=DEBUG dev-backend
```

### "Cannot connect to database"

Ensure PostgreSQL is running:

```bash
db-start
docker ps  # Should show alter-tracker-postgres
```

### Check-in not working / "Guest not RSVPed"

Sync the guest list from Mazmo first via `POST /meetups/{meetup_id}/sync`.

### Access the production database

The DB is a PostgreSQL container with no public port. On OCI, open a shell
through Bastion; the container already has the credentials:

```bash
infra/oci/scripts/admin-ssh.sh
sudo docker exec -it alter-tracker-db-1 sh -c 'psql -U "$POSTGRES_USER" -d alter_event_tracker'
```

### Port 8000 already in use

Kill the other process or use a different port:

```bash
lsof -i :8000
kill <PID>
# or
BACKEND_PORT=8001 dev-backend
```
