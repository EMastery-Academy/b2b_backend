"""Where a meeting meets the journeys: the calendar event comes before every confirmation, and a
cancellation (or a new link) is announced once, outside the journey."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.modules.messaging.infrastructure.b2b_emails import MESSAGES as EMAILS
from app.modules.sales.domain.whatsapp_catalog import CATALOG
from app.modules.sales.workflows.lead_workflow import LeadJourneyWorkflow
from app.modules.sales.workflows.meeting_notice_workflow import MESSAGES, MeetingNoticeWorkflow
from tests.unit.sales.test_matrix_journeys import Portal, _run

pytestmark = pytest.mark.anyio


async def test_event_is_ready_before_the_customer_is_told() -> None:
    portal = Portal()
    first, second = datetime.now(UTC) + timedelta(days=3), datetime.now(UTC) + timedelta(days=4)

    def move(p: Portal):  # the rep changes the date right after the first confirmation
        p.book(second)
        return p.wake()

    portal.on_step[f"meeting_comment:{first.isoformat()}"] = move
    portal.on_step[f"meeting_comment:{second.isoformat()}"] = portal.then_wake(lead_stage="attended")
    portal.book(first)
    await _run(portal, LeadJourneyWorkflow, ["lead-1"])

    keys = portal.keys()
    for when in (first, second):
        event, email = f"meeting_event:{when.isoformat()}", f"meeting_confirmed:{when.isoformat()}"
        assert keys.count(event) == 1 and keys.index(event) < keys.index(email)


@pytest.mark.parametrize("kind", ["cancelled", "updated"])
async def test_notice_sends_both_channels_even_when_one_fails(kind: str) -> None:
    sent: list[dict] = []

    @activity.defn(name="crm_step")
    async def crm_step(cmd: dict) -> dict:
        sent.append(cmd)
        if cmd["action"] == "email":
            from temporalio.exceptions import ApplicationError

            raise ApplicationError("no mailbox", type="CrmEmailFailed")
        return {"status": "succeeded", "ref": "x"}

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = str(uuid.uuid4())
        async with Worker(env.client, task_queue=queue, workflows=[MeetingNoticeWorkflow], activities=[crm_step]):
            result = await env.client.execute_workflow(
                MeetingNoticeWorkflow.run,
                {"kind": kind, "entity": "lead", "bitrix_id": 7, "lead_id": "lead-1", "meeting_at": "2026-12-20T09:00:00+00:00"},
                id=f"n-{queue}", task_queue=queue)
    assert result == {"email": "failed", "whatsapp": "succeeded"}
    assert [cmd["step_key"] for cmd in sent] == ["email", "whatsapp"]
    assert all(cmd["params"]["meeting_at"] for cmd in sent)


def test_notice_messages_exist() -> None:
    for email, whatsapp in MESSAGES.values():
        assert email["template"] in EMAILS
        assert whatsapp["template"] in CATALOG or whatsapp["template"] == "meeting_confirmed"
