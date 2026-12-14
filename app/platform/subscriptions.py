"""Integration events the platform reacts to: every outbound-webhook event goes to the webhook sender."""

from app.platform.webhooks import OUTBOUND_EVENTS, SUBSCRIBER

SUBSCRIPTIONS = {event: (SUBSCRIBER,) for event in OUTBOUND_EVENTS}
