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
    integrations/    provider-neutral ports (application/ports.py) + neutral DTOs (domain/models.py);
                     adapters bitrix/ (provider, client, simulator), activecampaign/, sendpulse/,
                     resend/, frappe/ (stub); registry.py picks them from settings   (no tables)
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

## Swapping a vendor

Business code asks `app/modules/integrations/infrastructure/registry.py` for a port
(`get_crm_provider`, `get_marketing_platform`, `get_whatsapp_sender`, `get_email_senders`) and
speaks only the neutral model (`CrmRecord`, `EntityRef`, `CustomField`, `StageGroup`…); it
degrades on `CrmCapabilities`, never on vendor names. Settings:
`CRM_PROVIDER=bitrix|simulator|frappe` (`CRM_BITRIX_MODE=simulate` still means simulator),
`MARKETING_PROVIDER=activecampaign|none`, `WHATSAPP_PROVIDER=sendpulse|none`,
`EMAIL_PROVIDERS=sendpulse,resend` (failover order).

A new CRM adapter is done when it passes `tests/contract/crm/contract.py`: subclass
`CrmProviderContract` with a harness that builds the provider, plays the rep (move, convert) and
forges the vendor webhook (see `test_bitrix_simulator.py`).

## Migrations

`migrations/YYYYMMDD_*.sql`, idempotent T-SQL with `OBJECT_ID(...) IS NULL` guards, recorded in
`platform.schema_migrations` by `scripts/apply_sql_migration.py` (`--apply-pending`, `--pending`,
`--record`, `--baseline`, `--detect`).

## Status (2026-12-09)

- Done: platform skeleton, identity, outbox, crm → `sales` and b2b → `catalog` ported with all 341
  tests green, local E2E (simulator journey, catalog parity with B2C).
- Done: provider-neutral ports + registry + contract suite (Bitrix provider over the simulator
  passes; Frappe is a 503 stub). 382 tests.
- Done: sales runs on the neutral `CrmProvider` (activities, services, WhatsApp poller, forms,
  webhook, reconciler, admin setup). No raw Bitrix dicts outside `integrations/infrastructure/bitrix/`
  except the simulator admin router (Bitrix-shaped on purpose), the default Bitrix stage ids in
  `sales/domain/models.py` and the field-code settings. DB columns and workflow inputs keep the
  `bitrix_*` names until cutover (replay safety). Webhook: `POST /api/v1/crm/webhooks/crm`
  (`/webhooks/bitrix24` kept as alias); status: `GET /api/v1/admin/crm/provider/status`.
- Done: `marketing/` split out of sales (2026-12-09). The two talk through outbox events only:
  `sales.milestone`, `sales.form_submitted` and `sales.contact_snapshot` go to marketing;
  `marketing.sales_signal` and `marketing.unsubscribed` go to sales. Sales imports only
  `marketing.public`, and `tests/unit/test_module_boundaries.py` enforces it. Marketing runs its own
  worker module and queue (`mastery-b2b-marketing`). Email rendering and sending are shared in
  `messaging/` (`b2b_emails.py`, `b2b_email.py`). Event table and cutover snapshot:
  `app/modules/marketing/README.md`.
- Next: messaging failover service (`get_email_senders` replacing the SendPulse→Resend branch in
  `messaging/application/b2b_email.py`), staging deploy, cutover script (copy rows, then
  `POST /admin/crm/marketing/snapshot`). Plan:
  `~/.claude/plans/newwebsitebackend-app-modules-b2b-b2b-s-shimmying-gray.md`.
