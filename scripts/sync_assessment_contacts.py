"""Send everyone who already finished an assessment to ActiveCampaign (list, tags, contact fields).

    python scripts/sync_assessment_contacts.py            # counts only, sends nothing
    python scripts/sync_assessment_contacts.py --apply

On the server: ansible-playbook infra/ansible/run-script.yml -e script=sync_assessment_contacts.py [-e args=--apply]
Needs the image that has the assessment list, and the ActiveCampaign setup run once (new fields).
Safe to repeat. Oldest first, so the fields end with a person's latest attempt. Joining the list or
getting a tag starts any ActiveCampaign automation that listens for it.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

if "__file__" in globals():  # fed on stdin by infra/ansible/run-script.yml: PYTHONPATH is set there
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


async def main(apply: bool) -> None:
    from app.core.config import get_settings
    from app.modules.integrations.infrastructure.activecampaign.client import sync_b2b_contact
    from app.modules.marketing.application import mirror
    from app.modules.messaging.application.b2b_email import recipient_allowed
    from app.modules.sales.application.assessments import EXPORT_LIMIT, AssessmentService
    from app.modules.sales.domain.forms import ASSESSMENT_FORM
    from app.modules.sales.infrastructure.assessment_repository import AssessmentRepository
    from app.modules.sales.infrastructure.database import crm_session
    from app.platform.events import IntegrationEvent

    settings = get_settings()
    print(f"ActiveCampaign on: {settings.activecampaign_b2b_enabled}, list: {settings.activecampaign_b2b_assessment_list_id}")
    if apply and not settings.activecampaign_b2b_enabled:
        raise SystemExit("ACTIVECAMPAIGN_B2B_ENABLED is off: nothing sent")

    events: list[IntegrationEvent] = []
    async with crm_session() as session:
        repo = AssessmentRepository(session)
        service = AssessmentService(repo, settings)
        for assessment in await repo.list_assessments():
            docs = {v["version_id"]: v["doc"] for v in await repo.versions(assessment["assessment_id"])}
            rows, _ = await repo.list_responses(assessment["assessment_id"], {"status": "completed"}, limit=EXPORT_LIMIT, offset=0)
            done = [r for r in rows if r["status"] == "completed" and recipient_allowed(settings, r["email"])]
            print(f"{assessment['slug']}: {len(done)} finished")
            for row in done:
                events.append(IntegrationEvent("sales.form_submitted", f"resync:{row['response_id']}", {
                    "form_key": ASSESSMENT_FORM, "lead_created": False, "completed_at": row["completed_at"],
                    **{key: row.get(key) for key in ("email", "full_name", "phone", "company")},
                    **service.marketing_meta(assessment, docs[row["version_id"]], row),
                }))
    if not apply:
        print("Nothing sent. Add --apply to send.")
        return

    sent = 0

    async def sync(config, **kwargs):  # noqa: ANN001, ANN003
        nonlocal sent
        await sync_b2b_contact(config, **kwargs)
        sent += 1

    for event in sorted(events, key=lambda e: e.payload["completed_at"]):
        await mirror.on_form_submitted(event, sync=sync)  # logs a failure and goes on
    print(f"Sent {sent} of {len(events)}")


asyncio.run(main("--apply" in sys.argv[1:]))
