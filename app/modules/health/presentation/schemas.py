from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str
    service: str
    version: str
    environment: str


class DatabasePoolResponse(BaseModel):
    pool_class: str
    size: int | None = None
    checked_in: int | None = None
    checked_out: int | None = None
    overflow: int | None = None


class DatabaseHealthResponse(BaseModel):
    status: str
    database: str
    connection_time_ms: float
    pool: DatabasePoolResponse
    error: str | None = None
