"""Integration events marketing reacts to (delivered by the outbox dispatcher, at least once)."""

SUBSCRIPTIONS = {
    "sales.milestone": ("app.modules.marketing.application.mirror:on_sales_milestone",),
    "sales.form_submitted": ("app.modules.marketing.application.mirror:on_form_submitted",),
    "sales.contact_snapshot": ("app.modules.marketing.application.mirror:on_contact_snapshot",),
    "sales.stage_changed": ("app.modules.marketing.application.mirror:on_stage_changed",),
    "sales.company_page_linked": ("app.modules.marketing.application.mirror:on_company_page_linked",),
    "sales.company_page_viewed": ("app.modules.marketing.application.mirror:on_company_page_viewed",),
}
