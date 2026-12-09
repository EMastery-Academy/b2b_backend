# Cutover: B2C backend → b2b_backend

Moves Sales Academy operations (CRM journeys, marketing automations, custom flows, email studio,
company pages, site config) from `newwebsitebackend` (B2C) to this backend, and points the ops
dashboard at it. One window, one direction. Rollback is at the end.

Tools: `scripts/cutover_from_b2c.py` (`copy`, `restart`; both are dry runs without `--apply`),
`scripts/apply_sql_migration.py`, `scripts/provision_admin.py`.

## 0. Before the window

1. Merge the open PRs: newwebsitebackend#70 (dashboard API) and b2b_backend#1, then release B2C so
   prod has migrations `20271201`–`20271204` applied (the copy reads those tables).
2. Deploy this backend next to prod with `CRM_ENABLED=false`. That means a host, a Temporal
   namespace with queues `mastery-b2b-*`, database `mastery_b2b` on the prod RDS, and the
   CRM/AC/Resend/SendPulse settings copied from B2C. `IDENTITY_JWT_SECRET` must be set (32+ chars).
3. `apply_sql_migration.py --apply-pending` on `mastery_b2b`, then `provision_admin.py --email … --scopes '*'`
   for the first admin.
4. Dry run against prod (read-only on both sides):
   `cutover_from_b2c.py copy --source-database mastery` (or `SOURCE_DATABASE_URL=…`).
   Every table must show no problems; the counts give the window's size.
5. Dashboard: create team accounts in Team (roles Marketing / Content team / Sales manager / View only).
   Check a preview deploy with `BACKEND_KIND=b2b` + `BACKEND_TARGET=https://<b2b host>`.
6. Live TEST lead on staging through the booking form (split plan step 6), then delete the TEST data.

## 1. Freeze B2C (start of the window)

1. B2C prod: `CRM_ENABLED=false`, then restart the API and the unified worker. This stops new starts,
   the reconciler and the WhatsApp poller. It does **not** stop journeys already running: only
   sequences check the switch.
2. Terminate B2C's open CRM workflows in the B2C Temporal namespace: every id starting with `crm-`
   (lead, deal, mkt, flow, seq, nurture, webinar, ac, …). Their state is in
   `crm.*` already, and `restart` re-creates them on this side.
   `temporal workflow terminate --query 'WorkflowId STARTS_WITH "crm-" AND ExecutionStatus="Running"' --reason cutover`

## 2. Copy

`cutover_from_b2c.py copy --source-database mastery --apply`

- Runs in one transaction on the target; on any error nothing is written.
- The target must be empty: `--replace` re-runs it after a failed attempt.
- It verifies row counts per table.
- Simulator tables and `crm.app_settings` are not copied, because B2C keeps those settings in env.

## 3. Switch the doors

1. Bitrix outbound webhook 42 → `https://<b2b host>/api/v1/crm/webhooks/bitrix24`.
2. ActiveCampaign webhooks → `https://<b2b host>/api/v1/crm/webhooks/activecampaign/{signal}`.
3. demo1 (business.sales): `BACKEND_URL` / Pages vars → b2b host (forms, `/b2b/*`, site config, company
   pages `/{slug}/{hash}`).
4. Framer / form webhooks → b2b host.
5. Ops dashboard (Pages project `mastery-b2b-admin`): `BACKEND_KIND=b2b`, `BACKEND_TARGET=https://<b2b host>`,
   then redeploy. Team members sign in with the accounts from step 0.5. B2C admin cookies stop working there.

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

1. Put the doors back: steps 3.1–3.5 with the B2C URLs, and `BACKEND_KIND=prod` on the dashboard.
2. This backend: `CRM_ENABLED=false`, then terminate its `crm-*` workflows.
3. B2C: `CRM_ENABLED=true`, then restart. B2C's reconciler restarts `pending_start` leads. Rows written
   on this side during the window are not copied back: replay them from `crm.inbound_events` if needed.
