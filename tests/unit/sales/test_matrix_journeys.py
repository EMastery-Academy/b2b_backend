"""Sales Academy automation matrix (automations.txt §7) on Temporal's time-skipping server.

Each test drives a lead or deal like the sales rep would and checks *which* matrix rows ran
and *when*, against the timings in ``domain/automation_matrix.py``.

Every scenario runs twice: on the fixed sequences (customers who started before the editable
journeys) and on the built-in graphs of ``domain/journey_flows.py``. Same assertions, so releasing the
visual builder changes nothing a customer sees. ``_fixed_key`` translates a graph step to the key the
fixed path uses.
"""

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from temporalio import activity
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.modules.sales.domain.automation_matrix import (
    MATRIX,
    MATRIX_EMAILS,
    MATRIX_WHATSAPP,
    SEQUENCES,
    Sequence,
    Tag,
    sequence_ref,
)
from app.modules.sales.domain.journey_flows import default_graph, journey_workflow_id
from app.modules.sales.domain.no_answer import NoAnswerRules
from app.modules.sales.domain.policies import BusinessCalendar
from app.modules.sales.domain.whatsapp_catalog import CATALOG
from app.modules.messaging.infrastructure.b2b_emails import MESSAGES
from app.modules.sales.workflows.deal_workflow import DealJourneyWorkflow
from app.modules.sales.workflows.journey_flow_workflow import JourneyFlowWorkflow
from app.modules.sales.workflows.lead_workflow import LeadJourneyWorkflow
from app.modules.sales.workflows.nurture_workflow import NurtureWorkflow, nurture_workflow_id
from app.modules.sales.workflows.sequence_workflow import HesitantSequenceWorkflow, sequence_workflow_id

pytestmark = pytest.mark.anyio
TOL = timedelta(minutes=1)
LADDER = NoAnswerRules(statuses=("UC_NOANS1", "UC_NOANS2", "UC_NOANS3"), nurture_status="UC_NURTURE")


FLOWS = False


@pytest.fixture(autouse=True, params=["fixed", "graphs"])
def mode(request):
    """Run the scenario on the fixed sequences, then on the built-in graphs."""
    global FLOWS
    FLOWS = request.param == "graphs"
    yield request.param
    FLOWS = False


RUNGS = {"no_answer_2": "UC_NOANS2", "no_answer_3": "UC_NOANS3", "nurture": "UC_NURTURE"}
_KEYS = {"r01-email-tag": "r01:tag", "r01-email": "welcome_email", "r02-whatsapp": "welcome_whatsapp",
         "nurture-note": "nurture:comment", "nurture-start": "nurture:start", "n1": "r13:nurture_1",
         "n2": "r13:nurture_2", "n3": "r13:nurture_3", "journey:registered": "seq:nobooking"}


def _fixed_key(cmd: dict) -> str:
    """The step key the fixed path uses for what this graph step does."""
    key, wid, params = cmd["step_key"], cmd["workflow_id"], cmd.get("params") or {}
    if key.startswith("journey:noshow"):
        return key.replace("journey:", "seq:")
    if key.startswith("enter:") and key.endswith(":journey"):
        return key.removesuffix("journey") + "seq"
    if wid.startswith("crm-journey-meeting"):
        m = params.get("meeting_at")
        return {"r03-email-tag": "r03:tag", "r03-email": f"meeting_confirmed:{m}", "note": f"meeting_comment:{m}",
                "r04-moved": f"meeting_confirmed_wa:{m}", "r04-whatsapp": f"meeting_confirmed_wa:{m}"}.get(
                    key, f"{key.replace('-', ':')}:{m}")
    if wid.startswith("crm-journey-attended") and key in ("once:tag", "r08-email", "r09-whatsapp"):
        if cmd["entity"] == "deal":
            return f"enter:meeting_held#1:{'tag' if key == 'once:tag' else key.replace('-', ':')}"
        return f"{key.replace('-', ':')}:{params.get('meeting_at')}"
    if wid.startswith("crm-journey-quote") and key.startswith("r14"):
        return "enter:proposal#1:tag" if key.endswith("tag") else "enter:proposal#1:email"
    if wid.startswith("crm-journey-won"):
        return "enter:won#1:tag" if key == "once:tag" else f"enter:won#1:{key}"
    if wid.startswith("crm-journey-no_answer"):
        return "no_answer:tag" if key == "tag" else f"no_answer:{key}"
    return _KEYS.get(key, key.replace("-tag", ":tag"))


class Portal:
    """Bitrix as the journeys see it + every guarded step (shared by lead, deal and nurture)."""

    def __init__(self, *, lead_stage: str = "new", deal_stage: str = "new", scale: float = 1.0) -> None:
        self.lead_stage = lead_stage
        self.deal_stage = deal_stage
        self.meeting_at: str | None = None
        self.missed = False
        self.scale = scale
        self.tags: set[str] = set()
        self.steps: list[tuple[str, str, dict, datetime]] = []  # (key, action, params, when)
        self.done: set[tuple[str, str]] = set()
        self.on_step: dict = {}
        self.moved_at: str | None = None  # deal MOVED_TIME
        self.nurture = None  # handle of the started NurtureWorkflow
        self.nurture_args: list = []
        self.sequences: dict[str, object] = {}  # workflow id -> handle of a HesitantSequenceWorkflow
        self.replied = False  # the gate sees a customer reply (WhatsApp poller / replied field)
        self.unsubscribed = False
        self.runs: dict[str, tuple[str, str | None]] = {}  # journey run -> (status, why it stopped)
        self.throttle_rows: set[str] = set()  # rows whose first gate answers "one WhatsApp a day"
        self.gates: list[tuple[str, str, str | None]] = []  # (sequence, row, stop)
        self.status_id: str | None = None  # raw CRM status (the no-answer ladder keys off it)

    def keys(self) -> list[str]:
        return [key for key, _, _, _ in self.steps]

    def at(self, key: str) -> datetime:
        return next(when for k, _, _, when in self.steps if k == key)

    def sent(self, action: str) -> list[str]:
        return [params.get("template") for _, a, params, _ in self.steps if a == action]

    async def wake(self) -> None:
        """What Bitrix's outbound webhook does after a rep edit: wake the journey under test."""
        await self.client.get_workflow_handle(self.main_id).signal("bitrix_changed")

    def then_wake(self, **changes):
        """A step hook that changes the portal like the rep would, then wakes the journey."""
        async def hook(p: "Portal") -> None:
            for name, value in changes.items():
                setattr(p, name, value)
            await p.wake()
        return hook

    def book(self, when: datetime) -> None:
        self.meeting_at, self.lead_stage, self.missed = when.isoformat(), "meeting", False

    def activities(self) -> list:
        portal = self
        config = {"matrix_only": True, "time_scale": portal.scale, "meeting_minutes": 30, "journey_flows": FLOWS}

        async def start_journey(cmd: dict, params: dict) -> str:
            """activities._start_journey with the built-in graphs."""
            if params.get("replaces"):
                with contextlib.suppress(RPCError):  # already finished
                    await portal.client.get_workflow_handle(params["replaces"]).signal("cancel")
            deal = cmd["entity"] == "deal"
            spec = {"journey": params["journey"], "version": 0, "graph": default_graph(params["journey"]),
                    "lead_id": cmd.get("lead_id") or "lead-1", "bitrix_lead_id": None if deal else cmd["bitrix_id"],
                    "deal_id": cmd["bitrix_id"] if deal else None, "entity": cmd["entity"],
                    "anchor": params.get("anchor") or datetime.now(UTC).isoformat(), "time_scale": portal.scale,
                    "meeting_minutes": 30, **{k: v for k, v in params.items() if k != "anchor"}}
            if "anchor" not in params:
                spec["anchor"] = activity.info().current_attempt_scheduled_time.isoformat()
            wid = journey_workflow_id(spec["journey"], lead_id=spec["lead_id"], deal_id=spec["deal_id"], ref=spec.get("ref"))
            try:
                handle = await portal.client.start_workflow(JourneyFlowWorkflow.run, spec, id=wid, task_queue=portal.queue)
            except WorkflowAlreadyStartedError:
                return wid
            if spec["journey"] == "nurture":
                portal.nurture = handle
            else:
                portal.sequences[wid] = handle
            return wid

        @activity.defn(name="crm_load_lead")
        async def crm_load_lead(lead_id: str) -> dict:
            return {"lead_id": lead_id, "bitrix_lead_id": 9000001, "created": True, "stage": portal.lead_stage,
                    "status_id": "NEW", "assigned_user_id": 14, "has_email": True, **config}

        @activity.defn(name="crm_sync_lead")
        async def crm_sync_lead(lead_id: str) -> dict:
            snapshot = {"stage": portal.lead_stage, "status_id": portal.status_id or "X",
                        "meeting_at": portal.meeting_at, "missed": portal.missed}
            ladder = LADDER.snapshot(portal.status_id)
            if ladder is not None:
                snapshot["no_answer"] = ladder
            return snapshot

        @activity.defn(name="crm_lead_converted")
        async def crm_lead_converted(lead_id: str) -> int | None:
            return 9000002

        @activity.defn(name="crm_finish_execution")
        async def crm_finish_execution(workflow_id: str, kind: str, status: str, step: str) -> None:
            return None

        @activity.defn(name="crm_mark_execution")
        async def crm_mark_execution(workflow_id: str, kind: str, values: dict) -> None:
            return None

        @activity.defn(name="crm_sync_deal")
        async def crm_sync_deal(bitrix_deal_id: int) -> dict:
            return {"exists": True, "tracked": True, "stage": portal.deal_stage, "stage_id": "X", "meeting_at": None,
                    "proposal_url": "https://example.com/proposal.pdf", "loss_reason": None, "lead_id": "lead-1",
                    "meeting_field": None, "loss_field": None, "stage_moved_at": portal.moved_at, **config}

        @activity.defn(name="crm_step")
        async def crm_step(cmd: dict) -> dict:
            marker = (cmd["workflow_id"], cmd["step_key"])
            if marker in portal.done:
                return {"status": "already", "ref": None}
            portal.done.add(marker)
            params = cmd.get("params") or {}
            when = activity.info().current_attempt_scheduled_time
            key = cmd["step_key"]
            if FLOWS:
                key = _fixed_key(cmd)
                if cmd["action"] == "move_lead_status":
                    params = {**params, "to": RUNGS[params["rung"]]}
            portal.steps.append((key, cmd["action"], params, when))
            result = {"status": "succeeded", "ref": "ref"}
            if cmd["action"] == "tag":
                if params["tag"] in portal.tags:
                    result = {"status": "skipped", "ref": None, "detail": "already_tagged"}
                portal.tags.add(params["tag"])
            if cmd["action"] == "move_lead_status":
                # activities._move_lead_status: only while the lead still sits where the journey saw it
                if portal.status_id != params["expect"] or portal.replied or portal.meeting_at:
                    result = {"status": "skipped", "ref": None, "detail": "status_changed"}
                else:
                    portal.status_id = params["to"]
                    portal.lead_stage = "nurture" if params["to"] == LADDER.nurture_status else "no_answer"
                    if FLOWS:
                        await portal.wake()  # as activities._move_lead_status does
            if cmd["action"] == "start_sequence":
                deal = cmd["entity"] == "deal"
                spec = {
                    "sequence": params["sequence"],
                    "lead_id": cmd.get("lead_id") or "lead-1",
                    "bitrix_lead_id": None if deal else cmd["bitrix_id"],
                    "deal_id": cmd["bitrix_id"] if deal else None,
                    "anchor": params["anchor"],
                    "time_scale": portal.scale,
                    "ref": params.get("ref"),
                }
                wid = sequence_workflow_id(spec["sequence"], lead_id=spec["lead_id"], deal_id=spec["deal_id"],
                                           ref=spec["ref"])
                if wid not in portal.sequences:
                    portal.sequences[wid] = await portal.client.start_workflow(
                        HesitantSequenceWorkflow.run, spec, id=wid, task_queue=portal.queue
                    )
            if cmd["action"] == "start_journey":
                if params["journey"] == "nurture":
                    portal.nurture_args.append((cmd.get("lead_id"), params["first_delay_seconds"]))
                result["ref"] = await start_journey(cmd, params)
            hook = portal.on_step.get(key)
            if hook:
                outcome = hook(portal)
                if asyncio.iscoroutine(outcome):
                    await outcome
            return result

        @activity.defn(name="crm_start_nurture")
        async def crm_start_nurture(lead_id: str, bitrix_lead_id: int, time_scale: float,
                                    first_delay_seconds: float = 0.0) -> str:
            portal.nurture_args.append((lead_id, first_delay_seconds))
            if FLOWS:
                return await start_journey({"entity": "lead", "bitrix_id": bitrix_lead_id, "lead_id": lead_id},
                                           {"journey": "nurture", "first_delay_seconds": first_delay_seconds})
            try:
                portal.nurture = await portal.client.start_workflow(
                    NurtureWorkflow.run, args=[lead_id, bitrix_lead_id, time_scale, first_delay_seconds],
                    id=nurture_workflow_id(lead_id), task_queue=portal.queue,
                )
            except WorkflowAlreadyStartedError:
                pass
            return nurture_workflow_id(lead_id)

        @activity.defn(name="crm_journey_gate")
        async def crm_journey_gate(cmd: dict) -> dict:
            if cmd["journey"] == "meeting":
                return {} if portal.meeting_at == cmd["meeting_at"] else {"stop": "meeting_changed"}
            if not cmd["followup"]:
                return {"stop": "missed"} if portal.missed else {}
            if cmd["journey"] == "no_answer" and (portal.status_id != cmd["status"] or portal.replied):
                return {"stop": "status_changed"}
            now = activity.info().current_attempt_scheduled_time
            if cmd["journey"] == "nurture" and portal.meeting_at and datetime.fromisoformat(portal.meeting_at) > now:
                return {"stop": "meeting_booked"}
            return await crm_sequence_gate(cmd)

        @activity.defn(name="crm_journey_run")
        async def crm_journey_run(cmd: dict) -> None:
            portal.runs[cmd["workflow_id"]] = (cmd["status"], cmd.get("detail"))

        @activity.defn(name="crm_sequence_gate")
        async def crm_sequence_gate(cmd: dict) -> dict:
            """The real stop rules (activities._gate_reason) over the portal state."""
            sequence, row = cmd["sequence"], cmd["row"]
            stop = None
            if portal.unsubscribed:
                stop = "unsubscribed"
            elif portal.replied:
                stop = "replied"
            elif sequence == "nobooking" and portal.meeting_at:
                stop = "booked"
            elif sequence == "nobooking" and portal.lead_stage not in ("new", "contact_attempt", "no_answer"):
                stop = f"stage:{portal.lead_stage}"
            elif sequence == "noshow" and (not portal.missed or portal.lead_stage in ("converted", "attended")):
                stop = "left_missed"
            elif sequence == "noshow" and portal.meeting_at and sequence_ref(portal.meeting_at) != cmd.get("ref"):
                stop = "rebooked"
            elif sequence == "attended_quiet" and portal.deal_stage in ("proposal", "negotiation", "won", "lost"):
                stop = f"deal:{portal.deal_stage}"
            elif sequence == "quote" and portal.deal_stage != "proposal":
                stop = f"deal:{portal.deal_stage}"
            portal.gates.append((sequence, row, stop))
            if stop:
                return {"stop": stop}
            if row in portal.throttle_rows:
                portal.throttle_rows.discard(row)
                tomorrow = activity.info().current_attempt_scheduled_time + timedelta(days=1)
                return {"wait_until": tomorrow.isoformat()}
            return {}

        return [crm_load_lead, crm_sync_lead, crm_lead_converted, crm_finish_execution, crm_mark_execution,
                crm_sync_deal, crm_step, crm_start_nurture, crm_sequence_gate, crm_journey_gate, crm_journey_run]


async def _run(portal: Portal, workflow_cls, args: list, drive=None):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"crm-matrix-{uuid.uuid4()}"
        portal.client, portal.queue = env.client, queue
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[LeadJourneyWorkflow, DealJourneyWorkflow, NurtureWorkflow, HesitantSequenceWorkflow,
                       JourneyFlowWorkflow],
            activities=portal.activities(),
        ):
            portal.main_id = f"crm-{uuid.uuid4()}"
            handle = await env.client.start_workflow(workflow_cls.run, args=args, id=portal.main_id, task_queue=queue)
            if drive is not None:
                await drive(handle)
            result = await handle.result()
            # Sequences and the nurture series outlive the journey that started them.
            while any(not getattr(h, "_done", False) for h in portal.sequences.values()):
                for h in list(portal.sequences.values()):
                    h.outcome = await h.result()
                    h._done = True
            if portal.nurture is not None:
                await portal.nurture.result()
            return result


def _meeting_in(days: int) -> datetime:
    return (datetime.now(UTC) + timedelta(days=days)).replace(second=0, microsecond=0)


# ------------------------------------------------------------------ the table itself


def test_matrix_matches_automations_txt() -> None:
    rows = sorted({r.row for r in MATRIX})
    assert rows == list(range(1, 21))
    timing = {(r.row, r.channel): r.offset for r in MATRIX if r.row != 13}
    assert timing[(5, "email")] == timedelta(hours=24)
    assert timing[(6, "whatsapp")] == timedelta(hours=3)
    assert timing[(7, "whatsapp")] == timedelta(minutes=15)
    assert timing[(8, "email")] == timing[(9, "whatsapp")] == timedelta(hours=1)
    assert timing[(10, "email")] == timedelta(hours=24)
    assert timing[(11, "whatsapp")] == timedelta(days=3)
    assert timing[(12, "action")] == timedelta(days=7)
    assert [r.offset for r in MATRIX if r.row == 13] == [timedelta(0), timedelta(days=7), timedelta(days=14)]
    assert timing[(15, "whatsapp")] == timedelta(days=2)
    assert timing[(16, "email")] == timedelta(days=5)
    assert timing[(17, "whatsapp")] == timedelta(days=10)
    tags = {r.row: r.tag for r in MATRIX if r.tag}
    assert tags == {1: Tag.REGISTERED, 3: Tag.BOOKED, 8: Tag.ATTENDED, 10: Tag.NOSHOW, 12: Tag.NURTURE,
                    14: Tag.QUOTE, 18: Tag.WON}


def test_every_matrix_message_has_copy() -> None:
    assert set(MATRIX_EMAILS) <= set(MESSAGES)
    assert set(MATRIX_WHATSAPP) <= set(CATALOG)


CAL = BusinessCalendar()


def _due(anchor: datetime, offset: timedelta) -> datetime:
    """When a sequence row fires (calendar time pulled into the KSA sending window)."""
    return CAL.next_open(anchor + offset)


def _rows(sequence: Sequence) -> list[str]:
    return [row.step for row in SEQUENCES[sequence]]


def _stops(portal: Portal, sequence: str) -> list[str]:
    return [stop for seq, _, stop in portal.gates if seq == sequence and stop]


# ------------------------------------------------------------------ the table itself


def test_matrix_matches_automation_scripts() -> None:
    rows = sorted({r.row for r in MATRIX})
    assert rows == list(range(1, 21))
    timing = {(r.row, r.channel): r.offset for r in MATRIX if r.row != 13}
    assert timing[(5, "email")] == timedelta(hours=24)
    assert timing[(6, "whatsapp")] == timedelta(hours=3)
    assert timing[(7, "whatsapp")] == timedelta(minutes=15)
    assert timing[(8, "email")] == timing[(9, "whatsapp")] == timedelta(hours=1)
    assert [r.offset for r in MATRIX if r.row == 13] == [timedelta(0), timedelta(days=7), timedelta(days=14)]
    # Track 2 (المسار الثاني) — the doc's 20-row hand-off matrix.
    offsets = {seq: [(r.channel, r.offset) for r in rows] for seq, rows in SEQUENCES.items()}
    d, h = (lambda n: timedelta(days=n)), (lambda n: timedelta(hours=n))
    wa, em = "whatsapp", "email"
    assert offsets[Sequence.NO_BOOKING] == [(wa, h(4)), (em, d(1)), (wa, d(3)), (em, d(5)), (wa, d(7)), (em, d(10))]
    assert offsets[Sequence.NOSHOW] == [(wa, timedelta(0)), (em, h(24)), (wa, d(3)), (em, d(7))]
    assert offsets[Sequence.ATTENDED_QUIET] == [(wa, d(3)), (em, d(5)), (wa, d(8)), (em, d(12))]
    assert offsets[Sequence.QUOTE] == [(wa, h(1)), (wa, d(2)), (em, d(5)), (wa, d(10)), (em, d(15))]
    first_tags = {seq: rows[0].tag or rows[1].tag for seq, rows in SEQUENCES.items()}
    assert first_tags == {Sequence.NO_BOOKING: Tag.NO_BOOKING, Sequence.NOSHOW: Tag.NOSHOW,
                          Sequence.ATTENDED_QUIET: Tag.ATTENDED_QUIET, Sequence.QUOTE: Tag.QUOTE_QUIET}
    # Track-1 step keys are what prod's step log already holds: they must never change.
    assert [r.step for r in MATRIX if r.row in (5, 6, 7)] == ["r05:email", "r06:whatsapp", "r07:whatsapp"]
    # Only the quote's +1h WhatsApp (track 1) skips the one-WhatsApp-a-day rule.
    assert [r.step for rows in SEQUENCES.values() for r in rows if r.channel == wa and not r.throttled] == ["qq0"]


# ------------------------------------------------------------------ track 1: lead


async def test_registered_booked_reminders_then_attended_thanks_an_hour_after_the_meeting() -> None:
    meeting = _meeting_in(3)
    m = meeting.isoformat()
    portal = Portal()
    portal.on_step["first_contact_task"] = lambda p: p.book(meeting)
    portal.on_step[f"r07:whatsapp:{m}"] = lambda p: setattr(p, "lead_stage", "attended")

    def converted_with_quote(p: Portal) -> None:
        p.lead_stage, p.deal_stage = "converted", "proposal"

    portal.on_step[f"r08:email:{m}"] = converted_with_quote

    assert await _run(portal, LeadJourneyWorkflow, ["lead-1"]) == "converted"

    assert portal.sent("email")[:1] == ["lead_welcome"] and "sa_welcome" in portal.sent("whatsapp")
    assert "meeting_confirmed" in portal.sent("email") and "sa_booked_card" in portal.sent("whatsapp")
    assert abs(portal.at(f"r05:email:{m}") - (meeting - timedelta(hours=24))) < TOL
    assert abs(portal.at(f"r06:whatsapp:{m}") - (meeting - timedelta(hours=3))) < TOL
    assert abs(portal.at(f"r07:whatsapp:{m}") - (meeting - timedelta(minutes=15))) < TOL
    end = meeting + timedelta(minutes=30)
    assert abs(portal.at(f"r08:email:{m}") - (end + timedelta(hours=1))) < TOL
    assert f"r09:whatsapp:{m}" in portal.keys()
    assert portal.tags == {"SA-Registered", "SA-Booked", "SA-Attended"}
    # Sequence A stopped at its first check (booked); sequence C at its first (the quote went out).
    assert _stops(portal, "nobooking") == ["booked"] and _stops(portal, "attended_quiet") == ["deal:proposal"]
    assert not {"nb1", "aq1"} & set(portal.keys())
    assert not {"lead_followup", "meeting_warmup", "meeting_reminder"} & set(portal.sent("email"))
    assert f"attendance_check:{m}" not in portal.keys()


async def test_time_scale_shrinks_every_delay_for_live_demos() -> None:
    meeting = _meeting_in(1)
    portal = Portal(scale=60)
    portal.on_step["first_contact_task"] = lambda p: p.book(meeting)
    portal.on_step[f"r07:whatsapp:{meeting.isoformat()}"] = lambda p: setattr(p, "lead_stage", "converted")

    await _run(portal, LeadJourneyWorkflow, ["lead-6"])
    m = meeting.isoformat()
    assert abs(portal.at(f"r05:email:{m}") - (meeting - timedelta(minutes=24))) < TOL
    assert abs(portal.at(f"r06:whatsapp:{m}") - (meeting - timedelta(minutes=3))) < TOL


# ------------------------------------------------------------------ A) registered, no booking


async def test_no_booking_sequence_runs_to_nurture_a_week_after_its_closing_email() -> None:
    portal = Portal()
    # The rep's first call ("Call attempts") does not end the sequence.
    portal.on_step["nb2"] = lambda p: setattr(p, "lead_stage", "contact_attempt")

    await _run(portal, LeadJourneyWorkflow, ["lead-a1"])

    start = portal.at("seq:nobooking")
    assert [k for k in portal.keys() if k in _rows(Sequence.NO_BOOKING)] == _rows(Sequence.NO_BOOKING)
    assert abs(portal.at("nb1") - _due(start, timedelta(hours=4))) < TOL
    assert abs(portal.at("nb2") - _due(start, timedelta(days=1))) < TOL
    assert abs(portal.at("nb6") - _due(start, timedelta(days=10))) < TOL
    assert portal.sent("email")[1:4] == ["nobooking_d1", "nobooking_video_d5", "nobooking_close_d10"]
    assert {"SA-Registered", "SA-NoBooking", "SA-Nurture"} <= portal.tags
    assert portal.nurture_args == [("lead-a1", timedelta(days=7).total_seconds())]
    assert abs(portal.at("r13:nurture_1") - (portal.at("nurture:tag") + timedelta(days=7))) < TOL


async def test_no_booking_sequence_stops_on_a_reply() -> None:
    portal = Portal()
    portal.on_step["nb2"] = lambda p: setattr(p, "replied", True)  # e.g. the WhatsApp reply poller saw an answer

    await _run(portal, LeadJourneyWorkflow, ["lead-a2"])
    assert "nb2" in portal.keys() and "nb3" not in portal.keys() and "nurture:tag" not in portal.keys()
    assert _stops(portal, "nobooking") == ["replied"] and portal.nurture is None


async def test_no_booking_sequence_stops_on_unsubscribe_and_qualified_stage() -> None:
    portal = Portal()
    portal.on_step["nb1"] = lambda p: setattr(p, "unsubscribed", True)
    await _run(portal, LeadJourneyWorkflow, ["lead-a3"])
    assert _stops(portal, "nobooking") == ["unsubscribed"] and "nb2" not in portal.keys()

    portal = Portal()
    portal.on_step["nb1"] = lambda p: setattr(p, "lead_stage", "qualified")
    await _run(portal, LeadJourneyWorkflow, ["lead-a4"])
    assert _stops(portal, "nobooking") == ["stage:qualified"]


async def test_one_whatsapp_a_day_defers_a_row_to_the_next_day() -> None:
    portal = Portal()
    portal.throttle_rows.add("nb3")  # the customer already got a WhatsApp that day
    portal.on_step["nb3"] = lambda p: setattr(p, "replied", True)

    await _run(portal, LeadJourneyWorkflow, ["lead-a5"])
    start = portal.at("seq:nobooking")
    assert abs(portal.at("nb3") - (_due(start, timedelta(days=3)) + timedelta(days=1))) < TOL


# ------------------------------------------------------------------ B) no-show


def _missed(p: Portal) -> None:
    p.lead_stage, p.missed = "meeting_reschedule", True


async def test_unmarked_meeting_asks_the_rep_then_no_show_sequence_and_nurture() -> None:
    meeting = _meeting_in(2)
    m = meeting.isoformat()
    portal = Portal()
    portal.on_step["first_contact_task"] = lambda p: p.book(meeting)
    portal.on_step[f"attendance_check:{m}"] = _missed  # the rep answers the task: did not attend

    assert await _run(portal, LeadJourneyWorkflow, ["lead-2"]) == "stale"

    check = portal.at(f"attendance_check:{m}")
    assert abs(check - (meeting + timedelta(minutes=30))) < TOL  # v2: at the meeting end
    anchor = portal.at(f"seq:noshow:{sequence_ref(m)}")
    assert abs(portal.at("ns1") - _due(anchor, timedelta(0))) < TOL
    assert abs(portal.at("ns2") - _due(anchor, timedelta(hours=24))) < TOL
    assert abs(portal.at("ns3") - _due(anchor, timedelta(days=3))) < TOL
    assert abs(portal.at("ns4") - _due(anchor, timedelta(days=7))) < TOL
    assert [w for w in portal.sent("whatsapp") if w.startswith("sa_noshow")] == ["sa_noshow_30m", "sa_noshow_rebook"]
    assert ["noshow_reschedule", "noshow_video_w1"] == [e for e in portal.sent("email") if e.startswith("noshow")]
    assert abs(portal.at("r13:nurture_1") - (portal.at("nurture:tag") + timedelta(days=7))) < TOL
    assert {"SA-NoShow", "SA-Nurture"} <= portal.tags and "SA-Attended" not in portal.tags
    assert not [k for k in portal.keys() if k.startswith(("r10:", "r11:", "nurture_tag:noshow"))]  # v1 rows are off


async def test_rebooking_during_no_show_cancels_the_rest_and_confirms_the_new_meeting() -> None:
    meeting, again = _meeting_in(2), _meeting_in(6)
    m, n = meeting.isoformat(), again.isoformat()
    portal = Portal()
    portal.on_step["first_contact_task"] = lambda p: p.book(meeting)
    portal.on_step[f"attendance_check:{m}"] = _missed
    portal.on_step[f"r07:whatsapp:{n}"] = portal.then_wake(lead_stage="junk")
    # The rep sets a new date; the status still says "Meeting Missed".
    portal.on_step["ns2"] = portal.then_wake(meeting_at=n)

    assert await _run(portal, LeadJourneyWorkflow, ["lead-3"]) == "junk"
    assert "ns3" not in portal.keys() and "nurture:tag" not in portal.keys()
    assert _stops(portal, "noshow") == ["rebooked"]
    assert f"meeting_confirmed:{n}" in portal.keys()
    assert abs(portal.at(f"r06:whatsapp:{n}") - (again - timedelta(hours=3))) < TOL


# ------------------------------------------------------------------ nurture


async def test_retarget_goes_straight_to_nurture() -> None:
    portal = Portal()
    portal.on_step["first_contact_task"] = lambda p: setattr(p, "lead_stage", "nurture")

    assert await _run(portal, LeadJourneyWorkflow, ["lead-4"]) == "nurture"
    assert "SA-Nurture" in portal.tags
    assert [k for k in portal.keys() if k.startswith("r13:")] == ["r13:nurture_1", "r13:nurture_2", "r13:nurture_3"]
    assert portal.nurture_args == [("lead-4", 0.0)]
    assert _stops(portal, "nobooking") == ["stage:nurture"]
    assert "nurture_subscribe" not in portal.keys()  # the legacy newsletter-only path is off


async def test_nurture_stops_when_the_customer_books_again_or_replies() -> None:
    portal = Portal()
    portal.on_step["first_contact_task"] = lambda p: setattr(p, "lead_stage", "nurture")
    portal.on_step["r13:nurture_1"] = lambda p: setattr(p, "meeting_at", _meeting_in(20).isoformat())
    await _run(portal, LeadJourneyWorkflow, ["lead-5"])
    assert "r13:nurture_1" in portal.keys() and "r13:nurture_2" not in portal.keys()

    portal = Portal()
    portal.on_step["first_contact_task"] = lambda p: setattr(p, "lead_stage", "nurture")
    portal.on_step["r13:nurture_1"] = lambda p: setattr(p, "replied", True)
    await _run(portal, LeadJourneyWorkflow, ["lead-5b"])
    assert "r13:nurture_2" not in portal.keys() and _stops(portal, "nurture") == ["replied"]


# ------------------------------------------------------------------ C) attended, then quiet


async def test_attended_quiet_sequence_from_the_deal_runs_to_nurture() -> None:
    portal = Portal(deal_stage="meeting_held")
    portal.on_step["nurture:comment"] = portal.then_wake(deal_stage="lost")

    await _run(portal, DealJourneyWorkflow, [9000020, None])
    anchor = portal.at("enter:meeting_held#1:seq")
    assert "attended_thanks" in portal.sent("email")
    assert abs(portal.at("aq1") - _due(anchor, timedelta(days=3))) < TOL
    assert abs(portal.at("aq4") - _due(anchor, timedelta(days=12))) < TOL
    assert portal.sent("whatsapp")[-2:] == ["sa_attended_quiet_d3", "sa_attended_quiet_d8"]
    assert {"SA-Attended", "SA-Attended-Quiet", "SA-Nurture"} <= portal.tags


async def test_attended_quiet_stops_when_the_quote_goes_out() -> None:
    portal = Portal(deal_stage="meeting_held")
    portal.on_step["aq2"] = portal.then_wake(deal_stage="proposal")
    portal.on_step["qq2"] = portal.then_wake(deal_stage="lost")  # the quote sequence takes over, then ends

    await _run(portal, DealJourneyWorkflow, [9000021, None])
    assert "aq2" in portal.keys() and "aq3" not in portal.keys()
    assert _stops(portal, "attended_quiet") == ["deal:proposal"]


# ------------------------------------------------------------------ D) quote, then quiet + won


async def test_quote_sequence_on_calendar_days_then_won() -> None:
    portal = Portal(deal_stage="proposal")
    portal.on_step["qq3"] = portal.then_wake(deal_stage="won")

    assert await _run(portal, DealJourneyWorkflow, [9000002, None]) == "won"
    entered = portal.at("enter:proposal#1:email")
    first = ["enter:proposal#1:tag", "enter:proposal#1:email"]
    assert [k for k in portal.keys() if k != "enter:proposal#1:seq"][:2] == first
    assert abs(portal.at("qq0") - _due(entered, timedelta(hours=1))) < TOL
    assert abs(portal.at("qq1") - _due(entered, timedelta(days=2))) < TOL
    assert abs(portal.at("qq2") - _due(entered, timedelta(days=5))) < TOL
    assert abs(portal.at("qq3") - _due(entered, timedelta(days=10))) < TOL
    assert "qq4" not in portal.keys() and _stops(portal, "quote") == ["deal:won"]
    assert portal.sent("whatsapp") == ["sa_quote_1h", "sa_quote_followup", "sa_quote_final", "sa_won"]
    assert "deal_won" in portal.sent("email") and "proposal_followup" in portal.sent("email")
    assert {"SA-Quote", "SA-Quote-Quiet", "SA-Won"} <= portal.tags
    assert not [k for k in portal.keys() if k.startswith(("r15", "r16", "r17", "review_request"))]


async def test_quote_sequence_closes_the_file_at_day_15_then_nurture_tag() -> None:
    portal = Portal(deal_stage="proposal")
    portal.on_step["nurture:comment"] = portal.then_wake(deal_stage="lost")

    await _run(portal, DealJourneyWorkflow, [9000006, None])
    entered = portal.at("enter:proposal#1:email")
    assert abs(portal.at("qq4") - _due(entered, timedelta(days=15))) < TOL
    assert "quote_quiet_close_d15" in portal.sent("email") and "SA-Nurture" in portal.tags


async def test_customer_reply_stops_quote_chasers() -> None:
    portal = Portal(deal_stage="proposal")
    portal.on_step["enter:proposal#1:email"] = lambda p: setattr(p, "replied", True)

    await _run(portal, DealJourneyWorkflow, [9000003, None])  # the deal idles out on its own
    assert not [k for k in portal.keys() if k.startswith("qq")]  # replied before the first chaser
    assert _stops(portal, "quote") == ["replied"]


async def test_won_messages_go_out_once_per_customer() -> None:
    portal = Portal(deal_stage="won")
    portal.tags.add("SA-Won")  # already welcomed (e.g. a second deal for the same lead)

    assert await _run(portal, DealJourneyWorkflow, [9000004, None]) == "won"
    assert "deal_won" not in portal.sent("email") and "sa_won" not in portal.sent("whatsapp")


async def test_deal_meeting_held_thanks_only_when_the_lead_journey_did_not() -> None:
    portal = Portal(deal_stage="meeting_held")
    portal.tags.add("SA-Attended")
    portal.on_step["enter:meeting_held#1:tag"] = lambda p: setattr(p, "deal_stage", "lost")

    await _run(portal, DealJourneyWorkflow, [9000005, None])
    assert "attended_thanks" not in portal.sent("email")
    if FLOWS:  # the run stops at the once-per-customer tag
        assert [detail for _, detail in portal.runs.values()] == ["already_sent"]
    else:
        assert "enter:meeting_held#1:seq" not in portal.keys()  # the lead journey owns sequence C then


# ------------------------------------------------------------------ pre-existing deals (reconciler pick-up)


async def test_old_won_deal_edited_later_sends_nothing() -> None:
    portal = Portal(deal_stage="won")
    portal.moved_at = (datetime.now(UTC) - timedelta(days=60)).isoformat()

    assert await _run(portal, DealJourneyWorkflow, [9000010, None]) == "won"
    assert portal.keys() == []  # no "welcome partner" to a customer won two months ago


async def test_old_quote_deal_gets_no_chasers_but_its_next_move_does() -> None:
    portal = Portal(deal_stage="proposal")
    portal.moved_at = (datetime.now(UTC) - timedelta(days=20)).isoformat()

    async def drive(handle) -> None:
        await asyncio.sleep(0.3)
        portal.deal_stage = "won"  # the customer signs: a real stage change
        await handle.signal(DealJourneyWorkflow.bitrix_changed)

    assert await _run(portal, DealJourneyWorkflow, [9000011, None], drive) == "won"
    assert not [k for k in portal.keys() if k.startswith(("enter:proposal", "qq", "r15", "r16", "r17"))]
    assert "deal_won" in portal.sent("email") and "SA-Won" in portal.tags


async def test_freshly_moved_deal_is_not_a_baseline() -> None:
    portal = Portal(deal_stage="won")
    portal.moved_at = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    await _run(portal, DealJourneyWorkflow, [9000012, None])
    assert "deal_won" in portal.sent("email")


# ------------------------------------------------------------------ no-answer ladder


def _no_answer_sends(portal: Portal) -> list[tuple[str, datetime]]:
    return [(k, when) for k, a, params, when in portal.steps if a == "whatsapp" and params.get("template") == "sa_no_answer"]


def _moves(portal: Portal) -> list[tuple[str, datetime]]:
    return [(params["to"], when) for k, a, params, when in portal.steps if a == "move_lead_status"]


async def test_no_answer_ladder_whatsapp_then_no_answer_2_after_24h_then_nurture_after_7_days() -> None:
    portal = Portal()
    portal.on_step["first_contact_task"] = portal.then_wake(status_id="UC_NOANS1", lead_stage="no_answer")

    assert await _run(portal, LeadJourneyWorkflow, ["lead-na1"]) == "nurture"
    sends, moves = _no_answer_sends(portal), _moves(portal)
    assert len(sends) == 2  # No Answer 1 and No Answer 2, the same message
    assert [to for to, _ in moves] == ["UC_NOANS2", "UC_NURTURE"]
    assert abs(moves[0][1] - sends[0][1] - timedelta(hours=24)) < TOL
    assert abs(sends[1][1] - moves[0][1]) < TOL  # entering No Answer 2 sends right away
    assert abs(moves[1][1] - moves[0][1] - timedelta(days=7)) < TOL
    assert {"SA-NoAnswer", "SA-Nurture"} <= portal.tags
    assert [k for k in portal.keys() if k.startswith("r13:")] == ["r13:nurture_1", "r13:nurture_2", "r13:nurture_3"]
    assert _stops(portal, "nobooking") == ["stage:nurture"]  # sequence A ran alongside, then stopped


async def test_rep_moving_the_lead_stops_the_ladder() -> None:
    portal = Portal()
    portal.on_step["first_contact_task"] = portal.then_wake(status_id="UC_NOANS1", lead_stage="no_answer")
    meeting = _meeting_in(3)

    def callback_booked(p: Portal):
        # The customer called back: the rep books the meeting well before the 24 hours are up.
        p.status_id = "UC_GXBGJR"
        p.book(meeting)
        return p.wake()

    portal.on_step["no_answer:tag"] = callback_booked
    await _run(portal, LeadJourneyWorkflow, ["lead-na2"])
    assert _moves(portal) == []
    assert len(_no_answer_sends(portal)) == 1
    assert f"meeting_confirmed:{meeting.isoformat()}" in portal.keys()


async def test_no_automatic_move_after_a_whatsapp_reply() -> None:
    portal = Portal()
    portal.on_step["first_contact_task"] = portal.then_wake(status_id="UC_NOANS1", lead_stage="no_answer")

    async def replied(p: Portal):
        await p.client.get_workflow_handle(p.main_id).signal("customer_replied")
        p.replied = True

    portal.on_step["no_answer:tag"] = replied
    await _run(portal, LeadJourneyWorkflow, ["lead-na3"])
    assert _moves(portal) == []


async def test_no_answer_3_set_by_the_rep_goes_to_nurture_after_7_days() -> None:
    portal = Portal()
    portal.on_step["first_contact_task"] = portal.then_wake(status_id="UC_NOANS3", lead_stage="no_answer")
    assert await _run(portal, LeadJourneyWorkflow, ["lead-na4"]) == "nurture"
    sends, moves = _no_answer_sends(portal), _moves(portal)
    assert len(sends) == 1 and [to for to, _ in moves] == ["UC_NURTURE"]
    assert abs(moves[0][1] - sends[0][1] - timedelta(days=7)) < TOL
