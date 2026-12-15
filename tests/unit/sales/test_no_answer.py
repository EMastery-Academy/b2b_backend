"""No-answer ladder: the rules, the guarded automatic move, the scoped manual move and journey control."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.errors import NotFoundError, ValidationError
from app.modules.integrations.domain.conventions import ORIGINATOR_ID
from app.modules.integrations.domain.models import (
    CrmRecord,
    EntityKind,
    EntityRef,
    Stage,
    StageGroup,
)
from app.modules.sales.application.admin_crm import OutOfScopeError, SalesAcademyCrm
from app.modules.sales.application.journey_control import (
    JourneyControl,
    wake_after_move,
)
from app.modules.sales.domain.models import LeadStage, guess_semantic_key
from app.modules.sales.domain.no_answer import NoAnswerRules, rules_from
from app.modules.sales.domain.whatsapp_catalog import CATALOG
from app.modules.sales.workflows import activities

pytestmark = pytest.mark.anyio

RULES = NoAnswerRules(statuses=("UC_NOANS1", "UC_NOANS2", "UC_NOANS3"), nurture_status="UC_NURTURE")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# --------------------------------------------------------------------------- rules


def test_ladder_moves() -> None:
    assert RULES.next_move("UC_NOANS1") == ("UC_NOANS2", timedelta(hours=24))
    assert RULES.next_move("UC_NOANS2") == ("UC_NURTURE", timedelta(days=7))
    assert RULES.next_move("UC_NOANS3") == ("UC_NURTURE", timedelta(days=7))
    assert RULES.next_move("NEW") is None and RULES.snapshot("NEW") is None
    assert RULES.snapshot("UC_NOANS2") == {"level": 2, "status": "UC_NOANS2", "move_to": "UC_NURTURE",
                                           "move_after_seconds": 7 * 86400.0, "to_nurture": True}
    off = NoAnswerRules(statuses=RULES.statuses, nurture_status="UC_NURTURE", enabled=False)
    assert off.snapshot("UC_NOANS1") is None


def test_rules_from_settings_defaults_on() -> None:
    from app.modules.sales.settings import SalesSettings

    rules = rules_from(SalesSettings())
    assert rules.enabled and rules.statuses == ("UC_NOANS1", "UC_NOANS2", "UC_NOANS3")
    assert rules.nurture_status == "UC_NURTURE" and rules.advance_after == timedelta(hours=24)


def test_template_is_the_sales_team_wording() -> None:
    template = CATALOG["sa_no_answer"]
    assert template.category == "UTILITY" and template.body_params == ("first_name",)
    assert template.draft.startswith("*فريق اكاديمية المبيعات*")
    assert "مرحبا {{1}} ، حاولنا نتواصل معك بمكالمة بس ما قدرنا نوصلك" in template.draft
    assert template.draft.endswith("متى يكون الوقت المناسب نتصل فيك و نحدد موعد لمناقشة التفاصيل؟")


def test_stage_guess() -> None:
    assert guess_semantic_key("lead", "UC_NOANS1", "No Answer 1 / لم يرد 1", None) == LeadStage.NO_ANSWER.value


# --------------------------------------------------------------------------- the automatic move (activity)


class MoveCrm:
    def __init__(self, record: CrmRecord | None) -> None:
        self.record = record
        self.updates: list = []
        self.notes: list = []

    async def get(self, ref):
        return self.record

    async def update(self, ref, changes):
        self.updates.append(changes.status)

    async def add_note(self, ref, text):
        self.notes.append(text)
        return "n1"


def _lead(status: str, **custom) -> CrmRecord:
    return CrmRecord(ref=EntityRef(EntityKind.LEAD, "5"), status=status, custom=custom)


SETTINGS = SimpleNamespace(crm_no_answer_enabled=True, crm_lead_no_answer_status_ids="UC_NOANS1,UC_NOANS2",
                           crm_lead_nurture_status_id="UC_NURTURE", crm_no_answer_advance_hours=24,
                           crm_no_answer_nurture_days=7)
PARAMS = {"to": "UC_NOANS2", "expect": "UC_NOANS1", "note": "moved"}


async def test_move_happens_while_the_lead_still_waits() -> None:
    crm = MoveCrm(_lead("UC_NOANS1"))
    assert await activities._move_lead_status(crm, EntityRef(EntityKind.LEAD, "5"), SETTINGS, PARAMS) == "UC_NOANS2"
    assert crm.updates == ["UC_NOANS2"] and crm.notes == ["moved"]


@pytest.mark.parametrize(
    ("record", "reason"),
    [
        (None, "lead_deleted"),
        (_lead("UC_GXBGJR"), "status_changed:UC_GXBGJR"),
        (_lead("UC_NOANS1", replied="Y"), "customer_replied"),
        (_lead("UC_NOANS1", meeting_at=(datetime.now(UTC) + timedelta(days=2)).isoformat()), "meeting_booked"),
    ],
)
async def test_move_is_skipped_when_someone_acted(record, reason) -> None:
    crm = MoveCrm(record)
    with pytest.raises(activities._Skip, match=reason):
        await activities._move_lead_status(crm, EntityRef(EntityKind.LEAD, "5"), SETTINGS, PARAMS)
    assert crm.updates == []


# --------------------------------------------------------------------------- manual move (API / MCP)


class ScopeRepo:
    def __init__(self, by_bitrix=None) -> None:
        self.by_bitrix = by_bitrix or {}

    async def get_lead_by_bitrix(self, bitrix_id):
        return self.by_bitrix.get(bitrix_id)

    async def get_lead_by_deal(self, deal_id):
        return None

    async def get_execution(self, workflow_id):
        return None


class StageCrm(MoveCrm):
    def __init__(self, records) -> None:
        super().__init__(None)
        self.records = {(r.ref.kind.value, r.ref.id): r for r in records}

    async def get(self, ref):
        return self.records.get((ref.kind.value, ref.id))

    async def list_stages(self, kind, pipeline=None):
        if kind == EntityKind.LEAD:
            return [Stage(id=i, name=i, sort=n, group=StageGroup.OPEN) for n, i in enumerate(("NEW", "UC_NOANS1", "UC_NOANS2", "UC_NURTURE"))]
        return [Stage(id="UC_1S3V5Q", name="Sent/Follow up", sort=50, group=StageGroup.OPEN, pipeline=pipeline)]


def _service(records, by_bitrix=None) -> tuple[SalesAcademyCrm, StageCrm]:
    crm = StageCrm(records)
    settings = SimpleNamespace(crm_deal_category_id=None, crm_manager_user_id=None, **vars(SETTINGS))
    return SalesAcademyCrm(ScopeRepo(by_bitrix), crm, settings), crm


async def test_move_validates_the_target_and_the_scope() -> None:
    ours = CrmRecord(ref=EntityRef(EntityKind.LEAD, "5"), status="NEW", originator=ORIGINATOR_ID)
    other = CrmRecord(ref=EntityRef(EntityKind.LEAD, "6"), status="NEW", source_description="Other campaign")
    service, crm = _service([ours, other])
    result = await service.move("lead", "5", "UC_NURTURE")
    assert result["changed"] and result["from"] == "NEW" and crm.updates == ["UC_NURTURE"]
    with pytest.raises(ValidationError, match="not a lead stage"):
        await service.move("lead", "5", "UC_NOPE")
    with pytest.raises(OutOfScopeError):
        await service.move("lead", "6", "UC_NOANS1")


async def test_mark_no_answer_moves_to_the_first_rung_once() -> None:
    lead = CrmRecord(ref=EntityRef(EntityKind.LEAD, "5"), status="NEW", originator=ORIGINATOR_ID)
    service, crm = _service([lead])
    assert (await service.mark_no_answer("5"))["to"] == "UC_NOANS1"
    waiting = CrmRecord(ref=EntityRef(EntityKind.LEAD, "7"), status="UC_NOANS2", originator=ORIGINATOR_ID)
    service, crm = _service([waiting])
    result = await service.mark_no_answer("7")
    assert result["changed"] is False and crm.updates == []


# --------------------------------------------------------------------------- journey control


class Starter:
    def __init__(self, live) -> None:
        self.live = live
        self.cancelled: list[str] = []
        self.signalled: list[str] = []

    async def describe_workflow(self, workflow_id):
        status = self.live.get(workflow_id)
        return None if status is None else {"workflow_id": workflow_id, "status": status}

    async def cancel_workflow(self, workflow_id):
        self.cancelled.append(workflow_id)
        return True

    async def signal_lead_journey(self, lead_id):
        self.signalled.append(lead_id)

    async def signal_deal_journey(self, deal_id):
        return f"crm-deal-{deal_id}"


class JourneyRepo:
    def __init__(self, row) -> None:
        self.row = row

    async def get_lead(self, lead_id):
        return self.row if self.row and str(lead_id) == self.row["lead_id"] else None

    async def get_lead_by_bitrix(self, bitrix_id):
        return self.row

    async def executions_for_lead(self, lead_id, deal_id):
        return [{"workflow_id": f"crm-lead-{lead_id}", "kind": "lead", "status": "waiting"}]

    async def list_steps(self, workflow_ids):
        lead_id = workflow_ids[0].removeprefix("crm-lead-")
        return [{"workflow_id": workflow_ids[0], "action": "start_sequence", "status": "succeeded",
                 "provider_reference": f"crm-seq-nobooking-{lead_id}"},
                {"workflow_id": workflow_ids[0], "action": "email", "status": "succeeded", "provider_reference": "x"}]


async def test_stop_cancels_only_running_workflows_of_the_lead() -> None:
    row = {"lead_id": "L1", "status": "running", "bitrix_deal_id": None}
    starter = Starter({"crm-lead-L1": "running", "crm-seq-nobooking-L1": "running", "crm-nurture-L1": "completed"})
    control = JourneyControl(JourneyRepo(row), starter)
    state = await control.state("L1")
    assert [w["temporal"]["status"] for w in state["workflows"]] == ["running", "running", "completed"]
    result = await control.stop("L1", ["crm-seq-nobooking-L1", "crm-lead-OTHER"])
    assert result == {"lead_id": "L1", "stopped": ["crm-seq-nobooking-L1"], "not_running": ["crm-lead-OTHER"]}
    assert (await control.stop("L1"))["stopped"] == ["crm-lead-L1", "crm-seq-nobooking-L1"]


async def test_deleted_lead_is_not_woken() -> None:
    row = {"lead_id": "L1", "status": "deleted", "bitrix_deal_id": None}
    starter = Starter({})
    with pytest.raises(NotFoundError):
        await JourneyControl(JourneyRepo(row), starter).wake("L1")
    assert await wake_after_move(JourneyRepo(row), starter, "lead", "5") is None
    assert starter.signalled == []
    assert await wake_after_move(JourneyRepo(row), starter, "deal", "9") == "crm-deal-9"


async def test_simulator_delete_keeps_ids_unique() -> None:
    from app.modules.integrations.infrastructure.bitrix.simulator import MemorySimStore

    store = MemorySimStore()
    first = await store.insert("lead", {"TITLE": "a"})
    assert await store.delete("lead", first) and await store.get("lead", first) is None
    assert await store.insert("lead", {"TITLE": "b"}) == first + 1
    assert [r["TITLE"] for r in await store.all("lead")] == ["b"]
    assert await store.delete("lead", first) is False


def test_a_rung_accepts_alternative_statuses() -> None:
    settings = SimpleNamespace(crm_no_answer_enabled=True, crm_lead_no_answer_status_ids="UC_G24FQL|UC_NOANS1, UC_NOANS2,UC_NOANS3",
                               crm_lead_nurture_status_id="UC_NURTURE", crm_no_answer_advance_hours=24,
                               crm_no_answer_nurture_days=7)
    rules = rules_from(settings)
    assert rules.statuses == ("UC_G24FQL", "UC_NOANS2", "UC_NOANS3")
    # Either "No Answer 1" starts the ladder and moves on to No Answer 2 after 24 h.
    for first in ("UC_G24FQL", "UC_NOANS1"):
        assert rules.level(first) == 1
        assert rules.next_move(first) == ("UC_NOANS2", timedelta(hours=24))
        assert rules.snapshot(first)["status"] == first
    assert rules.level("UC_NOANS2") == 2 and rules.level("NEW") == 0


async def test_wake_reuses_the_running_journey_id_whatever_the_case() -> None:
    from app.modules.sales.application.journey_control import journey_lead_key

    row = {"lead_id": "82CBCAD7-DE16", "status": "running", "bitrix_deal_id": None}

    class Repo(JourneyRepo):
        async def get_lead(self, lead_id):  # SQL Server compares UNIQUEIDENTIFIERs without case
            return self.row if str(lead_id).lower() == self.row["lead_id"].lower() else None

        async def executions_for_lead(self, lead_id, deal_id):
            return [{"workflow_id": "crm-lead-82CBCAD7-DE16", "kind": "lead", "status": "waiting"}]

    starter = Starter({})
    assert await journey_lead_key(Repo(row), row) == "82CBCAD7-DE16"
    # The URL may carry the lower-case spelling; the journey's own id is what gets signalled.
    row_from_lower = {**row}
    result = await JourneyControl(Repo(row_from_lower), starter).wake("82cbcad7-de16")
    assert result == {"workflow_id": "crm-lead-82CBCAD7-DE16"} and starter.signalled == ["82CBCAD7-DE16"]
    no_journey = {"lead_id": "AB-1", "status": "running", "bitrix_deal_id": None}

    class Empty(JourneyRepo):
        async def executions_for_lead(self, lead_id, deal_id):
            return []

    assert await journey_lead_key(Empty(no_journey), no_journey) == "AB-1"
