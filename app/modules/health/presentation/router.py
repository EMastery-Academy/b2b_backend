from fastapi import APIRouter, Depends, status

from app.modules.health.application.ports import DatabaseHealthCheckPort
from app.modules.health.application.services import HealthService
from app.modules.health.presentation.dependencies import (
    get_database_health_check,
    get_health_service,
)
from app.modules.health.presentation.schemas import (
    DatabaseHealthResponse,
    DatabasePoolResponse,
    HealthResponse,
)

router = APIRouter(prefix="/health", tags=["Health"])


@router.get(
    "",
    response_model=HealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Check service health",
)
async def health_check(
    service: HealthService = Depends(get_health_service),
) -> HealthResponse:
    health = service.get_status()
    return HealthResponse(
        status=health.status,
        service=health.service,
        version=health.version,
        environment=health.environment,
    )


@router.get(
    "/database",
    response_model=DatabaseHealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Check database connectivity and pool status",
)
def database_health_check(
    service: HealthService = Depends(get_health_service),
    database_check: DatabaseHealthCheckPort = Depends(get_database_health_check),
) -> DatabaseHealthResponse:
    health = service.get_database_status(database_check)
    return DatabaseHealthResponse(
        status=health.status,
        database=health.database,
        connection_time_ms=health.connection_time_ms,
        pool=DatabasePoolResponse(
            pool_class=health.pool.pool_class,
            size=health.pool.size,
            checked_in=health.pool.checked_in,
            checked_out=health.pool.checked_out,
            overflow=health.pool.overflow,
        ),
        error=health.error,
    )
