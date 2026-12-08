# Health Module

Exposes liveness and database-readiness endpoints for the service and its connection pool. It is dependency-light and registered directly by the API router.

**Status:** Core

## Responsibilities

- `GET /health` — report service name, version, and environment.
- `GET /health/database` — run `SELECT 1` and report connection latency plus pool metrics (size, checked-in, checked-out, overflow).
- Degrade gracefully: database failures return `status: unhealthy` with the SQLAlchemy error class instead of raising.

## Layers

| Layer | Files | Contents |
| --- | --- | --- |
| domain | `domain/models.py` | `HealthStatus:4`, `DatabasePoolStatus:12`, `DatabaseHealthStatus:21` |
| application | `application/ports.py:6` | `DatabaseHealthCheckPort` |
| application | `application/services.py:6` | `HealthService` (`get_status`, `get_database_status`) |
| infrastructure | `infrastructure/checks.py:18` | `SQLAlchemyDatabaseHealthCheck`; `DependencyChecks:11` placeholder |
| presentation | `presentation/router.py:15` | `router` with the two endpoints |
| presentation | `presentation/dependencies.py:9,15` | `get_health_service`, `get_database_health_check` |
| presentation | `presentation/schemas.py` | `HealthResponse`, `DatabaseHealthResponse`, `DatabasePoolResponse` |

## Owned Data

None. The health module defines no tables.

## External Dependencies

- SQL Server via the shared synchronous engine (`app.core.database.get_engine`).
- `app.core.config.Settings` for app name/version/environment and database name.

## HTTP API

Routes are registered under `/api/v1`. Neither route requires authentication.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/health` | None | Liveness/status payload |
| GET | `/health/database` | None | `SELECT 1` + pool metrics; `unhealthy` on failure |

The `GET /health/database` handler is synchronous (`router.py:42`) and uses the sync engine, so it does not block on the async pool.

## Depends On (modules this module uses)

| Module | Why | file:line |
| --- | --- | --- |
| None | Uses only `app.core.config` and `app.core.database` | — |

## Depended On By (modules that use this module)

| Module | Why | file:line |
| --- | --- | --- |
| API router | Includes `health_router` at `/api/v1` | `app/api/v1/router.py:11,22` |
| middleware | Health paths are exempt from rate limiting | `app/core/middleware.py:143` |

## Data Flow / Workflows

```mermaid
flowchart LR
    Client[Client / load balancer] --> R[health router]
    R -->|GET /health| S[HealthService.get_status]
    S --> Resp1[HealthResponse]
    R -->|GET /health/database| S2[HealthService.get_database_status]
    S2 --> C[SQLAlchemyDatabaseHealthCheck]
    C -->|SELECT 1 on get_engine| DB[(SQL Server)]
    C --> P[pool metrics]
    P --> Resp2[DatabaseHealthResponse]
```

## Configuration / Notes

- No required settings beyond the shared database config; no tables, no worker, no migrations.
- `_is_rate_limit_exempt` exempts any request whose path starts with `/api/v1/health` (`app/core/middleware.py:143`), so probes are never throttled.
- `DependencyChecks.ready()` (`infrastructure/checks.py:14`) is a placeholder for future cache/broker readiness checks.
- Pool metric values are best-effort: unsupported metrics return `None`, and `overflow` is clamped to a non-negative value (`infrastructure/checks.py:47-69`).
