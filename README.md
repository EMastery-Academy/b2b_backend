# Mastery B2B backend

The single source of truth for B2B automations, operations and integrations: the Sales Academy
lead/deal journeys, marketing automations and segmentation, email/WhatsApp delivery, the B2B
library/showcase API, and every connection to external services (Bitrix24, ActiveCampaign,
SendPulse, Resend).

Same architecture as the B2C backend (`newwebsitebackend`): a FastAPI **modular monolith** with
**Temporal** for durable workflows, SQL Server, raw T-SQL repositories, and a unified worker.

## Layout

```
app/
  main.py            FastAPI factory (middleware, DomainError mapping, routers)
  worker.py          unified worker: Temporal queues + background loops (WORKER_MODULES)
  api/v1/router.py   the explicit list of served routers
  core/              config (platform keys + one mixin per module), database, logging,
                     telemetry, metrics, middleware (rate limits), public response cache
  platform/          integration events + transactional outbox (events.py, outbox.py, router.py)
  modules/
    identity/        admin users, scopes, JWT sessions, service API keys, audit log  (schema iam)
    temporal/        Temporal client, WorkerSpec, run_temporal_workers
    integrations/    provider adapters: bitrix/ (client, adapter, simulator), activecampaign/,
                     sendpulse/; shared conventions                                   (no tables)
    sales/           lead/deal journeys, intake, webhooks, reconciler, forms, marketing
                     automations (to be split into marketing/)                        (schema crm)
    messaging/       outbound email model, templates, Resend sender
    catalog/         /b2b/* library (LMS mirror, read only) + showcase              (schema catalog)
    hr/              boundary only (ports + README)
    health/          /health, /health/database
```

Every module keeps the four layers `domain/ application/ infrastructure/ presentation/`, ports are
`typing.Protocol`s, wiring is FastAPI `Depends` factories. Modules never join each other's tables;
they call another module's application service or subscribe to its integration events
(`app/platform/events.py`).

## Run locally

```bash
cp .env.example .env               # set IDENTITY_DEV_TOKEN for a dev bearer token
docker compose up -d --build       # SQL Server :1434, Redis :6381, Temporal :7235 (UI :8234), API :8020
docker compose run --rm --no-deps backend python scripts/create_database.py
docker compose run --rm --no-deps backend python scripts/apply_sql_migration.py --apply-pending
docker compose exec -e ADMIN_PASSWORD=... backend python scripts/provision_admin.py --email you@example.com
uv run --group dev pytest -q       # unit + contract tests (no services needed)
```

On this Mac the host ODBC driver cannot load OpenSSL, so run DB scripts inside the image as above.
`CRM_BITRIX_MODE=simulate` runs the journeys against the in-DB Bitrix simulator (`/admin/crm/sim/*`).

## Migrations

`migrations/YYYYMMDD_*.sql`, idempotent T-SQL with `OBJECT_ID(...) IS NULL` guards, recorded in
`platform.schema_migrations` by `scripts/apply_sql_migration.py` (`--apply-pending`, `--pending`,
`--record`, `--baseline`, `--detect`).

## Status (2026-12-08)

- Done: platform skeleton, identity, outbox, crm → `sales` and b2b → `catalog` ported with all 341
  tests green, local E2E (simulator journey, catalog parity with B2C).
- Next: provider-neutral ports + registry in `integrations` (CRM_PROVIDER), move sales activities
  onto them, split `marketing/` out of sales with outbox events, messaging failover service,
  staging deploy, cutover script. Plan: `~/.claude/plans/newwebsitebackend-app-modules-b2b-b2b-s-shimmying-gray.md`.
