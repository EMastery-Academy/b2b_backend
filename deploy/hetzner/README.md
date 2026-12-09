# Production deploy (Hetzner, shared with B2C)

b2b_backend runs on **mastery-workers-1** (`5.161.33.163`, private `10.20.0.5`) as compose project
`mastery-b2b` in `/opt/mastery-b2b`: `b2b_backend` (API, 2 uvicorn workers, 700 MB), `b2b_worker`
(Temporal + background loops, 500 MB), `b2b_redis` (128 MB). The API listens on `10.20.0.5:8100` only.

Public URL: `https://api.v3.emasteryacademy.com/_b2b/<path>`. Every node's Nginx forwards `/_b2b/`
there via `/etc/nginx/mastery.d/b2b.conf` (`nginx-b2b.conf`), included from B2C's site template
(newwebsitebackend `ansible/templates/nginx-mastery.conf.j2`).

| Piece | Value |
|---|---|
| Database | `mastery_b2b` on the prod RDS (same login as B2C); library reads B2C's `mastery_b2c` (`LEGACY_DATABASE_URL`) |
| Temporal | B2C's prod namespace, queues `mastery-b2b-sales`, `mastery-b2b-marketing` |
| Settings | `/opt/mastery-b2b/.env` (mode 600), generated on the node by `make_env.py` from the running B2C API container; own `IDENTITY_JWT_SECRET` / `BEHAVIOR_AUDIT_SECRET`; `CRM_ENABLED=false` until the cutover |
| Tracing | off (`OTEL_ENABLED=false`): B2C's Alloy collector is on B2C's compose network |

Redeploy HEAD: `deploy/hetzner/deploy.sh` (builds amd64 locally, ships the image over SSH, applies
pending migrations, restarts, checks health). First admin: `docker exec -e ADMIN_PASSWORD=… b2b_backend
python scripts/provision_admin.py --email … --scopes '*'` on the node.

Rollback: `TAG=<previous> docker compose up -d` in `/opt/mastery-b2b` (images stay loaded), or stop the
project: B2C is unaffected either way.
