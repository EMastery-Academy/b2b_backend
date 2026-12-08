"""The Bitrix dialect the provider writes: field names, bindings, owner types, webhook formats."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from app.modules.integrations.domain.models import (
    CustomField,
    EmailActivity,
    EntityKind,
    EntityRef,
    LeadDraft,
    RecordChanges,
    StageGroup,
    StageSpec,
    TaskDraft,
)
from app.modules.integrations.infrastructure.bitrix.provider import BitrixCrmProvider
from app.modules.integrations.infrastructure.bitrix.simulator import MemorySimStore, SimulatedBitrixAdapter

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def sim() -> SimulatedBitrixAdapter:
    return SimulatedBitrixAdapter(MemorySimStore())


def _provider(sim: SimulatedBitrixAdapter, **kwargs) -> BitrixCrmProvider:
    return BitrixCrmProvider(
        sim,
        field_map={CustomField.TAGS: "UF_CRM_SA_TAGS", CustomField.MEETING_AT: "UF_CRM_MEET"},
        outbound_token="tok",
        domain="crm.example.test",
        **kwargs,
    )


async def test_lead_fields_use_the_bitrix_names(sim: SimulatedBitrixAdapter) -> None:
    lead_id = await _provider(sim).create_lead(
        LeadDraft(
            title="Acme",
            first_name="Sara",
            emails=("s@acme.test",),
            phones=("+966500000000",),
            company="Acme",
            assignee_id="14",
            origin_id="o-1",
            country_code="SA",
            utm={"utm_source": "x" * 300},
            custom={"tags": ("SA-Registered",), "meeting_at": datetime(2026, 12, 9, 10, tzinfo=UTC), "replied": True},
            extra={"UF_CRM_1763654826992": "11-30", "UF_CRM_EMPTY": ""},
        )
    )
    raw = await sim.store.get("lead", int(lead_id))
    assert raw["TITLE"] == "Acme" and raw["NAME"] == "Sara" and raw["COMPANY_TITLE"] == "Acme"
    assert raw["EMAIL"][0]["VALUE"] == "s@acme.test" and raw["PHONE"][0]["VALUE"] == "+966500000000"
    assert raw["ASSIGNED_BY_ID"] == "14"
    assert (raw["ORIGINATOR_ID"], raw["ORIGIN_ID"], raw["SOURCE_ID"]) == ("mastery-backend", "o-1", "WEB")
    assert raw["ADDRESS_COUNTRY_CODE"] == "SA"
    assert len(raw["UTM_SOURCE"]) == 200
    assert raw["UF_CRM_SA_TAGS"] == ["SA-Registered"]
    assert raw["UF_CRM_MEET"] == "2026-12-09T10:00:00+00:00"
    assert "replied" not in raw and not any(k for k in raw if k.endswith("REPLIED"))  # not configured: skipped
    assert raw["UF_CRM_1763654826992"] == "11-30" and "UF_CRM_EMPTY" not in raw
    assert "LAST_NAME" not in raw or raw["LAST_NAME"] == ""


async def test_status_update_targets_status_or_stage(sim: SimulatedBitrixAdapter) -> None:
    provider = _provider(sim)
    lead_id = await provider.create_lead(LeadDraft(title="A", first_name="B"))
    await provider.update(EntityRef(EntityKind.LEAD, lead_id), RecordChanges(status="CONVERTED"))
    lead = await sim.store.get("lead", int(lead_id))
    assert lead["STATUS_ID"] == "CONVERTED" and lead["STATUS_SEMANTIC_ID"] == "S"

    deal_id = await sim.convert_lead(int(lead_id))
    await provider.update(EntityRef(EntityKind.DEAL, str(deal_id)), RecordChanges(status="WON"))
    deal = await provider.get(EntityRef(EntityKind.DEAL, str(deal_id)))
    assert deal.status == "WON" and deal.stage_group == StageGroup.WON and deal.stage_changed_at is not None


async def test_task_bindings_and_comment_entity(sim: SimulatedBitrixAdapter) -> None:
    provider = _provider(sim)
    await provider.add_task(
        TaskDraft(
            title="Call",
            description="d",
            assignee_id="14",
            deadline=datetime(2026, 12, 9, tzinfo=UTC),
            links=(EntityRef(EntityKind.LEAD, "7"), EntityRef(EntityKind.DEAL, "9")),
        )
    )
    await provider.add_note(EntityRef(EntityKind.DEAL, "9"), "hello")
    task = (await sim.store.all("task"))[0]
    comment = (await sim.store.all("comment"))[0]
    assert task["UF_CRM_TASK"] == ["L_7", "D_9"] and task["RESPONSIBLE_ID"] == "14"
    assert (comment["ENTITY_TYPE"], comment["ENTITY_ID"]) == ("deal", "9")


async def test_email_owner_and_communication_types(sim: SimulatedBitrixAdapter) -> None:
    provider = _provider(sim)
    lead_id = await provider.create_lead(LeadDraft(title="A", first_name="B", emails=("b@a.test",)))
    deal_id = str(await sim.convert_lead(int(lead_id)))
    base = dict(to_email="b@a.test", to_name="B", from_user_id="14", from_address="Rep <r@x.test>",
                subject="s", html="<p/>")
    await provider.send_email(EmailActivity(ref=EntityRef(EntityKind.LEAD, lead_id), origin_id="o1", **base))
    await provider.send_email(EmailActivity(ref=EntityRef(EntityKind.DEAL, deal_id), origin_id="o2", **base))
    lead_act, deal_act = await sim.store.all("activity")
    assert lead_act["OWNER_TYPE_ID"] == "1" and lead_act["COMMUNICATIONS"][0]["ENTITY_TYPE_ID"] == 1
    assert lead_act["SETTINGS"]["MESSAGE_FROM"] == "Rep <r@x.test>"
    deal = await sim.store.get("deal", int(deal_id))
    assert deal_act["OWNER_TYPE_ID"] == "2"
    assert deal_act["COMMUNICATIONS"][0] == {
        "VALUE": "b@a.test", "ENTITY_ID": int(deal["CONTACT_ID"]), "ENTITY_TYPE_ID": 3, "TYPE_ID": "EMAIL"
    }


async def test_deal_without_contact_cannot_be_emailed(sim: SimulatedBitrixAdapter) -> None:
    deal_id = await sim.store.insert("deal", {"STAGE_ID": "NEW", "CONTACT_ID": "0", "DATE_MODIFY": "2026-12-08T10:00:00+03:00"})
    email = EmailActivity(ref=EntityRef(EntityKind.DEAL, str(deal_id)), to_email="x@y.test", to_name=None,
                          from_user_id="14", from_address="r@x.test", subject="s", html="h", origin_id="o")
    with pytest.raises(ValueError, match="deal_without_contact"):
        await _provider(sim).send_email(email)


async def test_deal_stages_outside_the_default_pipeline_get_the_category_prefix(sim: SimulatedBitrixAdapter) -> None:
    created = await _provider(sim).ensure_stage(
        EntityKind.DEAL, StageSpec(id="UC_HESITANT", name="Hesitant 2", sort=55, pipeline="4", group=StageGroup.LOST)
    )
    row = (await sim.store.all("status"))[0]
    assert created and row["ENTITY_ID"] == "DEAL_STAGE_4" and row["STATUS_ID"] == "C4:UC_HESITANT"
    assert row["SEMANTICS"] == "F"


def test_webhook_json_shape_and_domain_check(sim: SimulatedBitrixAdapter) -> None:
    provider = _provider(sim)
    payload = {"event": "ONCRMDEALMOVETOCATEGORY", "data": {"FIELDS": {"ID": "12"}},
               "auth": {"application_token": "tok", "domain": "CRM.example.test"}}
    assert provider.verify_webhook(payload)
    [event] = provider.parse_webhook(payload)
    assert (event.action, event.ref) == ("updated", EntityRef(EntityKind.DEAL, "12"))
    assert "auth" not in event.raw
    assert not provider.verify_webhook({**payload, "auth": {"application_token": "tok", "domain": "evil.test"}})
    assert provider.parse_webhook({"event": "ONTASKADD", "data": {"FIELDS": {"ID": "1"}}}) == []
    assert provider.parse_webhook({"event": "ONCRMLEADADD", "data": {"FIELDS": {"ID": "x"}}}) == []


def test_webhook_raw_form_body(sim: SimulatedBitrixAdapter) -> None:
    body = b"event=ONCRMLEADUPDATE&data%5BFIELDS%5D%5BID%5D=55&auth%5Bapplication_token%5D=tok"
    provider = _provider(sim)
    assert provider.verify_webhook(body)
    assert provider.parse_webhook(body)[0].ref == EntityRef(EntityKind.LEAD, "55")


def test_no_configured_token_refuses_every_webhook(sim: SimulatedBitrixAdapter) -> None:
    provider = BitrixCrmProvider(sim)
    assert not provider.verify_webhook({"event": "ONCRMLEADADD", "auth[application_token]": ""})


async def test_user_falls_back_to_configured_users(sim: SimulatedBitrixAdapter) -> None:
    provider = _provider(sim, known_users=json.loads('{"77": {"NAME": "Mona", "EMAIL": "m@x.test"}}'))
    user = await provider.get_user("77")
    assert (user.id, user.name, user.email) == ("77", "Mona", "m@x.test")
    rep = await provider.get_user("14")
    assert rep.email == "ebrahim@emasteryacademy.com"
