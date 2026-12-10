# Separation: B2B off the B2C platform

This document covers moving every B2B and Sales Academy operation off the B2C platform (`newwebsitebackend`, its Hetzner nodes and its RDS database) onto this backend. The backend gets its own Hetzner machine and its own database. Terraform provisions the machine. Ansible manages the containers on it: every change goes through a playbook, and nobody changes the machine by hand over SSH.

`CUTOVER.md` describes the switch itself (freeze B2C, copy, switch the doors, turn on). This document wraps that switch in the infrastructure work that comes before and the cleanup that comes after. Phase 5 is the cutover, and it updates `CUTOVER.md` to land on the new machine.

## Scope

**Moves to b2b_backend:**

- All of `newwebsitebackend/app/modules/crm`: lead and deal journeys, Bitrix24 sync, WhatsApp, ActiveCampaign, marketing automations, custom flows, email studio, company pages, landing forms, site config and the simulator.
- All of `newwebsitebackend/app/modules/b2b`: the public library `/b2b/*` and admin editing at `/admin/b2b/*`.
- Their tables: every `crm.*` table and `b2c.b2b_companies`, `b2c.b2b_stories`, `b2c.b2b_stats` (see the [table map](#a-table-map)).
- The `crm` worker module, Temporal task queue `mastery-b2c-crm`.

Every B2C route already exists in b2b_backend: 88 B2C routes, 92 in b2b_backend. B2C and b2b_backend share no Python code. The only links are HTTP and the database.

**Stays in B2C (not part of this move):**

- **Company requests:** `app/modules/public_requests.py`, at `/requests/company-training` and `/admin/requests/*`. Tables `b2c.public_requests`, `b2c.public_request_attachments`, `b2c.public_request_notes`.
- **Company subscriptions:** `app/modules/subscriptions`.
  - Company plans are `b2c.subscription_plans` rows with `audience_type='company'`.
  - The other tables: `b2c.subscription_seat_assignments`, `b2c.subscription_team_leads` and `b2c.subscription_onboarding_contact`.
  - The "company subscribed" email lives in `notifications/infrastructure/company_onboarding.py` and is started from the payments workflow. It also uses `company_onboarding_cc_email`.

Neither of these imports `crm` or `b2b`, so they stay in place untouched.

## Decisions

| Topic | Decision |
|---|---|
| Machine | Its own Hetzner VPS, `mastery-b2b-1`: **CPX22** (2 vCPU / 4 GB / 80 GB / 20 TB) in **Helsinki (hel1)**, $19.49/mo. CPX22 isn't sold in Ashburn, so the VPS is **not** on B2C's US-only private network |
| Hostname | `api.b2b.emasteryacademy.com`: an A record to the VPS public IP (a CNAME can't point at an IP). This name already matches the JWT issuer default in `app/modules/identity/settings.py` |
| Database | SQL Server 2022 **Express** in Docker on the VPS. Free, with a 10 GB limit per database, which is enough for CRM data. Off B2C's RDS completely |
| Catalog data | A b2b worker job copies the LMS catalog tables into `mastery_b2b`. Requests never read B2C's database |
| Provisioning | Terraform (`hcloud`), with state separate from B2C's |
| Configuration and deploys | Ansible playbooks, run by CI. No `deploy.sh`, no `docker save \| ssh` |
| Order | The new VPS is ready **before** the cutover window (2026-12-16 to 12-23). The cutover lands straight on it, and then b2b is removed from `mastery-workers-1` |
| Old URLs | `api.v3` keeps permanent compatibility routes for `/api/v1/crm/`, `/api/v1/b2b/`, `/api/v1/admin/crm/` and `/_b2b/`, forwarded over HTTPS to `api.b2b`. Emails already sent and webhooks not yet moved keep working |
| Temporal | Keep B2C's Temporal Cloud namespace for now. The queues are already separate (`mastery-b2b-*`). A separate namespace can come later |

## Target layout

```
                       Internet
           ┌──────────────┴───────────────┐
           │                              │
  api.b2b.emasteryacademy.com     api.v3.emasteryacademy.com
   (A record → VPS public IP)       (Hetzner LB → 3 B2C nodes)
           │                              │
┌──────────▼───────────────────┐   ┌──────▼──────────────────────────┐
│ mastery-b2b-1  (hel1, CPX22) │   │ B2C nodes (Nginx, ash)          │
│  Nginx + Let's Encrypt       │◄──┤  /api/v1/crm/, /api/v1/b2b/,    │
│  ├─ b2b_backend   (api)      │   │  /api/v1/admin/crm/, /_b2b/     │
│  ├─ b2b_worker    (Temporal) │   │  → https://api.b2b (internet)   │
│  ├─ b2b_redis                │   │  everything else → B2C          │
│  ├─ b2b_sqlserver (Express)  │   └─────────────────────────────────┘
│  │   └─ /mnt/b2b-data (vol)  │
│  └─ backups → R2             │   AWS RDS (mastery_b2c)
└──────────────┬───────────────┘    ▲
               │ catalog sync (hourly, read-only login)
               └────────────────────┘
               b2c mirror (every 2 min, only until the cutover)
```

## Timeline

| Phase | What | When |
|---|---|---|
| 0 | Prep: access, accounts, secrets | 2026-12-10 → 12-11 |
| 1 | Terraform: provision the VPS | 2026-12-11 |
| 2 | Ansible: set up the server | 2026-12-11 → 12-12 |
| 3 | Code changes in b2b_backend | 2026-12-11 → 12-14 |
| 4 | Shadow run on the new VPS | 2026-12-14 → 12-16 |
| 5 | Cutover onto the new VPS | window 2026-12-16 → 12-23 |
| 6 | Remove b2b containers from the B2C nodes | cutover + 2 days |
| 7 | Remove B2B code from B2C | cutover + 1 week |
| 8 | Data cleanup on B2C | cutover + 30 days |

Phases 1–4 are tight. If they aren't done by the window, move the window. Don't fall back to cutting over on `workers-1`: that would mean moving everything twice.

---

## Phase 0: Prep

**Goal:** everything phases 1–5 need is in hand before anyone starts.

1. **DNS:** access to the `emasteryacademy.com` DNS so you can add the `api.b2b` A record in phase 1.
2. **Hetzner:** an API token. Use the same project as B2C, so one token and one SSH key cover both. Store it as `HCLOUD_TOKEN`, never in git.
3. **Image registry:** the Docker Hub account B2C already uses (`$DOCKER_USERNAME`), with a new repository `mastery-b2b-backend`.
4. **Terraform state:** reuse the bucket `mastery-b2c-tfstate-844339186365` with the key `b2b/hetzner/terraform.tfstate` and `use_lockfile = true`. Don't use local state like B2C's Hetzner Terraform does: that only works with one operator.
5. **Backups:** an R2 bucket `mastery-b2b-backups` and a token scoped to that bucket.
6. **Catalog login on RDS:** a DBA creates `b2b_catalog_reader` in `mastery_b2c`. It gets `SELECT` on the catalog tables listed in phase 3.2 and nothing else. This replaces b2b_backend's current use of B2C's full login (`LEGACY_DATABASE_URL`).
7. **Mirror login on RDS:** `b2b_mirror_reader` gets `SELECT` on schema `crm` in `mastery_b2c`. It is used only until the cutover and dropped in phase 8. (You can merge it into the catalog login if you prefer.)
8. **Secrets inventory:** list every env var b2b_backend reads today. The source is `/opt/mastery-b2b/.env` on `workers-1`, which `make_env.py` generated. Add them to the b2b_backend repo:
   - Secrets: database password, SQL `sa` password, JWT and audit secrets, Bitrix, ActiveCampaign, SendPulse, Resend, Temporal API key, intake key, form secrets, unsubscribe secret.
   - Variables: everything else.

   Phase 7 then deletes them from B2C, which also frees room under B2C's 100-secret cap.

**Check:** a short checklist in the PR for phases 1–2, with every item ticked.

---

## Phase 1: Terraform, provision the VPS

**Goal:** a reproducible `mastery-b2b-1` with a data volume and a firewall. **Status: written and planned on 2026-12-10, see `infra/terraform/README.md`.**

**Where:** `b2b_backend/infra/terraform/` (new). Copy the patterns from `newwebsitebackend/infrastructure/hetzner/terraform/main.tf`, but keep the state separate so this plan can never touch B2C resources.

```
infra/terraform/
  versions.tf      # hcloud ~> 1.70, backend "s3" (key b2b/hetzner/terraform.tfstate)
  variables.tf     # location=hel1, server_type=cpx22, image, data_volume_size=30, ssh_source_ips
  main.tf
  outputs.tf       # public_ipv4, public_ipv6, data_volume_device, ansible_inventory
```

**Resources in `main.tf`:**

| Resource | Settings |
|---|---|
| `data.hcloud_ssh_key.deploy` | the existing deploy key |
| `hcloud_server.b2b` | `mastery-b2b-1`, `cpx22` (2 vCPU / 4 GB: SQL Server capped at 1.5 GB, API 1 worker about 400 MB, worker 500 MB, Redis 128 MB, plus 2 GB swap), Ubuntu 26.04 as on the B2C nodes, `hel1`, IPv4 + IPv6, `keep_disk = true`, `prevent_destroy` |
| `hcloud_volume.data` + attachment | 30 GB, `format = "ext4"`, no automount, mounted at `/mnt/b2b-data` by Ansible (SQL data and local backup files), `prevent_destroy` |
| `hcloud_firewall.b2b` | inbound 22 from `admin_cidrs` plus the GitHub Actions runner range or a bastion; 80 and 443 from anywhere; ICMP. **1433 never open.** Everything arrives on the public interface |

**Steps:**

1. `terraform init && terraform plan`. The plan shows only new `b2b` resources.
2. `terraform apply`.
3. DNS: add the A record `api.b2b.emasteryacademy.com` → `public_ipv4`, and an AAAA record for IPv6 if you want one. Use a low TTL (300) until phase 5 is done. If the DNS provider has a Terraform provider, add this record to Terraform. Otherwise it stays the one manual step, recorded in the PR.
4. Write `terraform output -raw ansible_inventory` to `infra/ansible/inventory.ini`.

**Check:** `dig +short api.b2b.emasteryacademy.com` returns the VPS IP.

**Rollback:** `terraform destroy`. Nothing depends on the VPS yet.

---

## Phase 2: Ansible, set up the server

**Goal:** the VPS runs Docker, SQL Server, Nginx with TLS, backups and monitoring. All of it comes from one playbook, so nobody makes changes by hand.

**Status (2026-12-10):** done except monitoring. See `infra/ansible/README.md`.
- `https://api.b2b.emasteryacademy.com` serves image `646b1ed` behind a Let's Encrypt certificate (expires 2027-03-10, auto-renews).
- SQL Server Express runs with all 14 migrations applied. The database is still empty: the data moves in phase 4.
- `/b2b/tracks`, `/b2b/courses` and `/b2b/site-config` answer exactly like `api.v3`. The catalog still reads RDS (about 3 s uncached, 0.3 s cached).
- Nightly backup to R2 is on, and the restore drill passed (31 tables and 14 ledger rows restored, then dropped).
- A second full playbook run changes nothing.
- Deliberately off until later phases:
  - the worker (since phase 3 it runs `catalog` only: `b2b_worker_modules`);
  - the B2C mirror (`CRM_B2C_MIRROR_DATABASE=` in `infra.env`, phase 3.1);
  - Alloy, which waits for Grafana Cloud values in `secrets/vault.yml`.
- Found during the checks, not caused by the move: `/api/v1/b2b/trainers` returned 500 on both hosts. The trainers query used `tr.track_count` without joining `tr`. Fixed in phase 3 (b2b_backend) and in B2C's `app/modules/b2b` (uncommitted, needs a B2C release).

Ansible connects over SSH. "No SSH" means no hand-run sessions or `scp`: every change is a playbook run, first from a laptop, then from CI (phase 3.6).

**Where:** `b2b_backend/infra/ansible/` (new).

```
infra/ansible/
  ansible.cfg
  inventory.ini              # from terraform output; groups: b2b, b2c_nodes
  group_vars/b2b.yml         # non-secret settings
  group_vars/b2b.vault.yml   # ansible-vault, or injected by CI
  site.yml                   # roles below, by tag
  retire_b2c.yml             # phase 6
  roles/
    base/        # Docker + Compose plugin, UFW (22/80/443), 2 GB swap, SSH hardening, unattended upgrades
    volume/      # mount /mnt/b2b-data (fstab by UUID)
    sqlserver/   # mssql container, database + app login creation
    backup/      # nightly BACKUP DATABASE → R2, retention, restore script
    nginx_tls/   # Nginx, certbot, public vhost
    app/         # compose file, .env, migrations, up -d, health checks
    monitoring/  # Grafana Alloy → existing Grafana Cloud stack
```

Copy the `base` tasks from `newwebsitebackend/ansible/hetzner.yml` (`setup` tag): Docker, UFW and swap. Leave out the private interface pin (`enp7s0`): this server has no private network.

**Role details:**

- **`sqlserver`**
  - Image `mcr.microsoft.com/mssql/server:2022-latest` with `ACCEPT_EULA=Y`, `MSSQL_PID=Express`, `MSSQL_SA_PASSWORD` from the vault, `MSSQL_MEMORY_LIMIT_MB=1536` and a container memory limit of about 1.8 GB (the server has 4 GB).
  - Data at `/mnt/b2b-data/mssql`, owned by uid 10001.
  - Published only on `127.0.0.1:1433`. The app reaches it on the compose network as `b2b_sqlserver:1433`.
  - A one-off `sqlcmd` (with `-C`) task creates the `mastery_b2b` database and the app login `mastery_b2b_app` (db_owner on `mastery_b2b` only). It never uses `sa`.
- **`backup`**
  - SQL Server Express has no SQL Agent, so a host `systemd` timer runs the backup at 02:30 UTC:
    1. `sqlcmd … BACKUP DATABASE mastery_b2b TO DISK='/var/opt/mssql/backup/mastery_b2b_<date>.bak' WITH COMPRESSION, CHECKSUM`
    2. `rclone copy` to `r2:mastery-b2b-backups/daily/`.
  - Keep 14 daily and 8 weekly backups in R2, and 2 on local disk.
  - It also ships `restore.sh <file> <target_db>` for the restore drill and for rollback.
- **`nginx_tls`**
  - A public vhost for `api.b2b.emasteryacademy.com`: HTTP→HTTPS redirect, then `proxy_pass http://127.0.0.1:8100`. Use the same proxy headers as `deploy/hetzner/nginx-b2b.conf`, but with **no prefix strip and no `X-Forwarded-Prefix`**, because the app is served at the root.
  - certbot with an `--nginx` renewal timer.
  - The B2C nodes' compatibility routes arrive on this same public vhost. Add `set_real_ip_from` for the B2C node public IPs (`5.161.33.106`, `5.161.33.58`, `5.161.33.163`) with `real_ip_header X-Forwarded-For`, so the app sees the real client IP rather than B2C's.
  - `/nginx-health` on both.
- **`app`**
  - Renders `docker-compose.yml` with services `b2b_backend`, `b2b_worker`, `b2b_redis` and `b2b_sqlserver`. Limits for 4 GB: API on **1 uvicorn worker** at 500 MB, worker 500 MB, Redis 128 MB, SQL Server 1.8 GB. The API binds to `127.0.0.1:8100:8000`.
  - Renders `.env` (mode 600) from `group_vars` and the vault. This **replaces `deploy/hetzner/make_env.py`**, which copied values out of B2C's running container.
  - Then:
    1. `docker compose pull`.
    2. Run `python scripts/apply_sql_migration.py --apply-pending` in a one-off container.
    3. `docker compose up -d`.
    4. Wait for `http://127.0.0.1:8100/api/v1/health` and `https://api.b2b…/api/v1/health`.
    5. Write the tag to `/opt/mastery-b2b/DEPLOYED`.
  - Rollback: `-e image_tag=<previous>`.
- **`monitoring`**
  - Grafana Alloy with the same stack as B2C (see `newwebsitebackend/ansible` `monitoring` tag).
  - Set `OTEL_ENABLED=true` and `OTEL_EXPORTER_OTLP_ENDPOINT=http://alloy:4317` in `.env`. On `workers-1` this was off because Alloy sat on B2C's compose network.

**Tags:** `setup` (base, volume), `db` (sqlserver), `backup`, `tls` (nginx_tls), `deploy` (app), `monitoring`. `retire_b2c` is a separate playbook (phase 6).

**First run:** `ansible-playbook -i inventory.ini site.yml --tags setup,db,backup,tls,monitoring`, then `--tags deploy` with `CRM_ENABLED=false` and the mirror off.

**Checks:**

- `https://api.b2b.emasteryacademy.com/api/v1/health` returns 200 with a valid certificate.
- `python scripts/apply_sql_migration.py --list` (one-off container) shows all migrations applied on the empty database.
- Run the backup timer once, then restore that `.bak` into `mastery_b2b_restore_test` with `restore.sh`, compare row counts, and drop it.
- Alloy shows the host and containers in Grafana Cloud.

**Rollback:** nothing points at the VPS yet. Fix and re-run.

---

## Phase 3: Code changes in b2b_backend

**Goal:** the backend runs on its own server. It reads B2C only through two read-only logins, and CI deploys it.

**Status (2026-12-10):** code done and deployed to `api.b2b` as image `646b1ed-p3`; CI deploy written, not yet run.
- 3.1: the mirror reads `CRM_B2C_MIRROR_URL` over its own engine (falls back to `CRM_B2C_MIRROR_DATABASE`). Still off on the new server.
- 3.2: the catalog sync is migration `20270215_catalog_source_sync.sql` (`catalog.source_sync` status table; copies live in their own tables, PII columns dropped). The source is `CATALOG_SOURCE_URL`, else `LEGACY_DATABASE_URL`. On the server the worker runs `WORKER_MODULES=catalog`. The first pass copied 12 tables / 6,272 rows from RDS in 13.5 s. `/b2b/tracks` and `/b2b/courses` now come from the local copy and match `api.v3` byte for byte. `/b2b/trainers` answers 200.
- 3.3–3.5: tested on throwaway local databases. The `cutover_from_b2c.py copy` showcase mapping copied 73 companies and 13 stories and kept `b2b_stats`. `copy_database.py --apply --replace` copied every table (387 rows). A freshly migrated target already has seeded `catalog.b2b_stats`, so phase 4 needs `--replace`.
- 3.7: `.github/workflows/deploy.yml` tests, builds and pushes `ghcr.io/emastery-academy/b2b_backend:<sha7>` and `:prod`, then runs `site.yml --tags deploy` with a pull-only GHCR login. It needs the secrets `B2B_SSH_PRIVATE_KEY`, `B2B_SSH_KNOWN_HOSTS`, `B2B_ANSIBLE_VAULT` and `B2B_APP_ENV`, plus a `production` environment. `deploy/hetzner/deploy.sh` and `make_env.py` get deleted after the first green CI deploy.

1. **Mirror over its own connection.**
   - `app/modules/sales/infrastructure/b2c_mirror.py` reads `[mastery_b2c].[crm].[…]` and `[db].sys.columns` today. Those cross-database queries only work when both databases share one SQL Server instance.
   - Change it to open a separate engine from a new `CRM_B2C_MIRROR_URL` (login `b2b_mirror_reader`). It reads each table from that engine and writes to the local session in one transaction, with the same replace-and-retry-counter logic as today.
   - The mirror still runs only while `CRM_ENABLED` is off and the URL is set. Keep `CRM_B2C_MIRROR_DATABASE` as a deprecated alias only if the cutover needs it; otherwise remove it.
   - Tests: the existing mirror unit tests, plus a case where the source and target are different engines.
2. **Catalog sync, a local copy of the LMS catalog.**
   - New migration `migrations/2027021x_catalog_src.sql`: schema `catalog_src` with copies of these tables (the columns the repositories use, plus keys and indexes):
     - `legacy.B2B_DEF_Course`, `legacy.B2B_COU_Info`, `legacy.B2B_COU_Units`
     - `legacy.MAS_B2B_SubLibrary`, `legacy.MAS_B2B_SUL_Courses`
     - `legacy.MAS_COU_Categories`, `legacy.MAS_COU_IN_Categories`
     - `legacy.MAS_COU_Trainers`, `legacy.MAS_DEF_Trainers`
     - `legacy.MAS_DEF_Consultancy`, `legacy.MAS_COU_Curriculum`
     - the avatar columns of `b2c.instructors` (the only B2C table the library reads; the query uses an `OUTER APPLY` that prefers the B2C avatar).
   - New worker loop `catalog/worker.py:run_catalog_sync`, registered in `app/worker.py`. Every `CATALOG_SYNC_INTERVAL_SECONDS` (default 3600) it reads the source through `CATALOG_SOURCE_URL` (login `b2b_catalog_reader`) and replaces each table in one transaction. It records the run in a `catalog_src.sync_runs` row (time, row counts, error).
   - It is **on by default** (`CATALOG_SYNC_ENABLED=true`). If the source is unreachable it keeps the last copy and logs `catalog_sync_failed`, and the library keeps serving.
   - Point `app/modules/catalog/infrastructure/database.py` and the repositories at the local `catalog_src` tables. After that, only the sync job uses the source URL.
   - Add `GET /admin/b2b/catalog-sync` (last run and counts) and `POST /admin/b2b/catalog-sync/run` for the dashboard.
   - Tests: the repository tests against `catalog_src`, plus the sync job with a fake source.
3. **Showcase tables in the cutover copy.** `scripts/cutover_from_b2c.py` copies `crm.*` only today. Add `b2c.b2b_companies`, `b2c.b2b_stories` and `b2c.b2b_stats` → `catalog.b2b_*`, with "target wins" like email documents, since the dashboard may already have edited them here.
4. **Copies between servers.** Make `cutover_from_b2c.py --source-url` (or `SOURCE_DATABASE_URL`) the documented path. Keep `--source-database` working, but remove it from the docs, since the databases are no longer on one server.
5. **Generic database copy for phase 4.** Add `scripts/copy_database.py --source-url … --apply [--replace]`. It reuses the copy code in `cutover_from_b2c.py` (foreign-key order, one transaction, row-count check), applied to every table in every schema of `mastery_b2b`.
6. **Config for the new host:**
   - `API_PUBLIC_BASE_URL=https://api.b2b.emasteryacademy.com`. It builds unsubscribe and click links, so new emails get the new host while old links go through the compatibility routes.
   - `CORS_ALLOW_ORIGINS` must include the landing site origins (`https://www.emasteryacademy.com`, `https://business.sales.emasteryacademy.com`), the dashboard (`https://mastery-b2b-admin.pages.dev`) and preview aliases.
   - `TRUSTED_HOSTS` must include `api.b2b.emasteryacademy.com`.
   - `TRUSTED_PROXY_IPS=127.0.0.1,172.16.0.0/12` (host Nginx and the docker network; Nginx has already resolved the real client IP).
   - `IDENTITY_JWT_ISSUER` already defaults to `https://api.b2b.emasteryacademy.com/`.
7. **CI deploy.** New `.github/workflows/deploy.yml`, run on push to a `prod` branch or manually with an `image_tag` input:
   1. Tests (reuse `ci.yaml`).
   2. Build and push `mastery-b2b-backend:<sha>` and `:latest`.
   3. Write the SSH key from `B2B_DEPLOY_SSH_KEY`.
   4. Build `.env` values from repo secrets and variables.
   5. `ansible-playbook -i infra/ansible/inventory.ini infra/ansible/site.yml --tags deploy -e image_tag=<sha>`.
   6. Smoke test `https://api.b2b…/api/v1/health`.

   Then delete `deploy/hetzner/deploy.sh` and `deploy/hetzner/make_env.py`, and turn `deploy/hetzner/README.md` into a pointer to `infra/`.

**Check:** `pytest -m "not integration"` passes, and CI deploys a tag to the VPS on its own.

---

## Phase 4: Shadow run on the new VPS (finish by 2026-12-16)

**Goal:** the new VPS holds today's B2B data, mirrors B2C live, and serves the dashboard and catalog. B2C is still the one sending.

**Status (2026-12-10):** steps 1–6 done, step 7 prepared; the overnight backup is the remaining check.
- **1. Data moved.** `workers-1`'s `b2b_worker` was stopped (`b2c-retire.yml -e services=worker`), then `copy-database.yml -e apply=true -e replace=true` copied RDS `mastery_b2b` (30 tables, about 560 rows) onto the new server. The RDS login came from `workers-1`'s `.env` into `secrets/vault.yml` (`rds_b2b_url`, `crm_b2c_mirror_url`).
- **5, done early, before 2–4.** `b2c-routes.yml` points `/etc/nginx/mastery.d/b2b.conf` on all three B2C nodes at `https://api.b2b.emasteryacademy.com`, so `api.v3/_b2b/` (the dashboard and demo1's site config) reached the new server with no frontend change. After that, `b2c-retire.yml` stopped the whole old stack on `workers-1` (restart policy `no`). B2C's Nginx appends its load balancer (`10.20.0.2`) to `X-Forwarded-For`, so the new server also trusts `10.20.0.0/16` behind those nodes (`b2c_private_cidr`).
- **2. Mirror on.** `CRM_B2C_MIRROR_URL` (RDS `mastery_b2c`) is in `infra.env`, and `b2b_worker_modules: all`. The first `crm_b2c_mirror_pass` counts matched B2C's. Outbox, marketing reconciler and the sales loops (with CRM off) now run here.
- **3. Catalog.** `catalog_sync_pass` copied 12 tables / 6,272 rows. `/b2b/tracks`, `/categories` and `/courses` are identical to B2C's own `/api/v1/b2b/*`. `/b2b/stats`, `/companies` and `/stories` differ: `mastery_b2b` never held B2C's showcase rows, they move at the cutover, and the landing still reads them from B2C. `/trainers` answers 200 here and on `api.v3/_b2b`, but still 500 on B2C's own route until B2C ships the fix.
- **4. Dashboard.** The Pages variable `BACKEND_TARGET` (production and preview) is `https://api.b2b.emasteryacademy.com`. `115785f` (origin/main) was redeployed so the variable applies. Requests reach the new server from Cloudflare. A signed-in check of each page is still open.
- **6. Cutover dry run** (`copy-database.yml -e cutover=true`) is clean. Mirrored tables already match. The real copy adds B2C's 21 `marketing_templates` and 2 `sync_cursor` rows, and keeps the email document, 3 flows and site config edited here. About 560 rows: seconds.
- **7. demo1** branch `feat/b2b-upstreams` (not pushed): the Pages Function reads `CATALOG_UPSTREAM`, `B2B_UPSTREAM` (`/api/v1/b2b/*`, `/api/v1/crm/*`) and `SITE_CONFIG_UPSTREAM` from Pages variables. Defaults keep today's behaviour, except site config reads `api.b2b` directly. `BACKEND_URL` (lead intake) is commented for the cutover. `src/lib/api.ts` is unchanged: on www the browser calls `api.v3`, and phase 5's compatibility routes forward those paths.

Rollback now: `b2c-routes.yml` with the old private target (`http://10.20.0.5:8100/`), `docker update --restart=unless-stopped` + `docker start` on `b2b_redis`, `b2b_backend` and `b2b_worker` on `workers-1`, `b2b_worker_modules: catalog` here, and `BACKEND_TARGET` back to `https://api.v3.emasteryacademy.com/_b2b`. Edits made here since 2026-12-10 13:31 UTC would need copying back.

1. **Move the current `mastery_b2b` from RDS.** This covers everything edited here since 2026-12-09: identity users and API keys, email studio documents and versions, flows, site config, `crm.app_settings` and showcase tables.
   - Stop writes first: tell the team not to use the dashboard for about 15 minutes, and stop `b2b_worker` on `workers-1` with a one-off Ansible `community.docker.docker_compose_v2` task, `state=stopped`, on the `b2c_nodes` group.
   - Run `docker exec b2b_backend python scripts/copy_database.py --source-url <RDS mastery_b2b> --replace`. It's a dry run first: every table must show no problems.
   - Then run it again with `--apply`. It checks row counts per table.

   Don't use an RDS native `.bak` export: it needs option-group changes on the shared B2C instance.
2. **Turn on the mirror** on the new VPS: set `CRM_B2C_MIRROR_URL` and keep `CRM_ENABLED=false`, then deploy. In the log, `crm_b2c_mirror_pass` should appear every 2 minutes with counts matching B2C's `crm.*`.
3. **Catalog sync:** trigger `POST /admin/b2b/catalog-sync/run`. Compare `/api/v1/b2b/courses`, `/tracks` and `/trainers` from `api.b2b` with the same calls on `api.v3` (`diff` of sorted JSON). They must match.
4. **Dashboard on the new host:** set the Pages project `mastery-b2b-admin` to `BACKEND_KIND=b2b`, `BACKEND_TARGET=https://api.b2b.emasteryacademy.com` (no `/_b2b` prefix) and redeploy. The team signs in with their existing accounts (copied in step 1) and checks Overview, Pipeline, Email studio, Automations and Site.
5. **Old instance on `workers-1`:** leave it stopped. Phase 6 removes it. The `/_b2b/` route on `api.v3` now has nothing behind it. Point it at `https://api.b2b.emasteryacademy.com` with the B2C Nginx change from phase 5 step 3 (it's safe to ship early), or accept the 502 until then.
6. **Cutover dry run** against prod: `cutover_from_b2c.py copy --source-url <RDS mastery_b2c>` (no `--apply`). Every table must show no problems, and the counts give the size of the window.
7. **demo1 change ready** (phase 5 step 4), merged behind env vars that still point at `api.v3`.

**Checks:** the mirror counts match, the catalog diff is empty, the dashboard works on `api.b2b`, the dry run is clean, and the backup ran overnight.

**Rollback:** point the dashboard back to `BACKEND_TARGET=https://api.v3.emasteryacademy.com/_b2b` and start `b2b_worker` on `workers-1` again. B2C is untouched.

---

## Phase 5: Cutover onto the new VPS (window 2026-12-16 → 12-23)

**Goal:** B2C stops running Sales Academy, and the new VPS takes over with all state.

**Status (2026-12-10, started 13:50 UTC, ahead of the planned window at the user's request):**
- **1. Freeze.** `PROD_CRM_ENABLED=false` (newwebsitebackend repo secret, so B2C deploys keep it off), then `b2c-crm-switch.yml -e crm_enabled=false` set `/opt/mastery-backend/.env` and recreated `fastapi_backend` on the three nodes and `unified_worker` on workers-1, one node at a time. `temporal-workflows.yml` terminated B2C's 21 running CRM workflows (12 lead, 4 marketing, 3 deal, 2 hesitant). No Temporal CLI needed: the script runs inside `b2b_backend`.
- **2. Copy.** Mirror off (`b2c_mirror_enabled: false`), then `copy-database.yml -e cutover=true -e apply=true -e replace=true`: 641 rows, including 73 companies, 13 stories and 21 marketing templates. The email document, 3 flows, site config and `b2b_stats` edited here were kept.
- **3. Doors.** Done with `b2c-routes.yml -e cutover=true` (`/etc/nginx/mastery.d/b2b.conf`, the include B2C's template already has on `prod`) instead of a B2C template change. `/api/v1/crm/`, `/api/v1/b2b/`, `/api/v1/admin/crm/` and `/_b2b/` on `api.v3` reach the new server, and `/api/v1/health` still reaches B2C. CORS passes for www and business.sales. The intake key, form secrets, unsubscribe secret, Bitrix and ActiveCampaign tokens and Resend key hash the same on both sides. Every CRM setting matches, except `API_PUBLIC_BASE_URL`.
- **4. Frontends.** The dashboard has been on `api.b2b` since phase 4. demo1 needs no deploy: its browser calls and form posts reach the new server through the doors. Branch `feat/b2b-upstreams` can move them to `api.b2b` later to save the hop.
- **5. On.** `crm_enabled: true` (in `infra.env`), then `cutover_from_b2c.py restart --apply`: 12 leads and 4 marketing runs set to `pending_start`, and 1 deal journey started. `cutover_admin.py snapshot` (marketing contacts) and `stages` (46 stages, same map) ran through `run-script.yml`.
- **Incident during step 5 (fixed, nothing sent).** 7 of the 12 restarted leads had been deleted in Bitrix (3416–3426 from 12-02 and the 12-09 E2E lead 3522). `crm_load_lead` retried them forever, because Bitrix answers `400 {"error":"","error_description":"Not found"}`. The first fix (image `646b1ed-p5`, client maps that reply to `CrmRecordNotFound`) made the adapter's existing "not found → None" path reachable, so those journeys carried on with no record and started 6 "nobooking" sequences at 14:05. All 6 were terminated within minutes, inside their 4-hour wait, and the welcome and alert steps had already run on B2C (skipped). `646b1ed-p6`: `crm_load_lead` treats a missing record as deleted, marks the lead `failed` and ends the journey (non-retryable). Tests in `tests/unit/sales/test_load_lead_deleted.py` and `test_bitrix_client.py`.
- **Restarted live journeys run the current (v2) matrix.** Lead 3472 (meeting attended 12-06) got `attended_quiet` and `nobooking` sequences, lead 3474 a `nobooking` one. The first `attended_quiet` WhatsApp (aq1) ended in a SendPulse `ReadTimeout`, so it may or may not have reached the customer. Deal webhooks through the doors started journeys for deals 1222 (proposal, quote sequence), 1142, 1124, 1150 and 1224 (won). Email steps so far were `skipped`.
- **Scope fix (`d896fb9`, PR #5).** The inherited `crm_deal_category_id=0` ("every Closing deal") ran journeys on deals from other campaigns (1124, 1134, 1142, 1150, 1222, 1224): Bitrix tags, a comment, and a quote sequence for 1222. Email and WhatsApp steps were skipped. The default is now `None`: only deals converted from Sales Academy leads. Those journeys and the sequence were terminated, and their 7 tracking rows deleted. The Bitrix portal is shared with other live campaigns: nothing here may touch a record that isn't Sales Academy.
- **Frontends.** demo1 `fa2e3de` reads `/api/v1/b2b/*` and `/api/v1/crm/*` from `api.b2b` and posts leads, visitors and page views there (`wrangler.toml`). The deploy runner is pinned to `ubuntu-24.04`. B2C's trainers fix is on its `main` (`be586ce`), not released: `api.v3/api/v1/b2b/*` is served here through the doors.
- Still open: a live TEST lead on the booking form (it creates a Bitrix lead and notifies reps), the dashboard number check, an hour of worker-log watch, and demo1/webhook re-registration (phase 5.7, after a stable week).
- `/api/v1/admin/b2b` (showcase editing in B2C's admin app) stays on B2C and now edits nothing the landing reads. Edit the showcase in the b2b dashboard. Phase 7 removes the B2C route.

Follow `CUTOVER.md`, with the changes below. **First update `CUTOVER.md` in a PR** so the runbook used in the window is the one that matches reality: source URL, new host, door routes in B2C's Ansible.

1. **Freeze B2C** (`CUTOVER.md` §1, unchanged):
   - Set `CRM_ENABLED=false` on B2C prod and restart the API and the unified worker.
   - Terminate open workflows: `temporal workflow terminate --query 'TaskQueue="mastery-b2c-crm" AND ExecutionStatus="Running"' --reason cutover`.
2. **Copy** (`CUTOVER.md` §2, changed):
   - Stop the mirror: empty `CRM_B2C_MIRROR_URL` in the Ansible vars and run the playbook with `--tags deploy`. The log must stop showing `crm_b2c_mirror_pass`.
   - `docker exec b2b_backend python scripts/cutover_from_b2c.py copy --source-url <RDS mastery_b2c> --apply --replace`. The copy now includes the showcase tables (phase 3.3).
3. **Doors** (`CUTOVER.md` §3, changed):
   - In `newwebsitebackend/ansible/templates/nginx-mastery.conf.j2`, add permanent location blocks: `^~ /api/v1/crm/`, `^~ /api/v1/b2b/` and `^~ /api/v1/admin/crm/` → `proxy_pass https://api.b2b.emasteryacademy.com;` (no prefix strip), and `/_b2b/` → `proxy_pass https://api.b2b.emasteryacademy.com/;` (prefix strip). Add `proxy_ssl_server_name on;` and `proxy_set_header Host api.b2b.emasteryacademy.com;`. Use the other proxy headers from `deploy/hetzner/nginx-b2b.conf`. These requests cross the Atlantic (ash → hel1, about 100 ms more), which is fine for old email links and webhooks.
   - Roll it out with B2C's own pipeline (`hetzner.yaml`) or `ansible-playbook hetzner.yml --tags deploy`. It replaces both the hand-copied `/etc/nginx/mastery.d/b2b.conf` and the planned `b2b-cutover.conf`.
   - These routes stay **for good**. Emails already sent carry unsubscribe and click links on `api.v3`, and some partners may never change their webhook URL.
   - Check:
     - `curl https://api.v3.emasteryacademy.com/api/v1/b2b/tracks` and `https://api.b2b.emasteryacademy.com/api/v1/b2b/tracks` return the same thing.
     - The request appears in the VPS Nginx log.
     - `/api/v1/health` on `api.v3` still reaches B2C.
4. **Frontends:**
   - **Dashboard:** already on `api.b2b` since phase 4.
   - **demo1:**
     - `functions/api/[[path]].ts`: replace the hardcoded `UPSTREAM` and `SITE_CONFIG_UPSTREAM` with env vars `B2C_UPSTREAM=https://api.v3.emasteryacademy.com` and `B2B_UPSTREAM=https://api.b2b.emasteryacademy.com`. Send `/api/v1/b2b/*` and `/api/v1/crm/*` to `B2B_UPSTREAM`, and `/api/v1/catalog/*` to `B2C_UPSTREAM`. Keep the cache rules (`/crm/pages/*` never cached, site-config 60 s, the rest 300 s).
     - `wrangler.toml` and the Pages vars: `BACKEND_URL=https://api.b2b.emasteryacademy.com`. This moves `POST /crm/leads`, `/crm/visitors` and `/crm/pages/{hash}/view`.
     - `src/lib/api.ts`: split the production `API_BASE` into `B2B_API_BASE` (`/b2b/*`, site-config, company pages) and `CATALOG_API_BASE` (`/catalog/*`, stays `api.v3`).
     - Update the `api.v3` defaults in `vite.config.ts` and `scripts/sync-path-courses.mjs`.
     - Deploy: push to `main` triggers the Pages deploy.
5. **Turn it on** (`CUTOVER.md` §4):
   - Set `CRM_ENABLED=true` in the Ansible vars and deploy.
   - `cutover_from_b2c.py restart`: check the counts, then `--apply`.
   - `POST /api/v1/admin/crm/marketing/snapshot`.
   - `POST /api/v1/admin/crm/stages/sync`, then check the stage map in the dashboard.
6. **Check** (`CUTOVER.md` §5): the dashboard numbers match B2C's last day. A live TEST lead on the booking form gets the welcome email once and creates a Bitrix lead (delete it afterwards). Watch `crm_reconcile_pass` and errors for an hour.
7. **After a stable week, re-register the webhooks on the new host.** Old URLs keep working through the doors, so there is no rush.

   | Sender | New URL |
   |---|---|
   | Bitrix24 outbound webhook 42 | `https://api.b2b.emasteryacademy.com/api/v1/crm/webhooks/bitrix24` |
   | Framer forms | `https://api.b2b.emasteryacademy.com/api/v1/crm/forms/integrated-marketing` (same signing secret) |
   | ActiveCampaign automations | `https://api.b2b.emasteryacademy.com/api/v1/crm/webhooks/activecampaign/{signal}?token=…` |

**Rollback** (`CUTOVER.md` rollback, adapted):

1. Point the door routes in B2C's Nginx template back to B2C (revert the template commit and deploy). Set demo1's `B2B_UPSTREAM`/`BACKEND_URL` to `api.v3`, and set the dashboard's `BACKEND_TARGET` back.
2. This backend: set `CRM_ENABLED=false` and terminate its workflows (`TaskQueue STARTS_WITH "mastery-b2b-"`).
3. B2C: set `CRM_ENABLED=true` and restart. Rows written on the VPS during the window aren't copied back: replay them from `crm.inbound_events` if you need them.

---

## Phase 6: Remove b2b containers from the B2C nodes (Ansible)

**Goal:** nothing B2B runs on `mastery-workers-1` any more.

**Status (2026-12-10, done, about 2 hours after the cutover at the user's request):**
- Gate: a post-cutover backup was taken first (`daily/mastery_b2b_20261210_174723.bak.gz`, 2.4 MB, verified). The 2-day wait was skipped: the old stack is in no rollback path (rollback turns B2C's CRM back on).
- `/opt/mastery-b2b/.env` archived to `infra/ansible/secrets/workers1-mastery-b2b.env` (git-ignored), then `b2c-retire.yml -e remove=true` removed `b2b_backend`, `b2b_worker`, `b2b_redis`, image `mastery-b2b-backend:646b1ed`, network `mastery-b2b_b2b` and the directory. `redis:7-alpine` stays: B2C's `redis_cache` uses it.
- Step 4 does not apply: `/etc/nginx/mastery.d/b2b.conf` is now the doors file (`b2c-routes.yml`) and stays on all three nodes.
- Checks: workers-1 runs only `unified_worker`, `fastapi_backend`, `alloy`, `redis_cache`. Nothing listens on 8100. `nginx -t` passes on all nodes, and the doors point at `api.b2b` with no old target. `api.v3/api/v1/b2b/tracks` equals `api.b2b`, and B2C health is green. Memory on workers-1 was already freed in phase 4, when the stack was stopped.

Only start once phase 5 has been stable for 2 days and a VPS backup from after the cutover exists in R2.

**`infra/ansible/retire_b2c.yml`**, run against group `b2c_nodes` (workers-1 for the containers, all three nodes for the Nginx files):

1. `community.docker.docker_compose_v2: project_src=/opt/mastery-b2b state=absent remove_volumes=true` on `mastery-workers-1`. This removes `b2b_backend`, `b2b_worker` and `b2b_redis`.
2. Remove the b2b images (`community.docker.docker_image state=absent`, name `mastery-b2b-backend`, all tags).
3. Archive `/opt/mastery-b2b/.env` to the vault, for reference, then delete `/opt/mastery-b2b`.
4. On all three nodes, delete `/etc/nginx/mastery.d/b2b.conf` and any `b2b-cutover.conf`. The template routes from phase 5 replace them. Then run `nginx -t` and reload, as Ansible handlers.

**Checks:**
- Nothing listens on `10.20.0.5:8100`.
- `docker ps` on workers-1 shows only B2C containers (ad-hoc `community.docker.docker_host_info`).
- Memory is freed on workers-1 (Grafana).
- `api.v3/api/v1/b2b/tracks` still answers from the VPS.
- B2C health is green on all three nodes.

**Rollback:** nothing reads the old instance any more. If you need it back, B2C's Ansible can't restore it, because it never managed it. Redeploy b2b to the VPS instead.

---

## Phase 7: Remove B2B code from B2C (`newwebsitebackend`)

**Goal:** B2C carries no CRM or B2B code, worker, settings or secrets.

Work on a branch and release through the normal B2C pipeline.

1. **Worker:** drop `crm` from `WORKER_MODULES` everywhere it's listed:
   - `ansible/inventory.hetzner.ini:4` (`workers=…`)
   - `.github/workflows/hetzner.yaml:172` (generated inventory)
   - `ansible/HETZNER.md:205`
   - the `worker_modules` default in `app/core/config.py`
   - `app/worker.py`: the `"crm"` entry (`:45`) and the reconcile and WhatsApp loops (`:139-177`)
2. **Routes and models:**
   - `app/api/v1/router.py:23-34, 119-129`: remove the `crm` and `b2b` routers (`/crm`, `/b2b`, `/admin/crm/*`, `/admin/b2b`).
   - `app/db/models.py:10`: remove the b2b models import.
   - `app/core/public_cache.py:56-58`: remove the `/b2b/*` cache regexes. The edge cache now lives on demo1's proxy and the b2b backend.
   - `app/core/settings_registry.py:106-120`: remove the `crm.bitrix`, `crm.sendpulse` and `crm.activecampaign` groups. Delete their rows from `b2c.app_settings` in the phase 8 migration.
3. **Coupling points:**
   - **Advisor:** `app/modules/advisor/infrastructure/agent_data.py:105-113` `b2b_tracks()` calls `B2BQueryService`. Replace it with an HTTP call to `https://api.b2b.emasteryacademy.com/api/v1/b2b/tracks`, with a 1-hour in-process cache and an empty list on failure. Make the base URL a setting, `B2B_API_BASE_URL`.
   - **Admin AI:** `app/modules/admin/ai/toolkit/marketing.py:350-470` defines the tools `crm.leads`, `crm.lead`, `crm.form_submissions` and `crm.webinar_campaign`. **Remove them**, along with their mentions in `admin/ai/agents/specialists/marketing/`, because the b2b dashboard is now where CRM is run. If the marketing agent still needs CRM data later, add tools that call b2b's admin API with a scoped API key (b2b `identity` API keys).
4. **Delete the modules:** `app/modules/crm/`, `app/modules/b2b/`, `scripts/seed_b2b_showcase.py`, `tests/unit/crm/`, `tests/unit/b2b/` and `tests/integration/test_b2b_showcase_db.py`. Keep the migration files: they are history.
5. **Settings and secrets:**
   - From `app/core/config.py` (`:556`, `:564-741`), remove `TEMPORAL_CRM_TASK_QUEUE`, `CRM_*`, `crm_*`, `BITRIX24_*`, `bitrix24_*`, `SEND_PULSE_API_KEY`, `ACTIVECAMPAIGN_B2B_*`, `activecampaign_b2b_*`, `CRM_FORM_SECRETS` and `CRM_UNSUBSCRIBE_SECRET`.
   - **Keep `company_onboarding_cc_email`** (subscriptions).
   - Delete the matching `PROD_*` secrets and variables in the B2C repo and the `DEV_ENV_FILE` entries.
6. **Docs:** remove the CRM sections from B2C's README, `HETZNER.md` and `CLAUDE.md` files, and point to this repository.

**Checks:**

- `rg -n "modules\.crm|modules\.b2b|crm_session|B2BQueryService" app tests` returns nothing.
- The B2C unit and integration tests pass.
- These still work on staging and then prod: company training request submit and admin view, team-lead checkout, a company plan purchase that sends the onboarding email, and the advisor's B2B tracks answer.
- The unified worker starts without `crm`, and the Temporal queue `mastery-b2c-crm` has no pollers.

**Rollback:** revert the release. The `crm.*` tables are still there until phase 8, but B2C must not turn `CRM_ENABLED` back on unless it is doing the phase 5 rollback.

---

## Phase 8: Data cleanup on B2C (cutover + 30 days)

**Goal:** B2C's database no longer holds B2B data, and B2C's RDS no longer serves B2B.

1. **Final archive:** export every `crm.*` table and `b2c.b2b_companies`, `b2c.b2b_stories`, `b2c.b2b_stats` from `mastery_b2c` with `bcp` (native format) into `r2:mastery-b2b-backups/archive/b2c-crm-<date>/`. Write the row counts next to them.
2. **Drop migration:** add `newwebsitebackend/migrations/2027xxxx_drop_crm_b2b.sql`. It drops the `crm.*` tables (foreign-key order, then schema `crm`), the three `b2c.b2b_*` tables and the `crm.*` rows in `b2c.app_settings`.
   - The B2C app login can't run DDL on prod, so **a DBA runs it**.
   - Run it on staging first.
3. **Old database on RDS:** after one more backup to R2, drop `mastery_b2b` from the RDS instance.
4. **Logins:**
   - Drop `b2b_mirror_reader`.
   - Remove the b2b_backend `.env`'s use of B2C's full login. It should already be gone since phase 4.
   - `b2b_catalog_reader` is the only B2B login left on RDS.

**Checks:**
- `SELECT name FROM sys.schemas WHERE name='crm'` on `mastery_b2c` returns nothing.
- B2C runs normally.
- The b2b catalog sync still succeeds.

**Rollback:** restore the tables from the R2 archive (`bcp in`).

---

## Appendix

### A. Table map

| B2C (`mastery_b2c` on RDS) | b2b_backend (`mastery_b2b` on the VPS) | How it moves |
|---|---|---|
| `crm.leads`, `crm.inbound_events`, `crm.workflow_executions`, `crm.workflow_steps`, `crm.stage_map`, `crm.sync_cursor` | same names | mirror until the cutover, then `cutover_from_b2c.py copy` |
| `crm.whatsapp_contacts` | same | mirror, then copy |
| `crm.lead_tags` | same | mirror, then copy |
| `crm.sim_records`, `crm.sim_calls` | same (empty) | not copied (simulator) |
| `crm.form_submissions` | same | mirror (retry counters set to 1000), then copy |
| `crm.marketing_contacts`, `crm.marketing_signals`, `crm.marketing_runs` | same | mirror, then copy |
| `crm.marketing_templates` | same | copy |
| `crm.company_pages` | same | mirror, then copy |
| `crm.email_documents`, `crm.email_document_versions` | same | copy, target wins |
| `crm.site_config` | same | copy, target wins |
| `crm.flow_definitions`, `crm.flow_versions` | same | copy, target wins |
| (env vars in B2C) | `crm.app_settings` | not copied: set in the dashboard or env |
| `b2c.b2b_companies`, `b2c.b2b_stories`, `b2c.b2b_stats` | `catalog.b2b_companies`, `catalog.b2b_stories`, `catalog.b2b_stats` | copy, target wins (phase 3.3) |
| `legacy.B2B_*`, `legacy.MAS_B2B_*`, `legacy.MAS_COU_*`, `legacy.MAS_DEF_Trainers`, `legacy.MAS_DEF_Consultancy`, `b2c.instructors` (avatar) | `catalog_src.*` | hourly catalog sync. **The source stays in B2C**: it is the LMS mirror B2C keeps up to date |
| — | `iam.*`, `platform.*` (identity, audit, outbox) | already only in b2b; moved from RDS in phase 4 |

Stays in B2C: `b2c.public_requests*`, `b2c.subscription_*` and everything else.

### B. Env vars that move

From B2C's `PROD_*` to the b2b_backend repo:
- Bitrix: `BITRIX24_WEBHOOK_URL`, `BITRIX24_FALLBACK_WEBHOOK_URL`, `BITRIX24_OUTBOUND_TOKEN`
- Shared: `CRM_INTAKE_KEY`, `CRM_FORM_SECRETS`, `CRM_UNSUBSCRIBE_SECRET`, `SEND_PULSE_API_KEY`
- ActiveCampaign: `ACTIVECAMPAIGN_B2B_URL`, `ACTIVECAMPAIGN_B2B_KEY`, `ACTIVECAMPAIGN_B2B_EVENT_KEY`, `ACTIVECAMPAIGN_B2B_WEBHOOK_TOKEN`
- The non-secret `crm_*` and `activecampaign_b2b_*` settings.
- The Resend key and the Temporal API key.

Keep the secrets that B2C still needs (Resend, Temporal) in both repos. The demo1 Pages secret `CRM_INTAKE_KEY` must equal b2b_backend's.

New on b2b_backend:
- Database: `DATABASE_HOST=b2b_sqlserver`, `DATABASE_NAME=mastery_b2b`, `DATABASE_USER=mastery_b2b_app`, `MSSQL_SA_PASSWORD`
- Sync sources: `CRM_B2C_MIRROR_URL` (until the cutover), `CATALOG_SOURCE_URL`, `CATALOG_SYNC_ENABLED=true`, `CATALOG_SYNC_INTERVAL_SECONDS=3600`
- Host: `API_PUBLIC_BASE_URL`
- Backups: `R2_BACKUP_*`
- Observability: `OTEL_ENABLED=true`

New on B2C: `B2B_API_BASE_URL` (advisor).

### C. Risks

| Risk | Mitigation |
|---|---|
| SQL Server Express 10 GB limit per database | Grafana alert on database size at 7 GB. `crm.inbound_events` grows fastest: add a 180-day cleanup job if needed. Plan B is SQL Server Standard on the same VPS (licence) or a managed database |
| 4 GB RAM on CPX22 (SQL Server + API + worker) | SQL Server capped at 1.5 GB, API on 1 uvicorn worker, 2 GB swap. Grafana alerts on memory over 85% and on swap in use. Resize in place to a larger type if needed (short outage) |
| VPS in Helsinki, B2C and RDS in Ashburn | Only the hourly catalog sync, the mirror (until the cutover) and the compatibility routes cross the Atlantic. Requests from users and webhooks go straight to Helsinki, which is closer to the Saudi/Egypt audience |
| One VPS is a single point of failure | Nightly backups to R2 plus a restore drill in phase 2. Terraform and Ansible rebuild the machine in under an hour. demo1's `/api/leads` already falls back to the Bitrix webhook when the backend is down |
| Express caps SQL Server at 1 socket / 4 cores and about 1.4 GB buffer pool | Enough for CRM load. Watch slow queries in Grafana |
| The phase 1–4 window is tight | Move the cutover window rather than cut over on `workers-1` |
| Old email links and partner webhooks | Permanent compatibility routes on `api.v3` (phase 5.3) |
| Catalog sync falls behind or fails | It keeps the last copy, exposes the last run time in the dashboard and alerts on `catalog_sync_failed` |
| Temporal namespace shared with B2C | Always filter terminations by task queue (ids overlap: `crm-…`). Move to a separate namespace later if needed |
