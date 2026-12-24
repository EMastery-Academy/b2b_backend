"""Every public router of the API. A module's routes are served only when listed here."""

from fastapi import APIRouter

from app.ai.router import router as ai_router

from app.modules.catalog.presentation.admin_router import admin_router as catalog_admin_router
from app.modules.catalog.presentation.router import router as catalog_router
from app.modules.health.presentation.router import router as health_router
from app.modules.identity.presentation.router import admin_router as identity_admin_router
from app.modules.identity.presentation.router import router as identity_router
from app.modules.marketing.presentation.activecampaign_router import router as activecampaign_admin_router
from app.modules.marketing.presentation.admin_router import router as marketing_admin_router
from app.modules.marketing.presentation.dashboard_router import router as marketing_dashboard_router
from app.modules.marketing.application.flows import register_sales_catalog as register_flow_sales_catalog
from app.modules.marketing.presentation.flow_router import router as marketing_flow_router
from app.modules.marketing.application.email_catalog import email_source as marketing_email_source
from app.modules.marketing.presentation.router import router as marketing_router
from app.modules.marketing.presentation.site_config_router import admin_router as site_config_admin_router
from app.modules.marketing.presentation.site_config_router import public_router as site_config_public_router
from app.modules.messaging.application import email_catalog
from app.modules.messaging.presentation.email_studio_router import router as email_studio_router
from app.modules.sales.application.admin_crm import stage_catalog as sales_stage_catalog
from app.modules.sales.application.email_catalog import email_source as sales_email_source
from app.modules.sales.domain.signals import SALES_SIGNALS
from app.modules.sales.domain.whatsapp_catalog import CATALOG as WHATSAPP_CATALOG
from app.modules.sales.presentation.admin_router import router as sales_admin_router
from app.modules.sales.presentation.assessments_router import admin_router as sales_assessments_admin_router
from app.modules.sales.presentation.assessments_router import router as sales_assessments_router
from app.modules.sales.presentation.bitrix_router import router as sales_bitrix_router
from app.modules.sales.presentation.dashboard_router import router as sales_dashboard_router
from app.modules.sales.presentation.inbound_router import router as sales_inbound_router
from app.modules.sales.presentation.journeys_router import router as sales_journeys_router
from app.modules.sales.presentation.meetings_router import router as sales_meetings_router
from app.modules.sales.presentation.whatsapp_router import router as whatsapp_editor_router
from app.modules.sales.presentation.needs_admin_router import router as sales_needs_admin_router
from app.modules.sales.presentation.outreach_router import router as sales_outreach_router
from app.modules.sales.presentation.router import router as sales_router
from app.modules.sales.presentation.sim_router import router as sales_sim_router
from app.platform.router import router as platform_router
from app.platform.settings_router import router as platform_settings_router
from app.platform.webhooks_router import router as platform_webhooks_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(identity_router)
api_router.include_router(identity_admin_router)
api_router.include_router(platform_router)
api_router.include_router(platform_settings_router)
api_router.include_router(platform_webhooks_router)
# Public paths kept identical to the B2C backend (/crm/*, /b2b/*) so the cutover only
# switches base URLs (landing Pages Functions, Bitrix/AC/Framer webhooks).
api_router.include_router(sales_router)
api_router.include_router(sales_admin_router)
api_router.include_router(sales_bitrix_router)
api_router.include_router(sales_dashboard_router)
api_router.include_router(sales_inbound_router)
api_router.include_router(sales_meetings_router)
api_router.include_router(sales_journeys_router)
api_router.include_router(whatsapp_editor_router)
api_router.include_router(sales_needs_admin_router)
api_router.include_router(sales_assessments_router)
api_router.include_router(sales_assessments_admin_router)
api_router.include_router(sales_outreach_router)
api_router.include_router(sales_sim_router)
api_router.include_router(marketing_router)
api_router.include_router(marketing_admin_router)
api_router.include_router(activecampaign_admin_router)
api_router.include_router(marketing_dashboard_router)
api_router.include_router(site_config_admin_router)
api_router.include_router(site_config_public_router)
api_router.include_router(marketing_flow_router)
api_router.include_router(email_studio_router)
api_router.include_router(catalog_router)
api_router.include_router(catalog_admin_router)
# AI access (tokens, OAuth consent, connected apps) for the MCP endpoint at /mcp.
api_router.include_router(ai_router)

# Composition root: the email studio (messaging) learns which keys sales and marketing send.
email_catalog.register(sales_email_source())
email_catalog.register(marketing_email_source())

def _custom_whatsapp():  # noqa: ANN202 - read per call: the setting changes at runtime
    from app.core.config import get_settings
    from app.modules.sales.domain.whatsapp_catalog import parse_custom

    return parse_custom(getattr(get_settings(), "crm_whatsapp_custom_templates", "{}"))


# The flow builder (marketing) offers sales' rep tasks and WhatsApp templates without importing sales.
register_flow_sales_catalog(
    rep_tasks=lambda: [{"key": s.key, "title": s.title} for s in SALES_SIGNALS.values()],
    whatsapp=lambda: [{"key": t.key, "category": t.category}
                      for t in [*WHATSAPP_CATALOG.values(), *_custom_whatsapp().values()]],
    stages=sales_stage_catalog,
)
