# Backend operations runbook

This runbook covers the supported OneBox backend roles: `api` and
`automation_worker` in production, and `combined` only for local development.
Automation supports one configured mailbox (`AUTOMATION_OWNER_ID`) at a time.
Do not enable it until the owner has completed the Google OAuth, Gmail watch,
Pub/Sub push-authentication, database, Redis, DNS/TLS, and secret-manager setup.

## API contract

`docs/openapi.json` is generated from the live FastAPI application. Regenerate
it after changing any route or public Pydantic schema:

```bash
.venv/bin/python scripts/generate_openapi.py
.venv/bin/python scripts/generate_openapi.py --check
```

`POST /generate-stream/` returns `text/event-stream`, not one JSON response.
Each non-comment `data:` frame contains JSON matching `AgentStreamEvent`; the
terminal event is exactly `done` or `error`. All request-validation errors use
the safe `{"error": "validation_error", "detail": ...}` envelope.

## Configuration contract

`.env.example` is the complete commented setting reference. Use placeholder
values or secret-manager mounts only; never place token JSON, OAuth client
files, service-account files, keyrings, or real endpoints in Git.

| Scope | Settings required before the role can perform its work |
| --- | --- |
| All roles | `DATABASE_URL`, `REDIS_URL`, `SECRET_KEY`, `JWT_ISSUER`, `JWT_AUDIENCE`, `GOOGLE_OAUTH_CLIENT_SECRETS`, `OAUTH_REDIRECT_URI`, `FRONTEND_OAUTH_CALLBACK_URI`, `GOOGLE_PROJECT_ID`, `GOOGLE_LOCATION`, `GOOGLE_MODEL` |
| OAuth credential operations | `OAUTH_TOKEN_KEYRING_PATH` and `OAUTH_TOKEN_ACTIVE_KEY_ID`; credential work fails closed when the pair is absent. Legacy dual-read migration data can remain, so do not claim every historical token row is encrypted until the plaintext-column contraction migration is complete. |
| Automation worker / local combined role | `AUTOMATION_ENABLED=true`, `AUTOMATION_OWNER_ID`, `PUBSUB_TOPIC`, `PUBSUB_SUBSCRIPTION`, `PUBSUB_PUSH_AUDIENCE`, and `PUBSUB_PUSH_SERVICE_ACCOUNT_EMAIL` |
| Pending-action reconciliation endpoint | `PENDING_ACTION_OPERATOR_IDS` containing authorized authenticated user UUIDs; an empty list disables the endpoint. |
| Production transport | PostgreSQL TLS in `DATABASE_URL`; authenticated `rediss://` unless `REDIS_TRUSTED_LOCAL_NETWORK=true` is a controlled private-network exception. |
| Compose only | `POSTGRES_PASSWORD`, `GOOGLE_OAUTH_CLIENT_SECRETS_HOST_PATH`, `GOOGLE_APPLICATION_CREDENTIALS_HOST_PATH`, `OAUTH_TOKEN_KEYRING_HOST_PATH`, and `OAUTH_TOKEN_ACTIVE_KEY_ID` for the read-only credential/keyring mounts. |

`ENVIRONMENT`, `SERVICE_ROLE`, `AUTOMATION_ENABLED`, provider timeout/retry
bounds, pool sizing, retention, worker lease/recovery bounds, and CORS origin
allowlist all have validated defaults or documented optional overrides in
`.env.example`. Unknown setting names fail startup.

## Human actions versus agent actions

Direct authenticated mail endpoints such as `/mail/send`, message deletion, and
mailbox mutations are human API actions and dispatch their provider operation
from that endpoint. They are not available as agent tools.

Interactive agent email sends/replies, calendar-event creation, and task
creation create owner-bound pending actions. They are dispatched only after
`POST /actions/{action_id}/approve`; a successful external result is
`status: "succeeded"`, never `completed`. Draft creation and marking a message
read are immediate interactive-only agent mutations. Automated inbound triage
has no tools and does not mark promotional or no-reply messages as read, create
events/tasks, draft replies, or send mail.

## Process roles

| Role | Target Command | Primary Responsibilities |
| --- | --- | --- |
| `api` | `uvicorn server.main:app` | Serves REST/SSE routes, authenticates user JWTs, handles OAuth flows, accepts Pub/Sub webhook pushes, and manages pending action approvals. |
| `automation_worker` | `python -m server.workers` | Claims pending notification jobs from PostgreSQL, executes inbox triage with zero tools, renews Gmail push watches, and runs retention cleanups. |
| `combined` | `uvicorn server.main:app` | **Local development only**. Runs API routes and in-process automation worker tasks concurrently. |
| `migrate` | `alembic upgrade head` | One-shot migration container running schema upgrades prior to API or worker boot. |

## Running with Docker Compose

OneBox ships a multi-container topology in `docker-compose.yaml` consisting of `postgres`, `redis`, a one-shot `migrate` service, the FastAPI `app`, and the background `worker`:

```bash
# Verify Compose configuration syntax
make compose-config

# Launch all services in background
make compose-up
```

Credential and keyring files are mounted read-only from the host into `/run/secrets/`:

```bash
export GOOGLE_OAUTH_CLIENT_SECRETS_HOST_PATH="$PWD/onebox_oauth.json"
export GOOGLE_APPLICATION_CREDENTIALS_HOST_PATH="$PWD/executive-agent.json"
export OAUTH_TOKEN_KEYRING_HOST_PATH="$PWD/onebox-oauth-token-keyring.json"
export OAUTH_TOKEN_ACTIVE_KEY_ID="active-key-id"
export POSTGRES_PASSWORD="secure-postgres-password"
export SECRET_KEY="$(openssl rand -hex 32)"   # at least 32 bytes; shorter keys fail startup
export GOOGLE_PROJECT_ID="your-gcp-project-id"

# The migrate, app, and worker services share the automation settings, so Compose also requires:
export AUTOMATION_OWNER_ID="00000000-0000-0000-0000-000000000000"   # OneBox user UUID
export PUBSUB_TOPIC="projects/your-gcp-project-id/topics/gmail-notifications"
export PUBSUB_SUBSCRIPTION="projects/your-gcp-project-id/subscriptions/gmail-notifications"
export PUBSUB_PUSH_AUDIENCE="https://your-api-host/mail/notifications"
export PUBSUB_PUSH_SERVICE_ACCOUNT_EMAIL="pubsub-push@your-gcp-project-id.iam.gserviceaccount.com"

make compose-up
```

Compose stops with a `Set ... in your local environment` error if any of these variables is missing.

To tail logs from the application and worker:

```bash
docker compose logs -f app worker
```

To gracefully shut down services:

```bash
make compose-down
```

Verified by running the commands on 2026-11-07: Compose publishes no host port for PostgreSQL or Redis, so these services are reachable only from other containers. For local development outside Compose, start your own containers with a published port, as shown in the [development guide](DEVELOPMENT.md#2-start-postgresql-and-redis). `POSTGRES_PASSWORD` is read by Compose only; do not put it in `.env`, because the settings reject names they do not know and the API will not start.

## Deploy, migrate, and verify

1. Build the immutable image and deploy one one-shot migration role before API
   or worker replicas. Do not run migrations in every API process.
2. Run `alembic upgrade head` with the restricted migration role, then run
   `alembic check` from the release source.
3. Start API replicas with `SERVICE_ROLE=api`. Start the dedicated worker with
   `SERVICE_ROLE=automation_worker` only when automation is fully configured.
   `combined` is local-development convenience mode, not a production role.
4. Check `/livez` for process liveness and `/readyz` for database schema and
   role-required Redis readiness. In the worker and combined roles `/readyz`
   also requires a valid watch, a fresh heartbeat, idle recovery state, and no
   dead-lettered jobs. `/readyz` deliberately makes no Google call.
5. With the configured operator JWT, check `/mail/agent/health` and
   `/mail/agent/status`. Healthy automation requires a valid persisted watch,
   fresh worker heartbeat, idle recovery state, and no terminal queue failure.

The Compose topology runs PostgreSQL, Redis, `migrate`, `app`, and `worker`.
Credential and keyring files are host-mounted read-only and are not copied into
the image.

## Watch renewal, recovery, and reconciliation

The worker renews the Gmail watch under a singleton database lease. Operators
can request a bounded renewal through `POST /mail/renew-watch` after checking
`/mail/agent/status`; never call Gmail `users.stop` during a rolling restart.

A resync looks at inbox mail from the last `GMAIL_TRIAGE_RETENTION_DAYS` days
(14 by default), so an old backlog is not re-analyzed.
If bounded history recovery reaches `GMAIL_RESYNC_MAX_MESSAGES`, the persisted
state becomes `manual_required` and the cursor is intentionally not advanced.
Investigate the queue/status data, establish a safe mailbox baseline under the
owner's approved procedure, and only then resume automation. This prevents
silent message loss. While the state is `manual_required`, every new
notification job is dead-lettered with `resync_manual_required`, and worker
readiness reports `automation_recovery_required`. There is currently no API
endpoint or command that leaves `manual_required`; resuming requires a
reviewed, direct change to the mailbox's `gmail_mailbox_states` row.

An ambiguous provider write becomes `reconciliation_required`; it is never
blindly retried. An authorized operator calls
`POST /actions/{action_id}/reconcile`. The service searches deterministic
provider markers, records evidence, and changes state only when the outcome is
known. Keep reconciliation-required records until the operator resolves them.

## Rollback

Before migration, take an owner-managed database backup and record the image
and Alembic revision. On application rollback, stop new rollout attempts,
deploy the previous tested image only if it is compatible with the current
expand-phase schema, and keep the durable worker from racing multiple versions.
Do not run `alembic downgrade` against shared data without an owner-approved,
revision-specific rollback plan and a restore test. Preserve pending actions,
notification jobs, watches, and reconciliation evidence for operator review.

## When something is wrong

Start from the symptom. "Today" describes what the code does now; "Planned" names the task in `.lock/TASKS.md` that changes it.

### An action is stuck in `processing` or shows "needs checking" (`reconciliation_required`)

1. Read it: `GET /actions/{action_id}` shows the status and its audit events.
2. Today: an authorized operator (a user id in `PENDING_ACTION_OPERATOR_IDS`) calls `POST /actions/{action_id}/reconcile`. It searches the provider for the deterministic marker, records what it found, and changes the state only when the outcome is known.
3. A `processing` row whose 2-minute lease ended more than 60 seconds ago is moved to `reconciliation_required` by the worker's sweep (every `ACTION_SWEEP_INTERVAL_SECONDS`, 30 by default), so it shows "needs checking" within about 3.5 minutes. The audit event is `swept_expired_lease` and the worker logs a warning per row. `overdue_processing_actions` in `GET /mail/agent/status` counts the rows the next sweep would promote. Alert when it is above 0 for more than 5 minutes: it means the worker is down or its sweep keeps failing (look for "Stuck-action sweep failed" in the worker log).
4. A lookup that finds nothing says `failed` only 10 minutes after the attempt started. Before that the action stays "needs checking" with `error_code` `reconcile_quiet_period` (the audit event shows `quiet_period_until`); reconcile it again after that time. The Gmail lookup includes Spam and Trash, but before trusting `failed` on a send, still check Sent by hand.
5. Never approve again, resend by hand, edit the stored payload or delete the row. The payload hash check refuses an edited row, and a second send is a duplicate.

### New mail is not being processed, or `/readyz` is red

1. Check `/livez` and `/readyz`, then with the operator token `/mail/agent/health` and `/mail/agent/status` (valid watch, fresh worker heartbeat, idle recovery, no dead-lettered jobs, `overdue_processing_actions` at 0).
2. Expired watch: `POST /mail/renew-watch` after checking the status. Never call Gmail `users.stop` during a rolling restart. See "Watch renewal, recovery, and reconciliation" above for `manual_required`.
3. Dead-lettered jobs: read the job's error code. `credentials_unavailable` means the next section.
4. A failing retention cleanup does not stop the worker: it logs "Retention cleanup failed; it will be retried at the next interval" and the heartbeat, renewal and job claim carry on. If that line repeats, fix the cause; old rows are not pruned meanwhile.

### Google says the token expired or was revoked

1. What happens: a failed refresh marks the stored connection `reconnect_required` and calls raise a reconnect error. The worker records `watch_credentials_unavailable` for renewals and `credentials_unavailable` for jobs. `GET /agent/status` shows `not_connected`; it does not yet say that a reconnect is what is needed (planned: task 2.3).
2. Expected in the demo: Google's Testing status expires authorizations seven days after consent (checked against Google's own page on 2026-11-07).
3. Fix: the user opens `GET /agent/oauth/start` and consents again, then `GET /agent/status` should show `connected`. Afterwards check `/mail/agent/status` for dead-lettered jobs or `manual_required`.

### After restoring a database backup

A restored database can hold approvals that were already carried out. Serving traffic from it could run them again.

1. Stop the API and the worker before the restore, and keep them stopped afterwards.
2. Today there is no restore command. With the owner reviewing the rows, in one transaction: set every `pending` action to `expired` and every `processing` action to `reconciliation_required`. Record the image and the Alembic revision.
3. Start the API, then reconcile each `reconciliation_required` action as in the first section.
4. Planned: a command that does steps 2 and 3 safely (task 2.6, [ADR-0012](../.lock/DECISIONS/ADR-0012-data-lifecycle.md)).

Alerts that say which of these happened are planned in task 6.3; extend this section when they exist.

## Release gate

From a clean checkout, install the hashed lock, regenerate/check the OpenAPI
artifact, run Ruff, compilation, tests, migration upgrade/check, Compose
rendering, image smoke checks, and local secret/image scanning. CI runs the
same non-cloud code, contract, migration, image, and committed-history checks.
A staging smoke test with owner-supplied non-production Google credentials is
still a separate manual step; it is not automated in this repository.
