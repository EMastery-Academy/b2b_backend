"""Durable journey of one B2B Sales Academy lead, from form submission to conversion.

v2 (patch ``crm-sequences-v2``, automation_scripts.docx.md): journeys started after the v2 deploy
hand the hesitant-customer follow-ups to ``HesitantSequenceWorkflow``:

    form            -> also starts sequence A (no booking): WA +4h … email d10 -> nurture
    Meeting Missed  -> starts sequence B (no-show) instead of rows 10–12 below
    attended thanks -> also starts sequence C (attended, then quiet)
    attendance task -> at the meeting end (v1: one hour later)

Journeys started before v2 replay the v1 behaviour below unchanged.

Editable journeys (``journey_flows`` in ``crm_load_lead``, 2026-12): the messages below are drawn as
graphs staff edit (domain/journey_flows.py). This workflow still decides *when* something happened
(registered, meeting set, missed, attended, no answer) and starts that moment's graph as its own
``JourneyFlowWorkflow``; rep tasks and escalations stay here. A journey loaded before the flag existed
keeps sending its messages itself.

Matrix mode (``CRM_MATRIX_ONLY``, default) — rows 1–12 of b2b_sales_academy/automations.txt:

    form            -> tag SA-Registered, welcome email (1) + WhatsApp (2)
    meeting booked  -> tag SA-Booked, confirmation email (3) + WhatsApp card (4); a moved
                       meeting re-confirms and re-arms the reminders
    before meeting  -> email -24h (5), WhatsApp -3h (6), WhatsApp -15m (7)
    meeting end +1h -> attended (rep marked "Meeting Done" / converted): tag SA-Attended,
                       thanks email (8) + WhatsApp (9); not marked yet: rep task to mark it
    no-show         -> (rep marked "Meeting Missed"), from max(meeting end, marked):
                       +24h tag SA-NoShow + email (10), +3d WhatsApp (11),
                       +7d tag SA-Nurture + NurtureWorkflow (12 -> 13); a new meeting cancels it
    Retarget / Not a Lead -> tag SA-Nurture + NurtureWorkflow; converted -> deal journey

Internal steps stay in both modes: duplicate check, rep alert, first-contact task, rep
reminder (+1 business day) and manager escalation (+4).

Legacy mode (``CRM_MATRIX_ONLY=false``) keeps the earlier journey: customer follow-up at +2
business days, "we tried to call" on Call attempts, warm-up 48h, reminders 24h/1h, immediate
reschedule message on Postponed/Missed, Retarget -> SendPulse newsletter.

No-answer ladder (patch ``crm-no-answer-v1``, domain/no_answer.py; any journey, the first time it
sees a No Answer status): every No Answer status sends the «حاولنا نتواصل معك» WhatsApp and tags
SA-NoAnswer; No Answer 1 untouched for 24 h -> the journey moves it to No Answer 2; No Answer 2/3
untouched for 7 days -> the nurture status («متردد / Nurturing») -> SA-Nurture + nurture emails.

``bitrix_changed`` (outbound webhook / reconciler) wakes any wait; the workflow re-reads the
lead from Bitrix and decides. ``customer_replied`` (WhatsApp reply poller) stops chasers.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from app.modules.sales.domain.automation_matrix import Sequence, Tag, phase, scaled, sequence_ref
    from app.modules.sales.domain.models import LEAD_TERMINAL, LeadStage
    from app.modules.sales.domain.policies import (
        FIRST_CONTACT_SLA_HOURS,
        LEAD_FOLLOWUPS,
        LEAD_MAX_IDLE,
        MEETING_REMINDERS,
        MEETING_WARMUP_BEFORE,
        BusinessCalendar,
        iso,
    )
    from app.modules.sales.workflows.activities import (
        crm_finish_execution,
        crm_lead_converted,
        crm_load_lead,
        crm_mark_execution,
        crm_start_nurture,
        crm_step,
        crm_sync_lead,
    )
    from app.modules.sales.workflows.nurture_workflow import (
        NurtureWorkflow,
        nurture_workflow_id,
    )

STATE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,  # Bitrix outages: keep trying, the journey just waits
    non_retryable_error_types=["CrmLeadNotFound", "CrmNotConfigured"],
)
STEP_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=10),
    maximum_attempts=6,
    non_retryable_error_types=[
        "CrmNotConfigured",
        "CrmUnknownAction",
        "NotificationConfigError",
        "NotificationRecipientMissing",
    ],
)
# Internal (rep/manager) steps that also run in matrix mode.
MATRIX_INTERNAL_FOLLOWUPS = frozenset({"rep_reminder", "manager_escalation"})
ATTENDED_STAGES = frozenset({LeadStage.ATTENDED, LeadStage.CONVERTED})


@workflow.defn
class LeadJourneyWorkflow:
    def __init__(self) -> None:
        self._version = 0
        self._seen = 0  # last signal version the workflow has acted on
        self._cancelled = False
        self._stage: str | None = None
        self._step = "starting"
        self._lead: dict = {}
        self._meeting_at: str | None = None
        self._missed = False
        self._confirmed_meeting: str | None = None
        self._meeting_known_since: dict[str, str] = {}  # meeting time -> when the workflow first saw it
        self._done: list[str] = []
        self._entered_stage: str | None = None  # last stage whose entry messages were handled
        self._entries: dict[str, int] = {}
        self._replied = False  # the customer answered on WhatsApp: no more automated chasers
        # matrix mode
        self._matrix = False
        self._scale = 1.0
        self._meeting_minutes = 30
        self._dead_meetings: list[str] = []  # meetings marked missed/postponed: no reminders
        self._noshow: dict | None = None  # {"meeting": iso|None, "anchor": iso}
        self._attended_meeting: str | None = None  # meeting whose thanks went out
        self._last_meeting: str | None = None  # last booked meeting (kept after the field changes)
        self._prev_stage: str | None = None
        self._prev_missed = False
        self._v2 = False  # hesitant-customer sequences (patch crm-sequences-v2)
        self._flows = False  # messages run as editable journeys (recorded in crm_load_lead)
        self._meeting_run: str | None = None  # workflow id of the current meeting's journey
        self._meeting_runs = 0
        # no-answer ladder (patch crm-no-answer-v1, decided the first time a No Answer status is seen)
        self._na: bool | None = None
        self._status_id: str | None = None
        self._status_since: str | None = None  # when the workflow first saw the current status
        self._ladder: dict | None = None  # crm_sync_lead["no_answer"] for the current status
        self._na_entries: list[str] = []  # "status@since" whose WhatsApp was handled

    @workflow.signal
    async def bitrix_changed(self) -> None:
        self._version += 1

    @workflow.signal
    async def customer_replied(self) -> None:
        self._replied = True

    @workflow.signal
    async def cancel(self) -> None:
        self._cancelled = True

    @workflow.query
    def state(self) -> dict:
        return {
            "stage": self._stage,
            "step": self._step,
            "meeting_at": self._meeting_at,
            "matrix": self._matrix,
            "noshow": self._noshow,
            "attended_meeting": self._attended_meeting,
            "done": list(self._done),
            "cancelled": self._cancelled,
            "replied": self._replied,
            "v2": self._v2,
            "flows": self._flows,
            "status_id": self._status_id,
            "no_answer": self._ladder if self._na else None,
        }

    # ------------------------------------------------------------------ run

    @workflow.run
    async def run(self, lead_id: str) -> str:
        self._v2 = workflow.patched("crm-sequences-v2")
        self._lead = await workflow.execute_activity(
            crm_load_lead, lead_id, start_to_close_timeout=timedelta(minutes=2), retry_policy=STATE_RETRY
        )
        self._matrix = bool(self._lead.get("matrix_only"))
        self._flows = self._v2 and self._matrix and bool(self._lead.get("journey_flows"))
        self._scale = float(self._lead.get("time_scale") or 1.0)
        self._meeting_minutes = int(self._lead.get("meeting_minutes") or 30)
        self._stage = self._lead["stage"]
        self._entered_stage = self._stage
        started = workflow.now()
        calendar = BusinessCalendar()

        if not self._terminal():
            await self._onboard(lead_id, calendar)
            await self._refresh(lead_id)

        idle_until = started + LEAD_MAX_IDLE
        while not self._terminal() and not self._cancelled:
            if self._matrix:
                self._observe()
            if self._stage != self._entered_stage:
                await self._on_enter(lead_id, self._stage)
            if self._na:
                await self._on_no_answer(lead_id)
            if self._meeting_live():
                # The appointment field is the truth: portal robots may move the lead between
                # "Meeting Scheduling" / "Scheduled" statuses on their own.
                await self._confirm_meeting_if_changed(lead_id)
            timers = [t for t in self._timers(started, calendar) if t[1] not in self._done]
            due, key, payload = min(timers, key=lambda t: t[0]) if timers else (idle_until, "idle", None)
            await self._mark("waiting", f"wait:{key}", due)
            before = self._fingerprint()
            woke = await self._wait(due)
            # Always re-read before acting: a lost webhook must not trigger a stale step.
            await self._refresh(lead_id)
            if woke or self._cancelled or self._fingerprint() != before:
                continue
            if key == "idle":
                break
            self._step = key
            await self._run_timer(lead_id, key, payload, calendar)
            self._done.append(key)
            if self._matrix:
                # Matrix steps hinge on what the rep did meanwhile (attendance, rebooking):
                # re-read now instead of waiting for the next webhook.
                await self._refresh(lead_id)

        return await self._finish(lead_id)

    # ------------------------------------------------------------------ phases

    async def _onboard(self, lead_id: str, calendar: BusinessCalendar) -> None:
        self._step = "onboarding"
        now = workflow.now()
        await self._do(lead_id, "duplicate_check", "duplicate_check")
        if self._flows:
            await self._start_journey(lead_id, "registered", now)
        elif self._matrix:
            await self._do(lead_id, "r01:tag", "tag", {"tag": Tag.REGISTERED.value, "row": 1})
            await self._do(lead_id, "welcome_email", "email", {"template": "lead_welcome"})
            await self._do(lead_id, "welcome_whatsapp", "whatsapp", {"template": "sa_welcome"})
            if self._v2:
                # Sequence A: it waits 4 hours itself and stops as soon as a meeting is booked.
                await self._start_sequence(lead_id, Sequence.NO_BOOKING, now)
        else:
            await self._do(lead_id, "welcome_email", "email", {"template": "lead_welcome"})
            await self._do(lead_id, "welcome_whatsapp", "whatsapp", {"template": "lead_welcome"})
        await self._do(lead_id, "rep_alert_email", "internal_email", {"template": "internal_new_lead"})
        # Segment timing (domain/segmentation.py): S01 1h, S02 2h, warm 2 days, exploring 3 days.
        sla = float(self._lead.get("first_contact_hours") or FIRST_CONTACT_SLA_HOURS)
        hot = self._lead.get("heat") == "hot"
        await self._do(
            lead_id,
            "first_contact_task",
            "task",
            {
                "title": ("🔥 عميل ساخن، اتصل الآن: {company}" if hot else "تواصل مع العميل المحتمل: {company}"),
                "description": "عميل جديد من أكاديمية المبيعات. اتصل به واتفق على موعد الجلسة التعريفية."
                + (" يريد البدء خلال شهر." if hot else ""),
                "deadline": iso(self._business_hours(calendar, now, sla)),
            },
        )
        # The lead stays in "New Lead": the rep moves it to "Call attempts" after a real call.

    async def _followup_action(self, lead_id: str, rule_key: str, action: str, calendar: BusinessCalendar) -> None:
        now = workflow.now()
        if action == "rep_reminder":
            await self._do(
                lead_id,
                f"{rule_key}:task",
                "task",
                {
                    "title": "تذكير: لم يتم التواصل بعد مع {company}",
                    "description": "مرّ يوم عمل على العميل المحتمل دون تغيير حالته. حدّث الحالة بعد التواصل.",
                    "deadline": iso(self._business_hours(calendar, now, 2)),
                },
            )
        elif action == "escalate":
            await self._do(
                lead_id,
                f"{rule_key}:task",
                "task",
                {
                    "to": "manager",
                    "title": "تصعيد: عميل محتمل بلا تواصل منذ 4 أيام عمل — {company}",
                    "description": "راجع الإسناد أو تابع مع مسؤول المبيعات.",
                    "deadline": iso(self._business_hours(calendar, now, 4)),
                },
            )
            await self._do(
                lead_id, f"{rule_key}:email", "internal_email", {"template": "internal_escalation", "to": "manager"}
            )
        else:
            kind, _, template = action.partition(":")
            if self._replied and kind in ("email", "whatsapp"):
                return  # the customer already answered; the rep follows up personally
            await self._do(lead_id, f"{rule_key}:{kind}", kind, {"template": template})

    async def _finish(self, lead_id: str) -> str:
        outcome = "cancelled" if self._cancelled else (self._stage or "stale")
        if self._stage == LeadStage.CONVERTED:
            self._step = "converted"
            try:
                await workflow.execute_activity(
                    crm_lead_converted, lead_id, start_to_close_timeout=timedelta(minutes=2), retry_policy=STEP_RETRY
                )
            except ActivityError:
                # The deal webhook / reconciler starts the deal journey anyway.
                workflow.logger.exception("crm lead conversion hand-off failed")
            if self._matrix and not self._cancelled:
                await self._attended_after_conversion(lead_id)
        elif self._stage == LeadStage.NURTURE:
            self._step = "nurture"
            if self._matrix:
                await self._start_nurture(lead_id, "retarget")
            else:
                # Long nurture (monthly newsletter) runs in SendPulse.
                await self._do(lead_id, "nurture_subscribe", "nurture", {"template": "nurture"})
                await self._do(
                    lead_id,
                    "nurture_comment",
                    "comment",
                    {"text": "أُضيف العميل إلى قائمة النشرة الشهرية (نيرتشر طويل) وتوقفت متابعات المبيعات الآلية."},
                )
        elif not self._terminal():
            outcome = "stale"
        await workflow.execute_activity(
            crm_finish_execution,
            args=[workflow.info().workflow_id, "lead", "completed", outcome],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=STATE_RETRY,
        )
        return outcome

    # ------------------------------------------------------------------ matrix: meeting outcome

    def _observe(self) -> None:
        """Fold the latest Bitrix read into the meeting / no-show state (matrix mode).

        Entering "Meeting Postponed / Missed" retires the current meeting (no more reminders);
        a different date set afterwards is a new booking, even if the status is not changed back.
        Entering "Meeting Missed" starts the no-show steps; a new booking or leaving the status stops them.
        """
        meeting = self._meeting_at
        if meeting:
            self._last_meeting = meeting
        entered_reschedule = self._stage == LeadStage.MEETING_RESCHEDULE and self._prev_stage != LeadStage.MEETING_RESCHEDULE
        entered_missed = self._missed and not self._prev_missed
        if (entered_reschedule or entered_missed) and meeting and meeting not in self._dead_meetings:
            self._dead_meetings.append(meeting)
        thanked = self._attended_meeting == meeting
        if thanked and self._flows and meeting and workflow.now() < self._meeting_end(meeting) + self._d(timedelta(hours=1)):
            thanked = False  # corrected before the thank-you went out: its journey stops, the no-show one starts
        if entered_missed and (meeting is None or not thanked):
            anchor = workflow.now()
            if meeting:
                if self._v2:  # sequence B: WhatsApp 30 minutes after the meeting time, at the earliest
                    anchor = max(anchor, datetime.fromisoformat(meeting) + self._d(timedelta(minutes=30)))
                else:
                    anchor = max(anchor, self._meeting_end(meeting))
            self._noshow = {"meeting": meeting, "anchor": anchor.isoformat()}
        elif self._noshow is not None:
            rebooked = bool(meeting) and meeting != self._noshow["meeting"] and meeting not in self._dead_meetings
            if rebooked or not self._missed:
                self._noshow = None
        self._prev_stage, self._prev_missed = self._stage, self._missed

    def _meeting_end(self, meeting: str) -> datetime:
        return datetime.fromisoformat(meeting) + self._d(timedelta(minutes=self._meeting_minutes))

    def _attended_due(self) -> datetime | None:
        meeting = self._last_meeting
        if not meeting or self._attended_meeting == meeting or meeting in self._dead_meetings:
            return None
        if self._flows:
            return workflow.now()  # the journey itself waits for its moment after the meeting
        return max(workflow.now(), self._meeting_end(meeting) + self._d(timedelta(hours=1)))

    async def _send_attended(self, lead_id: str, meeting: str) -> None:
        self._attended_meeting = meeting
        if self._flows:
            await self._start_journey(
                lead_id, "attended", self._meeting_end(meeting) if meeting else workflow.now(),
                ref=sequence_ref(meeting or None), meeting_at=meeting or None)
            return
        guard = await self._do(lead_id, f"r08:tag:{meeting}", "tag", {"tag": Tag.ATTENDED.value, "row": 8})
        if guard.get("detail") == "already_tagged":
            return  # the deal journey already thanked the customer (deal moved to "تم الاجتماع")
        for row in phase("attended"):
            await self._do(lead_id, f"{row.step}:{meeting}", row.channel, {"template": row.message, "meeting_at": meeting})
        if self._v2:
            # Sequence C counts from the meeting end (attended, then no reply and no quote).
            end = self._meeting_end(meeting) if meeting else workflow.now()
            await self._start_sequence(lead_id, Sequence.ATTENDED_QUIET, end, key=f"seq:attended_quiet:{meeting}")

    async def _start_sequence(self, lead_id: str, sequence: Sequence, anchor: datetime, *, key: str | None = None,
                              ref: str | None = None) -> None:
        params = {"sequence": sequence.value, "anchor": iso(anchor)}
        if ref:
            params["ref"] = ref
        await self._do(lead_id, key or f"seq:{sequence.value}", "start_sequence", params)

    async def _start_journey(self, lead_id: str, journey: str, anchor: datetime, *, ref: str | None = None, **extra) -> str | None:
        """Start an editable journey once per ``ref``; returns its workflow id (None = switched off)."""
        params = {"journey": journey, "anchor": iso(anchor), **{k: v for k, v in extra.items() if v is not None}}
        if ref:
            params["ref"] = ref
        result = await self._do(lead_id, f"journey:{journey}" + (f":{ref}" if ref else ""), "start_journey", params)
        return result.get("ref")

    async def _attended_after_conversion(self, lead_id: str) -> None:
        """Converted = attended: thanks one hour after the meeting ends (rows 8–9)."""
        due = self._attended_due()
        if due is None:
            return
        self._step = "attended_wait"
        remaining = due - workflow.now()
        if remaining > timedelta(0):
            await workflow.sleep(remaining)
        await self._send_attended(lead_id, self._last_meeting or "")

    async def _start_nurture(self, lead_id: str, reason: str) -> None:
        await self._do(lead_id, f"nurture_tag:{reason}", "tag", {"tag": Tag.NURTURE.value, "row": 12})
        try:
            await workflow.execute_activity(
                crm_start_nurture,
                args=[lead_id, self._lead["bitrix_lead_id"], self._scale],
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=STEP_RETRY,
            )
        except ActivityError:
            workflow.logger.exception("crm nurture start failed")
        await self._do(
            lead_id,
            f"nurture_comment:{reason}",
            "comment",
            {"text": "أُضيف العميل إلى قائمة Nurturing (SA-Nurture): ٣ رسائل توعوية أسبوعية."},
        )

    # ------------------------------------------------------------------ helpers

    def _d(self, delay: timedelta) -> timedelta:
        return scaled(delay, self._scale)

    def _business_days(self, calendar: BusinessCalendar, start: datetime, days: int) -> datetime:
        if self._scale > 1:
            return start + self._d(timedelta(days=days))
        return calendar.add_business_days(start, days)

    def _business_hours(self, calendar: BusinessCalendar, start: datetime, hours: float) -> datetime:
        if self._scale > 1:
            return start + self._d(timedelta(hours=hours))
        return calendar.add_business_hours(start, hours)

    def _fingerprint(self) -> tuple:
        if self._na:  # No Answer 1 -> 2 is a status change inside one stage
            return (self._stage, self._meeting_at, self._missed, self._status_id)
        return (self._stage, self._meeting_at, self._missed)

    def _terminal(self) -> bool:
        return self._stage in LEAD_TERMINAL

    def _timers(self, started: datetime, calendar: BusinessCalendar) -> list[tuple[datetime, str, object]]:
        timers: list[tuple[datetime, str, object]] = []
        for rule in LEAD_FOLLOWUPS:
            if self._matrix and rule.key not in MATRIX_INTERNAL_FOLLOWUPS:
                continue  # customer follow-up is not in the matrix
            timers.append((self._business_days(calendar, started, rule.business_days), rule.key, rule))
        escalate_after = self._lead.get("hot_escalation_hours")
        if escalate_after:
            # A02 step 2: a hot lead nobody touched within 4 business hours goes to the manager.
            due = self._business_hours(calendar, started, float(escalate_after))
            timers.append((due, "hot_escalation", ("hot_escalation", None)))
        timers.extend(self._no_answer_timers())
        if self._matrix:
            return timers + self._matrix_timers()
        if self._meeting_live():
            meeting = datetime.fromisoformat(self._meeting_at)
            known = datetime.fromisoformat(self._meeting_known_since.get(self._meeting_at, self._meeting_at))
            for key, before in (("meeting_warmup", MEETING_WARMUP_BEFORE), *MEETING_REMINDERS):
                due = meeting - before
                # Only messages still ahead when the meeting was booked (or moved).
                if due > known:
                    timers.append((due, f"{key}:{self._meeting_at}", key))
        return timers

    def _matrix_timers(self) -> list[tuple[datetime, str, object]]:
        timers: list[tuple[datetime, str, object]] = []
        meeting = self._meeting_at
        if self._meeting_live() and meeting:
            start = datetime.fromisoformat(meeting)
            known = datetime.fromisoformat(self._meeting_known_since.get(meeting, meeting))
            for row in () if self._flows else phase("reminders"):
                due = start - self._d(row.offset)
                if due > known:  # only reminders still ahead when the meeting was booked
                    timers.append((due, f"{row.step}:{meeting}", ("reminder", row)))
            if self._stage not in ATTENDED_STAGES and not self._missed:
                # Nobody marked the meeting: ask the rep (once) — v2 at the meeting end, v1 an hour later.
                check = self._meeting_end(meeting) + (timedelta(0) if self._v2 else self._d(timedelta(hours=1)))
                timers.append((check, f"attendance_check:{meeting}", ("attendance_check", None)))
        if self._stage == LeadStage.ATTENDED:
            due = self._attended_due()
            if due is not None:
                timers.append((due, f"attended:{self._last_meeting}", ("attended", None)))
        if self._noshow is not None and self._v2:
            ref = sequence_ref(self._noshow["meeting"])
            timers.append((workflow.now(), f"seq:noshow:{ref}", ("noshow_sequence", ref)))
        elif self._noshow is not None:
            anchor = datetime.fromisoformat(self._noshow["anchor"])
            ref = self._noshow["meeting"] or "none"
            for row in phase("noshow"):
                timers.append((anchor + self._d(row.offset), f"{row.step}:{ref}", ("noshow", row)))
        return timers

    async def _run_timer(self, lead_id: str, key: str, payload: object, calendar: BusinessCalendar) -> None:
        if isinstance(payload, tuple):  # matrix timer
            kind, row = payload
            await self._run_matrix_timer(lead_id, key, kind, row, calendar)
            return
        if payload == "meeting_warmup":
            params = {"template": "meeting_warmup", "meeting_at": self._meeting_at}
            await self._do(lead_id, f"{key}:email", "email", params)
            await self._do(lead_id, f"{key}:whatsapp", "whatsapp", params)
            return
        if isinstance(payload, str):  # meeting reminder
            when = {"meeting_reminder_24h": "غدًا", "meeting_reminder_1h": "بعد ساعة"}.get(payload, "قريبًا")
            params = {"template": "meeting_reminder", "meeting_at": self._meeting_at, "when": when}
            await self._do(lead_id, f"{key}:email", "email", params)
            await self._do(lead_id, f"{key}:whatsapp", "whatsapp", params)
            return
        rule = payload
        # A booked meeting counts as contact: no chasers, whatever the status says.
        if self._stage in rule.while_stages and not self._meeting_at:
            for action in rule.actions:
                await self._followup_action(lead_id, rule.key, action, calendar)

    async def _run_matrix_timer(self, lead_id: str, key: str, kind: str, row, calendar: BusinessCalendar) -> None:
        meeting = self._meeting_at
        if kind == "no_answer_move":
            await self._move_no_answer(lead_id, key, row)
            return
        if kind == "hot_escalation":
            if self._stage == LeadStage.NEW and not meeting:
                await self._do(
                    lead_id,
                    "hot_escalation:task",
                    "task",
                    {
                        "to": "manager",
                        "title": "تصعيد عميل ساخن: لم يُتواصل معه خلال 4 ساعات عمل — {company}",
                        "description": "عميل يريد البدء خلال شهر وما زال في «عميل جديد». تابع مع المستشار أو أعد الإسناد.",
                        "deadline": iso(self._business_hours(calendar, workflow.now(), 1)),
                    },
                )
            return
        if kind == "reminder":  # rows 5–7
            await self._do(lead_id, key, row.channel, {"template": row.message, "meeting_at": meeting})
        elif kind == "attendance_check":
            await self._do(
                lead_id,
                key,
                "task",
                {
                    "title": "سجّل حضور جلسة {company}",
                    "description": (
                        "انتهى موعد الجلسة التعريفية. حدّث حالة العميل: Meeting Done (حضر) أو Good Lead، "
                        "أو Meeting Missed (لم يحضر). رسائل الشكر أو إعادة الجدولة تُرسل بعد التحديث."
                    ),
                    "deadline": iso(self._business_hours(calendar, workflow.now(), 2)),
                },
            )
        elif kind == "attended":  # rows 8–9
            await self._send_attended(lead_id, self._last_meeting or "")
        elif kind == "noshow_sequence":  # v2: sequence B owns the no-show follow-ups
            anchor = datetime.fromisoformat(self._noshow["anchor"]) if self._noshow else workflow.now()
            if self._flows:
                await self._start_journey(lead_id, "noshow", anchor, ref=str(row))
                return
            await self._start_sequence(lead_id, Sequence.NOSHOW, anchor, key=key, ref=str(row))
        elif kind == "noshow":  # rows 10–12
            if row.tag is not None and row.channel != "action":
                await self._do(lead_id, f"{key}:tag", "tag", {"tag": row.tag.value, "row": row.row})
            if row.channel == "action":
                await self._start_nurture(lead_id, "noshow")
            elif not self._replied:
                await self._do(lead_id, key, row.channel, {"template": row.message})

    async def _on_enter(self, lead_id: str, stage: str | None) -> None:
        """Messages that belong to entering a status (the rep or a robot moved the lead)."""
        self._entered_stage = stage
        if stage is None:
            return
        count = self._entries.get(stage, 0) + 1
        self._entries[stage] = count
        if self._matrix:
            return  # matrix messages hang off the meeting / attendance, not status entry
        tag = f"enter:{stage}#{count}"
        if stage == LeadStage.CONTACT_ATTEMPT:
            # "Call attempts": we tried to reach you, send us a time.
            await self._do(lead_id, f"{tag}:email", "email", {"template": "lead_call_attempt"})
            await self._do(lead_id, f"{tag}:whatsapp", "whatsapp", {"template": "lead_call_attempt"})
        elif stage == LeadStage.MEETING_RESCHEDULE:
            # "Meeting Postponed / Missed": ask for another time; reminders already stopped.
            await self._do(lead_id, f"{tag}:email", "email", {"template": "meeting_reschedule"})
            await self._do(lead_id, f"{tag}:whatsapp", "whatsapp", {"template": "meeting_reschedule"})

    # ------------------------------------------------------------------ no-answer ladder

    def _no_answer_key(self) -> str:
        return f"{self._status_id}@{self._status_since}"

    async def _on_no_answer(self, lead_id: str) -> None:
        """Entering a No Answer status: the «حاولنا نتواصل معك» WhatsApp, once per entry."""
        ladder = self._ladder
        if not ladder or self._no_answer_key() in self._na_entries:
            return
        self._na_entries.append(self._no_answer_key())
        self._step = f"no_answer_{ladder['level']}"
        if self._flows:
            await self._start_journey(
                lead_id, "no_answer", workflow.now(), ref=f"{ladder['level']}-{sequence_ref(self._status_since)}",
                level=int(ladder["level"]), status=ladder["status"])
            return
        await self._do(lead_id, "no_answer:tag", "tag", {"tag": Tag.NO_ANSWER.value})
        await self._do(lead_id, f"no_answer:{self._no_answer_key()}", "whatsapp", {"template": "sa_no_answer"})

    def _no_answer_timers(self) -> list[tuple[datetime, str, object]]:
        ladder = self._ladder
        if self._flows or not self._na or not ladder or not ladder.get("move_to") or not self._status_since:
            return []
        due = datetime.fromisoformat(self._status_since) + self._d(timedelta(seconds=float(ladder["move_after_seconds"])))
        return [(due, f"no_answer_move:{self._no_answer_key()}", ("no_answer_move", dict(ladder)))]

    async def _move_no_answer(self, lead_id: str, key: str, ladder: dict) -> None:
        """Still unanswered: No Answer 1 -> No Answer 2, or No Answer 2/3 -> nurture («متردد»)."""
        if self._replied:
            return  # the customer answered on WhatsApp: the rep takes it from here
        if ladder.get("to_nurture"):
            note = ("📵 لم يرد العميل منذ أسبوع بعد آخر محاولة اتصال: نُقل تلقائيًا إلى «متردد / Nurturing» "
                    "(رسائل النيرتشر البريدية + جمهور إعادة الاستهداف SA-Nurture).")
        else:
            note = ("📵 لم يرد العميل خلال 24 ساعة من «No Answer 1»: نُقل تلقائيًا إلى «No Answer 2» "
                    "وأُرسلت له رسالة واتساب.")
        await self._do(lead_id, key, "move_lead_status", {"to": ladder["move_to"], "expect": ladder["status"], "note": note})
        await self._refresh(lead_id)

    def _meeting_live(self) -> bool:
        """A booked appointment that is still on (not marked Meeting Postponed / Missed)."""
        if not self._meeting_at:
            return False
        if self._matrix:
            return self._meeting_at not in self._dead_meetings and self._attended_meeting != self._meeting_at
        return self._stage != LeadStage.MEETING_RESCHEDULE

    async def _confirm_meeting_if_changed(self, lead_id: str) -> None:
        meeting = self._meeting_at
        if not meeting or meeting == self._confirmed_meeting:
            return
        self._meeting_known_since.setdefault(meeting, workflow.now().isoformat())
        if datetime.fromisoformat(meeting) > workflow.now():
            self._step = "meeting_confirmed"
            moved = bool(self._confirmed_meeting)
            params = {"template": "meeting_confirmed", "meeting_at": meeting}
            if workflow.patched("crm-google-meet-v1"):
                # A date typed in the CRM gets its calendar event and Meet link before we confirm it.
                await self._do(lead_id, f"meeting_event:{meeting}", "ensure_meeting", {"meeting_at": meeting})
            if self._flows:
                self._meeting_runs += 1
                self._meeting_run = await self._start_journey(
                    lead_id, "meeting", workflow.now(), ref=f"{sequence_ref(meeting)}-{self._meeting_runs}",
                    meeting_at=meeting, moved=moved, status=self._status_id, replaces=self._meeting_run)
                self._confirmed_meeting = meeting
                return
            if self._matrix:
                await self._do(lead_id, f"r03:tag:{meeting}", "tag", {"tag": Tag.BOOKED.value, "row": 3})
                await self._do(lead_id, f"meeting_confirmed:{meeting}", "email", params)
                # Row 4: the "confirmed" card; a changed time uses the "appointment moved" template.
                wa = {"template": "meeting_confirmed", "moved": True} if moved else {"template": "sa_booked_card"}
                await self._do(lead_id, f"meeting_confirmed_wa:{meeting}", "whatsapp", {**wa, "meeting_at": meeting})
                note = "تذكير قبلها بـ 24 ساعة (بريد) و3 ساعات و15 دقيقة (واتساب)"
            else:
                await self._do(lead_id, f"meeting_confirmed:{meeting}", "email", params)
                await self._do(lead_id, f"meeting_confirmed_wa:{meeting}", "whatsapp", {**params, "moved": moved})
                note = "التذكير قبلها بـ 24 ساعة وساعة"
            await self._do(
                lead_id,
                f"meeting_comment:{meeting}",
                "comment",
                {"text": f"تم تأكيد موعد الجلسة مع العميل وجدولة {note}. ({meeting})"},
            )
        self._confirmed_meeting = meeting

    async def _wait(self, due: datetime) -> bool:
        """True when a Bitrix change (or cancel) arrived before ``due`` — including one
        that came in while an earlier step was running."""
        if self._version == self._seen and not self._cancelled:
            remaining = due - workflow.now()
            if remaining <= timedelta(0):
                return False
            try:
                await workflow.wait_condition(lambda: self._version != self._seen or self._cancelled, timeout=remaining)
            except TimeoutError:
                return False
        self._seen = self._version
        return True

    async def _refresh(self, lead_id: str) -> None:
        snapshot = await workflow.execute_activity(
            crm_sync_lead, lead_id, start_to_close_timeout=timedelta(minutes=1), retry_policy=STATE_RETRY
        )
        self._stage = snapshot["stage"]
        self._meeting_at = snapshot.get("meeting_at")
        self._missed = bool(snapshot.get("missed"))
        status_id = snapshot.get("status_id")
        if status_id != self._status_id:
            self._status_id = status_id
            self._status_since = workflow.now().isoformat()
        self._ladder = snapshot.get("no_answer")
        if self._ladder and self._na is None:
            # First No Answer status this journey sees: journeys already running get the ladder
            # too, and their earlier history replays unchanged.
            self._na = workflow.patched("crm-no-answer-v1")

    async def _do(self, lead_id: str, step_key: str, action: str, params: dict | None = None) -> dict:
        """A failed side effect is logged and recorded, never blocks the journey."""
        try:
            return await workflow.execute_activity(
                crm_step,
                {
                    "workflow_id": workflow.info().workflow_id,
                    "step_key": step_key,
                    "action": action,
                    "entity": "lead",
                    "bitrix_id": self._lead["bitrix_lead_id"],
                    "lead_id": lead_id,
                    "params": params or {},
                },
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=STEP_RETRY,
            )
        except ActivityError:
            workflow.logger.exception("crm lead step failed", extra={"step": step_key})
            return {"status": "failed"}

    async def _mark(self, status: str, step: str, next_run_at) -> None:
        self._step = step
        try:
            await workflow.execute_activity(
                crm_mark_execution,
                args=[
                    workflow.info().workflow_id,
                    "lead",
                    {"status": status, "current_step": step, "stage": self._stage, "next_run_at": iso(next_run_at)},
                ],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=STEP_RETRY,
            )
        except ActivityError:
            workflow.logger.warning("crm projection update failed")
