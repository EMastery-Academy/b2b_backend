#!/usr/bin/env bash
# Build b2b_backend for linux/amd64, ship it to mastery-workers-1, migrate, restart.
#   SSH_KEY=~/.ssh/<key> deploy/hetzner/deploy.sh            # deploys HEAD
# Needs root SSH to the node. The image travels over SSH (no registry); .env stays on the node
# (regenerate it with make_env.py when B2C's settings change).
set -euo pipefail
cd "$(dirname "$0")/../.."
HOST=${HOST:-5.161.33.163}
KEY=${SSH_KEY:-$HOME/.ssh/hetzner_lab}
TAG=${TAG:-$(git rev-parse --short HEAD)}
SSH=(ssh -i "$KEY" -o BatchMode=yes "root@$HOST")

[ -z "$(git status --porcelain -- app migrations scripts pyproject.toml uv.lock Dockerfile)" ] || { echo "uncommitted changes: commit first"; exit 1; }
docker buildx build --platform linux/amd64 -t "mastery-b2b-backend:$TAG" --load .
docker save "mastery-b2b-backend:$TAG" | gzip -1 | "${SSH[@]}" 'gunzip | docker load'
scp -q -i "$KEY" deploy/hetzner/docker-compose.yml deploy/hetzner/make_env.py "root@$HOST:/opt/mastery-b2b/"
"${SSH[@]}" "cd /opt/mastery-b2b && docker run --rm --env-file .env mastery-b2b-backend:$TAG python scripts/apply_sql_migration.py --apply-pending \
  && TAG=$TAG docker compose up -d && sleep 25 && docker ps --filter name=b2b_ --format '{{.Names}} {{.Status}}' \
  && curl -fsS -m 5 http://10.20.0.5:8100/api/v1/health && echo $TAG > DEPLOYED"
curl -fsS -m 10 https://api.v3.emasteryacademy.com/_b2b/api/v1/health && echo " ← public ok ($TAG)"
