"""Load «مؤشر جاهزية فريق المبيعات» as a draft assessment. Does nothing when it is already there.

    python scripts/seed_assessments.py

On the server: ansible-playbook infra/ansible/run-script.yml -e script=seed_assessments.py
Run after migrations/20270227_crm_assessments.sql. Publishing stays a decision in the dashboard.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

if "__file__" in globals():  # fed on stdin by infra/ansible/run-script.yml: PYTHONPATH is set there
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.modules.sales.domain.assessment_templates import SALES_READINESS, SALES_READINESS_SLUG  # noqa: E402
from app.modules.sales.domain.assessments import validate_doc  # noqa: E402


async def main() -> None:
    from app.modules.sales.infrastructure.assessment_repository import AssessmentRepository
    from app.modules.sales.infrastructure.database import crm_session

    assert validate_doc(SALES_READINESS) == []
    async with crm_session() as session:
        repo = AssessmentRepository(session)
        if await repo.get_by_slug(SALES_READINESS_SLUG):
            print(f"{SALES_READINESS_SLUG}: already there, nothing changed")
            return
        row = await repo.create(slug=SALES_READINESS_SLUG, title=SALES_READINESS["title"], draft=SALES_READINESS,
                                settings={}, updated_by="seed")
        print(f"{SALES_READINESS_SLUG}: draft created ({row['assessment_id']})")


asyncio.run(main())
