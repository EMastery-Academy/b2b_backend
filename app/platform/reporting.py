"""KSA day ranges and daily series for read-only reporting endpoints (dashboard stats).

Days are KSA calendar days (UTC+3, no DST): a range ``from..to`` covers ``from 00:00`` to
``to 24:00`` Riyadh time. SQL buckets with ``CAST(DATEADD(hour, 3, created_at) AS date)``.
Pure; shared by every module (see app/platform/calendar.py for the business calendar).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

KSA_OFFSET_HOURS = 3
DEFAULT_DAYS = 30
MAX_DAYS = 366
MAX_SERIES = 8
OTHER = "other"

# The journey milestones in funnel order, then the side exits.
class RangeError(ValueError):
    pass


@dataclass(frozen=True)
class DayRange:
    start: date  # first KSA day, inclusive
    end: date  # last KSA day, inclusive

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def start_utc(self) -> datetime:
        """Naive UTC datetime of ``start`` 00:00 KSA (the DB stores naive UTC)."""
        return datetime.combine(self.start, datetime.min.time()) - timedelta(
            hours=KSA_OFFSET_HOURS
        )

    @property
    def end_utc(self) -> datetime:
        """Exclusive upper bound: the day after ``end`` at 00:00 KSA, in naive UTC."""
        return datetime.combine(
            self.end + timedelta(days=1), datetime.min.time()
        ) - timedelta(hours=KSA_OFFSET_HOURS)

    def previous(self) -> DayRange:
        """The same number of days right before this range (for period-over-period deltas)."""
        return DayRange(
            self.start - timedelta(days=self.days), self.start - timedelta(days=1)
        )

    def all_days(self) -> list[date]:
        return [self.start + timedelta(days=i) for i in range(self.days)]

    def as_dict(self) -> dict[str, str]:
        return {"from": self.start.isoformat(), "to": self.end.isoformat()}


def ksa_today(now: datetime | None = None) -> date:
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return (now.astimezone(UTC) + timedelta(hours=KSA_OFFSET_HOURS)).date()


def day_range(
    start: date | None,
    end: date | None,
    *,
    now: datetime | None = None,
    default_days: int = DEFAULT_DAYS,
) -> DayRange:
    """``from``/``to`` query values → a validated range. Missing values default to the last N days."""
    end = end or ksa_today(now)
    start = start or end - timedelta(days=default_days - 1)
    if start > end:
        raise RangeError("'from' must be on or before 'to'")
    if (end - start).days + 1 > MAX_DAYS:
        raise RangeError(f"range is limited to {MAX_DAYS} days")
    return DayRange(start, end)


def as_day(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def daily_series(
    rows: list[dict[str, Any]],
    rng: DayRange,
    *,
    key: str = "key",
    value: str = "n",
    day: str = "day",
    max_series: int = MAX_SERIES,
) -> dict[str, Any]:
    """``[{day, key, n}]`` → zero-filled points per key, biggest first; the tail folds into ``other``."""
    days = rng.all_days()
    index = {d: i for i, d in enumerate(days)}
    totals: dict[str, int] = {}
    points: dict[str, list[int]] = {}
    for row in rows:
        d = as_day(row[day])
        if d not in index:
            continue
        name = str(row.get(key) if row.get(key) is not None else "(none)")
        n = int(row.get(value) or 0)
        points.setdefault(name, [0] * len(days))[index[d]] += n
        totals[name] = totals.get(name, 0) + n
    ranked = sorted(totals, key=lambda name: (-totals[name], name))
    keep, rest = ranked[:max_series], ranked[max_series:]
    series = [
        {"key": name, "total": totals[name], "points": points[name]} for name in keep
    ]
    if rest:
        other = [sum(points[name][i] for name in rest) for i in range(len(days))]
        series.append({"key": OTHER, "total": sum(other), "points": other})
    return {
        "days": [d.isoformat() for d in days],
        "series": series,
        "total": sum(totals.values()),
    }


def ratio(n: int, base: int | None) -> float | None:
    if not base:
        return None
    return round(n / base, 4)


def delta(current: int, previous: int) -> float | None:
    """Relative change vs the previous period (None when there is no base)."""
    if not previous:
        return None
    return round((current - previous) / previous, 4)
