"""Assessments end to end: the public quiz, delivery of a result, and the dashboard.

A finished attempt becomes a ``crm.form_submissions`` row of the ``sales-assessment`` form, so the
team email, the Bitrix lead and their retries are the ones every landing form already has. It never
starts a sales journey: the lead has the forms originator and a source description that the CRM
router does not adopt (services.py), and marketing gets no ``lead_created`` for it.
"""

from __future__ import annotations

import copy
import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from app.core.config import Settings
from app.modules.sales.domain import assessments as rules
from app.modules.sales.domain.assessment_analytics import analytics
from app.modules.sales.domain.forms import ASSESSMENT_FORM, SUBMISSION_META
from app.modules.sales.infrastructure.assessment_repository import AssessmentRepository, SlugTaken
from app.platform.calendar import BusinessCalendar

logger = logging.getLogger("app.crm.assessments")

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
EMAIL_ATTEMPTS = 6
MAX_DAYS = 366
EXPORT_LIMIT = 20_000
# Filters that only a finished attempt can match.
FINISHED_FILTERS = ("team_size", "level_id", "option")


def assessments_on(settings: Settings) -> bool:
    return bool(getattr(settings, "crm_assessments_enabled", True))


class AssessmentError(Exception):
    def __init__(self, code: str, issues: list[rules.Issue] | None = None, current_revision: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.issues = [i.as_dict() for i in issues or []]
        self.current_revision = current_revision


class AssessmentService:
    def __init__(self, repo: AssessmentRepository, settings: Settings) -> None:
        self._repo = repo
        self._settings = settings
        self._tz = BusinessCalendar().tz

    # ------------------------------------------------------------------ public

    def result_url(self, slug: str, token: str) -> str:
        return f"{self._settings.crm_assessments_base_url.rstrip('/')}/assessments/{slug}/r/{token}"

    async def public_list(self) -> list[dict[str, Any]]:
        return [
            {"slug": row["slug"], "title": row["doc"]["title"], "summary": row["doc"]["summary"],
             "minutes": row["doc"]["minutes"], "questions": len(row["doc"]["questions"])}
            for row in await self._repo.published()
        ]

    async def _published(self, slug: str) -> dict[str, Any]:
        row = await self._repo.get_by_slug(slug) if rules.slug_ok(slug) else None
        if row is None or row["status"] != "published" or not row["live_version_id"]:
            raise AssessmentError("not_found")
        return row

    async def public_view(self, slug: str) -> dict[str, Any]:
        row = await self._published(slug)
        version = await self._repo.get_version(row["live_version_id"]) or {}
        return {"slug": slug, "version_id": version["version_id"], **rules.public_doc(version["doc"])}

    async def _attempt(self, slug: str, respondent: Any, version_id: Any, attribution: dict[str, Any],
                       source_ip: str | None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """(assessment, response, document answered). An attempt keeps the version it started with, and
        can be finished after the assessment was taken down; only new attempts need it published."""
        if not isinstance(respondent, str) or not rules.KEY_RE.match(respondent):
            raise AssessmentError("invalid", [rules.Issue("/respondent", "غير صالح")])
        assessment = await self._repo.get_by_slug(slug) if rules.slug_ok(slug) else None
        if assessment is None:
            raise AssessmentError("not_found")
        response = await self._repo.response_by_key(assessment["assessment_id"], respondent)
        if response is None:
            await self._published(slug)
            version = await self._repo.get_version(version_id) if isinstance(version_id, str) and UUID_RE.match(version_id) else None
            if version is None or version["assessment_id"] != assessment["assessment_id"]:
                version = await self._repo.get_version(assessment["live_version_id"])
            response = await self._repo.start_response(
                assessment_id=assessment["assessment_id"], version_id=(version or {})["version_id"],
                respondent_key=respondent, token=secrets.token_hex(16), attribution=attribution, source_ip=source_ip,
            )
        version = await self._repo.get_version(response["version_id"]) or {}
        return assessment, response, version["doc"]

    @staticmethod
    def _with_points(doc: dict[str, Any], answers: dict[str, str]) -> dict[str, tuple[str, int | None]]:
        return {q: (o, rules.points_of(doc, q, o)) for q, o in answers.items()}

    async def save_progress(self, slug: str, *, respondent: Any, version_id: Any, answers: Any,
                            attribution: dict[str, Any], source_ip: str | None) -> dict[str, Any]:
        _, response, doc = await self._attempt(slug, respondent, version_id, attribution, source_ip)
        cleaned, issues = rules.clean_answers(doc, answers, final=False)
        if issues:
            raise AssessmentError("invalid", issues)
        saved = await self._repo.save_progress(response["response_id"], self._with_points(doc, cleaned))
        return {"status": "saved" if saved else "completed"}

    async def submit(self, slug: str, *, respondent: Any, version_id: Any, answers: Any, contact: Any,
                     attribution: dict[str, Any], source_ip: str | None) -> tuple[dict[str, Any], str | None]:
        """(reply, response id to deliver). Sending the same attempt again returns the first result."""
        assessment, response, doc = await self._attempt(slug, respondent, version_id, attribution, source_ip)
        if response["status"] != "completed":
            cleaned, issues = rules.clean_answers(doc, answers, final=True)
            person, contact_issues = rules.clean_contact(doc, contact)
            if issues or contact_issues:
                raise AssessmentError("invalid", [*issues, *contact_issues])
            result = rules.score(doc, cleaned)
            first = await self._repo.complete(response["response_id"], answers=self._with_points(doc, cleaned),
                                              contact=person, result=result)
        else:
            first = False
        stored = await self._repo.get_response(response["response_id"]) or {}
        reply = {"token": stored["result_token"], "result": rules.result_view(doc, stored["result"])}
        return {**reply, "slug": assessment["slug"]}, response["response_id"] if first else None

    async def result(self, token: str) -> dict[str, Any]:
        row = await self._repo.response_by_token(token) if rules.KEY_RE.match(token or "") else None
        if row is None or row["status"] != "completed":
            raise AssessmentError("not_found")
        assessment = await self._repo.get(row["assessment_id"]) or {}
        version = await self._repo.get_version(row["version_id"]) or {}
        # No contact details: the link may be forwarded.
        return {"slug": assessment["slug"], "completed_at": row["completed_at"],
                "result": rules.result_view(version["doc"], row["result"])}

    async def booking_context(self, token: str | None) -> dict[str, Any] | None:
        """What a booking lead carries when the person came from their result."""
        try:
            found = await self.result(token or "")
        except AssessmentError:
            return None
        result = found["result"]
        return {"title": result["title"], "score": result["score"], "level": result["level"]["name"],
                "url": self.result_url(found["slug"], token or "")}

    # ------------------------------------------------------------------ delivery

    async def deliver(self, response_id: str, *, forms: Any, after_submission: Callable[[str], Awaitable[None]], sender: Any) -> None:
        """The lead (once) and the result email. Safe to repeat; the worker calls it for what is missing."""
        row = await self._repo.get_response(response_id)
        if row is None or row["status"] != "completed":
            return
        assessment = await self._repo.get(row["assessment_id"]) or {}
        version = await self._repo.get_version(row["version_id"]) or {}
        doc = version["doc"]
        view = rules.result_view(doc, row["result"])
        url = self.result_url(assessment["slug"], row["result_token"])
        if row["submission_id"] is None:
            answers = await self._repo.answers(response_id)
            contact = {key: row.get(key) for key in ("full_name", "email", "phone", "company")}
            submission, created = await forms.insert_form_submission(
                form_key=ASSESSMENT_FORM, external_id=response_id, contact=contact, source_ip=row["source_ip"],
                user_agent=None, channel="assessment", payload=self._payload(assessment, doc, row, view, url, answers, contact),
            )
            submission_id = str(submission["submission_id"])
            await self._repo.set_submission(response_id, submission_id)
            if created:
                await after_submission(submission_id)
        await self._send_result(row, view, url, sender)

    def _payload(self, assessment: dict[str, Any], doc: dict[str, Any], row: dict[str, Any], view: dict[str, Any],
                 url: str, answers: dict[str, str], contact: dict[str, Any]) -> dict[str, Any]:
        labels = {f["id"]: f["label"] for f in doc["contact"]["fields"]}
        person = {**row, "team_size": rules.team_size_label(doc, row["team_size"])}
        config = assessment.get("settings") or {}
        priorities = [a["label"] for a in view["axes"] if a["id"] in view["priorities"]]
        return {
            **{labels[key]: person[key] for key in rules.CONTACT_FIELDS if key in labels and person.get(key)},
            "الدرجة": f"{view['score']} من 100",
            "المستوى": view["level"]["name"],
            "الأولويات": "، ".join(priorities) or "—",
            "رابط النتيجة": url,
            **{f"س{a['number']}. {a['question']}": a["answer"] or "—" for a in rules.answer_rows(doc, answers)},
            SUBMISSION_META: {
                "title": f"تقييم «{doc['title']}»",
                "notify": config.get("notify") or [],
                "assigned_by_id": config.get("assigned_by_id"),
                "contact": contact,
                "job_title": row.get("job_title"),
                **self.marketing_meta(assessment, doc, row),
            },
        }

    def marketing_meta(self, assessment: dict[str, Any], doc: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
        """Tags and details of a finished attempt for the marketing contact."""
        view = rules.result_view(doc, row["result"])
        done = row.get("completed_at")
        return {
            "tags": [f"assessment:{assessment['slug']}", f"assessment-level:{row['level_id']}"],
            "assessment": {
                "title": doc["title"],
                "score": view["score"],
                "level": view["level"]["name"],
                "priorities": "، ".join(a["label"] for a in view["axes"] if a["id"] in view["priorities"]),
                "result_url": self.result_url(assessment["slug"], row["result_token"]),
                "completed_on": done.replace(tzinfo=UTC).astimezone(self._tz).date().isoformat() if done else None,
                "job_title": row.get("job_title"),
                "team_size": rules.team_size_label(doc, row.get("team_size")),
                **{key: row.get(key) for key in ("utm_source", "utm_medium", "utm_campaign")},
            },
        }

    async def _send_result(self, row: dict[str, Any], view: dict[str, Any], url: str, sender: Any) -> None:
        from app.modules.messaging.application.b2b_email import recipient_allowed
        from app.modules.sales.application.assessment_emails import result_email

        response_id = row["response_id"]
        if not await self._repo.claim_email(response_id, max_attempts=EMAIL_ATTEMPTS):
            return
        if not recipient_allowed(self._settings, row["email"]):  # outside production: test recipients only
            await self._repo.set_email_status(response_id, "skipped")
            logger.info("crm_assessment_email_not_allowed", extra={"response_id": response_id})
            return
        try:
            await sender.send(result_email(self._settings, view=view, name=row["full_name"], to=row["email"], url=url))
        except Exception as exc:  # noqa: BLE001 - the worker tries again
            logger.warning("crm_assessment_email_failed", extra={"response_id": response_id, "error": str(exc)[:200]})
            await self._repo.set_email_status(response_id, "failed")
            return
        await self._repo.set_email_status(response_id, "sent")

    # ------------------------------------------------------------------ dashboard: editing

    async def _get(self, assessment_id: str) -> dict[str, Any]:
        row = await self._repo.get(assessment_id) if UUID_RE.match(assessment_id or "") else None
        if row is None:
            raise AssessmentError("not_found")
        return row

    async def _admin_view(self, row: dict[str, Any]) -> dict[str, Any]:
        versions = await self._repo.versions(row["assessment_id"])
        live = next((v for v in versions if v["version_id"] == row["live_version_id"]), None)
        return {
            **{key: row[key] for key in ("assessment_id", "slug", "title", "status", "revision", "draft", "settings",
                                         "updated_by", "created_at", "updated_at")},
            "url": f"{self._settings.crm_assessments_base_url.rstrip('/')}/assessments/{row['slug']}",
            "issues": [i.as_dict() for i in rules.validate_doc(row["draft"])],
            "unpublished_changes": live is None or live["doc"] != row["draft"],
            "versions": [{"version_id": v["version_id"], "version": v["version_no"], "published_at": v["published_at"],
                          "published_by": v["published_by"], "live": v is live and row["status"] == "published"}
                         for v in versions],
        }

    async def admin_list(self) -> list[dict[str, Any]]:
        rows = await self._repo.list_assessments()
        return [{**row, "avg_score": round(row["avg_score"], 1) if row["avg_score"] is not None else None,
                 "completion_rate": round(100 * row["completed"] / row["started"], 1) if row["started"] else None}
                for row in rows]

    async def admin_get(self, assessment_id: str) -> dict[str, Any]:
        return await self._admin_view(await self._get(assessment_id))

    async def create(self, *, title: str, slug: str, copy_from: str | None, by: str | None) -> dict[str, Any]:
        """A new draft: a copy of ``copy_from``, else a blank one."""
        from app.modules.sales.domain.assessment_templates import blank_assessment

        self._check_slug(slug)
        source = await self._get(copy_from) if copy_from else None
        draft = copy.deepcopy(source["draft"]) if source else blank_assessment(title)
        draft["title"] = title
        try:
            row = await self._repo.create(slug=slug, title=title, draft=draft, settings=(source or {}).get("settings") or {}, updated_by=by)
        except SlugTaken as exc:
            raise AssessmentError("invalid", [rules.Issue("/slug", "العنوان مستخدم")]) from exc
        return await self._admin_view(row)

    @staticmethod
    def _check_slug(slug: str) -> None:
        if not rules.slug_ok(slug):
            raise AssessmentError("invalid", [rules.Issue("/slug", "حروف إنجليزية صغيرة وأرقام وشرطات فقط")])

    async def update(self, assessment_id: str, *, base_revision: int, slug: str | None, draft: dict[str, Any] | None,
                     settings: dict[str, Any] | None, by: str | None) -> dict[str, Any]:
        """Saves the draft as it is (it may be incomplete; ``issues`` in the reply says what is missing)."""
        row = await self._get(assessment_id)
        slug = slug or row["slug"]
        self._check_slug(slug)
        if slug != row["slug"] and row["live_version_id"]:
            raise AssessmentError("invalid", [rules.Issue("/slug", "لا يتغير الرابط بعد النشر، حتى تبقى روابط النتائج تعمل")])
        draft = row["draft"] if draft is None else draft
        title = draft.get("title") if isinstance(draft.get("title"), str) and draft["title"].strip() else row["title"]
        revision = await self._save(row, base_revision, slug, title, draft, row["settings"] if settings is None else settings, by)
        if revision is None:
            raise AssessmentError("conflict", current_revision=(await self._get(assessment_id))["revision"])
        return await self.admin_get(assessment_id)

    async def _save(self, row: dict[str, Any], base_revision: int, slug: str, title: str, draft: dict[str, Any],
                    settings: dict[str, Any], by: str | None) -> int | None:
        try:
            return await self._repo.update(row["assessment_id"], base_revision=base_revision, updated_by=by, slug=slug,
                                           title=title, draft=draft, settings=settings)
        except SlugTaken as exc:
            raise AssessmentError("invalid", [rules.Issue("/slug", "العنوان مستخدم")]) from exc

    async def publish(self, assessment_id: str, *, base_revision: int, by: str | None) -> dict[str, Any]:
        row = await self._get(assessment_id)
        issues = rules.validate_doc(row["draft"])
        if issues:
            raise AssessmentError("invalid", issues)
        versions = await self._repo.versions(assessment_id)
        if versions and versions[0]["doc"] == row["draft"] and row["revision"] == base_revision:
            await self._repo.set_status(assessment_id, "published", by)  # nothing new: put it back online
        elif await self._repo.publish(assessment_id, base_revision=base_revision, doc=row["draft"], by=by) is None:
            raise AssessmentError("conflict", current_revision=(await self._get(assessment_id))["revision"])
        return await self.admin_get(assessment_id)

    async def set_status(self, assessment_id: str, status: str, by: str | None) -> dict[str, Any]:
        """draft = taken offline, archived = also out of the way in the dashboard. Results stay readable."""
        await self._get(assessment_id)
        await self._repo.set_status(assessment_id, status, by)
        return await self.admin_get(assessment_id)

    # ------------------------------------------------------------------ dashboard: answers

    def _range(self, first: date | None, last: date | None) -> tuple[list[date], dict[str, Any]]:
        last = last or datetime.now(UTC).astimezone(self._tz).date()
        first = first or last - timedelta(days=29)
        if first > last or (last - first).days >= MAX_DAYS:
            raise AssessmentError("invalid", [rules.Issue("/from", f"المدة حتى {MAX_DAYS} يومًا")])
        days = [first + timedelta(days=i) for i in range((last - first).days + 1)]

        def utc(day: date) -> datetime:
            return datetime.combine(day, time(), tzinfo=self._tz).astimezone(UTC).replace(tzinfo=None)

        return days, {"since": utc(first), "until": utc(last + timedelta(days=1))}

    async def analytics(self, assessment_id: str, *, first: date | None, last: date | None, filters: dict[str, Any]) -> dict[str, Any]:
        row = await self._get(assessment_id)
        days, window = self._range(first, last)
        versions = await self._repo.versions(assessment_id)
        scope = [v for v in versions if not filters.get("version_id") or v["version_id"] == filters["version_id"].lower()]
        if filters.get("version_id") and not scope:
            raise AssessmentError("not_found")
        responses, answers = await self._repo.analytics_rows(assessment_id, {**filters, **window})
        return {
            "assessment_id": row["assessment_id"], "title": row["title"], "from": days[0], "to": days[-1],
            "versions": [{"version_id": v["version_id"], "version": v["version_no"], "published_at": v["published_at"]} for v in versions],
            **analytics(docs=[v["doc"] for v in scope], responses=responses, answers=answers, days=days, tz=self._tz,
                        finished_only=any(filters.get(key) for key in FINISHED_FILTERS)),
        }

    def _person(self, row: dict[str, Any], docs: dict[str, dict[str, Any]], slug: str) -> dict[str, Any]:
        doc = docs[row["version_id"]]
        level = next((lv["name"] for lv in doc["levels"] if lv["id"] == row["level_id"]), None)
        keys = ("response_id", "status", "answered", "full_name", "company", "job_title", "phone", "email", "score",
                "level_id", "utm_source", "utm_medium", "utm_campaign", "started_at", "completed_at", "bitrix_lead_id",
                "team_status", "email_status")
        return {**{key: row.get(key) for key in keys}, "level": level, "version": row.get("version_no"),
                "questions": len(doc["questions"]), "team_size": rules.team_size_label(doc, row["team_size"]),
                "result_url": self.result_url(slug, row["result_token"]) if row["status"] == "completed" else None}

    async def responses(self, assessment_id: str, *, first: date | None, last: date | None, filters: dict[str, Any],
                        limit: int, offset: int) -> dict[str, Any]:
        row = await self._get(assessment_id)
        window = self._range(first, last)[1] if first or last else {}
        docs = {v["version_id"]: v["doc"] for v in await self._repo.versions(assessment_id)}
        rows, total = await self._repo.list_responses(assessment_id, {**filters, **window}, limit=limit, offset=offset)
        return {"items": [self._person(r, docs, row["slug"]) for r in rows], "total": total, "limit": limit, "offset": offset}

    async def response(self, assessment_id: str, response_id: str) -> dict[str, Any]:
        assessment = await self._get(assessment_id)
        row = await self._repo.get_response(response_id) if UUID_RE.match(response_id) else None
        if row is None or row["assessment_id"] != assessment["assessment_id"]:
            raise AssessmentError("not_found")
        version = await self._repo.get_version(row["version_id"]) or {}
        return {**self._person({**row, "version_no": version["version_no"]}, {row["version_id"]: version["doc"]}, assessment["slug"]),
                "answers": rules.answer_rows(version["doc"], await self._repo.answers(row["response_id"])),
                "result": rules.result_view(version["doc"], row["result"]) if row["result"] else None}

    async def export(self, assessment_id: str, *, first: date | None, last: date | None, filters: dict[str, Any]) -> tuple[bytes, str]:
        """(xlsx, file name): one row per person, one column per question."""
        from app.modules.sales.application.needs_export import sheet_xml, workbook
        from app.modules.sales.domain.assessment_analytics import merged_questions

        assessment = await self._get(assessment_id)
        window = self._range(first, last)[1] if first or last else {}
        versions = await self._repo.versions(assessment_id)
        docs = {v["version_id"]: v["doc"] for v in versions}
        questions = merged_questions([v["doc"] for v in versions])
        rows, _ = await self._repo.list_responses(assessment_id, {**filters, **window}, limit=EXPORT_LIMIT, offset=0)
        answers = await self._repo.answers_for(assessment_id, {**filters, **window})
        head = ["الاسم", "الشركة", "المسمى الوظيفي", "عدد الفريق", "الجوال", "البريد", "الحالة", "الدرجة", "المستوى",
                "المصدر", "الحملة", "بدأ (UTC)", "أنهى (UTC)", "النسخة", "Bitrix", *(q["label"] for q in questions)]
        table: list[tuple[list[Any], int]] = [(head, 1)]
        for r in rows:
            p = self._person(r, docs, assessment["slug"])
            own = {a["question_id"]: a["answer"] for a in rules.answer_rows(docs[r["version_id"]], answers.get(r["response_id"], {}))}
            table.append(([p["full_name"], p["company"], p["job_title"], p["team_size"], p["phone"], p["email"],
                           "أنهى" if p["status"] == "completed" else "لم يكمل", p["score"], p["level"], p["utm_source"],
                           p["utm_campaign"], _when(p["started_at"]), _when(p["completed_at"]), p["version"], p["bitrix_lead_id"],
                           *(own.get(q["id"]) for q in questions)], 0))
        body = workbook([("الردود", sheet_xml(table, [24, 24, 20, 12, 18, 28, 12, 10, 24, 14, 18, 18, 18, 8, 10, *[36] * len(questions)]))])
        return body, f"assessment-{assessment['slug']}.xlsx"


def _when(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value else ""


__all__ = ["AssessmentError", "AssessmentService", "assessments_on"]
