"""B2B landing runtime config: validation, admin save with revisions, the public read."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.modules.marketing.domain import site_config as site
from app.modules.marketing.infrastructure.database import get_marketing_session
from app.modules.marketing.infrastructure.site_config_repository import SiteConfigConflict
from app.modules.marketing.presentation import site_config_router as router

pytestmark = pytest.mark.anyio


def test_valid_config_is_normalised():
    out = site.validate_site_config({
        "pixels": {"meta": ["1234567890", " 1234567890 ", ""], "gtag": ["g-abc123"], "ac_account_id": "1000"},
        "sections": [{"key": "faq", "visible": True}, {"key": "pricing"}, {"key": "booking", "visible": False}],
        "junk": 1,
    })
    assert out == {
        "pixels": {"meta": ["1234567890"], "gtag": ["G-ABC123"], "ac_account_id": "1000"},
        "sections": [{"key": "faq", "visible": True}, {"key": "pricing", "visible": True}, {"key": "booking", "visible": False}],
    }


def test_null_parts_keep_the_landing_defaults():
    assert site.validate_site_config({}) == {"pixels": None, "sections": None}
    assert site.public_view(None) == {"configured": False, "pixels": None, "sections": None, "updated_at": None}


def test_every_problem_is_listed():
    with pytest.raises(site.SiteConfigError) as exc:
        site.validate_site_config({
            "pixels": {"meta": ["abc"], "gtag": ["UA-1"], "ac_account_id": "x1"},
            "sections": [{"key": "hero"}, {"key": "faq"}, {"key": "faq"}],
        })
    errors = exc.value.errors
    assert any(e.startswith("pixels.meta[0]") for e in errors)
    assert any(e.startswith("pixels.gtag[0]") for e in errors)
    assert any(e.startswith("pixels.ac_account_id") for e in errors)
    assert any("unknown section 'hero'" in e for e in errors)
    assert any("listed twice" in e for e in errors)


def test_too_many_ids():
    with pytest.raises(site.SiteConfigError):
        site.validate_site_config({"pixels": {"meta": [str(10_000 + i) for i in range(6)]}})


class FakeRepo:
    row: dict | None = None
    fail = False

    def __init__(self, session=None):
        pass

    async def get(self, key):
        if FakeRepo.fail:
            raise RuntimeError("db down")
        return FakeRepo.row

    async def save(self, key, config, *, base_revision, by):
        current = int(FakeRepo.row["revision"]) if FakeRepo.row else 0
        if base_revision != current:
            raise SiteConfigConflict(current)
        FakeRepo.row = {"config": config, "revision": current + 1, "updated_by": by, "updated_at": None}
        return current + 1


def _app(monkeypatch) -> FastAPI:
    monkeypatch.setattr(router, "SiteConfigRepository", FakeRepo)
    FakeRepo.row, FakeRepo.fail = None, False
    app = FastAPI()
    app.include_router(router.admin_router)
    app.include_router(router.public_router)
    app.dependency_overrides[router._read] = lambda: SimpleNamespace(email="ops@example.com")
    app.dependency_overrides[router._write] = lambda: SimpleNamespace(email="ops@example.com")

    async def no_session():
        yield None

    app.dependency_overrides[get_marketing_session] = no_session
    return app


async def _call(app, method, path, json=None):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        return await http.request(method, path, json=json)


async def test_save_then_public_read(monkeypatch):
    app = _app(monkeypatch)
    first = await _call(app, "GET", "/admin/crm/site-config")
    assert first.status_code == 200 and first.json()["revision"] == 0
    assert [s["key"] for s in first.json()["sections"]] == list(site.SECTION_KEYS)

    public = await _call(app, "GET", "/b2b/site-config")
    assert public.json()["configured"] is False and public.headers["cache-control"] == "public, max-age=60"

    body = {"config": {"pixels": {"meta": ["123456"]}, "sections": [{"key": "faq", "visible": False}]}, "base_revision": 0}
    saved = await _call(app, "PUT", "/admin/crm/site-config", body)
    assert saved.status_code == 200 and saved.json() == {"revision": 1}
    assert FakeRepo.row["updated_by"] == "ops@example.com"

    public = (await _call(app, "GET", "/b2b/site-config")).json()
    assert public["configured"] is True and public["sections"] == [{"key": "faq", "visible": False}]
    assert public["pixels"] == {"meta": ["123456"], "gtag": [], "ac_account_id": None}


async def test_stale_and_invalid_saves(monkeypatch):
    app = _app(monkeypatch)
    await _call(app, "PUT", "/admin/crm/site-config", {"config": {}, "base_revision": 0})
    stale = await _call(app, "PUT", "/admin/crm/site-config", {"config": {}, "base_revision": 0})
    assert stale.status_code == 409 and stale.json()["detail"]["current_revision"] == 1
    bad = await _call(app, "PUT", "/admin/crm/site-config", {"config": {"sections": [{"key": "nope"}]}, "base_revision": 1})
    assert bad.status_code == 422 and bad.json()["detail"]["errors"]


async def test_public_read_never_fails(monkeypatch):
    app = _app(monkeypatch)
    FakeRepo.fail = True
    out = await _call(app, "GET", "/b2b/site-config")
    assert out.status_code == 200 and out.json()["configured"] is False
