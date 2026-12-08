from typing import Protocol

from app.modules.health.domain.models import DatabaseHealthStatus


class DatabaseHealthCheckPort(Protocol):
    def check(self) -> DatabaseHealthStatus:
        ...
