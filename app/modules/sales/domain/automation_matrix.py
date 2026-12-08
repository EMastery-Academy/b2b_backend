"""The Sales Academy automation matrix as data.

Source: b2b_sales_academy/automation_scripts.docx.md (v2, 2026-12-07). Two tracks:

- **Track 1, the responsive customer** (rows 1–20, keys ``r01``…``r20``): form → booking →
  reminders → attended → quote → won. Run by the lead / deal journeys.
- **Track 2, the hesitant customer** (``SEQUENCES``): four follow-up sequences, each run by one
  ``HesitantSequenceWorkflow`` and each ending in Nurturing (``SA-Nurture``):
  A ``nobooking`` (registered, never booked), B ``noshow`` (booked, did not attend),
  C ``attended_quiet`` (attended, then silence), D ``quote`` (quote sent, then silence).

Every customer message is one row: when it fires (anchor + offset), on which channel, which
message key, and which SA-* tag it applies. Step keys are stable (``r05:email``, ``nb3``…), so a
re-run never sends twice; track-1 keys are unchanged from v1 because prod's step log uses them.

Pure and deterministic: safe to import from workflow code.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum


class Anchor(StrEnum):
    ON_ENTER = "on_enter"  # the moment the stage/event happens
    BEFORE_MEETING = "before_meeting"  # meeting start minus offset
    AFTER_MEETING_END = "after_meeting_end"  # meeting end plus offset (attended)
    AFTER_NOSHOW = "after_noshow"  # max(meeting end, no-show marked) plus offset
    AFTER_NURTURE_START = "after_nurture_start"
    AFTER_STAGE_ENTRY = "after_stage_entry"  # deal stage entry plus offset
    MANUAL = "manual"  # admin-triggered campaign
    AFTER_SEQUENCE_START = "after_sequence_start"  # the sequence's own anchor plus offset


class Tag(StrEnum):
    REGISTERED = "SA-Registered"
    BOOKED = "SA-Booked"
    ATTENDED = "SA-Attended"
    NOSHOW = "SA-NoShow"
    NURTURE = "SA-Nurture"
    QUOTE = "SA-Quote"
    WON = "SA-Won"
    NO_BOOKING = "SA-NoBooking"
    ATTENDED_QUIET = "SA-Attended-Quiet"
    QUOTE_QUIET = "SA-Quote-Quiet"
    UNSUBSCRIBED = "SA-Unsubscribed"


@dataclass(frozen=True)
class MatrixRow:
    row: int
    phase: str
    anchor: Anchor
    offset: timedelta
    channel: str  # email | whatsapp | action
    message: str | None  # email key in infrastructure/emails.py / WhatsApp catalog key
    tag: Tag | None = None
    key: str | None = None  # explicit step key (track 2); track 1 derives ``r05:email``
    throttled: bool = False  # WhatsApp that counts against "one WhatsApp per customer per day"
    marketing: bool = False  # email carries the unsubscribe link + List-Unsubscribe header

    @property
    def step(self) -> str:
        """Stable step-key fragment, e.g. ``r05:email`` or ``nb3``."""
        return self.key or f"r{self.row:02d}:{self.channel}"


_d, _h, _m = (lambda n: timedelta(days=n)), (lambda n: timedelta(hours=n)), (lambda n: timedelta(minutes=n))
ZERO = timedelta(0)

MATRIX: tuple[MatrixRow, ...] = (
    # Lead: form submitted
    MatrixRow(1, "registered", Anchor.ON_ENTER, ZERO, "email", "lead_welcome", Tag.REGISTERED),
    MatrixRow(2, "registered", Anchor.ON_ENTER, ZERO, "whatsapp", "sa_welcome"),
    # Lead: meeting booked
    MatrixRow(3, "booked", Anchor.ON_ENTER, ZERO, "email", "meeting_confirmed", Tag.BOOKED),
    MatrixRow(4, "booked", Anchor.ON_ENTER, ZERO, "whatsapp", "sa_booked_card"),
    # Lead: before the meeting
    MatrixRow(5, "reminders", Anchor.BEFORE_MEETING, _h(24), "email", "meeting_reminder_24h"),
    MatrixRow(6, "reminders", Anchor.BEFORE_MEETING, _h(3), "whatsapp", "sa_reminder_3h"),
    MatrixRow(7, "reminders", Anchor.BEFORE_MEETING, _m(15), "whatsapp", "sa_reminder_15m"),
    # Lead: attended (marked by the rep) — one hour after the meeting ends
    MatrixRow(8, "attended", Anchor.AFTER_MEETING_END, _h(1), "email", "attended_thanks", Tag.ATTENDED),
    MatrixRow(9, "attended", Anchor.AFTER_MEETING_END, _h(1), "whatsapp", "sa_attended_thanks"),
    # Lead: no-show
    MatrixRow(10, "noshow", Anchor.AFTER_NOSHOW, _h(24), "email", "noshow_reschedule", Tag.NOSHOW),
    MatrixRow(11, "noshow", Anchor.AFTER_NOSHOW, _d(3), "whatsapp", "sa_noshow_rebook"),
    MatrixRow(12, "noshow", Anchor.AFTER_NOSHOW, _d(7), "action", "start_nurture", Tag.NURTURE),
    # Nurture: three weekly emails (NurtureWorkflow)
    MatrixRow(13, "nurture", Anchor.AFTER_NURTURE_START, ZERO, "email", "nurture_1"),
    MatrixRow(13, "nurture", Anchor.AFTER_NURTURE_START, _d(7), "email", "nurture_2"),
    MatrixRow(13, "nurture", Anchor.AFTER_NURTURE_START, _d(14), "email", "nurture_3"),
    # Deal: proposal sent
    MatrixRow(14, "quote", Anchor.ON_ENTER, ZERO, "email", "proposal_sent", Tag.QUOTE),
    MatrixRow(15, "quote", Anchor.AFTER_STAGE_ENTRY, _d(2), "whatsapp", "sa_quote_followup"),
    MatrixRow(16, "quote", Anchor.AFTER_STAGE_ENTRY, _d(5), "email", "proposal_followup"),
    MatrixRow(17, "quote", Anchor.AFTER_STAGE_ENTRY, _d(10), "whatsapp", "sa_quote_final"),
    # Deal: won
    MatrixRow(18, "won", Anchor.ON_ENTER, ZERO, "email", "deal_won", Tag.WON),
    MatrixRow(19, "won", Anchor.ON_ENTER, ZERO, "whatsapp", "sa_won"),
    # General: webinar invitation (admin campaign)
    MatrixRow(20, "webinar", Anchor.MANUAL, ZERO, "email", "webinar_invite"),
)


class Sequence(StrEnum):
    NO_BOOKING = "nobooking"  # A
    NOSHOW = "noshow"  # B
    ATTENDED_QUIET = "attended_quiet"  # C
    QUOTE = "quote"  # D


_S = Anchor.AFTER_SEQUENCE_START


def _wa(key: str, offset: timedelta, message: str, tag: Tag | None = None, *, throttled: bool = True) -> MatrixRow:
    return MatrixRow(0, f"seq:{key[:2]}", _S, offset, "whatsapp", message, tag, key=key, throttled=throttled)


def _mail(key: str, offset: timedelta, message: str, tag: Tag | None = None) -> MatrixRow:
    return MatrixRow(0, f"seq:{key[:2]}", _S, offset, "email", message, tag, key=key, marketing=True)


# Track 2 (automation_scripts.docx.md, "المسار الثاني" + its matrix). Offsets count from the
# sequence anchor; day offsets are calendar days delivered inside the KSA sending window.
SEQUENCES: dict[Sequence, tuple[MatrixRow, ...]] = {
    # A) registered, no booking: anchor = form submitted; the gate first checks at +4h.
    Sequence.NO_BOOKING: (
        _wa("nb1", _h(4), "sa_nobooking_4h", Tag.NO_BOOKING),
        _mail("nb2", _d(1), "nobooking_d1"),
        _wa("nb3", _d(3), "sa_nobooking_d3"),
        _mail("nb4", _d(5), "nobooking_video_d5"),
        _wa("nb5", _d(7), "sa_nobooking_d7"),
        _mail("nb6", _d(10), "nobooking_close_d10"),
    ),
    # B) no-show: anchor = max(rep marked Missed, meeting start + 30 min).
    Sequence.NOSHOW: (
        _wa("ns1", ZERO, "sa_noshow_30m", Tag.NOSHOW),
        _mail("ns2", _h(24), "noshow_reschedule"),
        _wa("ns3", _d(3), "sa_noshow_rebook"),
        _mail("ns4", _d(7), "noshow_video_w1"),
    ),
    # C) attended, then quiet (no reply, no quote yet): anchor = meeting end / deal "تم الاجتماع".
    Sequence.ATTENDED_QUIET: (
        _wa("aq1", _d(3), "sa_attended_quiet_d3", Tag.ATTENDED_QUIET),
        _mail("aq2", _d(5), "attended_quiet_question_d5"),
        _wa("aq3", _d(8), "sa_attended_quiet_d8"),
        _mail("aq4", _d(12), "attended_quiet_options_d12"),
    ),
    # D) quote sent (row 14 email is sent by the deal journey): anchor = deal entered the quote stage.
    Sequence.QUOTE: (
        _wa("qq0", _h(1), "sa_quote_1h", throttled=False),  # track 1: "بعد ساعة من إرسال العرض"
        _wa("qq1", _d(2), "sa_quote_followup", Tag.QUOTE_QUIET),
        _mail("qq2", _d(5), "proposal_followup"),
        _wa("qq3", _d(10), "sa_quote_final"),
        _mail("qq4", _d(15), "quote_quiet_close_d15"),
    ),
}

# Nurture after a sequence starts a week after its closing email (not the same day).
NURTURE_AFTER_SEQUENCE = _d(7)


def sequence_rows(name: str | Sequence) -> tuple[MatrixRow, ...]:
    return SEQUENCES[Sequence(name)]


def sequence_ref(meeting_iso: str | None) -> str:
    """Workflow-id-safe reference of a meeting time (``20261210T0800Z``); ``none`` without one."""
    if not meeting_iso:
        return "none"
    return datetime.fromisoformat(meeting_iso).astimezone(timezone.utc).strftime("%Y%m%dT%H%MZ")


def ref_to_datetime(ref: str) -> datetime:
    return datetime.strptime(ref, "%Y%m%dT%H%MZ").replace(tzinfo=timezone.utc)


def phase(name: str) -> tuple[MatrixRow, ...]:
    return tuple(row for row in MATRIX if row.phase == name)


def scaled(delay: timedelta, scale: float) -> timedelta:
    """Delays shrink by ``scale`` outside production (demo / live testing)."""
    return delay if scale <= 1 else delay / scale


ALL_ROWS: tuple[MatrixRow, ...] = MATRIX + tuple(row for rows in SEQUENCES.values() for row in rows)

# Message keys the journeys send in matrix mode (used by tests and the admin readiness view).
MATRIX_EMAILS = tuple(dict.fromkeys(r.message for r in ALL_ROWS if r.channel == "email" and r.message))
MATRIX_WHATSAPP = tuple(dict.fromkeys(r.message for r in ALL_ROWS if r.channel == "whatsapp" and r.message))
# Emails that get the unsubscribe link (nurture, webinar and every track-2 email).
MARKETING_EMAIL_KEYS = frozenset(
    {r.message for r in ALL_ROWS if r.channel == "email" and r.message and (r.marketing or r.phase in ("nurture", "webinar"))}
)
