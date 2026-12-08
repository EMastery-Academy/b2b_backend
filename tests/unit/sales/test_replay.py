"""The deployed journeys must replay on the new code (Temporal determinism).

``histories/*.json`` were recorded from the v1 workflows (prod 261c14e, before the
hesitant-customer sequences) by running the matrix scenarios of ``test_matrix_journeys``.
Replaying them with today's workflow classes proves a deploy cannot break a journey that is
already running in production: v2 changes sit behind ``workflow.patched``.
"""

from pathlib import Path

import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

from app.modules.sales.workflows.deal_workflow import DealJourneyWorkflow
from app.modules.sales.workflows.lead_workflow import LeadJourneyWorkflow
from app.modules.sales.workflows.nurture_workflow import NurtureWorkflow
from app.modules.sales.workflows.sequence_workflow import HesitantSequenceWorkflow

pytestmark = pytest.mark.anyio
HISTORIES = sorted((Path(__file__).parent / "histories").glob("*.json"))


@pytest.mark.parametrize("path", HISTORIES, ids=[p.stem for p in HISTORIES])
async def test_v1_history_replays_on_current_code(path: Path) -> None:
    history = WorkflowHistory.from_json(path.stem, path.read_text())
    replayer = Replayer(
        workflows=[LeadJourneyWorkflow, DealJourneyWorkflow, NurtureWorkflow, HesitantSequenceWorkflow]
    )
    await replayer.replay_workflow(history)


def test_histories_are_present() -> None:
    assert len(HISTORIES) >= 7
