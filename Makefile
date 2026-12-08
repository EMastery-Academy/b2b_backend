.PHONY: up down logs ps test migrate pending db-create admin

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f --tail=200 backend worker

ps:
	docker compose ps

test:
	uv run --frozen --group dev pytest -q

db-create:
	uv run python scripts/create_database.py

migrate: db-create
	uv run python scripts/apply_sql_migration.py --apply-pending

pending:
	uv run python scripts/apply_sql_migration.py --pending

# make admin EMAIL=you@example.com
admin:
	uv run python scripts/provision_admin.py --email $(EMAIL)
