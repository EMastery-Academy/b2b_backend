from app.core.config import Settings
from app.modules.health.application.ports import DatabaseHealthCheckPort
from app.modules.health.domain.models import DatabaseHealthStatus, HealthStatus


class HealthService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def get_status(self) -> HealthStatus:
        return HealthStatus(
            status="healthy",
            service=self._settings.app_name,
            version=self._settings.app_version,
            environment=self._settings.environment,
        )

    def get_database_status(self, check: DatabaseHealthCheckPort) -> DatabaseHealthStatus:
        return check.check()
