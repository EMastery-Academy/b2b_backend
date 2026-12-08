"""Lead and deal journeys with fake activities on a time-skipping Temporal server."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.modules.sales.domain.policies import BusinessCalendar
from app.modules.sales.workflows.deal_workflow import DealJourneyWorkflow
from app.modules.sales.workflows.lead_workflow import LeadJourneyWorkflow

pytestmark = pytest.mark.anyio


class FakeCrm:
    """Bitrix as the workflow sees it, plus a log of guarded steps."""

    def __init__(self, *, lead_stage: str = "new", deal_stage: str = "new", meeting_at: str | None = None) -> None:
        self.lead_stage = lead_stage
        self.deal_stage = deal_stage
        self.meeting_at = meeting_at
        self.steps: list[tuple[str, str, datetime]] = []  # (step_key, action, scheduled time)
        self.done: set[tuple[str, str]] = set()
        self.converted_calls = 0
        self.finished: list[str] = []
        # step_key -> callable(fake) run when that step executes (simulates the rep in Bitrix)
        self.on_step: dict = {}
        self.load_extra: dict = {}  # merged into crm_load_lead (segment timing etc.)
        self.params: dict[str, dict] = {}

    def keys(self) -> list[str]:
        return [key for key, _, _ in self.steps]

    def at(self, key: str) -> datetime:
        return next(when for k, _, when in self.steps if k == key)

    def activities(self) -> list:
        fake = self

        @activity.defn(name="crm_load_lead")
        async def crm_load_lead(lead_id: str) -> dict:
            return {
                "lead_id": lead_id,
                "bitrix_lead_id": 501,
                "created": True,
                "stage": fake.lead_stage,
                "status_id": "NEW",
                "assigned_user_id": 14,
                "has_email": True,
                **fake.load_extra,
            }

        @activity.defn(name="crm_sync_lead")
        async def crm_sync_lead(lead_id: str) -> dict:
            return {"stage": fake.lead_stage, "status_id": "X", "meeting_at": fake.meeting_at}

        @activity.defn(name="crm_lead_converted")
        async def crm_lead_converted(lead_id: str) -> int | None:
            fake.converted_calls += 1
            return 900

        @activity.defn(name="crm_finish_execution")
        async def crm_finish_execution(workflow_id: str, kind: str, status: str, step: str) -> None:
            fake.finished.append(step)

        @activity.defn(name="crm_mark_execution")
        async def crm_mark_execution(workflow_id: str, kind: str, values: dict) -> None:
            return None

        @activity.defn(name="crm_sync_deal")
        async def crm_sync_deal(bitrix_deal_id: int) -> dict:
            return {
                "exists": True,
                "tracked": True,
                "stage": fake.deal_stage,
                "stage_id": (fake.deal_stage or "PREPAYMENT_INVOICE").upper(),
                "meeting_at": fake.meeting_at,
                "proposal_url": "https://example.com/proposal.pdf",
                "loss_reason": None,
                "lead_id": "lead-1",
                "meeting_field": "UF_CRM_MEETING",
                "loss_field": "UF_CRM_LOSS",
            }

        @activity.defn(name="crm_step")
        async def crm_step(cmd: dict) -> dict:
            marker = (cmd["workflow_id"], cmd["step_key"])
            if marker in fake.done:
                return {"status": "already", "ref": None}
            fake.done.add(marker)
            fake.steps.append((cmd["step_key"], cmd["action"], activity.info().current_attempt_scheduled_time))
            fake.params[cmd["step_key"]] = cmd.get("params") or {}
            hook = fake.on_step.get(cmd["step_key"])
            if hook:
                hook(fake)
            return {"status": "succeeded", "ref": "ref"}

        return [
            crm_load_lead,
            crm_sync_lead,
            crm_lead_converted,
            crm_finish_execution,
            crm_mark_execution,
            crm_sync_deal,
            crm_step,
        ]


async def _run(fake: FakeCrm, workflow_cls, args: list, drive=None):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"crm-test-{uuid.uuid4()}"
        async with Worker(env.client, task_queue=queue, workflows=[workflow_cls], activities=fake.activities()):
            handle = await env.client.start_workflow(
                workflow_cls.run, args=args, id=f"crm-test-{uuid.uuid4()}", task_queue=queue
            )
            if drive is not None:
                await drive(handle)
            return await handle.result()


# ------------------------------------------------------------------ lead


async def test_untouched_lead_gets_onboarding_reminder_followup_escalation_then_goes_stale() -> None:
    fake = FakeCrm()
    result = await _run(fake, LeadJourneyWorkflow, ["lead-1"])

    assert result == "stale"
    assert fake.keys() == [
        "duplicate_check",
        "welcome_email",
        "welcome_whatsapp",
        "rep_alert_email",
        "first_contact_task",
        "rep_reminder:task",
        "customer_followup:email",
        "customer_followup:whatsapp",
        "manager_escalation:task",
        "manager_escalation:email",
    ]
    calendar = BusinessCalendar()
    start = fake.at("duplicate_check")
    for key, days in (("rep_reminder:task", 1), ("customer_followup:email", 2), ("manager_escalation:task", 4)):
        expected = calendar.add_business_days(start, days)
        assert abs(fake.at(key) - expected) < timedelta(minutes=1), key
    assert fake.finished == ["stale"]


HOT = {"heat": "hot", "decider": True, "first_contact_hours": 1, "hot_escalation_hours": 4}


async def test_hot_lead_gets_a_one_hour_task_and_manager_escalation_after_four_hours() -> None:
    fake = FakeCrm()
    fake.load_extra = HOT
    assert await _run(fake, LeadJourneyWorkflow, ["lead-1"]) == "stale"
    calendar = BusinessCalendar()
    start = fake.at("duplicate_check")
    task = fake.params["first_contact_task"]
    assert task["title"].startswith("🔥")
    deadline = datetime.fromisoformat(task["deadline"])
    assert abs(deadline - calendar.add_business_hours(start, 1)) < timedelta(minutes=1)
    assert fake.params["hot_escalation:task"]["to"] == "manager"
    assert abs(fake.at("hot_escalation:task") - calendar.add_business_hours(start, 4)) < timedelta(minutes=1)
    assert fake.keys().index("hot_escalation:task") < fake.keys().index("rep_reminder:task")


async def test_contacted_hot_lead_is_not_escalated() -> None:
    fake = FakeCrm()
    fake.load_extra = HOT
    fake.on_step["first_contact_task"] = lambda f: setattr(f, "lead_stage", "contacted")
    await _run(fake, LeadJourneyWorkflow, ["lead-1"])
    assert "hot_escalation:task" not in fake.keys()


async def test_contacted_lead_skips_customer_followups_even_if_the_webhook_was_lost() -> None:
    fake = FakeCrm()
    # The rep calls the customer after the day-1 reminder. No webhook arrives: the
    # workflow must still re-read Bitrix before the day-2 customer follow-up.
    fake.on_step["rep_reminder:task"] = lambda f: setattr(f, "lead_stage", "contacted")

    assert await _run(fake, LeadJourneyWorkflow, ["lead-1"]) == "stale"
    assert "customer_followup:email" not in fake.keys()
    assert "manager_escalation:task" not in fake.keys()


async def test_conversion_hands_off_the_deal() -> None:
    fake = FakeCrm()
    fake.on_step["rep_reminder:task"] = lambda f: setattr(f, "lead_stage", "converted")

    assert await _run(fake, LeadJourneyWorkflow, ["lead-2"]) == "converted"
    assert fake.converted_calls == 1
    assert "customer_followup:email" not in fake.keys()
    assert fake.finished == ["converted"]


async def test_signal_wakes_the_lead_and_ends_it_when_junked() -> None:
    fake = FakeCrm()

    async def drive(handle) -> None:
        fake.lead_stage = "junk"
        await handle.signal(LeadJourneyWorkflow.bitrix_changed)

    assert await _run(fake, LeadJourneyWorkflow, ["lead-3"], drive) == "junk"
    assert "rep_reminder:task" not in fake.keys()


async def test_lead_already_converted_does_nothing() -> None:
    fake = FakeCrm(lead_stage="converted")
    assert await _run(fake, LeadJourneyWorkflow, ["lead-4"]) == "converted"
    assert fake.keys() == []
    assert fake.converted_calls == 1


async def test_meeting_booked_on_the_lead_confirms_reminds_and_reconfirms_when_moved() -> None:
    meeting = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0)
    moved = meeting + timedelta(days=1)
    fake = FakeCrm()

    def book(f: FakeCrm) -> None:
        # The rep books the meeting; a portal robot leaves the lead in "Meeting Scheduling"
        # (mapped to contacted), so only the appointment field says a meeting exists.
        f.lead_stage, f.meeting_at = "contacted", meeting.isoformat()

    fake.on_step["first_contact_task"] = book
    fake.on_step[f"meeting_reminder_24h:{meeting.isoformat()}:email"] = lambda f: setattr(f, "meeting_at", moved.isoformat())
    fake.on_step[f"meeting_reminder_1h:{moved.isoformat()}:whatsapp"] = lambda f: setattr(f, "lead_stage", "converted")

    assert await _run(fake, LeadJourneyWorkflow, ["lead-m"]) == "converted"
    keys = fake.keys()
    assert f"meeting_confirmed:{meeting.isoformat()}" in keys
    assert f"meeting_confirmed:{moved.isoformat()}" in keys  # re-confirmed after the move
    assert f"meeting_reminder_1h:{moved.isoformat()}:email" in keys
    assert f"meeting_reminder_1h:{meeting.isoformat()}:email" not in keys  # old slot never reminded
    assert abs(fake.at(f"meeting_reminder_1h:{moved.isoformat()}:email") - (moved - timedelta(hours=1))) < timedelta(minutes=1)
    # A booked meeting counts as contact: no customer chasers.
    assert "customer_followup:email" not in keys and "manager_escalation:task" not in keys


# ------------------------------------------------------------------ deal


async def test_deal_proposal_followups_then_won_stops_everything() -> None:
    fake = FakeCrm(deal_stage="proposal")

    def won(f: FakeCrm) -> None:
        f.deal_stage = "won"

    # The customer signs after the second proposal follow-up.
    fake.on_step["proposal_followup_2#1:task"] = won

    async def drive(handle) -> None:
        return None

    result = await _run(fake, DealJourneyWorkflow, [900, None], drive)
    # The signature's webhook was lost: the idle timer's re-read still finds WON.
    assert result == "won"
    assert "enter:won#1:email" in fake.keys()
    keys = fake.keys()
    assert keys[:2] == ["enter:proposal#1:email", "enter:proposal#1:whatsapp"]
    assert "proposal_followup_1#1:email" in keys and "proposal_followup_2#1:email" in keys
    calendar = BusinessCalendar()
    entered = fake.at("enter:proposal#1:email")
    # Proposal series: day 1 (entry), day 3 (+2 business days), day 5 (+4 business days).
    assert abs(fake.at("proposal_followup_1#1:email") - calendar.add_business_days(entered, 2)) < timedelta(minutes=1)
    assert abs(fake.at("proposal_followup_2#1:email") - calendar.add_business_days(entered, 4)) < timedelta(minutes=1)


async def test_deal_meeting_confirms_and_reminds_and_reschedule_rearms() -> None:
    meeting = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0)
    fake = FakeCrm(deal_stage="meeting", meeting_at=meeting.isoformat())
    moved = meeting + timedelta(days=2)

    def reschedule(f: FakeCrm) -> None:
        # The rep moves the meeting right after the 24h reminder goes out.
        f.meeting_at = moved.isoformat()

    def finish(f: FakeCrm) -> None:
        f.deal_stage = "lost"

    fake.on_step[f"meeting_reminder_24h:{meeting.isoformat()}:email"] = reschedule
    fake.on_step[f"meeting_reminder_1h:{moved.isoformat()}:whatsapp"] = finish

    async def drive(handle) -> None:
        return None

    result = await _run(fake, DealJourneyWorkflow, [901, None], drive)
    keys = fake.keys()
    assert f"meeting_confirmed:{meeting.isoformat()}" in keys
    assert f"meeting_reminder_24h:{meeting.isoformat()}:email" in keys
    # The reschedule is noticed on the next re-read: re-confirmed and re-armed.
    assert f"meeting_confirmed:{moved.isoformat()}" in keys
    assert f"meeting_reminder_1h:{moved.isoformat()}:email" in keys
    assert abs(fake.at(f"meeting_reminder_1h:{moved.isoformat()}:email") - (moved - timedelta(hours=1))) < timedelta(minutes=1)
    assert result == "lost"


async def test_deal_signal_to_lost_asks_for_loss_reason() -> None:
    fake = FakeCrm(deal_stage="negotiation")

    async def drive(handle) -> None:
        while not fake.steps:  # wait until the deal has entered negotiation
            await asyncio.sleep(0.01)
        fake.deal_stage = "lost"
        await handle.signal(DealJourneyWorkflow.bitrix_changed)

    assert await _run(fake, DealJourneyWorkflow, [902, None], drive) == "lost"
    keys = fake.keys()
    assert keys[0] == "enter:negotiation#1:task"
    assert "enter:lost#1:loss_reason" in keys
    assert not any(key.startswith("negotiation_task_") for key in keys)


async def test_unmapped_stage_pauses_proposal_chasers() -> None:
    fake = FakeCrm(deal_stage="proposal")

    async def drive(handle) -> None:
        while not fake.steps:  # proposal email sent
            await asyncio.sleep(0.01)
        fake.deal_stage = None  # rep moves the deal back to "Draft proposal" (no mapping)
        await handle.signal(DealJourneyWorkflow.bitrix_changed)

    assert await _run(fake, DealJourneyWorkflow, [903, None], drive) == "stale"
    assert not any(key.startswith("proposal_followup") for key in fake.keys())


async def test_new_lead_is_never_moved_to_call_attempts_by_the_workflow() -> None:
    fake = FakeCrm()
    await _run(fake, LeadJourneyWorkflow, ["lead-new"])
    assert not any(action == "set_lead_stage" for _, action, _ in fake.steps)


async def test_deal_moved_to_customer_success_ends_the_sales_journey() -> None:
    fake = FakeCrm(deal_stage="negotiation")
    original = fake.activities

    def activities():
        acts = original()
        from temporalio import activity as _activity

        @_activity.defn(name="crm_sync_deal")
        async def crm_sync_deal(bitrix_deal_id: int) -> dict:
            moved = fake.deal_stage == "cs"
            return {
                "exists": True,
                "tracked": not moved,  # left the Closing pipeline
                "stage": None if moved else fake.deal_stage,
                "stage_id": "C2:NEW" if moved else "EXECUTING",
                "meeting_at": None,
                "proposal_url": None,
                "loss_reason": None,
                "lead_id": "lead-1",
                "meeting_field": None,
                "loss_field": None,
            }

        return [a for a in acts if getattr(a, "__temporal_activity_definition").name != "crm_sync_deal"] + [crm_sync_deal]

    fake.activities = activities  # type: ignore[method-assign]

    async def drive(handle) -> None:
        while not fake.steps:
            await asyncio.sleep(0.01)
        fake.deal_stage = "cs"  # robot moves the deal to Customer Success → On Boarding
        await handle.signal(DealJourneyWorkflow.bitrix_changed)

    assert await _run(fake, DealJourneyWorkflow, [904, None], drive) == "left_pipeline"
    assert fake.keys() == ["enter:negotiation#1:task"]  # no "book the meeting" task for On Boarding


async def test_postponed_meeting_gets_no_reminders() -> None:
    meeting = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0)
    fake = FakeCrm()

    def book(f: FakeCrm) -> None:
        f.lead_stage, f.meeting_at = "meeting", meeting.isoformat()

    def postpone(f: FakeCrm) -> None:  # rep marks "Meeting Postponed" but leaves the old date
        f.lead_stage = "meeting_reschedule"

    fake.on_step["first_contact_task"] = book
    fake.on_step[f"meeting_comment:{meeting.isoformat()}"] = postpone

    assert await _run(fake, LeadJourneyWorkflow, ["lead-p"]) == "stale"
    keys = fake.keys()
    assert f"meeting_confirmed:{meeting.isoformat()}" in keys
    assert not any(key.startswith("meeting_reminder") for key in keys)



# ------------------------------------------------------------------ stage map messages (lead)


async def test_call_attempts_sends_we_tried_to_reach_you_and_escalation_still_runs() -> None:
    fake = FakeCrm()
    fake.on_step["first_contact_task"] = lambda f: setattr(f, "lead_stage", "contact_attempt")

    assert await _run(fake, LeadJourneyWorkflow, ["lead-ca"]) == "stale"
    keys = fake.keys()
    assert "enter:contact_attempt#1:email" in keys and "enter:contact_attempt#1:whatsapp" in keys
    # The rep acted: no "not contacted yet" reminder and no duplicate customer chaser...
    assert "rep_reminder:task" not in keys and "customer_followup:email" not in keys
    # ...but a lead still unreached after 4 business days goes to the manager.
    assert "manager_escalation:task" in keys


async def test_postponed_meeting_sends_reschedule_message_once() -> None:
    meeting = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0)
    fake = FakeCrm()
    fake.on_step["first_contact_task"] = lambda f: (setattr(f, "lead_stage", "meeting"), setattr(f, "meeting_at", meeting.isoformat()))
    fake.on_step[f"meeting_comment:{meeting.isoformat()}"] = lambda f: setattr(f, "lead_stage", "meeting_reschedule")

    await _run(fake, LeadJourneyWorkflow, ["lead-rs"])
    keys = fake.keys()
    assert keys.count("enter:meeting_reschedule#1:email") == 1
    assert "enter:meeting_reschedule#1:whatsapp" in keys
    assert not any(k.startswith(("meeting_reminder", "meeting_warmup")) for k in keys)


async def test_meeting_warmup_goes_48h_before_then_reminders() -> None:
    meeting = (datetime.now(UTC) + timedelta(days=4)).replace(microsecond=0)
    fake = FakeCrm()
    fake.on_step["first_contact_task"] = lambda f: (setattr(f, "lead_stage", "meeting"), setattr(f, "meeting_at", meeting.isoformat()))
    fake.on_step[f"meeting_reminder_1h:{meeting.isoformat()}:whatsapp"] = lambda f: setattr(f, "lead_stage", "converted")

    assert await _run(fake, LeadJourneyWorkflow, ["lead-wu"]) == "converted"
    m = meeting.isoformat()
    assert abs(fake.at(f"meeting_warmup:{m}:email") - (meeting - timedelta(hours=48))) < timedelta(minutes=1)
    order = [k for k in fake.keys() if m in k and (k.endswith(":email") or k == f"meeting_confirmed:{m}")]
    assert order == [
        f"meeting_confirmed:{m}",
        f"meeting_warmup:{m}:email",
        f"meeting_reminder_24h:{m}:email",
        f"meeting_reminder_1h:{m}:email",
    ]


async def test_retarget_or_not_a_lead_hands_over_to_sendpulse_nurture() -> None:
    fake = FakeCrm()
    fake.on_step["first_contact_task"] = lambda f: setattr(f, "lead_stage", "nurture")

    assert await _run(fake, LeadJourneyWorkflow, ["lead-nu"]) == "nurture"
    steps = {key: action for key, action, _ in fake.steps}
    assert steps.get("nurture_subscribe") == "nurture"
    assert "customer_followup:email" not in steps


# ------------------------------------------------------------------ stage map messages (deal)


async def test_meeting_held_thanks_then_objection_content() -> None:
    fake = FakeCrm(deal_stage="meeting_held")
    fake.on_step["objection_content#1:whatsapp"] = lambda f: setattr(f, "deal_stage", "won")
    fake.on_step["review_request#1:whatsapp"] = lambda f: None

    assert await _run(fake, DealJourneyWorkflow, [910, None]) == "won"
    keys = fake.keys()
    assert keys[:2] == ["enter:meeting_held#1:email", "enter:meeting_held#1:whatsapp"]
    calendar = BusinessCalendar()
    assert abs(fake.at("objection_content#1:email") - calendar.add_business_days(fake.at(keys[0]), 2)) < timedelta(minutes=1)


async def test_hesitant_funnel_runs_in_order_with_rep_task_on_offer() -> None:
    fake = FakeCrm(deal_stage="hesitant")
    fake.on_step["hesitant_offer#1:task"] = lambda f: setattr(f, "deal_stage", "lost")

    assert await _run(fake, DealJourneyWorkflow, [911, None]) == "lost"
    emails = [k for k in fake.keys() if k.endswith(":email")]
    assert emails[:4] == [
        "enter:hesitant#1:email",
        "hesitant_free_product#1:email",
        "hesitant_case_study#1:email",
        "hesitant_offer#1:email",
    ]
    assert "hesitant_offer#1:task" in fake.keys()


async def test_won_sends_onboarding_then_review_request_after_21_days_even_in_customer_success() -> None:
    fake = FakeCrm(deal_stage="won")
    fake.on_step["enter:won#1:comment"] = lambda f: setattr(f, "deal_stage", None)  # moved to Customer Success

    assert await _run(fake, DealJourneyWorkflow, [912, None]) == "won"
    keys = fake.keys()
    assert "enter:won#1:email" in keys and "review_request#1:email" in keys
    assert abs(fake.at("review_request#1:email") - fake.at("enter:won#1:email") - timedelta(days=21)) < timedelta(minutes=1)


async def test_lost_subscribes_to_nurture_and_recontacts_after_90_days_only_if_still_lost() -> None:
    fake = FakeCrm(deal_stage="lost")
    assert await _run(fake, DealJourneyWorkflow, [913, None]) == "lost"
    keys = fake.keys()
    assert "enter:lost#1:nurture" in keys
    assert {"lost_recontact#1:email", "lost_recontact#1:whatsapp", "lost_recontact#1:task"} <= set(keys)
    assert abs(fake.at("lost_recontact#1:email") - fake.at("enter:lost#1:nurture") - timedelta(days=90)) < timedelta(minutes=1)

    reopened = FakeCrm(deal_stage="lost")
    reopened.on_step["enter:lost#1:comment"] = lambda f: setattr(f, "deal_stage", "negotiation")
    await _run(reopened, DealJourneyWorkflow, [914, None])
    assert "lost_recontact#1:email" not in reopened.keys()
    assert "enter:negotiation#1:task" in reopened.keys()


# ------------------------------------------------------------------ WhatsApp replies


async def test_lead_reply_on_whatsapp_stops_customer_chasers_but_not_rep_tasks() -> None:
    fake = FakeCrm()

    async def drive(handle) -> None:
        await handle.signal(LeadJourneyWorkflow.customer_replied)

    assert await _run(fake, LeadJourneyWorkflow, ["lead-reply"], drive) == "stale"
    keys = fake.keys()
    assert "welcome_whatsapp" in keys  # onboarding is not a chaser
    assert "customer_followup:email" not in keys and "customer_followup:whatsapp" not in keys
    assert "rep_reminder:task" in keys and "manager_escalation:task" in keys


async def test_deal_reply_stops_the_hesitant_funnel_messages_but_keeps_the_rep_task() -> None:
    fake = FakeCrm(deal_stage="hesitant")
    fake.on_step["hesitant_offer#1:task"] = lambda f: setattr(f, "deal_stage", "lost")

    async def drive(handle) -> None:
        # The customer answers the stage-entry message.
        for _ in range(100):
            if "enter:hesitant#1:whatsapp" in fake.keys():
                break
            await asyncio.sleep(0.02)
        await handle.signal(DealJourneyWorkflow.customer_replied)

    assert await _run(fake, DealJourneyWorkflow, [915, None], drive) == "lost"
    keys = fake.keys()
    assert "enter:hesitant#1:email" in keys and "enter:hesitant#1:whatsapp" in keys
    assert not any(k.startswith(("hesitant_free_product#1:", "hesitant_case_study#1:")) for k in keys)
    assert "hesitant_offer#1:email" not in keys and "hesitant_offer#1:task" in keys
    # The lost stage was entered after the reply: its 90-day re-contact still runs.
    assert "lost_recontact#1:email" in keys


async def test_moved_meeting_uses_the_moved_template_flag() -> None:
    fake = FakeCrm()
    first = (datetime.now(UTC) + timedelta(days=10)).replace(microsecond=0).isoformat()
    second = (datetime.now(UTC) + timedelta(days=12)).replace(microsecond=0).isoformat()
    fake.meeting_at = first
    params: dict[str, dict] = {}
    original = fake.activities

    def activities() -> list:
        acts = original()

        @activity.defn(name="crm_step")
        async def crm_step(cmd: dict) -> dict:
            params[cmd["step_key"]] = cmd["params"]
            fake.steps.append((cmd["step_key"], cmd["action"], activity.info().current_attempt_scheduled_time))
            if cmd["step_key"] == f"meeting_confirmed_wa:{first}":
                fake.meeting_at = second
            if cmd["step_key"].startswith("meeting_reminder_1h"):
                fake.lead_stage = "junk"
            return {"status": "succeeded", "ref": None}

        return [a for a in acts if a.__name__ != "crm_step"] + [crm_step]

    fake.activities = activities  # type: ignore[method-assign]

    async def drive(handle) -> None:
        await asyncio.sleep(0.5)
        await handle.signal(LeadJourneyWorkflow.bitrix_changed)

    await _run(fake, LeadJourneyWorkflow, ["lead-moved"], drive)
    assert params[f"meeting_confirmed_wa:{first}"]["moved"] is False
    assert params[f"meeting_confirmed_wa:{second}"]["moved"] is True
    assert params[f"meeting_confirmed_wa:{second}"]["meeting_at"] == second
