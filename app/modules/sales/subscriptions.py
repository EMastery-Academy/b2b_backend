"""Integration events sales reacts to (delivered by the outbox dispatcher, at least once)."""

SUBSCRIPTIONS = {
    "marketing.sales_signal": ("app.modules.sales.application.subscribers:on_sales_signal",),
    "marketing.unsubscribed": ("app.modules.sales.application.subscribers:on_unsubscribed",),
    "marketing.whatsapp_requested": ("app.modules.sales.application.subscribers:on_whatsapp_requested",),
}
