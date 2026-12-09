"""Integration events marketing reacts to (delivered by the outbox dispatcher, at least once)."""

SUBSCRIPTIONS = {
    "sales.milestone": ("app.modules.marketing.application.mirror:on_sales_milestone",),
    "sales.form_submitted": ("app.modules.marketing.application.mirror:on_form_submitted",),
    "sales.contact_snapshot": ("app.modules.marketing.application.mirror:on_contact_snapshot",),
}
