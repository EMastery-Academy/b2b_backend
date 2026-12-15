"""The "no answer" ladder for a lead whose phone call was not answered.

The rep marks the first unanswered call by moving the lead to **No Answer 1**. From there the
backend runs the ladder (``LeadJourneyWorkflow``):

    No Answer 1  -> WhatsApp «حاولنا نتواصل معك…» (``sa_no_answer``) + tag SA-NoAnswer
                 -> still No Answer 1 after 24 h: the backend moves it to No Answer 2
    No Answer 2  -> the same WhatsApp
                 -> still No Answer 2 after 7 days: the backend moves it to the lead status
                    «متردد / Nurturing», which is a nurture status: tag SA-Nurture (ActiveCampaign
                    -> ad retargeting audiences) and the nurture emails
    No Answer 3  -> only when the rep sets it: the same WhatsApp, then nurture after 7 days

The backend never moves a lead the rep moved meanwhile, nor one whose customer replied or booked
a meeting. Status ids are portal configuration (settings); ``POST /admin/crm/setup/ensure``
creates them. A rung can accept more than one status (``UC_G24FQL|UC_NOANS1,UC_NOANS2``): the
first id is the one the backend moves leads to, the others (a duplicate "No Answer 1" a rep may
pick) start the same rung. Pure and deterministic: the workflow reads it through the activity snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

NO_ANSWER_TEMPLATE = "sa_no_answer"
NO_ANSWER_TAG = "SA-NoAnswer"

# Default ids created by /admin/crm/setup/ensure (Bitrix custom statuses are UC_*).
DEFAULT_NO_ANSWER_STATUSES: tuple[tuple[str, str, int], ...] = (
    ("UC_NOANS1", "No Answer 1 / لم يرد 1", 21),
    ("UC_NOANS2", "No Answer 2 / لم يرد 2", 22),
    ("UC_NOANS3", "No Answer 3 / لم يرد 3", 23),
)
DEFAULT_NURTURE_STATUS: tuple[str, str, int] = ("UC_NURTURE", "متردد / Nurturing", 108)


@dataclass(frozen=True)
class NoAnswerRules:
    statuses: tuple[str, ...]  # ordered: No Answer 1, 2, 3 (the id the backend moves to)
    nurture_status: str | None
    advance_after: timedelta = timedelta(hours=24)  # No Answer 1 -> No Answer 2
    nurture_after: timedelta = timedelta(days=7)  # No Answer 2 (or 3) -> nurture
    enabled: bool = True
    aliases: tuple[tuple[str, int], ...] = ()  # (other status id, 1-based rung) that start the same rung

    def level(self, status_id: str | None) -> int:
        """1-based position of ``status_id`` in the ladder; 0 when it is not a no-answer status."""
        status = str(status_id or "")
        if status in self.statuses:
            return self.statuses.index(status) + 1
        return next((rung for alias, rung in self.aliases if alias == status), 0)

    def next_move(self, status_id: str | None) -> tuple[str, timedelta] | None:
        """(target status, delay from entering ``status_id``) or None when nothing is automatic."""
        level = self.level(status_id)
        if not self.enabled or level == 0:
            return None
        if level == 1 and len(self.statuses) > 1:
            return self.statuses[1], self.advance_after
        if self.nurture_status:
            return self.nurture_status, self.nurture_after
        return None

    def snapshot(self, status_id: str | None) -> dict | None:
        """What the lead journey needs for the current status (None = not in the ladder)."""
        level = self.level(status_id)
        if not self.enabled or level == 0:
            return None
        move = self.next_move(status_id)
        return {
            "level": level,
            "status": str(status_id),
            "move_to": move[0] if move else None,
            "move_after_seconds": move[1].total_seconds() if move else None,
            "to_nurture": bool(move and move[0] == self.nurture_status),
        }


def parse_rungs(value: str | None) -> list[list[str]]:
    """``"A|A2,B,C"`` -> [["A", "A2"], ["B"], ["C"]] (comma = rung, ``|`` = alternative ids)."""
    rungs = []
    for part in str(value or "").split(","):
        ids = [item.strip() for item in part.split("|") if item.strip()]
        if ids:
            rungs.append(ids)
    return rungs


def parse_status_ids(value: str | None) -> tuple[str, ...]:
    """The id of each rung the backend moves leads to (the first of its alternatives)."""
    return tuple(rung[0] for rung in parse_rungs(value))


def rules_from(settings) -> NoAnswerRules:
    raw = getattr(settings, "crm_lead_no_answer_status_ids", "")
    return NoAnswerRules(
        statuses=parse_status_ids(raw),
        aliases=tuple((alias, index + 1) for index, rung in enumerate(parse_rungs(raw)) for alias in rung[1:]),
        nurture_status=(getattr(settings, "crm_lead_nurture_status_id", "") or "").strip() or None,
        advance_after=timedelta(hours=float(getattr(settings, "crm_no_answer_advance_hours", 24))),
        nurture_after=timedelta(days=float(getattr(settings, "crm_no_answer_nurture_days", 7))),
        enabled=bool(getattr(settings, "crm_no_answer_enabled", True)),
    )
