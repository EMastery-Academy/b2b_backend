"""The shared ``CrmProvider`` contract. Every CRM adapter must pass it.

To add a vendor, subclass :class:`CrmProviderContract` in a ``test_<vendor>.py`` and give it a
``harness`` fixture (a :class:`CrmHarness`). The harness is the only vendor-aware piece: it builds
the provider, plays the sales rep inside the CRM (move a record, convert a lead) and forges
the vendor's webhook payloads. Capability-gated tests skip when the provider does not claim
the capability, so business code can rely on the capability flags.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import uuid4

import pytest

from app.modules.integrations.application.ports import CrmProvider
from app.modules.integrations.domain.models import (
    CrmCapabilities,
    CrmRecord,
    CustomField,
    EmailActivity,
    EndpointStatus,
    EntityKind,
    EntityRef,
    FieldSpec,
    LeadDraft,
    RecordChanges,
    StageGroup,
    StageSpec,
    TaskDraft,
)



class CrmHarness(Protocol):
    provider: CrmProvider
    known_user_id: str  # a CRM user that exists (a sales rep)

    async def rep_moves(self, ref: EntityRef, status: str) -> None:
        """The rep changes the status/stage in the CRM UI (not through the provider)."""

    async def rep_converts(self, lead_id: str) -> str:
        """The rep converts the lead into a deal (with a contact); returns the deal id."""

    def webhook(self, kind: EntityKind, action: str, entity_id: str, *, authentic: bool = True) -> Any:
        """The payload the CRM posts for this change, signed or not."""


@dataclass
class _Ids:
    origin: str
    email: str
    phone: str


def _ids() -> _Ids:
    token = uuid4().hex[:10]
    return _Ids(origin=f"contract-{token}", email=f"lead-{token}@example.test", phone=f"+9665{int(token, 16) % 10**8:08d}")


def _draft(ids: _Ids, **overrides: Any) -> LeadDraft:
    values: dict[str, Any] = dict(
        title="Contract Co",
        first_name="Sara",
        last_name="Ali",
        company="Contract Co",
        position="Head of Sales",
        emails=(ids.email,),
        phones=(ids.phone,),
        website="https://contract.example.test",
        country_code="SA",
        country_name="Saudi Arabia",
        comments="from the contract suite",
        source_description="Sales Academy booking form",
        origin_id=ids.origin,
        originator="mastery-backend",
        utm={"utm_source": "google", "utm_campaign": "contract"},
        custom={CustomField.BOOKING_LINK.value: "https://book.example.test/sara"},
    )
    values.update(overrides)
    return LeadDraft(**values)


async def _stage(provider: CrmProvider, kind: EntityKind, group: StageGroup) -> str:
    stages = await provider.list_stages(kind)
    return next(stage.id for stage in stages if stage.group == group)


class CrmProviderContract:
    """Subclass and provide ``harness``."""

    pytestmark = pytest.mark.anyio  # inherited by the vendor subclasses

    @pytest.fixture
    def harness(self) -> CrmHarness:  # pragma: no cover - overridden
        raise NotImplementedError

    # ------------------------------------------------------------------ shape

    def test_implements_the_port(self, harness: CrmHarness) -> None:
        provider = harness.provider
        assert isinstance(provider, CrmProvider)
        assert provider.name
        assert isinstance(provider.capabilities, CrmCapabilities)

    def test_health_lists_endpoints(self, harness: CrmHarness) -> None:
        statuses = harness.provider.health()
        assert statuses and all(isinstance(item, EndpointStatus) for item in statuses)

    async def test_probe_answers_without_raising(self, harness: CrmHarness) -> None:
        result = await harness.provider.probe()
        assert result.get("ok") is True

    def test_record_url_points_at_the_record(self, harness: CrmHarness) -> None:
        url = harness.provider.record_url(EntityRef(EntityKind.DEAL, "4242"))
        assert url is None or "4242" in url

    # ------------------------------------------------------------------ records

    async def test_created_lead_reads_back_in_neutral_terms(self, harness: CrmHarness) -> None:
        ids = _ids()
        lead_id = await harness.provider.create_lead(_draft(ids))
        assert lead_id

        record = await harness.provider.get(EntityRef(EntityKind.LEAD, lead_id))
        assert isinstance(record, CrmRecord)
        assert record.ref == EntityRef(EntityKind.LEAD, lead_id)
        assert (record.first_name, record.last_name, record.full_name) == ("Sara", "Ali", "Sara Ali")
        assert record.company == "Contract Co"
        assert record.position == "Head of Sales"
        assert record.email == ids.email and record.phone == ids.phone
        assert record.website == "https://contract.example.test"
        assert record.origin_id == ids.origin and record.originator == "mastery-backend"
        assert record.source_description == "Sales Academy booking form"
        assert record.utm.get("utm_source") == "google" and record.utm.get("utm_campaign") == "contract"
        assert record.custom.get(CustomField.BOOKING_LINK.value) == "https://book.example.test/sara"
        assert record.stage_group == StageGroup.OPEN
        assert record.status
        assert record.created_at is not None and record.modified_at is not None

    async def test_origin_lookup_makes_intake_idempotent(self, harness: CrmHarness) -> None:
        ids = _ids()
        provider = harness.provider
        assert await provider.find_by_origin(EntityKind.LEAD, ids.origin, originator="mastery-backend") is None
        lead_id = await provider.create_lead(_draft(ids))
        assert await provider.find_by_origin(EntityKind.LEAD, ids.origin, originator="mastery-backend") == lead_id

    async def test_unknown_record_is_none(self, harness: CrmHarness) -> None:
        assert await harness.provider.get(EntityRef(EntityKind.LEAD, "987654321")) is None
        assert await harness.provider.get(EntityRef(EntityKind.DEAL, "987654321")) is None

    async def test_update_changes_status_assignee_and_custom_fields(self, harness: CrmHarness) -> None:
        provider = harness.provider
        lead_id = await provider.create_lead(_draft(_ids()))
        ref = EntityRef(EntityKind.LEAD, lead_id)
        open_stages = [s for s in await provider.list_stages(EntityKind.LEAD) if s.group == StageGroup.OPEN]
        target = open_stages[-1].id
        await provider.update(
            ref,
            RecordChanges(
                status=target,
                assignee_id=harness.known_user_id,
                custom={CustomField.TAGS.value: ("SA-Registered", "SA-Booked")},
            ),
        )
        record = await provider.get(ref)
        assert record is not None
        assert record.status == target
        assert record.assignee_id == harness.known_user_id
        assert list(record.custom.get(CustomField.TAGS.value) or []) == ["SA-Registered", "SA-Booked"]

    async def test_empty_update_is_a_no_op(self, harness: CrmHarness) -> None:
        lead_id = await harness.provider.create_lead(_draft(_ids()))
        await harness.provider.update(EntityRef(EntityKind.LEAD, lead_id), RecordChanges())

    async def test_won_and_lost_statuses_map_to_stage_groups(self, harness: CrmHarness) -> None:
        provider = harness.provider
        won = await _stage(provider, EntityKind.LEAD, StageGroup.WON)
        lost = await _stage(provider, EntityKind.LEAD, StageGroup.LOST)
        for status, group in ((won, StageGroup.WON), (lost, StageGroup.LOST)):
            lead_id = await provider.create_lead(_draft(_ids()))
            ref = EntityRef(EntityKind.LEAD, lead_id)
            await harness.rep_moves(ref, status)
            record = await provider.get(ref)
            assert record is not None and record.status == status and record.stage_group == group

    async def test_converted_lead_lists_its_deal(self, harness: CrmHarness) -> None:
        provider = harness.provider
        lead_id = await provider.create_lead(_draft(_ids()))
        deal_id = await harness.rep_converts(lead_id)
        deals = await provider.deals_for_lead(lead_id)
        assert [deal.ref for deal in deals] == [EntityRef(EntityKind.DEAL, deal_id)]
        assert deals[0].lead_id == lead_id

        deal = await provider.get(EntityRef(EntityKind.DEAL, deal_id))
        assert deal is not None
        assert deal.lead_id == lead_id and deal.contact_id
        assert deal.pipeline is not None and deal.stage_group == StageGroup.OPEN

        lost = await _stage(provider, EntityKind.DEAL, StageGroup.LOST)
        await provider.update(deal.ref, RecordChanges(status=lost))
        moved = await provider.get(deal.ref)
        assert moved is not None and moved.stage_group == StageGroup.LOST

    async def test_duplicates_found_by_email_and_phone(self, harness: CrmHarness) -> None:
        if not harness.provider.capabilities.duplicate_search:
            pytest.skip("provider has no duplicate search")
        ids = _ids()
        lead_id = await harness.provider.create_lead(_draft(ids))
        by_email = await harness.provider.find_duplicates(emails=[ids.email], phones=[])
        by_phone = await harness.provider.find_duplicates(emails=[], phones=[ids.phone])
        assert lead_id in by_email.get(EntityKind.LEAD, [])
        assert lead_id in by_phone.get(EntityKind.LEAD, [])
        assert await harness.provider.find_duplicates(emails=["nobody-" + ids.email], phones=[]) == {}

    async def test_changed_since_reports_new_changes_only(self, harness: CrmHarness) -> None:
        provider = harness.provider
        lead_id = await provider.create_lead(_draft(_ids()))
        changes = await provider.changed_since(EntityKind.LEAD, None)
        mine = [change for change in changes if change.ref == EntityRef(EntityKind.LEAD, lead_id)]
        assert len(mine) == 1 and mine[0].status and mine[0].modified_at is not None
        assert mine[0].originator == "mastery-backend"

        later = datetime.now(UTC) + timedelta(days=1)
        assert all(change.ref.id != lead_id for change in await provider.changed_since(EntityKind.LEAD, later))

    # ------------------------------------------------------------------ people and activity

    async def test_users(self, harness: CrmHarness) -> None:
        user = await harness.provider.get_user(harness.known_user_id)
        assert user is not None and user.id == harness.known_user_id and user.name
        assert await harness.provider.get_user("987654321") is None

    async def test_tasks_and_notes_attach_to_records(self, harness: CrmHarness) -> None:
        provider = harness.provider
        lead_id = await provider.create_lead(_draft(_ids()))
        ref = EntityRef(EntityKind.LEAD, lead_id)
        if provider.capabilities.tasks:
            task_id = await provider.add_task(
                TaskDraft(
                    title="Call Sara",
                    description="first call",
                    assignee_id=harness.known_user_id,
                    deadline=datetime.now(UTC) + timedelta(hours=2),
                    links=(ref,),
                )
            )
            assert task_id and task_id != "0"
        assert await provider.add_note(ref, "segmentation brief")

    async def test_rep_mailbox_email_is_idempotent_by_origin(self, harness: CrmHarness) -> None:
        provider = harness.provider
        if not provider.capabilities.rep_mailbox_email:
            pytest.skip("provider cannot send from a rep mailbox")
        ids = _ids()
        lead_id = await provider.create_lead(_draft(ids))
        origin = uuid4().hex
        assert await provider.find_email_by_origin(origin) is None
        email = EmailActivity(
            ref=EntityRef(EntityKind.LEAD, lead_id),
            to_email=ids.email,
            to_name="Sara Ali",
            from_user_id=harness.known_user_id,
            from_address="Rep <rep@example.test>",
            subject="Welcome",
            html="<p>hi</p>",
            origin_id=origin,
        )
        sent = await provider.send_email(email)
        assert sent and await provider.find_email_by_origin(origin) == sent

        deal_id = await harness.rep_converts(lead_id)
        deal = await provider.get(EntityRef(EntityKind.DEAL, deal_id))
        for contact_id in (None, deal.contact_id):  # looked up by the provider, or given by the caller
            deal_email = EmailActivity(
                **{**email.__dict__, "ref": deal.ref, "origin_id": uuid4().hex, "contact_id": contact_id}
            )
            assert await provider.send_email(deal_email)

    # ------------------------------------------------------------------ configuration

    async def test_pipelines_and_ordered_stages(self, harness: CrmHarness) -> None:
        provider = harness.provider
        pipelines = await provider.list_pipelines()
        assert pipelines and all(p.id is not None for p in pipelines)
        for kind in (EntityKind.LEAD, EntityKind.DEAL):
            stages = await provider.list_stages(kind)
            assert [s.sort for s in stages] == sorted(s.sort for s in stages)
            groups = {s.group for s in stages}
            assert {StageGroup.OPEN, StageGroup.WON, StageGroup.LOST} <= groups

    async def test_ensure_stage_is_idempotent(self, harness: CrmHarness) -> None:
        provider = harness.provider
        if not provider.capabilities.custom_stages:
            pytest.skip("provider has fixed stages")
        token = uuid4().hex[:6].upper()
        spec = StageSpec(id=f"UC_CT{token}", name=f"Contract stage {token}", sort=58)
        assert await provider.ensure_stage(EntityKind.DEAL, spec) is True
        assert await provider.ensure_stage(EntityKind.DEAL, spec) is False
        same_name = StageSpec(id=f"UC_OTHER{token}", name=f"  contract STAGE {token} ", sort=59)
        assert await provider.ensure_stage(EntityKind.DEAL, same_name) is False
        names = [s.name for s in await provider.list_stages(EntityKind.DEAL)]
        assert names.count(spec.name) == 1

    async def test_ensure_custom_field_is_idempotent(self, harness: CrmHarness) -> None:
        provider = harness.provider
        if not provider.capabilities.custom_fields:
            pytest.skip("provider has fixed fields")
        spec = FieldSpec(key=CustomField.REPLIED.value, label="Customer replied", type="boolean",
                         labels={"en": "Customer replied", "ar": "العميل ردّ"})
        existed = await provider.custom_field_exists(EntityKind.DEAL, spec.key)
        assert await provider.ensure_custom_field(EntityKind.DEAL, spec) is (not existed)
        assert await provider.custom_field_exists(EntityKind.DEAL, spec.key) is True
        assert await provider.ensure_custom_field(EntityKind.DEAL, spec) is False

    # ------------------------------------------------------------------ inbound

    def test_webhooks_are_authenticated_and_normalised(self, harness: CrmHarness) -> None:
        provider = harness.provider
        if not provider.capabilities.webhooks:
            pytest.skip("provider has no webhooks")
        for kind, action in ((EntityKind.LEAD, "created"), (EntityKind.LEAD, "updated"), (EntityKind.DEAL, "updated"),
                             (EntityKind.LEAD, "deleted")):
            payload = harness.webhook(kind, action, "4242")
            assert provider.verify_webhook(payload) is True
            events = provider.parse_webhook(payload)
            assert [(e.action, e.ref) for e in events] == [(action, EntityRef(kind, "4242"))]
            assert events[0].key and events[0].key == provider.parse_webhook(payload)[0].key  # stable dedupe key
            assert events[0].source
        assert provider.verify_webhook(harness.webhook(EntityKind.LEAD, "updated", "4242", authentic=False)) is False
