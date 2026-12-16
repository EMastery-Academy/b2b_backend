"""Durable journey of one B2B deal: reacts to stage transitions until won or lost.

    NEW          -> task: schedule the discovery meeting
    MEETING      -> confirmation email + WhatsApp; reminders 24h and 1h before the meeting
                    (a changed meeting time re-confirms and re-arms the reminders)
    MEETING_HELD -> summary + thank-you; objection-handling content after 2 business days
    PROPOSAL     -> proposal series: day 1 (entry), day 3, day 5
    HESITANT     -> funnel: articles, free product (+2), case study (+4), limited offer (+6)
    NEGOTIATION  -> rep follow-up task every 3 business days (max 5)
    WON          -> onboarding welcome + getting started; review/referral request after
                    21 days (also after the deal moves to the Customer Success pipeline)
    LOST         -> loss-reason task, SendPulse newsletter list; re-contact after 90 days
                    if the deal is still lost

v2 (patch ``crm-sequences-v2``): deals first seen after the v2 deploy hand the quote follow-ups
(old rows 15–17) to sequence D and start sequence C on "تم الاجتماع" (HesitantSequenceWorkflow).

Editable journeys (``journey_flows`` in the first ``crm_sync_deal``, 2026-12): the customer messages of
the meeting, meeting-held, proposal and won stages are graphs staff edit (domain/journey_flows.py),
each run by its own ``JourneyFlowWorkflow``; rep tasks stay here. A deal first read before the flag
existed keeps sending them itself.

``customer_replied`` (WhatsApp reply poller) stops the automated customer chasers of the
stage the deal is in when the customer answers (meeting held, proposal, hesitant, lost);
stage-entry messages, rep tasks and meeting reminders still go out. A later stage starts
its chasers again.

Actions fire on *entering* a stage, so unrelated deal edits do nothing. Every step
key is stable, so a replay or a new run never repeats a message.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from app.modules.sales.domain.automation_matrix import Sequence, Tag, phase, scaled, sequence_ref
    from app.modules.sales.domain.models import DEAL_TERMINAL, DealStage
    from app.modules.sales.domain.policies import (
        DEAL_BASELINE_AFTER,
        DEAL_MAX_IDLE,
        HESITANT_FUNNEL,
        LOST_RECONTACT_AFTER,
        MEETING_HELD_FOLLOWUPS,
        MEETING_REMINDERS,
        NEGOTIATION_TASK_EVERY_DAYS,
        NEGOTIATION_TASK_MAX,
        PROPOSAL_FOLLOWUPS,
        REVIEW_REQUEST_AFTER,
        BusinessCalendar,
        iso,
    )
    from app.modules.sales.workflows.activities import (
        crm_finish_execution,
        crm_mark_execution,
        crm_step,
        crm_sync_deal,
    )

STATE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,
    non_retryable_error_types=["CrmNotConfigured"],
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
HISTORY_LIMIT = 8000
# Stages whose timed customer messages stop once the customer answers on WhatsApp.
REPLY_STOPS_CHASERS = frozenset({DealStage.MEETING_HELD, DealStage.PROPOSAL, DealStage.HESITANT, DealStage.LOST})
REMINDER_LABELS = {"meeting_reminder_24h": "غدًا", "meeting_reminder_1h": "بعد ساعة"}


@workflow.defn
class DealJourneyWorkflow:
    def __init__(self) -> None:
        self._version = 0
        self._seen = 0
        self._cancelled = False
        self._deal_id = 0
        self._snapshot: dict = {}
        self._handled: str | None = None
        self._entered_at: str | None = None
        self._entries: dict[str, int] = {}
        self._done: list[str] = []
        self._confirmed_meeting: str | None = None
        self._left_pipeline = False
        self._replied_at: str | None = None  # last WhatsApp reply from the customer (iso)
        self._matrix = False
        self._scale = 1.0
        self._baseline: str | None = None  # stage the deal was already in when first seen: no messages
        self._v2 = False  # hesitant-customer sequences (patch crm-sequences-v2)
        self._flows = False  # messages run as editable journeys
        self._meeting_run: str | None = None
        self._meeting_runs = 0

    @workflow.signal
    async def bitrix_changed(self) -> None:
        self._version += 1

    @workflow.signal
    async def customer_replied(self) -> None:
        self._replied_at = iso(workflow.now())

    @workflow.signal
    async def cancel(self) -> None:
        self._cancelled = True

    @workflow.query
    def state(self) -> dict:
        return {
            "stage": self._handled,
            "entered_at": self._entered_at,
            "meeting_at": self._snapshot.get("meeting_at"),
            "done": list(self._done),
            "replied_at": self._replied_at,
            "baseline": self._baseline,
        }

    # ------------------------------------------------------------------ run

    @workflow.run
    async def run(self, bitrix_deal_id: int, carried: dict | None = None) -> str:
        patched = workflow.patched("crm-sequences-v2")
        # A v1 journey that continues-as-new stays v1 (its quote chasers are already scheduled).
        self._v2 = patched and (carried is None or bool(carried.get("v2")))
        self._deal_id = int(bitrix_deal_id)
        if carried:
            self._handled = carried.get("handled")
            self._entered_at = carried.get("entered_at")
            self._entries = dict(carried.get("entries") or {})
            self._done = list(carried.get("done") or [])
            self._confirmed_meeting = carried.get("confirmed_meeting")
            self._replied_at = carried.get("replied_at")
            self._baseline = carried.get("baseline")
        self._snapshot = await self._sync()
        self._matrix = bool(self._snapshot.get("matrix_only"))
        self._scale = float(self._snapshot.get("time_scale") or 1.0)
        if carried:
            self._flows = bool(carried.get("flows"))
            self._meeting_run = carried.get("meeting_run")
            self._meeting_runs = int(carried.get("meeting_runs") or 0)
        else:
            self._flows = self._v2 and self._matrix and bool(self._snapshot.get("journey_flows"))
        if not self._snapshot.get("exists"):
            return "missing"
        if not self._snapshot.get("tracked"):
            return "ignored"
        if not carried:
            self._take_baseline()

        calendar = BusinessCalendar()
        while not self._cancelled:
            stage = self._snapshot.get("stage")
            if stage and stage != self._handled:
                await self._enter(stage, calendar)
            if stage == DealStage.MEETING:
                await self._confirm_meeting_if_changed()

            timers = [t for t in self._timers(calendar) if t[1] not in self._done]
            if self._handled in DEAL_TERMINAL and not timers:
                break  # closed and its post-close step (review / re-contact) is done
            idle_until = self._entered() + DEAL_MAX_IDLE
            due, key, actions = min(timers, key=lambda t: t[0]) if timers else (idle_until, "idle", ())
            await self._mark("waiting", f"wait:{key}", due)
            if await self._wait(due):
                self._snapshot = await self._sync()
                if not self._snapshot.get("exists") or self._left():
                    break
                continue
            # Re-read before acting: a lost webhook may hide a stage or meeting change.
            before = (self._snapshot.get("stage"), self._snapshot.get("meeting_at"))
            self._snapshot = await self._sync()
            if not self._snapshot.get("exists") or self._left():
                break
            if (self._snapshot.get("stage"), self._snapshot.get("meeting_at")) != before:
                continue
            if key == "idle":
                break
            for action in actions:
                await self._action(key, action)
            self._done.append(key)

            if workflow.info().get_current_history_length() > HISTORY_LIMIT:
                workflow.continue_as_new(args=[self._deal_id, self._carry()])

        outcome = "cancelled" if self._cancelled else (self._handled or "stale")
        if self._handled not in DEAL_TERMINAL and not self._cancelled:
            outcome = "left_pipeline" if self._left_pipeline else "stale"
        await workflow.execute_activity(
            crm_finish_execution,
            args=[workflow.info().workflow_id, "deal", "completed", outcome],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=STATE_RETRY,
        )
        return outcome

    def _take_baseline(self) -> None:
        """An old deal seen for the first time keeps its current stage silently: only stage
        changes from now on send messages (a rep editing a long-won deal must not re-welcome)."""
        stage = self._snapshot.get("stage")
        moved = self._snapshot.get("stage_moved_at")
        if not stage or not moved:
            return
        if workflow.now() - datetime.fromisoformat(moved) <= DEAL_BASELINE_AFTER:
            return
        self._handled = stage
        self._baseline = stage
        self._entered_at = moved
        self._entries[stage] = self._entries.get(stage, 0) + 1
        self._confirmed_meeting = self._snapshot.get("meeting_at")

    def _left(self) -> bool:
        """The deal moved to another pipeline (e.g. Customer Success): the sales journey ends
        without acting on the other pipeline's stages."""
        if self._handled == DealStage.WON:
            return False  # Won -> Customer Success is expected; the review request still follows
        if self._snapshot.get("exists") and not self._snapshot.get("tracked"):
            self._left_pipeline = True
        return self._left_pipeline

    # ------------------------------------------------------------------ stage entry

    async def _enter(self, stage: str, calendar: BusinessCalendar) -> None:
        count = self._entries.get(stage, 0) + 1
        self._entries[stage] = count
        tag = f"enter:{stage}#{count}"
        now = workflow.now()

        if self._matrix and stage in (DealStage.MEETING_HELD, DealStage.PROPOSAL, DealStage.HESITANT, DealStage.WON, DealStage.LOST):
            await self._enter_matrix(stage, tag, calendar)
        elif stage == DealStage.NEW:
            await self._task(
                f"{tag}:task",
                "حدد موعد الجلسة التعريفية مع {company}",
                "صفقة جديدة في أكاديمية المبيعات. اتفق مع العميل على موعد وسجّله في الصفقة.",
                calendar.add_business_days(now, 1),
            )
        elif stage == DealStage.MEETING:
            if not self._snapshot.get("meeting_at") and self._snapshot.get("meeting_field"):
                await self._task(
                    f"{tag}:meeting_missing",
                    "سجّل موعد الجلسة في صفقة {company}",
                    "انتقلت الصفقة إلى مرحلة الاجتماع بدون تاريخ. أضف التاريخ ليصل التأكيد والتذكير للعميل.",
                    calendar.add_business_hours(now, 2),
                )
        elif stage == DealStage.MEETING_HELD:
            await self._step(f"{tag}:email", "email", {"template": "meeting_held"})
            await self._step(f"{tag}:whatsapp", "whatsapp", {"template": "meeting_held"})
        elif stage == DealStage.PROPOSAL:
            await self._step(f"{tag}:email", "email", {"template": "proposal_sent", **self._links()})
            await self._step(f"{tag}:whatsapp", "whatsapp", {"template": "proposal_sent"})
        elif stage == DealStage.HESITANT:
            await self._step(f"{tag}:email", "email", {"template": "hesitant_articles"})
            await self._step(f"{tag}:whatsapp", "whatsapp", {"template": "hesitant_articles"})
        elif stage == DealStage.NEGOTIATION:
            await self._task(
                f"{tag}:task",
                "تابع التفاوض مع {company}",
                "سجّل طلبات التعديل وملاحظات صاحب القرار والخطوة التالية.",
                calendar.add_business_days(now, 1),
            )
        elif stage == DealStage.WON:
            await self._step(f"{tag}:email", "email", {"template": "deal_won"})
            await self._step(f"{tag}:whatsapp", "whatsapp", {"template": "deal_won"})
            await self._step(
                f"{tag}:comment",
                "comment",
                {"text": "✅ الصفقة مكتملة: أُرسلت رسالة الترحيب وخطوات البدء. طلب التقييم/الترشيح بعد 21 يومًا."},
            )
        elif stage == DealStage.LOST:
            if self._snapshot.get("loss_field") and not self._snapshot.get("loss_reason"):
                await self._task(
                    f"{tag}:loss_reason",
                    "سجّل سبب خسارة صفقة {company}",
                    "سبب الخسارة مطلوب لتحليل خط المبيعات.",
                    calendar.add_business_days(now, 1),
                )
            await self._step(f"{tag}:nurture", "nurture", {"template": "nurture"})
            await self._lost_event(tag)
            await self._step(
                f"{tag}:comment",
                "comment",
                {"text": "⛔ الصفقة خاسرة: توقفت المتابعات الآلية، وأُضيف العميل للنشرة الشهرية. إعادة تواصل بعد 90 يومًا."},
            )

        self._handled = stage
        self._entered_at = iso(now)
        await self._mark("running", tag, None)

    async def _enter_matrix(self, stage: str, tag: str, calendar: BusinessCalendar) -> None:
        """Automation matrix rows 8–9 (meeting held), 14 (quote) and 18–19 (won)."""
        now = workflow.now()
        if self._flows and stage in (DealStage.MEETING_HELD, DealStage.PROPOSAL, DealStage.WON):
            journey = {DealStage.MEETING_HELD: "attended", DealStage.PROPOSAL: "quote", DealStage.WON: "won"}[stage]
            await self._start_journey(f"{tag}:journey", journey, now, ref=f"deal{self._deal_id}-{self._entries[stage]}",
                                      links=self._links() or None)
            return
        if stage == DealStage.MEETING_HELD:
            # The lead journey normally thanks the customer; the SA-Attended tag makes it once.
            guard = await self._step(f"{tag}:tag", "tag", {"tag": Tag.ATTENDED.value, "row": 8})
            if guard.get("detail") != "already_tagged":
                for row in phase("attended"):
                    await self._step(f"{tag}:{row.step}", row.channel, {"template": row.message})
                if self._v2:
                    await self._start_sequence(f"{tag}:seq", Sequence.ATTENDED_QUIET, now)
        elif stage == DealStage.PROPOSAL:
            await self._step(f"{tag}:tag", "tag", {"tag": Tag.QUOTE.value, "row": 14})
            await self._step(f"{tag}:email", "email", {"template": "proposal_sent", **self._links()})
            if self._v2:
                # Sequence D: WhatsApp +1h, then the quiet-quote chasers; one run per entry into the stage.
                n = self._entries.get(stage, 1)
                await self._start_sequence(f"{tag}:seq", Sequence.QUOTE, now, ref=str(n))
        elif stage == DealStage.WON:
            guard = await self._step(f"{tag}:tag", "tag", {"tag": Tag.WON.value, "row": 18})
            if guard.get("detail") != "already_tagged":
                for row in phase("won"):
                    await self._step(f"{tag}:{row.step}", row.channel, {"template": row.message})
            await self._step(
                f"{tag}:comment", "comment", {"text": "✅ الصفقة مكتملة (SA-Won): أُرسلت رسالة الترحيب بالشريك الجديد."}
            )
        elif stage == DealStage.LOST:
            if self._snapshot.get("loss_field") and not self._snapshot.get("loss_reason"):
                await self._task(
                    f"{tag}:loss_reason",
                    "سجّل سبب خسارة صفقة {company}",
                    "سبب الخسارة مطلوب لتحليل خط المبيعات.",
                    self._bdays(calendar, now, 1),
                )
            await self._lost_event(tag)
            await self._step(f"{tag}:comment", "comment", {"text": "⛔ الصفقة خاسرة: توقفت المتابعات الآلية."})
        # HESITANT: no customer message in the matrix.

    async def _start_sequence(self, step_key: str, sequence: Sequence, anchor: datetime, *, ref: str | None = None) -> None:
        params = {"sequence": sequence.value, "anchor": iso(anchor)}
        if ref:
            params["ref"] = ref
        await self._step(step_key, "start_sequence", params)

    async def _start_journey(self, step_key: str, journey: str, anchor: datetime, *, ref: str, **extra) -> str | None:
        params = {"journey": journey, "anchor": iso(anchor), "ref": ref,
                  **{k: v for k, v in extra.items() if v is not None}}
        return (await self._step(step_key, "start_journey", params)).get("ref")

    async def _lost_event(self, tag: str) -> None:
        """deal_lost -> ActiveCampaign (B2B-05 reactivation). Patched: journeys that handled a
        loss before this step existed replay without it."""
        if workflow.patched("crm-ac-deal-lost-v1"):
            await self._step(f"{tag}:marketing", "marketing_event", {"event": "deal_lost"})

    def _bdays(self, calendar: BusinessCalendar, start: datetime, days: int) -> datetime:
        if self._scale > 1:
            return start + scaled(timedelta(days=days), self._scale)
        return calendar.add_business_days(start, days)

    def _calendar_days(self, calendar: BusinessCalendar, start: datetime, delay: timedelta) -> datetime:
        """Matrix delays are calendar days, delivered inside the KSA working window."""
        if self._scale > 1:
            return start + scaled(delay, self._scale)
        return calendar.next_open(start + delay)

    async def _confirm_meeting_if_changed(self) -> None:
        meeting = self._snapshot.get("meeting_at")
        if not meeting or meeting == self._confirmed_meeting:
            return
        if datetime.fromisoformat(meeting) <= workflow.now():
            self._confirmed_meeting = meeting
            return
        if workflow.patched("crm-google-meet-v1"):
            await self._step(f"meeting_event:{meeting}", "ensure_meeting", {"meeting_at": meeting})
        if self._flows:
            self._meeting_runs += 1
            ref = f"deal{self._deal_id}-{sequence_ref(meeting)}-{self._meeting_runs}"
            self._meeting_run = await self._start_journey(
                f"journey:meeting:{ref}", "meeting", workflow.now(), ref=ref, meeting_at=meeting,
                moved=bool(self._confirmed_meeting), replaces=self._meeting_run)
            self._confirmed_meeting = meeting
            return
        await self._step(f"meeting_confirmed:{meeting}", "email", {"template": "meeting_confirmed", "meeting_at": meeting})
        moved = bool(self._confirmed_meeting)
        await self._step(
            f"meeting_confirmed_wa:{meeting}", "whatsapp", {"template": "meeting_confirmed", "meeting_at": meeting, "moved": moved}
        )
        self._confirmed_meeting = meeting

    # ------------------------------------------------------------------ timers

    def _entered(self) -> datetime:
        return datetime.fromisoformat(self._entered_at) if self._entered_at else workflow.now()

    def _timers(self, calendar: BusinessCalendar) -> list[tuple[datetime, str, tuple[str, ...]]]:
        stage, entered = self._handled, self._entered()
        if self._baseline is not None and stage == self._baseline:
            return []  # pre-existing stage: no follow-ups until the deal moves
        timers: list[tuple[datetime, str, tuple[str, ...]]] = []
        n = self._entries.get(stage, 1) if stage else 1
        current = self._snapshot.get("stage")
        if self._matrix:
            if current != stage or stage in DEAL_TERMINAL:
                return timers  # no post-close steps in the matrix; paused outside a mapped stage
            if stage == DealStage.PROPOSAL and not self._v2:  # rows 15–17 (v2: sequence D)
                for row in phase("quote"):
                    if row.offset:
                        timers.append(
                            (self._calendar_days(calendar, entered, row.offset), f"r{row.row:02d}#{n}", (f"{row.channel}:{row.message}",))
                        )
            elif stage == DealStage.NEGOTIATION:
                for i in range(1, NEGOTIATION_TASK_MAX + 1):
                    due = self._bdays(calendar, entered, NEGOTIATION_TASK_EVERY_DAYS * i)
                    timers.append((due, f"negotiation_task_{i}#{n}", ("rep_task:negotiation",)))
            elif stage == DealStage.MEETING and self._snapshot.get("meeting_at") and not self._flows:
                meeting = datetime.fromisoformat(self._snapshot["meeting_at"])
                for row in phase("reminders"):
                    due = meeting - scaled(row.offset, self._scale)
                    if due > entered:
                        timers.append((due, f"{row.step}:{self._snapshot['meeting_at']}", (f"{row.channel}:{row.message}",)))
            return timers
        if stage == DealStage.WON and current in (DealStage.WON, None):
            # None = moved to Customer Success (On Boarding): the review request still applies.
            timers.append((entered + REVIEW_REQUEST_AFTER, f"review_request#{n}", ("email:review_request", "whatsapp:review_request")))
            return timers
        if stage == DealStage.LOST and current == DealStage.LOST:
            timers.append(
                (
                    entered + LOST_RECONTACT_AFTER,
                    f"lost_recontact#{n}",
                    ("email:lost_recontact", "whatsapp:lost_recontact", "rep_task:lost_recontact"),
                )
            )
            return timers
        if current != stage:
            # The deal sits in a stage with no automation (e.g. back to "Draft proposal"):
            # pause the previous stage's chasers until a mapped stage is entered again.
            return timers
        if stage == DealStage.MEETING and self._snapshot.get("meeting_at"):
            meeting = datetime.fromisoformat(self._snapshot["meeting_at"])
            for key, before in MEETING_REMINDERS:
                due = meeting - before
                # A reminder whose moment had already passed when the meeting was set is skipped.
                if due > entered:
                    timers.append((due, f"{key}:{self._snapshot['meeting_at']}", ("email:meeting_reminder", "whatsapp:meeting_reminder")))
        elif stage in (DealStage.MEETING_HELD, DealStage.HESITANT):
            rules = MEETING_HELD_FOLLOWUPS if stage == DealStage.MEETING_HELD else HESITANT_FUNNEL
            for rule in rules:
                timers.append((calendar.add_business_days(entered, rule.business_days), f"{rule.key}#{n}", rule.actions))
        elif stage == DealStage.PROPOSAL:
            for rule in PROPOSAL_FOLLOWUPS:
                timers.append((calendar.add_business_days(entered, rule.business_days), f"{rule.key}#{n}", rule.actions))
        elif stage == DealStage.NEGOTIATION:
            for i in range(1, NEGOTIATION_TASK_MAX + 1):
                due = calendar.add_business_days(entered, NEGOTIATION_TASK_EVERY_DAYS * i)
                timers.append((due, f"negotiation_task_{i}#{n}", ("rep_task:negotiation",)))
        return timers

    async def _action(self, key: str, action: str) -> None:
        kind, _, arg = action.partition(":")
        now = workflow.now()
        calendar = BusinessCalendar()
        if kind == "rep_task":
            titles = {
                "proposal": ("تابع العرض المرسل إلى {company}", "لم تتغير مرحلة الصفقة منذ إرسال العرض. اتصل بصاحب القرار."),
                "negotiation": ("متابعة التفاوض مع {company}", "حدّث الصفقة بآخر ما تم الاتفاق عليه."),
                "hesitant": ("اتصل بـ {company}: عرض محدود أُرسل للعميل", "العميل متردد وأُرسل له عرض لفترة محدودة. اتصل لمعرفة قراره."),
                "lost_recontact": ("إعادة تواصل مع {company} (مرّ 90 يومًا على الخسارة)", "أُرسلت للعميل رسالة إعادة تواصل. اتصل لمعرفة إن تغيّرت أولوياته."),
            }
            title, description = titles.get(arg, ("متابعة الصفقة: {company}", ""))
            await self._task(f"{key}:task", title, description, calendar.add_business_hours(now, 4))
            return
        if kind in ("email", "whatsapp") and self._replied_in_stage():
            return  # the customer answered on WhatsApp; the rep takes it from here
        params: dict = {"template": arg, **self._links()}
        if arg.startswith(("meeting_reminder", "sa_reminder")):
            params["meeting_at"] = self._snapshot.get("meeting_at")
            params["when"] = REMINDER_LABELS.get(key.split(":", 1)[0], "قريبًا")
        await self._step(f"{key}:{kind}", kind, params)

    # ------------------------------------------------------------------ helpers

    def _replied_in_stage(self) -> bool:
        """The customer answered on WhatsApp since this stage was entered."""
        if self._handled not in REPLY_STOPS_CHASERS or not self._replied_at:
            return False
        return datetime.fromisoformat(self._replied_at) >= self._entered()

    def _links(self) -> dict:
        return {"proposal_url": self._snapshot.get("proposal_url")} if self._snapshot.get("proposal_url") else {}

    def _carry(self) -> dict:
        return {
            "handled": self._handled,
            "entered_at": self._entered_at,
            "entries": self._entries,
            "done": self._done[-200:],
            "confirmed_meeting": self._confirmed_meeting,
            "replied_at": self._replied_at,
            "baseline": self._baseline,
            "v2": self._v2,
            "flows": self._flows,
            "meeting_run": self._meeting_run,
            "meeting_runs": self._meeting_runs,
        }

    async def _sync(self) -> dict:
        return await workflow.execute_activity(
            crm_sync_deal, self._deal_id, start_to_close_timeout=timedelta(minutes=1), retry_policy=STATE_RETRY
        )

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

    async def _task(self, step_key: str, title: str, description: str, deadline: datetime) -> None:
        await self._step(step_key, "task", {"title": title, "description": description, "deadline": iso(deadline)})

    async def _step(self, step_key: str, action: str, params: dict) -> dict:
        try:
            return await workflow.execute_activity(
                crm_step,
                {
                    "workflow_id": workflow.info().workflow_id,
                    "step_key": step_key,
                    "action": action,
                    "entity": "deal",
                    "bitrix_id": self._deal_id,
                    "lead_id": self._snapshot.get("lead_id"),
                    "params": params,
                },
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=STEP_RETRY,
            )
        except ActivityError:
            workflow.logger.exception("crm deal step failed", extra={"step": step_key})
            return {"status": "failed"}

    async def _mark(self, status: str, step: str, next_run_at: datetime | None) -> None:
        try:
            await workflow.execute_activity(
                crm_mark_execution,
                args=[
                    workflow.info().workflow_id,
                    "deal",
                    {
                        "status": status,
                        "current_step": step,
                        "stage": self._handled,
                        "bitrix_stage_id": self._snapshot.get("stage_id"),
                        "bitrix_entity_id": self._deal_id,
                        "next_run_at": iso(next_run_at) if next_run_at else None,
                    },
                ],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=STEP_RETRY,
            )
        except ActivityError:
            workflow.logger.warning("crm projection update failed")
