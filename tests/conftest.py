import os
from pathlib import Path

# Unit tests never read a developer's .env (real provider keys, prod-like flags).
os.environ["ENV_FILE"] = str(Path(__file__).parent / ".env.test")
os.environ.setdefault("ENVIRONMENT", "test")

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def disable_rate_limiting_for_unit_tests():
    from app.core.config import get_settings

    settings = get_settings()
    previous = settings.rate_limit_enabled
    settings.rate_limit_enabled = False
    try:
        yield
    finally:
        settings.rate_limit_enabled = previous


@pytest.fixture(autouse=True)
def disable_shared_caches_for_unit_tests():
    # The public response cache is Redis-backed; a developer's local Redis must not leak in.
    from app.core.config import get_settings

    settings = get_settings()
    previous = settings.public_cache_enabled
    settings.public_cache_enabled = False
    try:
        yield
    finally:
        settings.public_cache_enabled = previous


@pytest.fixture(autouse=True)
def no_outbound_webhooks_in_unit_tests():
    # The in-memory outbox runs every subscriber; the webhook sender would open a database session.
    # tests/unit/ai/test_webhooks_hub.py drives WebhookService directly with its own settings.
    from app.core.config import get_settings

    settings = get_settings()
    previous = settings.webhooks_outbound_enabled
    settings.webhooks_outbound_enabled = False
    try:
        yield
    finally:
        settings.webhooks_outbound_enabled = previous


@pytest.fixture(autouse=True)
def outbox(monkeypatch):
    """Unit tests never write platform.outbox: published events land in memory."""
    from app.platform import events
    from tests.outbox import MemoryOutbox

    memory = MemoryOutbox()
    monkeypatch.setattr(events, "publish_now", memory.publish_now)
    return memory
