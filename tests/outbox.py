"""In-memory outbox for unit tests: ``publish_now`` records events instead of writing
``platform.outbox``; ``deliver()`` runs the subscribers like the dispatcher would."""

from __future__ import annotations

from app.platform.events import IntegrationEvent, resolve_handler, subscribers_for


class MemoryOutbox:
    def __init__(self) -> None:
        self.events: list[IntegrationEvent] = []
        self._keys: set[str] = set()

    async def publish_now(self, event: IntegrationEvent) -> int:
        if event.key in self._keys or not subscribers_for(event.name):
            return 0
        self._keys.add(event.key)
        self.events.append(event)
        return len(subscribers_for(event.name))

    def named(self, name: str) -> list[IntegrationEvent]:
        return [event for event in self.events if event.name == name]

    async def deliver(self, name: str | None = None) -> int:
        """Deliver (and drop) the queued events, optionally only ``name``. Returns the count."""
        pending = [event for event in self.events if name is None or event.name == name]
        self.events = [event for event in self.events if event not in pending]
        for event in pending:
            for path in subscribers_for(event.name):
                await resolve_handler(path)(event)
        return len(pending)
