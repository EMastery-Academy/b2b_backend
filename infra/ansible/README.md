# B2B server (Ansible)

Everything on `mastery-b2b-1` (`api.b2b.emasteryacademy.com`, Helsinki) comes from `site.yml` (`SEPARATION.md`, phase 2). Ansible connects over SSH, but no change is made by hand on the server.

| Tag | Role | What |
|---|---|---|
| `setup` | `base` | Docker, Compose, UFW (22/80/443), 2 GB swap, SSH hardening, unattended upgrades, Docker network `b2b` |
| `setup` | `volume` | mounts the Hetzner volume at `/mnt/b2b-data` |
| `setup`, `tls` | `nginx_tls` | host Nginx → `127.0.0.1:8100`, Let's Encrypt (webroot, auto-renew), real client IP from B2C's nodes |
| `db` | `sqlserver` | SQL Server 2022 Express (`b2b_sqlserver`, 1.5 GB cap, data on the volume), database `mastery_b2b`, login `mastery_b2b_app` |
| `backup` | `backup` | nightly backup → gzip → R2 `mastery-b2b-backups` (daily 14 d, weekly 56 d), `b2b-restore` |
| `deploy` | `app` | `.env` + `infra.env`, image, migrations, compose project `mastery-b2b` (API, Redis, worker), health checks |
| `monitoring`, `deploy` | `monitoring` | Grafana Alloy → Grafana Cloud; skipped while `grafana_cloud_token` is empty |

## Files

- `inventory.ini`: from `terraform -chdir=../terraform output -raw ansible_inventory`.
- `group_vars/b2b.yml`: non-secret settings (memory limits, backup retention, worker modules).
- `secrets/` (git-ignored, mode 600):
  - `vault.yml`: SQL Server `sa` and app passwords, R2 key, Grafana Cloud values.
  - `app.env`: application settings, first copied from `workers-1`'s `/opt/mastery-b2b/.env`. Database, Redis, proxy and OTEL settings live in `infra.env` (rendered) and win over this file.

## Usage

```bash
cd b2b_backend/infra/ansible
ansible-playbook site.yml --tags setup
ansible-playbook site.yml --tags db,backup

# Deploy. Until CI pushes to a registry (phase 3.7), ship a local build:
TAG=$(git rev-parse --short HEAD)
docker buildx build --platform linux/amd64 -t mastery-b2b-backend:$TAG --load ../..
docker save mastery-b2b-backend:$TAG | gzip -1 > /tmp/b2b-$TAG.tar.gz
ansible-playbook site.yml --tags deploy -e image_tag=$TAG -e b2b_image_archive=/tmp/b2b-$TAG.tar.gz

# Rollback: deploy the previous tag (images stay on the server).
ansible-playbook site.yml --tags deploy -e image_tag=<previous>
```

**Worker:** `b2b_worker_modules` is `all` since 2026-12-10 (phase 4), when `workers-1`'s `b2b_worker` was stopped: the mirror, outbox, marketing, sales loops and the hourly catalog sync all run here. Never run `sales`/`marketing`/`outbox` here while another b2b worker polls the same Temporal queues. An empty value removes the worker.

## Playbooks for the move (`SEPARATION.md` phases 4–6)

| Playbook | Hosts | What |
|---|---|---|
| `copy-database.yml` | `b2b` | `copy_database.py` from RDS `mastery_b2b` (`rds_b2b_url`), or `-e cutover=true` for `cutover_from_b2c.py copy` from RDS `mastery_b2c` (`crm_b2c_mirror_url`). Dry run unless `-e apply=true` (`-e replace=true` to overwrite). |
| `b2c-routes.yml` | `b2c_nodes` (`-i inventory-b2c.ini`) | `/etc/nginx/mastery.d/b2b.conf` on B2C's nodes: `/_b2b/` → `https://api.b2b…`; `-e cutover=true` adds `/api/v1/crm/`, `/api/v1/b2b/`, `/api/v1/admin/crm/`. Restores the old file if `nginx -t` fails. |
| `b2c-retire.yml` | `b2c_workers` | the old stack on `workers-1`: stop (`-e services=worker` for one container), or `-e remove=true` to delete it (phase 6). |

## Operations (through Ansible, not SSH sessions)

```bash
# Run a backup now and read its log
ansible b2b -m command -a "systemctl start b2b-backup.service"
ansible b2b -m command -a "journalctl -u b2b-backup -n 20 --no-pager"

# Restore drill: newest daily backup into a scratch database, then drop it
ansible b2b -m shell -a 'b2b-restore daily/$(. /etc/b2b-backup.env; rclone lsf r2:$BUCKET/daily/ | sort | tail -1) mastery_b2b_restore_test'

# Container status and logs
ansible b2b -m command -a "docker ps"
ansible b2b -m command -a "docker logs --tail 50 b2b_backend"
```
