"""Storage for company brands, the needs-analysis template and the companies' answers.

Company pages themselves stay in ``CrmRepository`` (crm.company_pages); this repository adds the
revisioned edits the dashboard makes to a page (copy, form, brand) and the needs tables
(migrations/20270220_crm_company_needs.sql). Raw SQL, like the rest of the sales module.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import LargeBinary, bindparam, text
from sqlmodel.ext.asyncio.session import AsyncSession


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _loads(raw: Any, fallback: Any) -> Any:
    try:
        return json.loads(raw) if raw else fallback
    except ValueError:
        return fallback


class NeedsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _execute(self, sql: str, params: dict[str, Any] | None = None, *, binary: tuple[str, ...] = ()):
        statement = text(sql)
        if binary:
            statement = statement.bindparams(*(bindparam(name, type_=LargeBinary) for name in binary))
        return await self._session.execute(statement, params or {})

    async def commit(self) -> None:
        await self._session.commit()

    # ------------------------------------------------------------------ pages (dashboard edits)

    async def update_page(
        self,
        page_hash: str,
        *,
        company: str,
        slug: str,
        config: dict[str, Any],
        brand_id: str | None,
        base_revision: int,
    ) -> int | None:
        """Saves the page when ``base_revision`` is still current; the new revision, or None (conflict)."""
        result = await self._execute(
            """
            UPDATE crm.company_pages
            SET company = :c, slug = :s, config_json = :cfg, brand_id = :b, revision = revision + 1,
                updated_at = SYSUTCDATETIME()
            OUTPUT inserted.revision AS revision
            WHERE page_hash = :h AND revision = :rev AND revoked_at IS NULL
            """,
            {"h": page_hash, "c": company[:200], "s": slug[:60], "cfg": _json(config),
             "b": str(brand_id) if brand_id else None, "rev": int(base_revision)},
        )
        row = result.mappings().first()
        await self._session.commit()
        return int(row["revision"]) if row else None

    async def set_page_brand(self, page_hash: str, brand_id: str) -> None:
        await self._execute(
            "UPDATE crm.company_pages SET brand_id = :b, updated_at = SYSUTCDATETIME() WHERE page_hash = :h",
            {"h": page_hash, "b": str(brand_id)},
        )
        await self._session.commit()

    async def pages_for_brand(self, brand_id: str) -> list[dict[str, Any]]:
        result = await self._execute(
            "SELECT page_hash, kind, slug, company, revoked_at FROM crm.company_pages WHERE brand_id = :b "
            "ORDER BY created_at DESC",
            {"b": str(brand_id)},
        )
        return [dict(row) for row in result.mappings().all()]

    # ------------------------------------------------------------------ brands

    _BRAND_COLUMNS = (
        "brand_id, company, slug, website, primary_hex, accent_hex, ink_hex, font_key, logo_type, logo_etag, "
        "revision, updated_by, created_at, updated_at"
    )

    async def get_brand(self, brand_id: str) -> dict[str, Any] | None:
        result = await self._execute(
            f"SELECT {self._BRAND_COLUMNS} FROM crm.company_brands WHERE brand_id = :b", {"b": str(brand_id)}
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def get_brand_by_slug(self, slug: str) -> dict[str, Any] | None:
        result = await self._execute(
            f"SELECT {self._BRAND_COLUMNS} FROM crm.company_brands WHERE slug = :s", {"s": slug[:60]}
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def list_brands(self, *, limit: int = 200) -> list[dict[str, Any]]:
        result = await self._execute(
            f"SELECT TOP (:n) {self._BRAND_COLUMNS} FROM crm.company_brands ORDER BY updated_at DESC",
            {"n": max(1, min(limit, 500))},
        )
        return [dict(row) for row in result.mappings().all()]

    async def insert_brand(self, *, company: str, slug: str, updated_by: str | None) -> dict[str, Any]:
        result = await self._execute(
            """
            INSERT INTO crm.company_brands (company, slug, updated_by)
            OUTPUT inserted.brand_id AS brand_id
            VALUES (:c, :s, :by)
            """,
            {"c": company[:200], "s": slug[:60], "by": (updated_by or "")[:100] or None},
        )
        brand_id = result.mappings().first()["brand_id"]
        await self._session.commit()
        return await self.get_brand(str(brand_id)) or {}

    async def update_brand(self, brand_id: str, fields: dict[str, Any], *, base_revision: int, updated_by: str | None) -> int | None:
        allowed = ("company", "website", "primary_hex", "accent_hex", "ink_hex", "font_key")
        sets = [f"{name} = :{name}" for name in allowed if name in fields]
        params: dict[str, Any] = {name: fields[name] for name in allowed if name in fields}
        params.update({"b": str(brand_id), "rev": int(base_revision), "by": (updated_by or "")[:100] or None})
        result = await self._execute(
            f"""
            UPDATE crm.company_brands
            SET {', '.join(sets + ['revision = revision + 1', 'updated_by = :by', 'updated_at = SYSUTCDATETIME()'])}
            OUTPUT inserted.revision AS revision
            WHERE brand_id = :b AND revision = :rev
            """,
            params,
        )
        row = result.mappings().first()
        await self._session.commit()
        return int(row["revision"]) if row else None

    async def set_brand_logo(self, brand_id: str, *, data: bytes | None, content_type: str | None, etag: str | None,
                             updated_by: str | None) -> int | None:
        result = await self._execute(
            """
            UPDATE crm.company_brands
            SET logo_bytes = :data, logo_type = :t, logo_etag = :e, revision = revision + 1,
                updated_by = :by, updated_at = SYSUTCDATETIME()
            OUTPUT inserted.revision AS revision
            WHERE brand_id = :b
            """,
            {"b": str(brand_id), "data": data, "t": content_type, "e": etag, "by": (updated_by or "")[:100] or None},
            binary=("data",),
        )
        row = result.mappings().first()
        await self._session.commit()
        return int(row["revision"]) if row else None

    async def get_brand_logo(self, brand_id: str) -> tuple[bytes, str, str] | None:
        result = await self._execute(
            "SELECT logo_bytes, logo_type, logo_etag FROM crm.company_brands WHERE brand_id = :b AND logo_bytes IS NOT NULL",
            {"b": str(brand_id)},
        )
        row = result.mappings().first()
        return (bytes(row["logo_bytes"]), row["logo_type"], row["logo_etag"]) if row else None

    # ------------------------------------------------------------------ template

    async def get_template(self, key: str) -> dict[str, Any] | None:
        result = await self._execute("SELECT * FROM crm.needs_templates WHERE template_key = :k", {"k": key})
        row = result.mappings().first()
        if not row:
            return None
        out = dict(row)
        out["doc"] = _loads(out.pop("doc_json", None), {})
        return out

    async def save_template(self, key: str, *, title: str, doc: dict[str, Any], base_revision: int,
                            updated_by: str | None) -> int | None:
        """``base_revision`` 0 creates the row (first edit of the built-in template)."""
        params = {"k": key, "t": title[:200], "d": _json(doc), "rev": int(base_revision),
                  "by": (updated_by or "")[:100] or None}
        if int(base_revision) == 0:
            result = await self._execute(
                """
                INSERT INTO crm.needs_templates (template_key, title, doc_json, revision, updated_by)
                OUTPUT inserted.revision AS revision
                SELECT :k, :t, :d, 1, :by
                WHERE NOT EXISTS (SELECT 1 FROM crm.needs_templates WITH (UPDLOCK, HOLDLOCK) WHERE template_key = :k)
                """,
                params,
            )
        else:
            result = await self._execute(
                """
                UPDATE crm.needs_templates
                SET title = :t, doc_json = :d, revision = revision + 1, updated_by = :by, updated_at = SYSUTCDATETIME()
                OUTPUT inserted.revision AS revision
                WHERE template_key = :k AND revision = :rev
                """,
                params,
            )
        row = result.mappings().first()
        await self._session.commit()
        return int(row["revision"]) if row else None

    async def delete_template(self, key: str) -> None:
        await self._execute("DELETE FROM crm.needs_templates WHERE template_key = :k", {"k": key})
        await self._session.commit()

    # ------------------------------------------------------------------ responses

    @staticmethod
    def _response(row: Any) -> dict[str, Any] | None:
        if row is None:
            return None
        out = dict(row)
        out["answers"] = _loads(out.pop("answers_json", None), {})
        return out

    async def get_response(self, page_hash: str) -> dict[str, Any] | None:
        result = await self._execute("SELECT * FROM crm.needs_responses WHERE page_hash = :h", {"h": page_hash})
        return self._response(result.mappings().first())

    async def responses_for(self, hashes: list[str]) -> dict[str, dict[str, Any]]:
        if not hashes:
            return {}
        statement = text(
            "SELECT page_hash, status, progress_pct, current_step, submitted_at, updated_at, respondent_name "
            "FROM crm.needs_responses WHERE page_hash IN :hs"
        ).bindparams(bindparam("hs", expanding=True))
        result = await self._session.execute(statement, {"hs": list(hashes)})
        return {row["page_hash"]: dict(row) for row in result.mappings().all()}

    async def save_draft(
        self,
        page_hash: str,
        *,
        answers: dict[str, Any],
        current_step: str | None,
        progress: int,
        base_revision: int,
        respondent_name: str | None,
        respondent_email: str | None,
        source_ip: str | None,
    ) -> tuple[str, int | None]:
        """("saved", revision) | ("conflict", current) | ("locked", None)."""
        params = {
            "h": page_hash, "a": _json(answers), "st": (current_step or "")[:40] or None, "p": int(progress),
            "rev": int(base_revision), "n": (respondent_name or "")[:200] or None,
            "e": (respondent_email or "")[:320] or None, "ip": (source_ip or "")[:64] or None,
        }
        if int(base_revision) == 0:
            try:
                result = await self._execute(
                    """
                    INSERT INTO crm.needs_responses (page_hash, answers_json, current_step, progress_pct,
                      respondent_name, respondent_email, source_ip)
                    OUTPUT inserted.revision AS revision
                    SELECT :h, :a, :st, :p, :n, :e, :ip
                    WHERE NOT EXISTS (SELECT 1 FROM crm.needs_responses WITH (UPDLOCK, HOLDLOCK) WHERE page_hash = :h)
                    """,
                    params,
                )
                row = result.mappings().first()
                await self._session.commit()
            except Exception:  # noqa: BLE001 - a concurrent first save won: report the conflict
                await self._session.rollback()
                row = None
            if row:
                return "saved", int(row["revision"])
        else:
            result = await self._execute(
                """
                UPDATE crm.needs_responses
                SET answers_json = :a, current_step = :st, progress_pct = :p, revision = revision + 1,
                    respondent_name = COALESCE(:n, respondent_name), respondent_email = COALESCE(:e, respondent_email),
                    source_ip = COALESCE(:ip, source_ip), updated_at = SYSUTCDATETIME()
                OUTPUT inserted.revision AS revision
                WHERE page_hash = :h AND revision = :rev AND status IN (N'draft', N'submitted')
                """,
                params,
            )
            row = result.mappings().first()
            await self._session.commit()
            if row:
                return "saved", int(row["revision"])
        current = await self.get_response(page_hash)
        if current and current["status"] == "submitted":
            return "locked", None
        return "conflict", int(current["revision"]) if current else 0

    async def submit(
        self,
        page_hash: str,
        *,
        answers: dict[str, Any],
        current_step: str | None,
        progress: int,
        respondent_name: str | None,
        respondent_email: str | None,
        source_ip: str | None,
    ) -> str | None:
        """``first`` for the call that moved draft -> submitted; ``updated`` when the form was already
        sent and a colleague sends it again with more answers (the team is told again)."""
        params = {
            "h": page_hash, "a": _json(answers), "st": (current_step or "")[:40] or None, "p": int(progress),
            "n": (respondent_name or "")[:200] or None, "e": (respondent_email or "")[:320] or None,
            "ip": (source_ip or "")[:64] or None,
        }
        result = await self._execute(
            """
            UPDATE crm.needs_responses
            SET answers_json = :a, current_step = :st, progress_pct = :p, status = N'submitted',
                submitted_at = SYSUTCDATETIME(), revision = revision + 1,
                respondent_name = COALESCE(:n, respondent_name), respondent_email = COALESCE(:e, respondent_email),
                source_ip = COALESCE(:ip, source_ip), updated_at = SYSUTCDATETIME()
            OUTPUT inserted.revision AS revision
            WHERE page_hash = :h AND status = N'draft'
            """,
            params,
        )
        row = result.mappings().first()
        if row is not None:
            await self._session.commit()
            return "first"
        result = await self._execute(
            """
            UPDATE crm.needs_responses
            SET answers_json = :a, current_step = :st, progress_pct = :p, notified_at = NULL, revision = revision + 1,
                respondent_name = COALESCE(:n, respondent_name), respondent_email = COALESCE(:e, respondent_email),
                source_ip = COALESCE(:ip, source_ip), updated_at = SYSUTCDATETIME()
            OUTPUT inserted.revision AS revision
            WHERE page_hash = :h AND status = N'submitted'
            """,
            params,
        )
        if result.mappings().first() is not None:
            await self._session.commit()
            return "updated"
        result = await self._execute(
            """
            INSERT INTO crm.needs_responses (page_hash, answers_json, current_step, progress_pct, status,
              submitted_at, respondent_name, respondent_email, source_ip)
            OUTPUT inserted.revision AS revision
            SELECT :h, :a, :st, :p, N'submitted', SYSUTCDATETIME(), :n, :e, :ip
            WHERE NOT EXISTS (SELECT 1 FROM crm.needs_responses WITH (UPDLOCK, HOLDLOCK) WHERE page_hash = :h)
            """,
            params,
        )
        row = result.mappings().first()
        await self._session.commit()
        return "first" if row is not None else None

    async def mark_notified(self, page_hash: str) -> bool:
        """True once: the call that claims the notification."""
        result = await self._execute(
            "UPDATE crm.needs_responses SET notified_at = SYSUTCDATETIME() OUTPUT inserted.page_hash AS h "
            "WHERE page_hash = :h AND notified_at IS NULL AND status = N'submitted'",
            {"h": page_hash},
        )
        row = result.mappings().first()
        await self._session.commit()
        return row is not None

    async def reopen(self, page_hash: str) -> bool:
        result = await self._execute(
            "UPDATE crm.needs_responses SET status = N'draft', submitted_at = NULL, notified_at = NULL, "
            "revision = revision + 1, updated_at = SYSUTCDATETIME() OUTPUT inserted.page_hash AS h "
            "WHERE page_hash = :h AND status = N'submitted'",
            {"h": page_hash},
        )
        row = result.mappings().first()
        await self._session.commit()
        return row is not None


__all__ = ["NeedsRepository"]
