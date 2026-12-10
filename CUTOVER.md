# Cutover: B2C backend → b2b_backend

> **Done 2026-12-10 onto `api.b2b.emasteryacademy.com`** with the playbooks in `infra/ansible/` (see `SEPARATION.md` phase 5 status). The steps below are the original plan for workers-1; the playbook equivalents are: §1 `b2c-crm-switch.yml` + `temporal-workflows.yml`, §2 `copy-database.yml -e cutover=true`, §3 `b2c-routes.yml -e cutover=true`, §4 `crm_enabled: true` + `run-script.yml` (`cutover_admin.py`). Rollback: `b2c-routes.yml` (no cutover), `crm_enabled: false`, `b2c-crm-switch.yml -e crm_enabled=true` and the `PROD_CRM_ENABLED` secret back to true.

Moves Sales Academy operations (CRM journeys, marketing automations, custom flows, email studio,
company pages, site config) from `newwebsitebackend` (B2C) to this backend, and points the ops
dashboard at it. One window, one direction. Rollback is at the end.

Tools: `scripts/cutover_from_b2c.py` (`copy`, `restart`; both are dry runs without `--apply`),
`scripts/apply_sql_migration.py`, `scripts/provision_admin.py`.

## When

Not on launch day. Launch ran on B2C (2026-12-09); the cutover window is **1–2 weeks after launch**
(around 2026-12-16 to 2026-12-23), at a quiet hour, once launch traffic has settled.

Until then the b2b worker **mirrors** B2C's Sales Academy rows every 2 minutes
(`app/modules/sales/infrastructure/b2c_mirror.py`, `CRM_B2C_MIRROR_DATABASE=mastery_b2c`), so the ops
dashboard shows live leads, journeys, tags and pages. The mirror replaces leads, tags, journeys and
steps, company pages, form submissions, inbound events, marketing contacts/runs/signals, WhatsApp
contacts and the stage map; templates, email documents, flows, site config and settings edited here
are left alone. Form submissions arrive with their retry counters past every limit, so this side never
re-notifies them. While it runs, creating or revoking company pages here answers 409 (B2C creates
them). It also stops by itself when `CRM_ENABLED` turns on here, but that is step 4, too late: **stop
it at the start of step 2** (below), or it would delete rows that webhooks write here after step 3.

Dashboard edits to marketing templates and automation switches only affect this backend: until the
cutover, live sending follows B2C's copy.

## 0. Before the window

1. ✅ 2026-12-09: newwebsitebackend#70 and b2b_backend#1 merged. Still to do: release B2C so prod has
   migrations `20271201`–`20271204` applied (the copy reads those tables), and get newwebsitebackend#71
   (Nginx include) onto `prod` so B2C deploys keep the `/_b2b/` route.
2. ✅ 2026-12-09: deployed on mastery-workers-1 with `CRM_ENABLED=false` (see `deploy/hetzner/README.md`):
   `https://api.v3.emasteryacademy.com/_b2b/`, database `mastery_b2b` (14 migrations applied), B2C's
   Temporal namespace with queues `mastery-b2b-*`, settings generated from B2C's running container.
3. First admin: `provision_admin.py --email … --scopes '*'` inside `b2b_backend` on the node.
4. Dry run against prod (read-only on both sides), on the node:
   `docker exec b2b_backend python scripts/cutover_from_b2c.py copy --source-database mastery_b2c`.
   Every table must show no problems; the counts give the window's size.
5. Dashboard: create team accounts in Team (roles Marketing / Content team / Sales manager / View only).
   Check a preview deploy with `BACKEND_KIND=b2b` + `BACKEND_TARGET=https://api.v3.emasteryacademy.com/_b2b`.
6. Live TEST lead on staging through the booking form (split plan step 6), then delete the TEST data.

## 1. Freeze B2C (start of the window)

1. B2C prod: `CRM_ENABLED=false`, then restart the API and the unified worker. This stops new starts,
   the reconciler and the WhatsApp poller. It does **not** stop journeys already running: only
   sequences check the switch.
2. Terminate B2C's open CRM workflows. Both backends share one namespace, so filter on B2C's queue,
   never on the id alone (this side uses the same `crm-…` ids). Their state is in `crm.*` already,
   and `restart` re-creates them on this side.
   `temporal workflow terminate --query 'TaskQueue="mastery-b2c-crm" AND ExecutionStatus="Running"' --reason cutover`

## 2. Copy

First stop the mirror: on the node set `CRM_B2C_MIRROR_DATABASE=` (empty) in `/opt/mastery-b2b/.env`,
then `docker compose up -d b2b_worker`, and check the log shows `crm_b2c_mirror_started` with no further
`crm_b2c_mirror_pass`.

`docker exec b2b_backend python scripts/cutover_from_b2c.py copy --source-database mastery_b2c --apply`

- Runs in one transaction on the target; on any error nothing is written.
- The target must be empty: `--replace` re-runs it after a failed attempt. The mirror fills these
  tables before the cutover, so use `--replace` (with the mirror stopped, above).
- It verifies row counts per table.
- Simulator tables and `crm.app_settings` are not copied, because B2C keeps those settings in env.
- Email studio documents, custom flows and site config already edited here (the dashboard points at
  this backend since 2026-12-09) are kept; B2C's rows for those tables are not copied.

## 3. Switch the doors

Both backends answer on `api.v3`, so webhooks (Bitrix 42, ActiveCampaign, Framer forms) and demo1
keep their URLs: the switch is Nginx on the three nodes.

1. On every node add `/etc/nginx/mastery.d/b2b-cutover.conf` sending the Sales Academy paths to
   `http://10.20.0.5:8100` (same proxy headers as `deploy/hetzner/nginx-b2b.conf`, no prefix strip):
   `^~ /api/v1/crm/`, `^~ /api/v1/b2b/`, `^~ /api/v1/admin/crm/`. Then `nginx -t && systemctl reload nginx`.
   Check that `/api/v1/health` still reaches B2C and `/api/v1/b2b/tracks` now reaches this side (logs).
2. Ops dashboard (Pages project `mastery-b2b-admin`): `BACKEND_KIND=b2b`,
   `BACKEND_TARGET=https://api.v3.emasteryacademy.com/_b2b`, then redeploy. Team members sign in with the
   accounts from step 0.5. B2C admin cookies stop working there.

## 4. Turn it on

1. This backend: `CRM_ENABLED=true`, then restart the API and the worker.
2. `cutover_from_b2c.py restart`, check the counts, then `--apply`. This:
   - sets open leads and marketing/flow runs back to `pending_start`, so the reconcilers start them
     within a minute (marketing runs keep their original start as anchor);
   - starts open deal journeys with signal-with-start.
   Steps that already ran are skipped because `crm.workflow_steps` came across.
3. `POST /admin/crm/marketing/snapshot`: relinks marketing contacts and old unsubscribes.
4. `POST /admin/crm/stages/sync`, then check Integrations → stage map in the dashboard.

## 5. Check

- Dashboard: Overview numbers match B2C's last day, Pipeline opens lead timelines, Runs show
  restarted runs, Email studio shows the published documents, Automations lists the custom flows.
- One TEST lead end-to-end on the live booking form: the welcome email arrives once, and the Bitrix
  lead is created. Delete it afterwards.
- Watch the worker log for `crm_reconcile_pass` and errors for an hour.

## Known limits

- Nurture series and hesitant-customer sequences are not restarted directly. A lead's journey
  starts nurture again when it reaches that point, and sequences restart on their next trigger
  (stage change, no-show, …). Confirm on staging which of the open ones matter.
- Company pages revoked after the copy may still be linked from a marketing email until the deal
  gets a new page (it answers 404 meanwhile).
- WhatsApp steps in custom flows are skipped on this backend (`not_available_in_b2b`).

## Rollback

1. Put the doors back: delete `b2b-cutover.conf` on every node and reload Nginx; `BACKEND_KIND=prod` on the dashboard.
2. This backend: `CRM_ENABLED=false`, then terminate its workflows (`TaskQueue STARTS_WITH "mastery-b2b-"`).
3. B2C: `CRM_ENABLED=true`, then restart. B2C's reconciler restarts `pending_start` leads. Rows written
   on this side during the window are not copied back: replay them from `crm.inbound_events` if needed.
