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

The migration from AWS copies the existing JSON instead (see
`docs/runbooks/oci-migration.md`, step 6). A second secret,
`alter-tracker-backend-tunnel-token`, holds the Cloudflare Tunnel token and is
managed by tofu.

**Local dev:** `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `JWT_SIGNING_KEY`, `DB_USER`,
and `DB_PASSWORD` are all set in `devenv.nix`, so no cloud access is needed.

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

Production runs on one Oracle Cloud Always Free A1 instance (1 OCPU, 6 GB,
Oracle Linux 9, `sa-valparaiso-1`), defined in `infra/oci/`. The migration
from AWS, the cutover and the rollback are in
[`docs/runbooks/oci-migration.md`](docs/runbooks/oci-migration.md); the design
is in `docs/superpowers/specs/2026-11-27-oci-migration-design.md`.

| File                       | Purpose                                                              |
| -------------------------- | -------------------------------------------------------------------- |
| `compartment.tf`           | Compartment, Always Free quotas, zero-spend budget                   |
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
- **Budget**: any actual spend in the tenancy sends an email. Everything here
  is Always Free, so spend means something is wrong.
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

Oracle may reclaim an Always Free instance that is idle (CPU, network and
memory under 20%) for 7 days, which applies to Free Tier accounts after the
trial. Upgrading the account to Pay As You Go avoids it and keeps Always Free
resources free; the quotas and the budget catch anything that would cost
money. If the instance disappears, the `instance-absent` alarm fires and the
runbook section "Si Oracle reclama o pierde la instancia" rebuilds it. If OCI
answers "Out of host capacity", use `infra/oci/scripts/apply-with-retry.sh`.

---

## Infrastructure (AWS, retired)

The EC2 setup below served production until the OCI cutover on 2026-11-29
(`docs/runbooks/oci-migration.md`, step 10). Its app containers are stopped and
the database stays up for a rollback; the instance is stopped later (step 11)
but not destroyed for a while.

The `infra/` directory contains OpenTofu/Terraform configuration:

| File            | Purpose                                          |
| --------------- | ------------------------------------------------ |
| `ec2.tf`        | EC2 instance and security group                  |
| `vpc.tf`        | VPC, subnets (IPv4 + IPv6)                       |
| `cloudflare.tf` | Cloudflare DNS records (A + AAAA) + health check |
| `monitoring.tf` | SNS topic + disk usage alert cron job            |
| `secrets.tf`    | AWS Secrets Manager secret                       |
| `ssm.tf`        | SSM for instance management                      |
| `providers.tf`  | AWS and Cloudflare provider config               |
| `variables.tf`  | All input variable declarations                  |
| `outputs.tf`    | Instance IP outputs                              |
| `locals.tf`     | Shared locals                                    |

### Monitoring

Two alerting mechanisms are in place:

- **UptimeRobot** — free external uptime monitor. Set it up manually at
  [uptimerobot.com](https://uptimerobot.com): add an HTTPS monitor for
  `https://api-alter-tracker.club-vanta.com/health`, 5-minute interval, alert to
  `infra-alerts@club-vanta.com`. Cloudflare health checks require a paid plan
  and are not managed by Terraform.
- **Disk usage alert** — a cron job on the instance publishes an SNS alert to
  `infra-alerts@club-vanta.com` if disk usage exceeds 80%.

> **Note:** `infra-alerts@club-vanta.com` is not a real mailbox — it is an email
> routing rule configured manually in the Cloudflare Email Routing dashboard,
> forwarding to a real address. If the forwarding destination ever changes,
> update it there, not in Terraform.

### Credentials

**AWS** — credentials live in `~/.aws/credentials` (standard credential chain, picked up by both the S3 backend and provider):

```ini
[default]
aws_access_key_id = AKIA...
aws_secret_access_key = ...
```

Generate access keys at: IAM → Users → your user → Security credentials → Create access key.

**Cloudflare** — credentials live in `infra/terraform.tfvars` (gitignored — never commit it):

```hcl
cloudflare_api_token  = "cfut_..."
cloudflare_account_id = "..."
```

The Cloudflare API token must have:

| Resource                   | Permission |
| -------------------------- | ---------- |
| Account / Cloudflare Pages | Edit       |
| Zone / Health Checks       | Edit       |
| Zone / Zone Settings       | Edit       |
| Zone / DNS                 | Edit       |

### Deploying

```bash
cd infra
tofu init
tofu plan
tofu apply
```

### Deploying the application

After `tofu apply` has created the infrastructure and you have populated the
secret in AWS Secrets Manager, deploy the app to the instance.

`deploy.sh` and `docker-compose.yml` are bundled onto the instance by the
startup script — no git clone needed.

**Get the SSM login command from tofu:**

```bash
tofu output ssm_login_command
```

**SSM into the instance and deploy:**

```bash
# Paste the command from tofu output, then:
deploy.sh
```

This will:

1. Fetch all secrets from AWS Secrets Manager (using the instance IAM role — no
   credentials needed)
2. Pull the latest Docker image from GHCR
3. Run database migrations
4. Seed the initial admin user (idempotent — safe to run multiple times)
5. Start the app on port 8000

**To update the app after a new release:**

```bash
# SSM in and re-run:
deploy.sh
```

**Backfill meetup covers and excerpts (once, after deploying this version):**

Meetups created before covers and excerpts existed have both fields empty, so
the public site shows no cover for past alters. Fill them from Mazmo once, from
an SSM session on the instance:

```bash
docker exec -e PYTHONPATH=/app ec2-user-app-1 python scripts/backfill_meetup_event_details.py
```

The script only touches meetups without a cover, never changes dates, and
commits each meetup on its own. It logs how many were `updated` and how many
`failed`. If `failed` is greater than 0, Mazmo was unreachable or returned an
error for those meetups (each failure is logged with its `meetup_id`): run the
script again. It is idempotent, so meetups already filled are skipped. A
meetup whose Mazmo thread was deleted (404) can never be filled, so it shows up
as `failed` on every run; that is expected and safe to ignore.

---

### Starting/stopping the instance

The instance is kept running all the time. The workflows below exist to start
and stop it by hand (for example to save compute costs), but they are not used
day to day.

Use the GitHub Actions manual workflows — triggerable from the GitHub UI or the GitHub mobile app:

| Workflow | What it does |
| -------- | ------------ |
| **Start Instance** | Starts the EC2 instance, waits until running, then runs `tofu apply` to update Cloudflare DNS with the new public IP |
| **Stop Instance** | Stops the EC2 instance |

Go to **Actions → Start Instance (or Stop Instance) → Run workflow**.

### GitHub Secrets

The workflows require these repository secrets (already configured):

| Secret | Description |
| ------ | ----------- |
| `AWS_ACCESS_KEY_ID` | IAM user access key |
| `AWS_SECRET_ACCESS_KEY` | IAM user secret key |
| `TF_VAR_cloudflare_api_token` | Cloudflare API token |
| `TF_VAR_cloudflare_account_id` | Cloudflare account ID |

To recreate them:

```bash
gh secret set AWS_ACCESS_KEY_ID --repo club-vanta/alter-tracker-backend --body "AKIA..."
gh secret set AWS_SECRET_ACCESS_KEY --repo club-vanta/alter-tracker-backend --body "..."
gh secret set TF_VAR_cloudflare_api_token --repo club-vanta/alter-tracker-backend --body "cfut_..."
gh secret set TF_VAR_cloudflare_account_id --repo club-vanta/alter-tracker-backend --body "..."
```

> The values are in `~/.aws/credentials` (AWS keys) and `infra/terraform.tfvars` (Cloudflare). `terraform.tfvars` is gitignored and never committed.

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

### AWS credentials expired / "Unable to locate credentials"

Check that `aws_access_key_id` and `aws_secret_access_key` are set in `infra/terraform.tfvars`.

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

On the old AWS instance (rollback only), via SSM:

```bash
# 1. Open SSM session on the EC2 instance
aws ssm start-session --target i-054c0dd0cd6c37dc5 --document-name alter-tracker-backend-session-preferences

# 2. Fetch credentials and connect
SECRET=$(aws secretsmanager get-secret-value \
  --secret-id alter-tracker-backend/secrets \
  --query SecretString --output text)

DB_USER=$(echo $SECRET | python3 -c "import sys,json; print(json.load(sys.stdin)['db_user'])")
DB_PASS=$(echo $SECRET | python3 -c "import sys,json; print(json.load(sys.stdin)['db_password'])")

docker exec -it $(docker ps -qf name=db) psql -U $DB_USER -d alter_event_tracker
```

### Port 8000 already in use

Kill the other process or use a different port:

```bash
lsof -i :8000
kill <PID>
# or
BACKEND_PORT=8001 dev-backend
```
