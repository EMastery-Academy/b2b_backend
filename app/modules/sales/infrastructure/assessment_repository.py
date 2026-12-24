"""Storage for assessments (migrations/20270227_crm_assessments.sql). Raw SQL, like the rest of sales."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession

_IDS = ("assessment_id", "version_id", "response_id", "live_version_id", "submission_id")
_JSON = {"draft_json": "draft", "doc_json": "doc", "settings_json": "settings", "result_json": "result",
         "attribution_json": "attribution"}


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _row(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    for key in _IDS:
        if out.get(key) is not None:
            out[key] = str(out[key]).lower()
    for key, value in out.items():
        if isinstance(value, datetime) and value.tzinfo is None:
            out[key] = value.replace(tzinfo=UTC)  # stored in UTC; browsers read a bare time as local
    for column, name in _JSON.items():
        if column in out:
            raw = out.pop(column)
            out[name] = json.loads(raw) if raw else None
    return out


class SlugTaken(Exception):
    pass


class AssessmentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _rows(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        result = await self._session.execute(text(sql), params or {})
        return [_row(row) or {} for row in result.mappings().all()]

    async def _one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        result = await self._session.execute(text(sql), params or {})
        return _row(result.mappings().first())

    # ------------------------------------------------------------------ assessments

    async def list_assessments(self) -> list[dict[str, Any]]:
        return await self._rows(
            """
            SELECT a.assessment_id, a.slug, a.title, a.status, a.revision, a.live_version_id, a.updated_by,
              a.created_at, a.updated_at, v.version_no AS live_version, v.published_at,
              (SELECT COUNT(*) FROM crm.assessment_responses r WHERE r.assessment_id = a.assessment_id) AS started,
              (SELECT COUNT(*) FROM crm.assessment_responses r WHERE r.assessment_id = a.assessment_id
                AND r.status = N'completed') AS completed,
              (SELECT AVG(CAST(r.score AS FLOAT)) FROM crm.assessment_responses r WHERE r.assessment_id = a.assessment_id
                AND r.status = N'completed') AS avg_score
            FROM crm.assessments a LEFT JOIN crm.assessment_versions v ON v.version_id = a.live_version_id
            ORDER BY a.created_at DESC
            """
        )

    async def get(self, assessment_id: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM crm.assessments WHERE assessment_id = :a", {"a": assessment_id})

    async def get_by_slug(self, slug: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM crm.assessments WHERE slug = :s", {"s": slug})

    async def create(self, *, slug: str, title: str, draft: dict[str, Any], settings: dict[str, Any],
                     updated_by: str | None) -> dict[str, Any]:
        try:
            row = await self._one(
                """
                INSERT INTO crm.assessments (slug, title, draft_json, settings_json, updated_by)
                OUTPUT inserted.*
                VALUES (:s, :t, :d, :c, :by)
                """,
                {"s": slug, "t": title[:200], "d": _dump(draft), "c": _dump(settings), "by": (updated_by or "")[:100] or None},
            )
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise SlugTaken(slug) from exc
        return row or {}

    async def update(self, assessment_id: str, *, base_revision: int, updated_by: str | None, slug: str, title: str,
                     draft: dict[str, Any], settings: dict[str, Any]) -> int | None:
        """The new revision, or None when someone else saved first."""
        try:
            row = await self._one(
                """
                UPDATE crm.assessments SET slug = :s, title = :t, draft_json = :d, settings_json = :c,
                  revision = revision + 1, updated_by = :by, updated_at = SYSUTCDATETIME()
                OUTPUT inserted.revision AS revision
                WHERE assessment_id = :a AND revision = :rev
                """,
                {"a": assessment_id, "rev": base_revision, "s": slug, "t": title[:200], "d": _dump(draft),
                 "c": _dump(settings), "by": (updated_by or "")[:100] or None},
            )
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise SlugTaken(slug) from exc
        return int(row["revision"]) if row else None

    async def publish(self, assessment_id: str, *, base_revision: int, doc: dict[str, Any], by: str | None) -> dict[str, Any] | None:
        """A new locked version, live at once. None when the draft changed meanwhile."""
        held = await self._one(
            "SELECT revision FROM crm.assessments WITH (UPDLOCK, HOLDLOCK) WHERE assessment_id = :a", {"a": assessment_id}
        )
        if held is None or int(held["revision"]) != base_revision:
            await self._session.rollback()
            return None
        version = await self._one(
            """
            INSERT INTO crm.assessment_versions (assessment_id, version_no, doc_json, published_by)
            OUTPUT inserted.version_id, inserted.version_no, inserted.published_at
            SELECT :a, COALESCE(MAX(version_no), 0) + 1, :d, :by FROM crm.assessment_versions WHERE assessment_id = :a
            """,
            {"a": assessment_id, "d": _dump(doc), "by": (by or "")[:100] or None},
        )
        await self._session.execute(
            text("UPDATE crm.assessments SET status = N'published', live_version_id = :v, updated_at = SYSUTCDATETIME() "
                 "WHERE assessment_id = :a"),
            {"a": assessment_id, "v": (version or {})["version_id"]},
        )
        await self._session.commit()
        return version

    async def set_status(self, assessment_id: str, status: str, by: str | None) -> None:
        await self._session.execute(
            text("UPDATE crm.assessments SET status = :s, updated_by = :by, updated_at = SYSUTCDATETIME() WHERE assessment_id = :a"),
            {"a": assessment_id, "s": status, "by": (by or "")[:100] or None},
        )
        await self._session.commit()

    # ------------------------------------------------------------------ versions

    async def published(self) -> list[dict[str, Any]]:
        return await self._rows(
            "SELECT a.slug, v.doc_json FROM crm.assessments a JOIN crm.assessment_versions v ON v.version_id = a.live_version_id "
            "WHERE a.status = N'published' ORDER BY a.created_at DESC"
        )

    async def get_version(self, version_id: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM crm.assessment_versions WHERE version_id = :v", {"v": version_id})

    async def versions(self, assessment_id: str) -> list[dict[str, Any]]:
        """Newest first."""
        return await self._rows(
            "SELECT * FROM crm.assessment_versions WHERE assessment_id = :a ORDER BY version_no DESC", {"a": assessment_id}
        )

    # ------------------------------------------------------------------ responses

    async def get_response(self, response_id: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM crm.assessment_responses WHERE response_id = :r", {"r": response_id})

    async def response_by_key(self, assessment_id: str, respondent_key: str) -> dict[str, Any] | None:
        return await self._one(
            "SELECT * FROM crm.assessment_responses WHERE assessment_id = :a AND respondent_key = :k",
            {"a": assessment_id, "k": respondent_key},
        )

    async def response_by_token(self, token: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM crm.assessment_responses WHERE result_token = :t", {"t": token})

    async def start_response(self, *, assessment_id: str, version_id: str, respondent_key: str, token: str,
                             attribution: dict[str, Any], source_ip: str | None) -> dict[str, Any]:
        """The row of this attempt; a second first-save at the same moment gets the one that won."""
        try:
            row = await self._one(
                """
                INSERT INTO crm.assessment_responses (assessment_id, version_id, respondent_key, result_token,
                  utm_source, utm_medium, utm_campaign, attribution_json, source_ip)
                OUTPUT inserted.*
                VALUES (:a, :v, :k, :t, :us, :um, :uc, :attr, :ip)
                """,
                {"a": assessment_id, "v": version_id, "k": respondent_key, "t": token,
                 "us": attribution.get("utm_source"), "um": attribution.get("utm_medium"),
                 "uc": attribution.get("utm_campaign"), "attr": _dump(attribution) if attribution else None,
                 "ip": (source_ip or "")[:64] or None},
            )
            await self._session.commit()
            return row or {}
        except IntegrityError:
            await self._session.rollback()
            row = await self.response_by_key(assessment_id, respondent_key)
            if row is None:
                raise
            return row

    async def _lock_open(self, response_id: str) -> bool:
        row = await self._one(
            "SELECT status FROM crm.assessment_responses WITH (UPDLOCK, HOLDLOCK) WHERE response_id = :r", {"r": response_id}
        )
        return row is not None and row["status"] == "started"

    async def _write_answers(self, response_id: str, answers: dict[str, tuple[str, int | None]]) -> None:
        for question_id, (option_id, points) in answers.items():
            await self._session.execute(
                text(
                    """
                    MERGE crm.assessment_answers WITH (HOLDLOCK) AS t
                    USING (SELECT :r AS response_id, :q AS question_id) AS s
                      ON t.response_id = s.response_id AND t.question_id = s.question_id
                    WHEN MATCHED AND t.option_id <> :o THEN UPDATE SET option_id = :o, points = :p, answered_at = SYSUTCDATETIME()
                    WHEN NOT MATCHED THEN INSERT (response_id, question_id, option_id, points) VALUES (:r, :q, :o, :p);
                    """
                ),
                {"r": response_id, "q": question_id, "o": option_id, "p": points},
            )

    async def save_progress(self, response_id: str, answers: dict[str, tuple[str, int | None]]) -> bool:
        """False when the attempt was already finished (nothing changes then)."""
        if not await self._lock_open(response_id):
            await self._session.rollback()
            return False
        await self._write_answers(response_id, answers)
        await self._session.execute(
            text("UPDATE crm.assessment_responses SET answered = (SELECT COUNT(*) FROM crm.assessment_answers WHERE response_id = :r), "
                 "updated_at = SYSUTCDATETIME() WHERE response_id = :r"),
            {"r": response_id},
        )
        await self._session.commit()
        return True

    async def complete(self, response_id: str, *, answers: dict[str, tuple[str, int | None]], contact: dict[str, Any],
                       result: dict[str, Any]) -> bool:
        """Finish an attempt once. False when it already was."""
        if not await self._lock_open(response_id):
            await self._session.rollback()
            return False
        await self._write_answers(response_id, answers)
        await self._session.execute(
            text(
                """
                UPDATE crm.assessment_responses SET status = N'completed', answered = :n, full_name = :full_name,
                  company = :company, job_title = :job_title, team_size = :team_size, phone = :phone, email = :email,
                  score = :score, level_id = :level, result_json = :result, email_status = N'pending',
                  completed_at = SYSUTCDATETIME(), updated_at = SYSUTCDATETIME()
                WHERE response_id = :r
                """
            ),
            {"r": response_id, "n": len(answers), **contact, "score": result["score"], "level": result["level_id"],
             "result": _dump(result)},
        )
        await self._session.commit()
        return True

    async def answers(self, response_id: str) -> dict[str, str]:
        rows = await self._rows("SELECT question_id, option_id FROM crm.assessment_answers WHERE response_id = :r", {"r": response_id})
        return {row["question_id"]: row["option_id"] for row in rows}

    # ------------------------------------------------------------------ delivery

    async def set_submission(self, response_id: str, submission_id: str) -> None:
        await self._session.execute(
            text("UPDATE crm.assessment_responses SET submission_id = :s WHERE response_id = :r"),
            {"r": response_id, "s": submission_id},
        )
        await self._session.commit()

    async def claim_email(self, response_id: str, *, max_attempts: int) -> bool:
        """Take the result email for sending, so the request and the worker never both send it. A
        claim left behind by a crash is free again after ten minutes."""
        row = await self._one(
            """
            UPDATE crm.assessment_responses SET email_status = N'sending', email_attempts = email_attempts + 1,
              updated_at = SYSUTCDATETIME()
            OUTPUT inserted.response_id AS response_id
            WHERE response_id = :r AND status = N'completed' AND email_attempts < :m
              AND (email_status IN (N'pending', N'failed')
                   OR (email_status = N'sending' AND updated_at < DATEADD(minute, -10, SYSUTCDATETIME())))
            """,
            {"r": response_id, "m": max_attempts},
        )
        await self._session.commit()
        return row is not None

    async def set_email_status(self, response_id: str, status: str) -> None:
        await self._session.execute(
            text("UPDATE crm.assessment_responses SET email_status = :s, updated_at = SYSUTCDATETIME() WHERE response_id = :r"),
            {"r": response_id, "s": status},
        )
        await self._session.commit()

    async def undelivered(self, *, max_attempts: int, limit: int = 50) -> list[str]:
        """Finished more than a minute ago with the lead or the result email still missing (last 7 days)."""
        rows = await self._rows(
            """
            SELECT TOP (:n) response_id FROM crm.assessment_responses
            WHERE status = N'completed' AND completed_at < DATEADD(second, -60, SYSUTCDATETIME())
              AND completed_at > DATEADD(day, -7, SYSUTCDATETIME())
              AND (submission_id IS NULL OR (email_status NOT IN (N'sent', N'skipped') AND email_attempts < :m))
            ORDER BY completed_at
            """,
            {"n": limit, "m": max_attempts},
        )
        return [row["response_id"] for row in rows]

    # ------------------------------------------------------------------ dashboard

    @staticmethod
    def _where(assessment_id: str, filters: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        clauses, params = ["r.assessment_id = :a"], {"a": assessment_id}
        since: datetime | None = filters.get("since")
        until: datetime | None = filters.get("until")
        if since:
            clauses.append("r.started_at >= :since")
            params["since"] = since
        if until:
            clauses.append("r.started_at < :until")
            params["until"] = until
        for key in ("version_id", "team_size", "level_id", "status"):
            if filters.get(key):
                clauses.append(f"r.{key} = :{key}")
                params[key] = filters[key]
        if filters.get("source"):
            clauses.append("COALESCE(NULLIF(r.utm_source, N''), N'(none)') = :source")
            params["source"] = filters["source"]
        if filters.get("question") and filters.get("option"):
            clauses.append("EXISTS (SELECT 1 FROM crm.assessment_answers f WHERE f.response_id = r.response_id "
                           "AND f.question_id = :fq AND f.option_id = :fo)")
            params.update(fq=filters["question"], fo=filters["option"])
        if filters.get("search"):
            escaped = _escape_like(str(filters["search"])[:100])
            clauses.append("(r.full_name LIKE :s ESCAPE '\\' OR r.company LIKE :s ESCAPE '\\' "
                           "OR r.email LIKE :s ESCAPE '\\' OR r.phone LIKE :s ESCAPE '\\')")
            params["s"] = f"%{escaped}%"
        return " AND ".join(clauses), params

    async def analytics_rows(self, assessment_id: str, filters: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """(responses, answers) under the filters; the numbers are made in domain/assessment_analytics.py."""
        where, params = self._where(assessment_id, filters)
        responses = await self._rows(
            "SELECT r.response_id, r.version_id, r.status, r.answered, r.team_size, r.score, r.level_id, r.result_json, "
            f"r.utm_source, r.started_at, r.completed_at FROM crm.assessment_responses r WHERE {where}",
            params,
        )
        answers = await self._rows(
            "SELECT x.response_id, x.question_id, x.option_id FROM crm.assessment_answers x "
            f"JOIN crm.assessment_responses r ON r.response_id = x.response_id WHERE {where}",
            params,
        )
        return responses, answers

    async def list_responses(self, assessment_id: str, filters: dict[str, Any], *, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        where, params = self._where(assessment_id, filters)
        total = await self._one(f"SELECT COUNT(*) AS n FROM crm.assessment_responses r WHERE {where}", params)
        rows = await self._rows(
            f"""
            SELECT r.*, v.version_no, s.bitrix_lead_id, s.status AS team_status
            FROM crm.assessment_responses r
            JOIN crm.assessment_versions v ON v.version_id = r.version_id
            LEFT JOIN crm.form_submissions s ON s.submission_id = r.submission_id
            WHERE {where}
            ORDER BY COALESCE(r.completed_at, r.started_at) DESC, r.response_id
            OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """,
            {**params, "offset": offset, "limit": limit},
        )
        return rows, int((total or {}).get("n") or 0)

    async def answers_for(self, assessment_id: str, filters: dict[str, Any]) -> dict[str, dict[str, str]]:
        """response_id -> answers, for the export."""
        where, params = self._where(assessment_id, filters)
        out: dict[str, dict[str, str]] = {}
        for row in await self._rows(
            "SELECT x.response_id, x.question_id, x.option_id FROM crm.assessment_answers x "
            f"JOIN crm.assessment_responses r ON r.response_id = x.response_id WHERE {where}",
            params,
        ):
            out.setdefault(row["response_id"], {})[row["question_id"]] = row["option_id"]
        return out


def _escape_like(value: str) -> str:
    for char in ("\\", "%", "_", "["):
        value = value.replace(char, "\\" + char)
    return value


__all__ = ["AssessmentRepository", "SlugTaken"]
