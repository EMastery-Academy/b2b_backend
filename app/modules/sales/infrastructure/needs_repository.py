"""Storage for company brands, the needs-analysis template and the answers: one working copy per
person and the versions they sent.

Company pages themselves stay in ``CrmRepository`` (crm.company_pages); this repository adds the
revisioned edits the dashboard makes to a page (copy, form, brand) and the needs tables
(migrations/20270220_crm_company_needs.sql, 20270224_crm_needs_versions.sql). Raw SQL, like the rest of the sales module.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import LargeBinary, bindparam, text
from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession

from app.modules.sales.domain.needs_form import person_key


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
        out["response_id"] = str(out["response_id"]).lower()
        out["answers"] = _loads(out.pop("answers_json", None), {})
        return out

    async def get_response(self, page_hash: str, respondent_key: str) -> dict[str, Any] | None:
        result = await self._execute(
            "SELECT * FROM crm.needs_responses WHERE page_hash = :h AND respondent_key = :k",
            {"h": page_hash, "k": respondent_key},
        )
        return self._response(result.mappings().first())

    async def list_responses(self, page_hash: str) -> list[dict[str, Any]]:
        """Every person's working copy, latest change first."""
        result = await self._execute(
            "SELECT * FROM crm.needs_responses WHERE page_hash = :h ORDER BY updated_at DESC", {"h": page_hash}
        )
        return [self._response(row) or {} for row in result.mappings().all()]

    async def count_responses(self, page_hash: str) -> int:
        result = await self._execute("SELECT COUNT(*) AS n FROM crm.needs_responses WHERE page_hash = :h", {"h": page_hash})
        return int(result.mappings().first()["n"])

    async def responses_for(self, hashes: list[str]) -> dict[str, dict[str, Any]]:
        """Per page (dashboard list): ``people``, ``versions`` and the latest sent version, or the
        latest draft when nothing was sent yet."""
        if not hashes:
            return {}
        out: dict[str, dict[str, Any]] = {}
        drafts = text(
            "SELECT page_hash, progress_pct, current_step, updated_at, respondent_name, respondent_email, response_id "
            "FROM crm.needs_responses WHERE page_hash IN :hs ORDER BY updated_at DESC"
        ).bindparams(bindparam("hs", expanding=True))
        sent = text(
            "SELECT page_hash, progress_pct, submitted_at, respondent_name, respondent_email, response_id "
            "FROM crm.needs_versions WHERE page_hash IN :hs ORDER BY submitted_at DESC"
        ).bindparams(bindparam("hs", expanding=True))
        people: dict[str, set[str]] = {}
        for row in (await self._session.execute(drafts, {"hs": list(hashes)})).mappings().all():
            page = out.setdefault(row["page_hash"], {**dict(row), "status": "draft", "submitted_at": None, "versions": 0})
            people.setdefault(row["page_hash"], set()).add(person_key(row))
            page["people"] = len(people[row["page_hash"]])
        for row in (await self._session.execute(sent, {"hs": list(hashes)})).mappings().all():
            page = out.setdefault(row["page_hash"], {"versions": 0, "people": 1, "updated_at": row["submitted_at"]})
            if not page["versions"]:
                page.update(status="submitted", submitted_at=row["submitted_at"], progress_pct=row["progress_pct"],
                            respondent_name=row["respondent_name"], current_step=None)
            page["versions"] += 1
        return out

    async def save_draft(
        self,
        page_hash: str,
        respondent_key: str,
        *,
        answers: dict[str, Any],
        current_step: str | None,
        progress: int,
        base_revision: int,
        respondent_name: str | None,
        respondent_email: str | None,
        source_ip: str | None,
    ) -> tuple[str, int]:
        """("saved", revision) | ("conflict", current). One person's working copy."""
        params = {
            "h": page_hash, "k": respondent_key, "a": _json(answers), "st": (current_step or "")[:40] or None,
            "p": int(progress), "rev": int(base_revision), "n": (respondent_name or "")[:200] or None,
            "e": (respondent_email or "")[:320] or None, "ip": (source_ip or "")[:64] or None,
        }
        if int(base_revision) == 0:
            try:
                result = await self._execute(
                    """
                    INSERT INTO crm.needs_responses (page_hash, respondent_key, answers_json, current_step, progress_pct,
                      respondent_name, respondent_email, source_ip)
                    OUTPUT inserted.revision AS revision
                    SELECT :h, :k, :a, :st, :p, :n, :e, :ip
                    WHERE NOT EXISTS (SELECT 1 FROM crm.needs_responses WITH (UPDLOCK, HOLDLOCK)
                                      WHERE page_hash = :h AND respondent_key = :k)
                    """,
                    params,
                )
                row = result.mappings().first()
                await self._session.commit()
            except IntegrityError:  # a concurrent first save won: report the conflict
                await self._session.rollback()
                row = None
        else:
            result = await self._execute(
                """
                UPDATE crm.needs_responses
                SET answers_json = :a, current_step = :st, progress_pct = :p, revision = revision + 1,
                    respondent_name = COALESCE(:n, respondent_name), respondent_email = COALESCE(:e, respondent_email),
                    source_ip = COALESCE(:ip, source_ip), updated_at = SYSUTCDATETIME()
                OUTPUT inserted.revision AS revision
                WHERE page_hash = :h AND respondent_key = :k AND revision = :rev
                """,
                params,
            )
            row = result.mappings().first()
            await self._session.commit()
        if row:
            return "saved", int(row["revision"])
        current = await self.get_response(page_hash, respondent_key)
        return "conflict", int(current["revision"]) if current else 0

    # ------------------------------------------------------------------ versions (never changed)

    async def add_version(
        self,
        page_hash: str,
        respondent_key: str,
        *,
        answers: dict[str, Any],
        form: dict[str, Any],
        progress: int,
        respondent_name: str | None,
        respondent_email: str | None,
        source_ip: str | None,
    ) -> dict[str, Any] | None:
        """Stores the person's working copy as their next version: {version_id, version_no}; None when
        they have no working copy. Numbers continue across browsers for the same email."""
        result = await self._execute(
            """
            SET NOCOUNT ON;
            DECLARE @rid UNIQUEIDENTIFIER, @no INT;
            UPDATE crm.needs_responses WITH (UPDLOCK, HOLDLOCK)
            SET @rid = response_id, status = N'submitted', submitted_at = SYSUTCDATETIME()
            WHERE page_hash = :h AND respondent_key = :k;
            SELECT @no = COALESCE(MAX(version_no), 0) + 1 FROM crm.needs_versions WITH (UPDLOCK, HOLDLOCK)
            WHERE page_hash = :h AND (response_id = @rid OR respondent_email = :e);
            INSERT INTO crm.needs_versions (response_id, page_hash, version_no, answers_json, form_json, progress_pct,
              respondent_name, respondent_email, source_ip)
            OUTPUT inserted.version_id AS version_id, inserted.version_no AS version_no
            SELECT @rid, :h, @no, :a, :f, :p, :n, :e, :ip WHERE @rid IS NOT NULL;
            """,
            {"h": page_hash, "k": respondent_key, "a": _json(answers), "f": _json(form), "p": int(progress),
             "n": (respondent_name or "")[:200] or None, "e": (respondent_email or "")[:320] or None,
             "ip": (source_ip or "")[:64] or None},
        )
        row = result.mappings().first()
        await self._session.commit()
        return {"version_id": str(row["version_id"]), "version_no": int(row["version_no"])} if row else None

    @staticmethod
    def _version(row: Any) -> dict[str, Any]:
        out = dict(row)
        out["version_id"], out["response_id"] = str(out["version_id"]).lower(), str(out["response_id"]).lower()
        out["answers"] = _loads(out.pop("answers_json", None), {})
        if "form_json" in out:
            out["form"] = _loads(out.pop("form_json"), None)
        return out

    async def list_versions(self, page_hash: str) -> list[dict[str, Any]]:
        """Every sent version of the page, newest first, without the form copies."""
        result = await self._execute(
            "SELECT version_id, response_id, page_hash, version_no, answers_json, progress_pct, respondent_name, "
            "respondent_email, submitted_at, notified_at FROM crm.needs_versions WHERE page_hash = :h "
            "ORDER BY submitted_at DESC, version_no DESC",
            {"h": page_hash},
        )
        return [self._version(row) for row in result.mappings().all()]

    async def get_version(self, page_hash: str, version_id: str) -> dict[str, Any] | None:
        result = await self._execute(
            "SELECT * FROM crm.needs_versions WHERE page_hash = :h AND version_id = :v",
            {"h": page_hash, "v": str(version_id)},
        )
        row = result.mappings().first()
        return self._version(row) if row else None

    async def mark_notified(self, version_id: str) -> bool:
        """True once: the call that claims the version's notification."""
        result = await self._execute(
            "UPDATE crm.needs_versions SET notified_at = SYSUTCDATETIME() OUTPUT inserted.version_id AS v "
            "WHERE version_id = :v AND notified_at IS NULL",
            {"v": str(version_id)},
        )
        row = result.mappings().first()
        await self._session.commit()
        return row is not None


__all__ = ["NeedsRepository"]
