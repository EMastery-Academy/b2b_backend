"""Run a sales journey step and the marketing subscriber it feeds, in one unit test.

The tag step publishes ``sales.milestone`` (captured by the in-memory outbox); ``flush(settings)``
delivers it to marketing/application/mirror.py with the test's settings and fakes."""

from __future__ import annotations

from contextlib import asynccontextmanager

from app.modules.marketing.application import mirror


class LinkRepo:
    """Marketing contact store that remembers nothing (tests about ActiveCampaign only)."""

    def __init__(self, session=None) -> None:
        pass

    async def upsert_marketing_contact(self, **_):
        return []

    async def get_marketing_contact(self, key):
        return None


def install(monkeypatch, outbox, sync, repo_cls=LinkRepo):
    """Fake AC ``sync`` and contact store for the mirror; returns ``flush(settings)``."""

    @asynccontextmanager
    async def session():
        yield None

    monkeypatch.setattr(mirror, "_sync_b2b_contact", sync)
    monkeypatch.setattr(mirror, "marketing_session", session)
    monkeypatch.setattr(mirror, "MarketingRepository", repo_cls)

    async def flush(settings) -> int:
        monkeypatch.setattr(mirror, "get_settings", lambda: settings)
        return await outbox.deliver()

    return flush
