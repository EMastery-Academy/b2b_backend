import asyncio
from datetime import datetime, timezone

from app.platform.outbox import Delivery, OutboxDispatcher, backoff_seconds


class MemoryStore:
    def __init__(self, deliveries):
        self.pending = list(deliveries)
        self.done: list[int] = []
        self.failed: list[tuple[int, str, int | None]] = []

    async def claim(self, limit):
        batch, self.pending = self.pending[:limit], self.pending[limit:]
        return batch

    async def mark_done(self, outbox_id):
        self.done.append(outbox_id)

    async def mark_failed(self, outbox_id, *, error, retry_in_seconds):
        self.failed.append((outbox_id, error, retry_in_seconds))


def _delivery(outbox_id, subscriber, attempts=1):
    return Delivery(outbox_id, "sales.lead_created", f"lead:{outbox_id}", subscriber, {"lead_id": outbox_id},
                    datetime.now(timezone.utc), attempts)


def test_backoff_grows_and_caps():
    assert [backoff_seconds(n) for n in (1, 2, 3)] == [5, 10, 20]
    assert backoff_seconds(30) == 3600


def test_dispatcher_marks_done_retries_and_dead_letters():
    seen = []

    async def ok(event):
        seen.append(event.key)

    async def boom(event):
        raise RuntimeError("provider down")

    handlers = {"ok": ok, "boom": boom}
    store = MemoryStore([_delivery(1, "ok"), _delivery(2, "boom", attempts=2), _delivery(3, "boom", attempts=5)])
    dispatcher = OutboxDispatcher(store, max_attempts=5, resolver=handlers.__getitem__)
    assert asyncio.run(dispatcher.run_once(10)) == 3
    assert seen == ["lead:1"] and store.done == [1]
    assert store.failed[0][0] == 2 and store.failed[0][2] == 10  # retried with backoff
    assert store.failed[1][0] == 3 and store.failed[1][2] is None  # dead letter
    assert "provider down" in store.failed[1][1]
