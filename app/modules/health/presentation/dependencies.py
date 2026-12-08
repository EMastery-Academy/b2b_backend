from fastapi import Depends

from app.core.config import Settings, get_settings
from app.core.database import get_engine
from app.modules.health.application.services import HealthService
from app.modules.health.infrastructure.checks import SQLAlchemyDatabaseHealthCheck


def get_health_service(
    settings: Settings = Depends(get_settings),
) -> HealthService:
    return HealthService(settings)


def get_database_health_check(
    settings: Settings = Depends(get_settings),
) -> SQLAlchemyDatabaseHealthCheck:
    return SQLAlchemyDatabaseHealthCheck(get_engine(), settings)
