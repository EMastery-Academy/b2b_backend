import httpx
import pytest

from app.modules.integrations.infrastructure.bitrix import client as bitrix_client
from app.modules.integrations.infrastructure.bitrix.client import BitrixClient, BitrixError, BitrixNotConfigured

pytestmark = pytest.mark.anyio

WEBHOOK = "https://crm.example.com/rest/1/super-secret-token/"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def instant(_seconds):
        return None

    monkeypatch.setattr(bitrix_client.asyncio, "sleep", instant)


def _client(handler) -> BitrixClient:
    return BitrixClient(WEBHOOK, requests_per_second=1000, transport=httpx.MockTransport(handler))


async def test_call_posts_json_to_method_url() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.content))
        return httpx.Response(200, json={"result": 42})

    assert await _client(handler).call("crm.lead.add", {"fields": {"TITLE": "x"}}) == 42
    assert seen[0][0] == WEBHOOK + "crm.lead.add.json"


async def test_query_limit_is_retried_then_succeeds() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(503, json={"error": "QUERY_LIMIT_EXCEEDED", "error_description": "Too many"})
        return httpx.Response(200, json={"result": [1]})

    assert await _client(handler).call("crm.lead.list") == [1]
    assert calls["n"] == 3


async def test_business_errors_are_not_retried_and_never_leak_the_webhook() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, json={"error": "ACCESS_DENIED", "error_description": "no scope"})

    with pytest.raises(BitrixError) as info:
        await _client(handler).call("tasks.task.add")
    assert calls["n"] == 1
    assert info.value.code == "ACCESS_DENIED"
    assert "super-secret-token" not in str(info.value)


async def test_list_all_follows_next() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        start = int(__import__("json").loads(request.content).get("start", 0))
        if start == 0:
            return httpx.Response(200, json={"result": [{"ID": "1"}], "next": 50})
        return httpx.Response(200, json={"result": [{"ID": "2"}]})

    rows = await _client(handler).list_all("crm.deal.list", {"filter": {}})
    assert [row["ID"] for row in rows] == ["1", "2"]


def test_missing_webhook_is_reported() -> None:
    with pytest.raises(BitrixNotConfigured):
        BitrixClient(None)


async def test_deleted_record_is_not_found_and_never_retried() -> None:
    from app.modules.integrations.domain.errors import CrmRecordNotFound

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, json={"error": "", "error_description": "Not found"})

    with pytest.raises(CrmRecordNotFound) as caught:
        await _client(handler).call("crm.lead.get", {"id": 3416})
    assert isinstance(caught.value, BitrixError) and caught.value.code == "NOT_FOUND"
    assert calls["n"] == 1


async def test_other_400s_stay_generic_errors() -> None:
    from app.modules.integrations.domain.errors import CrmRecordNotFound

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "ERROR_CORE", "error_description": "Bad field"})

    with pytest.raises(BitrixError) as caught:
        await _client(handler).call("crm.lead.add", {})
    assert not isinstance(caught.value, CrmRecordNotFound)
