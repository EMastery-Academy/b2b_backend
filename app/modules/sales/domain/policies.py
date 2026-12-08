"""Sales timing rules: KSA business calendar and the follow-up schedules.

Pure and deterministic (fixed UTC offset, no tz database), so workflows can call it
directly. Schedules are data: change a delay here, not in the workflow code.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

from app.modules.sales.domain.models import DealStage, LeadStage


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


@dataclass(frozen=True)
class FollowUp:
    """One timed step. It runs only if the record is still in one of ``while_stages``."""

    key: str
    business_days: int
    while_stages: frozenset[str]
    actions: tuple[str, ...]


# Lead journey, counted from the moment the lead entered the workflow.
# Chasers stop once the rep has acted: moving the lead to "Call attempts" already sends the
# customer the "we tried to reach you" message, so the customer follow-up only covers leads
# nobody touched.
LEAD_FOLLOWUPS: tuple[FollowUp, ...] = (
    FollowUp("rep_reminder", 1, frozenset({LeadStage.NEW}), ("rep_reminder",)),
    FollowUp(
        "customer_followup",
        2,
        frozenset({LeadStage.NEW}),
        ("email:lead_followup", "whatsapp:lead_followup"),
    ),
    FollowUp("manager_escalation", 4, frozenset({LeadStage.NEW, LeadStage.CONTACT_ATTEMPT}), ("escalate",)),
)
# After the last follow-up a lead that never moves is left to the sales team; the
# workflow keeps listening for conversion for this long, then completes as stale.
LEAD_MAX_IDLE = timedelta(days=90)

# Deal stage timers, counted from the moment the deal entered that stage.
# Proposal series = day 1 (on entry: proposal_sent), day 3 and day 5.
PROPOSAL_FOLLOWUPS: tuple[FollowUp, ...] = (
    FollowUp(
        "proposal_followup_1",
        2,
        frozenset({DealStage.PROPOSAL}),
        ("email:proposal_followup", "whatsapp:proposal_followup"),
    ),
    FollowUp("proposal_followup_2", 4, frozenset({DealStage.PROPOSAL}), ("email:proposal_followup", "rep_task:proposal")),
)
NEGOTIATION_TASK_EVERY_DAYS = 3
NEGOTIATION_TASK_MAX = 5
MEETING_REMINDERS: tuple[tuple[str, timedelta], ...] = (
    ("meeting_reminder_24h", timedelta(hours=24)),
    ("meeting_reminder_1h", timedelta(hours=1)),
)
# Warm-up content before the discovery meeting (only if still ahead when it was booked).
MEETING_WARMUP_BEFORE = timedelta(hours=48)

# Deal "meeting held": objection-handling content after the summary/thank-you.
MEETING_HELD_FOLLOWUPS: tuple[FollowUp, ...] = (
    FollowUp("objection_content", 2, frozenset({DealStage.MEETING_HELD}), ("email:objection_content", "whatsapp:objection_content")),
)
# Deal "hesitant / nurture" funnel: articles on entry, then free product, case study, offer.
HESITANT_FUNNEL: tuple[FollowUp, ...] = (
    FollowUp("hesitant_free_product", 2, frozenset({DealStage.HESITANT}), ("email:hesitant_free_product", "whatsapp:hesitant_free_product")),
    FollowUp("hesitant_case_study", 4, frozenset({DealStage.HESITANT}), ("email:hesitant_case_study", "whatsapp:hesitant_case_study")),
    FollowUp(
        "hesitant_offer",
        6,
        frozenset({DealStage.HESITANT}),
        ("email:hesitant_offer", "whatsapp:hesitant_offer", "rep_task:hesitant"),
    ),
)
# After the deal closes (calendar days from closing).
REVIEW_REQUEST_AFTER = timedelta(days=21)  # won: ask for a review / referral
LOST_RECONTACT_AFTER = timedelta(days=90)  # lost: re-contact if still lost
FIRST_CONTACT_SLA_HOURS = 2
# A deal journey that first sees a deal sitting in a stage it entered longer ago than this
# (e.g. the reconciler picks up an old deal because someone edited it) takes that stage as its
# starting point: no entry messages and no follow-ups for it. Only later stage changes act.
DEAL_BASELINE_AFTER = timedelta(hours=2)
DEAL_MAX_IDLE = timedelta(days=180)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()
