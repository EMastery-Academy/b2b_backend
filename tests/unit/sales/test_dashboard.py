"""B2B operations dashboard (sales + marketing read endpoints, app/platform/reporting.py): pure stats helpers and the read endpoints' shapes and validation."""

from datetime import UTC, date, datetime
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.modules.marketing.domain import dashboard as mkt_dash
from app.modules.marketing.infrastructure.database import get_marketing_session
from app.modules.marketing.presentation import dashboard_router as marketing_dashboard_router
from app.modules.sales.domain import dashboard as dash
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.presentation import dashboard_router

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------------- domain


def test_day_range_defaults_to_last_30_ksa_days() -> None:
    # 22:30 UTC on Dec 8 is already Dec 9 in Riyadh.
    rng = dash.day_range(None, None, now=datetime(2026, 12, 8, 22, 30, tzinfo=UTC))
    assert rng.end == date(2026, 12, 9)
    assert rng.days == 30 and rng.start == date(2026, 11, 10)


def test_day_range_bounds_are_ksa_midnights_in_naive_utc() -> None:
    rng = dash.DayRange(date(2026, 12, 1), date(2026, 12, 2))
    assert rng.start_utc == datetime(2026, 11, 30, 21, 0)
    assert rng.end_utc == datetime(2026, 12, 2, 21, 0)
    assert rng.previous() == dash.DayRange(date(2026, 11, 29), date(2026, 11, 30))


@pytest.mark.parametrize(
    "start, end",
    [(date(2026, 12, 2), date(2026, 12, 1)), (date(2025, 1, 1), date(2026, 12, 1))],
)
def test_day_range_rejects_reversed_or_huge_ranges(start, end) -> None:
    with pytest.raises(dash.RangeError):
        dash.day_range(start, end)


def test_daily_series_zero_fills_ranks_and_folds_the_tail() -> None:
    rng = dash.DayRange(date(2026, 12, 1), date(2026, 12, 3))
    rows = [
        {"day": date(2026, 12, 1), "key": "booking_form", "n": 3},
        {"day": date(2026, 12, 3), "key": "booking_form", "n": 1},
        {"day": date(2026, 12, 2), "key": "bitrix", "n": 2},
        {"day": date(2026, 12, 2), "key": "fallback", "n": 1},
        {"day": date(2026, 12, 9), "key": "bitrix", "n": 99},  # outside the range
    ]
    out = dash.daily_series(rows, rng, max_series=2)
    assert out["days"] == ["2026-12-01", "2026-12-02", "2026-12-03"]
    assert [s["key"] for s in out["series"]] == ["booking_form", "bitrix", dash.OTHER]
    assert out["series"][0]["points"] == [3, 0, 1]
    assert out["series"][2] == {"key": dash.OTHER, "total": 1, "points": [0, 1, 0]}
    assert out["total"] == 7


def test_funnel_conversion_steps() -> None:
    shaped = dash.funnel(
        {
            "SA-Registered": 40,
            "SA-Booked": 20,
            "SA-Attended": 10,
            "SA-Won": 2,
            "SA-NoShow": 5,
        }
    )
    steps = {s["tag"]: s for s in shaped["steps"]}
    assert (
        steps["SA-Registered"]["from_previous"] is None
        and steps["SA-Registered"]["from_top"] == 1.0
    )
    assert steps["SA-Booked"]["from_previous"] == 0.5
    assert (
        steps["SA-Quote"]["count"] == 0 and steps["SA-Won"]["from_previous"] is None
    )  # no quotes → no base
    assert steps["SA-Won"]["from_top"] == 0.05
    assert {"tag": "SA-NoShow", "count": 5} in shaped["exits"]


def test_message_totals_and_tag_groups() -> None:
    totals = dash.message_totals(
        [
            {"action": "email", "status": "succeeded", "n": 4},
            {"action": "email", "status": "failed", "n": 1},
            {"action": "whatsapp", "status": "skipped", "n": 2},
            {"action": "task", "status": "succeeded", "n": 9},
        ]
    )
    assert totals["email"] == {
        "succeeded": 4,
        "failed": 1,
        "skipped": 0,
        "pending": 0,
        "total": 5,
    }
    assert totals["whatsapp"]["total"] == 2 and "task" not in totals
    groups = mkt_dash.tag_groups(
        [
            {"tag": "seg:hot", "n": 3},
            {"tag": "seg:warm", "n": 5},
            {"tag": "B2B", "n": 9},
            {"tag": "stage:sql", "n": 1},
        ]
    )
    assert [g["group"] for g in groups] == ["seg", "stage", "other"]
    assert (
        groups[0]["tags"][0] == {"tag": "seg:warm", "count": 5}
        and groups[0]["total"] == 8
    )


@pytest.mark.parametrize(
    "workflow_id, kind",
    [
        ("crm-lead-1", "lead"),
        ("crm-deal-9", "deal"),
        ("crm-mkt-hot-x", "marketing"),
        ("crm-seq-A-lead-1", "sequence"),
        ("x", "other"),
    ],
)
def test_workflow_kind(workflow_id, kind) -> None:
    assert dash.workflow_kind(workflow_id) == kind


# ---------------------------------------------------------------------- endpoints


class FakeSales:
    calls: list[tuple[str, dict]] = []

    def __init__(self, session) -> None:
        pass

    async def lead_count(self, rng):
        FakeSales.calls.append(("lead_count", {"start": rng.start}))
        return 10 if rng.end >= date(2026, 12, 1) else 5

    async def tag_counts(self, rng):
        return {"SA-Registered": 10, "SA-Booked": 4, "SA-Won": 1}

    async def messages_daily(self, rng):
        return [
            {"day": rng.start, "action": "email", "status": "succeeded", "n": 3},
            {"day": rng.end, "action": "email", "status": "succeeded", "n": 2},
            {"day": rng.end, "action": "whatsapp", "status": "failed", "n": 1},
        ]

    async def lead_breakdown(self, rng, group_by, top=10):
        return [{"key": "booking_form" if group_by == "source" else "SA", "n": 7}]

    async def journey_counts(self):
        return {"running_lead": 3, "running_deal": 1, "failed_steps_24h": 0}

    async def leads_daily(self, rng, group_by):
        FakeSales.calls.append(("leads_daily", {"group_by": group_by}))
        return [{"day": rng.start, "key": "google", "n": 2}]

    async def list_steps(self, **kwargs):
        FakeSales.calls.append(("list_steps", kwargs))
        row = {
            "workflow_id": "crm-mkt-hot-abc",
            "step_key": "email_1",
            "action": "email",
            "status": "succeeded",
            "attempts": 1,
            "provider_reference": None,
            "detail": None,
            "error": None,
            "created_at": datetime(2026, 12, 9, 8, 0),
            "executed_at": None,
            "kind": None,
            "lead_id": None,
            "bitrix_entity_id": None,
            "company": None,
            "full_name": None,
        }
        return [row], 1


class FakeMarketing:
    def __init__(self, session) -> None:
        pass

    async def list_contacts(self, **kwargs):
        row = {
            "email": "sara@elite.sa",
            "full_name": "Sara",
            "company": "Elite",
            "lead_id": uuid4(),
            "tags_json": '["seg:hot", "stage:sql"]',
            "intent_score": 55,
            "last_signal_at": None,
            "last_marketing_email_at": None,
            "intent_alerted_at": None,
            "created_at": datetime(2026, 12, 1),
            "updated_at": datetime(2026, 12, 2),
        }
        return [row], 1

    async def tag_counts(self):
        return [{"tag": "seg:hot", "n": 2}]

    async def contact_total(self):
        return 2


def _app(monkeypatch) -> FastAPI:
    monkeypatch.setattr(dashboard_router, "SalesDashboardQueries", FakeSales)
    monkeypatch.setattr(
        marketing_dashboard_router, "MarketingDashboardQueries", FakeMarketing
    )
    app = FastAPI()
    app.include_router(dashboard_router.router)
    app.include_router(marketing_dashboard_router.router)
    app.dependency_overrides[dashboard_router._read] = lambda: object()
    app.dependency_overrides[marketing_dashboard_router._read] = lambda: object()

    async def no_session():
        yield None

    app.dependency_overrides[get_crm_session] = no_session
    app.dependency_overrides[get_marketing_session] = no_session
    FakeSales.calls = []
    return app


async def _get(app: FastAPI, path: str) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as http:
        return await http.get(path)


async def test_overview_shape(monkeypatch) -> None:
    res = await _get(
        _app(monkeypatch), "/admin/crm/stats/overview?from=2026-12-01&to=2026-12-07"
    )
    assert res.status_code == 200
    body = res.json()
    assert body["range"] == {"from": "2026-12-01", "to": "2026-12-07"}
    assert body["leads"] == {"value": 10, "previous": 5, "delta": 1.0}
    assert body["booked"]["value"] == 4 and body["lead_to_won"] == 0.1
    assert (
        body["messages"]["email"]["succeeded"] == 5
        and body["messages"]["whatsapp"]["failed"] == 1
    )
    assert body["by_source"] == [{"key": "booking_form", "count": 7}]
    # the previous period is the 7 days before
    assert ("lead_count", {"start": date(2026, 11, 24)}) in FakeSales.calls


async def test_stats_validation(monkeypatch) -> None:
    app = _app(monkeypatch)
    assert (
        await _get(app, "/admin/crm/stats/funnel?from=2026-12-07&to=2026-12-01")
    ).status_code == 422
    assert (await _get(app, "/admin/crm/stats/leads?group_by=email")).status_code == 422
    res = await _get(
        app, "/admin/crm/stats/leads?from=2026-12-01&to=2026-12-02&group_by=utm_source"
    )
    assert res.status_code == 200 and res.json()["series"][0] == {
        "key": "google",
        "total": 2,
        "points": [2, 0],
    }
    assert ("leads_daily", {"group_by": "utm_source"}) in FakeSales.calls


async def test_messages_series_keyed_by_action_and_status(monkeypatch) -> None:
    res = await _get(
        _app(monkeypatch), "/admin/crm/stats/messages?from=2026-12-01&to=2026-12-02"
    )
    body = res.json()
    assert {s["key"] for s in body["series"]} == {"email:succeeded", "whatsapp:failed"}
    assert body["totals"]["email"]["total"] == 5


async def test_step_feed_maps_kind_to_prefix(monkeypatch) -> None:
    res = await _get(_app(monkeypatch), "/admin/crm/steps?kind=marketing&status=failed")
    assert res.status_code == 200
    assert res.json()["items"][0]["workflow_kind"] == "marketing"
    _, kwargs = next(call for call in FakeSales.calls if call[0] == "list_steps")
    assert kwargs["workflow_prefix"] == "crm-mkt-" and kwargs["status"] == "failed"


async def test_marketing_contacts_and_tags(monkeypatch) -> None:
    app = _app(monkeypatch)
    contacts = (
        await _get(app, "/admin/crm/marketing/contacts?sort=score&min_score=50")
    ).json()
    assert (
        contacts["items"][0]["tags"] == ["seg:hot", "stage:sql"]
        and contacts["items"][0]["intent_score"] == 55
    )
    tags = (await _get(app, "/admin/crm/marketing/tags")).json()
    assert tags == {
        "contacts": 2,
        "groups": [
            {"group": "seg", "tags": [{"tag": "seg:hot", "count": 2}], "total": 2}
        ],
    }
