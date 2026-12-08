"""HR ports (no adapters yet). See app/modules/hr/README.md."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ClientAccount:
    account_id: str
    company_name: str
    seats: int
    plan: str | None = None
    crm_deal_ref: str | None = None


@dataclass(frozen=True)
class Employee:
    external_id: str
    full_name: str
    email: str | None
    job_title: str | None = None


class ClientAccountPort(Protocol):
    async def provision(self, *, company_name: str, seats: int, plan: str | None, crm_deal_ref: str) -> ClientAccount: ...
    async def get(self, account_id: str) -> ClientAccount | None: ...


class WorkforcePort(Protocol):
    async def list_employees(self, account_id: str) -> list[Employee]: ...
    async def upsert_employees(self, account_id: str, employees: list[Employee]) -> int: ...


class InternalHrPort(Protocol):
    """Mastery's own staff, from the HR system of record."""

    async def list_sales_reps(self) -> list[Employee]: ...
