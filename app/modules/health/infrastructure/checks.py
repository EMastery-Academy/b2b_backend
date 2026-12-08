from time import perf_counter

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.modules.health.domain.models import DatabaseHealthStatus, DatabasePoolStatus


class DependencyChecks:
    """Add cache and broker readiness checks here as dependencies grow."""

    async def ready(self) -> bool:
        return True


class SQLAlchemyDatabaseHealthCheck:
    def __init__(self, engine: Engine, settings: Settings) -> None:
        self._engine = engine
        self._settings = settings

    def check(self) -> DatabaseHealthStatus:
        started_at = perf_counter()
        try:
            with self._engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            return DatabaseHealthStatus(
                status="healthy",
                database=self._settings.database_name,
                connection_time_ms=self._elapsed_ms(started_at),
                pool=self._pool_status(),
            )
        except SQLAlchemyError as exc:
            return DatabaseHealthStatus(
                status="unhealthy",
                database=self._settings.database_name,
                connection_time_ms=self._elapsed_ms(started_at),
                pool=self._pool_status(),
                error=exc.__class__.__name__,
            )

    @staticmethod
    def _elapsed_ms(started_at: float) -> float:
        return round((perf_counter() - started_at) * 1000, 2)

    def _pool_status(self) -> DatabasePoolStatus:
        pool = self._engine.pool
        return DatabasePoolStatus(
            pool_class=pool.__class__.__name__,
            size=self._call_pool_metric("size"),
            checked_in=self._call_pool_metric("checkedin"),
            checked_out=self._call_pool_metric("checkedout"),
            overflow=self._non_negative_pool_metric("overflow"),
        )

    def _call_pool_metric(self, metric: str) -> int | None:
        method = getattr(self._engine.pool, metric, None)
        if method is None:
            return None
        try:
            return int(method())
        except (TypeError, ValueError, NotImplementedError):
            return None

    def _non_negative_pool_metric(self, metric: str) -> int | None:
        value = self._call_pool_metric(metric)
        if value is None:
            return None
        return max(value, 0)
