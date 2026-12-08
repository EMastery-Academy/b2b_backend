from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class HealthStatus:
    status: str
    service: str
    version: str
    environment: str


@dataclass(frozen=True, slots=True)
class DatabasePoolStatus:
    pool_class: str
    size: int | None = None
    checked_in: int | None = None
    checked_out: int | None = None
    overflow: int | None = None


@dataclass(frozen=True, slots=True)
class DatabaseHealthStatus:
    status: str
    database: str
    connection_time_ms: float
    pool: DatabasePoolStatus
    error: str | None = None
