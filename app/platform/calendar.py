"""KSA business calendar and the demo time scale, shared by every module's workflows.

Pure and deterministic (fixed UTC offset, no tz database), so workflows can call it directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone


@dataclass(frozen=True)
class BusinessCalendar:
    utc_offset_hours: int = 3  # Asia/Riyadh, no DST
    weekend: frozenset[int] = frozenset({4, 5})  # Friday, Saturday (Monday = 0)
    day_start: time = time(9, 0)
    day_end: time = time(17, 0)

    @property
    def tz(self) -> timezone:
        return timezone(timedelta(hours=self.utc_offset_hours))

    def _is_workday(self, value: datetime) -> bool:
        return value.weekday() not in self.weekend

    def _next_open(self, local: datetime) -> datetime:
        """The first business instant at or after ``local``."""
        while True:
            opens = local.replace(hour=self.day_start.hour, minute=self.day_start.minute, second=0, microsecond=0)
            closes = local.replace(hour=self.day_end.hour, minute=self.day_end.minute, second=0, microsecond=0)
            if self._is_workday(local) and local < closes:
                return max(local, opens)
            local = (local + timedelta(days=1)).replace(
                hour=self.day_start.hour, minute=self.day_start.minute, second=0, microsecond=0
            )

    def next_open(self, value: datetime) -> datetime:
        """``value`` pushed into the next business window (unchanged when already inside)."""
        return self._next_open(value.astimezone(self.tz)).astimezone(timezone.utc)

    def add_business_hours(self, start: datetime, hours: float) -> datetime:
        local = self._next_open(start.astimezone(self.tz))
        remaining = timedelta(hours=hours)
        while True:
            closes = local.replace(hour=self.day_end.hour, minute=self.day_end.minute, second=0, microsecond=0)
            available = closes - local
            if remaining <= available:
                return (local + remaining).astimezone(timezone.utc)
            remaining -= available
            local = self._next_open(closes + timedelta(minutes=1))

    def add_business_days(self, start: datetime, days: int) -> datetime:
        """Same local time-of-day ``days`` working days later, pulled into business hours."""
        local = start.astimezone(self.tz)
        added = 0
        while added < days:
            local += timedelta(days=1)
            if self._is_workday(local):
                added += 1
        return self._next_open(local).astimezone(timezone.utc)


def scaled(delay: timedelta, scale: float) -> timedelta:
    """Delays shrink by ``scale`` outside production (demo / live testing)."""
    return delay if scale <= 1 else delay / scale


__all__ = ["BusinessCalendar", "scaled"]
