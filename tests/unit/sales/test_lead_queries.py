"""Dashboard lead queries: funnel position, booking-answer segment filters, facets and the
company-page deal picker (GET /admin/crm/pages/candidates)."""

import json
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.modules.integrations.domain.models import CrmRecord, CrmUser, EntityKind, EntityRef, Stage, StageGroup
from app.modules.sales.domain import dashboard as dash
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.presentation import admin_router

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------------- domain


@pytest.mark.parametrize(
    "tags, position",
    [
        (set(), None),
        ({"SA-Registered"}, "registered"),
        ({"SA-Registered", "SA-Booked"}, "booked"),
        ({"SA-Registered", "SA-Booked", "SA-NoShow"}, "no_show"),
        ({"SA-Registered", "SA-Booked", "SA-NoShow", "SA-Attended"}, "attended"),
        ({"SA-Registered", "SA-Booked", "SA-Attended", "SA-Quote"}, "quoted"),
        ({"SA-Quote", "SA-Won"}, "won"),
        ({"SA-Nurture"}, None),
    ],
)
def test_funnel_position(tags, position) -> None:
    assert dash.funnel_position(tags) == position


def test_funnel_sql_binds_tags_and_matches_the_deal_too() -> None:
    sql, params = dash.funnel_sql("booked")
    assert params == {"fh0": "SA-Booked", "fn0": "SA-Attended", "fn1": "SA-NoShow", "fn2": "SA-Quote", "fn3": "SA-Won"}
    assert "SA-" not in sql  # tags are bound, never inlined
    assert "t.bitrix_deal_id = l.bitrix_deal_id" in sql and "NOT EXISTS" in sql
    sql, params = dash.funnel_sql("nurture")
    assert params == {"fh0": "SA-Nurture"} and "NOT EXISTS" not in sql
    with pytest.raises(ValueError):
        dash.funnel_sql("nope")


def test_lead_facets_counts_positions_segments_and_tags() -> None:
    a, b, c = uuid4(), uuid4(), uuid4()
    leads = [
        {"lead_id": a, "status": "running", "stage": "meeting", "segments": ["S01", "S07"], "segment_tags": ["time:month", "plan:start", "beh:faq_qiwa"]},
        {"lead_id": b, "status": "running", "stage": "new", "segments": ["S03"], "segment_tags": ["time:3months"]},
        {"lead_id": c, "status": "completed", "stage": None, "segments": [], "segment_tags": []},
    ]
    tags = {str(a).upper(): {"SA-Registered", "SA-Booked"}, str(b).upper(): {"SA-Registered", "SA-Nurture"}}
    out = dash.lead_facets(leads, tags)
    assert out["funnel"]["booked"] == 1 and out["funnel"]["registered"] == 1 and out["funnel"]["none"] == 1
    assert out["flags"] == {"nurture": 1, "unsubscribed": 0}
    assert out["segments"] == {"S01": 1, "S03": 1, "S07": 1}
    assert out["tags"] == {"plan:start": 1, "time:3months": 1, "time:month": 1}  # beh:* is not a segment group
    assert out["statuses"] == {"running": 2, "completed": 1} and out["stages"]["(none)"] == 1


# ---------------------------------------------------------------------- endpoints


def _lead_row(timeline: str, role: str) -> dict:
    now = datetime(2026, 12, 9, 10, 0)
    return {
        "lead_id": uuid4(), "source": "booking_form", "status": "running", "stage": "new", "company": "Elite",
        "full_name": "Sara", "email": "sara@elite.sa", "phone": None, "employees_band": None, "sales_employees": 20,
        "country_code": "SA", "utm_source": None, "utm_medium": None, "utm_campaign": None, "bitrix_lead_id": 1,
        "bitrix_deal_id": None, "assigned_user_id": 14, "created_at": now, "updated_at": now,
        "payload_json": json.dumps({"startTimeline": timeline, "jobTitle": role, "plan": "start"}),
    }


class FakeQueries:
    calls: list[dict] = []
    rows: list[dict] = []

    def __init__(self, session) -> None:
        pass

    async def list_leads(self, **kwargs):
        FakeQueries.calls.append(kwargs)
        return FakeQueries.rows, len(FakeQueries.rows)

    async def lead_sa_tags(self):
        return {str(FakeQueries.rows[0]["lead_id"]).upper(): {"SA-Registered"}}


class FakeRepo:
    def __init__(self, session) -> None:
        pass

    async def stage_map(self, entity_type):
        return {"UC_HESITANT": "hesitant", "UC_1S3V5Q": "proposal"}

    async def list_company_pages(self, *, limit=100):
        return [
            {"page_hash": "OLD", "kind": "offer", "bitrix_deal_id": 7, "slug": "elite", "views": 1, "revoked_at": datetime(2026, 12, 1), "created_at": datetime(2026, 12, 1)},
            {"page_hash": "LIVE", "kind": "offer", "bitrix_deal_id": 7, "slug": "elite", "views": 3, "revoked_at": None, "created_at": datetime(2026, 12, 2)},
        ]


class FakeCrm:
    statuses: list[str] = []

    async def list_deals(self, *, pipeline, statuses, limit=50):
        FakeCrm.statuses = list(statuses)
        return [
            CrmRecord(ref=EntityRef(EntityKind.DEAL, "7"), title="Elite deal", first_name="Sara", company="Elite",
                      emails=("sara@elite.sa",), status="UC_1S3V5Q", assignee_id="14", amount=Decimal("16395"), currency="SAR"),
            CrmRecord(ref=EntityRef(EntityKind.DEAL, "8"), title="Other", status="UC_HESITANT", assignee_id="14"),
        ]

    async def list_stages(self, kind, pipeline=None):
        return [Stage("UC_1S3V5Q", "Sent/Follow up", 50, StageGroup.OPEN), Stage("UC_HESITANT", "متردد", 55, StageGroup.OPEN)]

    async def get_user(self, user_id):
        return CrmUser(id=user_id, name="Ebrahim")

    def record_url(self, ref):
        return f"https://crm.example/deal/{ref.id}/"


def _app(monkeypatch) -> FastAPI:
    monkeypatch.setattr(admin_router, "SalesDashboardQueries", FakeQueries)
    monkeypatch.setattr(admin_router, "CrmRepository", FakeRepo)
    monkeypatch.setattr(admin_router, "_crm", lambda settings: FakeCrm())
    app = FastAPI()
    app.include_router(admin_router.router)
    app.dependency_overrides[admin_router._read] = lambda: object()

    async def no_session():
        yield None

    app.dependency_overrides[get_crm_session] = no_session
    FakeQueries.calls = []
    return app


async def _get(app: FastAPI, path: str) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        return await http.get(path)


async def test_leads_filter_by_funnel_goes_to_sql(monkeypatch) -> None:
    FakeQueries.rows = [_lead_row("month", "general-manager")]
    res = await _get(_app(monkeypatch), "/admin/crm/leads?funnel=booked&limit=10")
    assert res.status_code == 200
    assert FakeQueries.calls[0]["funnel"] == "booked" and FakeQueries.calls[0]["limit"] == 10
    assert (await _get(_app(monkeypatch), "/admin/crm/leads?funnel=bogus")).status_code == 422


async def test_leads_filter_by_derived_segment_pages_in_python(monkeypatch) -> None:
    FakeQueries.rows = [_lead_row("month", "general-manager"), _lead_row("3-months", "hr"), _lead_row("month", "hr")]
    app = _app(monkeypatch)
    res = await _get(app, "/admin/crm/leads?segment=S01")
    body = res.json()
    assert res.status_code == 200 and body["total"] == 1 and body["items"][0]["segments"][0] == "S01"
    assert FakeQueries.calls[0]["limit"] == admin_router.DERIVED_FILTER_CAP and FakeQueries.calls[0]["offset"] == 0
    res = await _get(app, "/admin/crm/leads?segment_tag=time:month&limit=1&offset=1")
    body = res.json()
    assert body["total"] == 2 and len(body["items"]) == 1
    assert (await _get(app, "/admin/crm/leads?segment=X1")).status_code == 422


async def test_lead_facets(monkeypatch) -> None:
    FakeQueries.rows = [_lead_row("month", "general-manager"), _lead_row("exploring", "hr")]
    res = await _get(_app(monkeypatch), "/admin/crm/leads/facets")
    body = res.json()
    assert res.status_code == 200 and body["total"] == 2
    assert body["funnel"]["registered"] == 1 and body["funnel"]["none"] == 1
    assert body["segments"]["S01"] == 1 and body["segments"]["S04"] == 1
    assert body["tags"]["time:month"] == 1


async def test_page_candidates_lists_deals_with_their_live_page(monkeypatch) -> None:
    app = _app(monkeypatch)
    res = await _get(app, "/admin/crm/pages/candidates?kind=offer")
    body = res.json()
    assert res.status_code == 200
    assert "UC_HESITANT" in FakeCrm.statuses and "UC_1S3V5Q" in FakeCrm.statuses
    first = body["items"][0]
    assert first["bitrix_deal_id"] == 7 and first["stage_name"] == "Sent/Follow up" and first["assignee_name"] == "Ebrahim"
    assert first["page"]["hash"] == "LIVE" and first["amount"] == 16395.0
    assert body["items"][1]["page"] is None
    res = await _get(app, "/admin/crm/pages/candidates?kind=offer&q=elite")
    assert [i["bitrix_deal_id"] for i in res.json()["items"]] == [7]
    res = await _get(app, "/admin/crm/pages/candidates?kind=onboarding")
    assert FakeCrm.statuses == ["WON"]


async def test_bitrix_list_deals_merges_contact_and_company_names() -> None:
    from app.modules.integrations.infrastructure.bitrix.adapter import BitrixCrmAdapter

    class Client:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        async def call(self, method, params=None, **_):
            self.calls.append((method, params or {}))
            if method == "crm.deal.list":
                return [
                    {"ID": "7", "TITLE": "Elite", "STAGE_ID": "UC_1S3V5Q", "CONTACT_ID": "11", "COMPANY_ID": "5"},
                    {"ID": "8", "TITLE": "No contact", "STAGE_ID": "UC_1S3V5Q", "CONTACT_ID": None, "COMPANY_ID": "0"},
                ]
            if method == "crm.contact.list":
                return [{"ID": "11", "NAME": "Sara", "LAST_NAME": "A"}]
            if method == "crm.company.list":
                return [{"ID": "5", "TITLE": "Elite Co"}]
            return []

    client = Client()
    rows = await BitrixCrmAdapter(client).list_deals(category_id=0, stages=["UC_1S3V5Q"])
    assert rows[0]["NAME"] == "Sara" and rows[0]["COMPANY_TITLE"] == "Elite Co"
    assert rows[1]["NAME"] is None and rows[1]["COMPANY_TITLE"] is None
    assert client.calls[0][1]["filter"] == {"STAGE_ID": ["UC_1S3V5Q"], "CATEGORY_ID": 0}
    assert client.calls[1][1]["filter"] == {"ID": [11]} and client.calls[2][1]["filter"] == {"ID": [5]}
