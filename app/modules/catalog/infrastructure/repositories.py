"""SQL repositories for the B2B showcase.

Public reads are raw `text()` SQL over the `legacy` mirror (catalog) and the module-owned
`catalog.b2b_*` tables (curated content), matching the style of the catalog browse and blog
repositories. Nothing here writes to the legacy schema.

The B2B catalog mirror tables are opt-in (`scripts/b2b_mirror_tables.sql` + the mirror
refresh), so every read is gated by a cached table-existence probe: a database without
them returns empty collections instead of failing the public page.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.errors import NotFoundError
from app.modules.catalog.domain.models import (
    CategoryRef,
    Company,
    CompanyRecord,
    Consultancy,
    CustomProgram,
    Program,
    ProgramLesson,
    ProgramSection,
    Services,
    StatDefinition,
    StatRecord,
    Story,
    StoryCompany,
    StoryRecord,
    SubLibraryRef,
    TrainerRef,
    TrainerSummary,
    TrainingArea,
    is_visible_sub_library,
    parse_program_id,
    program_id_of,
)
from app.modules.catalog.domain.text import to_section_text, to_text

LEGACY_SCHEMA = "legacy"
# B2C tables read from the source database (b2c.instructors): read-only.
B2C_SCHEMA = "b2c"
# Curated showcase owned by this module, in the B2B database.
CONTENT_SCHEMA = "catalog"

# Table-existence probes are shared across requests: True is permanent for the process,
# False is re-checked (the mirror/migration may be applied while the API is running).
_READY: dict[str, bool] = {}

_COURSES_CTE = f"""
    WITH units AS (
        SELECT u.courseId AS course_id,
               COUNT(*) AS lesson_count,
               SUM(u.duration) AS units_duration
        FROM [{LEGACY_SCHEMA}].[B2B_COU_Units] u
        GROUP BY u.courseId
    ),
    courses AS (
        SELECT 'b2b-' + CONVERT(NVARCHAR(20), b.Id) AS program_id,
               CASE WHEN b.originalCourseId IS NULL THEN 'course' ELSE 'program' END AS kind,
               b.Id AS source_id,
               b.originalCourseId AS original_course_id,
               b.name AS title,
               b.linkName AS slug,
               COALESCE(NULLIF(b.image, ''), b.squareImage) AS image_url,
               COALESCE(NULLIF(b.shortDescription, ''), b.intro, b.description) AS short_text,
               b.description AS description,
               cat.category_id, cat.category_name,
               CAST(b.isDiploma AS INT) AS is_diploma,
               ISNULL(u.lesson_count, 0) AS lesson_count,
               COALESCE(u.units_duration, b.duration) AS duration_seconds,
               b.updateAt AS updated_at
        FROM [{LEGACY_SCHEMA}].[B2B_DEF_Course] b
        LEFT JOIN units u ON u.course_id = b.Id
        OUTER APPLY (
            SELECT TOP 1 c.Id AS category_id, c.name AS category_name
            FROM [{LEGACY_SCHEMA}].[MAS_COU_IN_Categories] ic
            JOIN [{LEGACY_SCHEMA}].[MAS_COU_Categories] c ON c.Id = ic.categoryId
            WHERE ic.courseId = b.originalCourseId
            ORDER BY c.[order], c.Id
        ) cat
        WHERE b.active = 1
    )
"""

_COURSES_COLUMNS = """
    c.program_id, c.kind, c.source_id, c.original_course_id, c.title, c.slug, c.image_url,
    c.short_text, c.description, c.category_id, c.category_name, c.is_diploma, c.lesson_count,
    c.duration_seconds, c.updated_at
"""

# Newest first, matching the legacy `/api/courses/b2blibrary/` payload order.
_COURSES_ORDER = "ORDER BY c.source_id DESC"

_COMPANY_COLUMNS = """
    company_id, legacy_company_id, name, name_en, industry, country, logo_url, website_url,
    quote, is_featured, is_published, sort_order, created_at, updated_at
"""

_STORY_COLUMNS = """
    s.story_id, s.kind, s.title, s.summary, s.youtube_video_id, s.video_url, s.thumbnail_url,
    s.duration_seconds, s.views_count, s.likes_count, s.course_title, s.published_at,
    s.company_id, s.is_featured, s.is_published, s.sort_order, s.created_at, s.updated_at,
    c.name AS company_name, c.logo_url AS company_logo, c.legacy_company_id AS company_legacy_id
"""

_STORY_FROM = f"""
    FROM [{CONTENT_SCHEMA}].[b2b_stories] s
    LEFT JOIN [{CONTENT_SCHEMA}].[b2b_companies] c
        ON c.company_id = s.company_id AND c.is_published = 1
"""

# Admin write whitelists: request fields that may reach a column. Anything else is ignored.
COMPANY_FIELDS = frozenset({
    "name", "name_en", "industry", "country", "logo_url", "website_url", "quote",
    "is_featured", "is_published", "sort_order",
})
STORY_FIELDS = frozenset({
    "kind", "title", "summary", "youtube_video_id", "video_url", "thumbnail_url",
    "duration_seconds", "views_count", "likes_count", "company_id", "course_title",
    "is_featured", "is_published", "sort_order", "published_at",
})
STAT_FIELDS = frozenset({"label_ar", "label_en", "source", "value", "suffix", "sort_order", "is_published"})


def _like(value: str) -> str:
    """Escape a user query for a SQL Server `LIKE` with `ESCAPE '\\'`."""
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _text_or_none(value: Any, limit: int) -> str | None:
    return to_text(value, limit=limit) if isinstance(value, str) else None


def _program(row: Any) -> Program:
    category = (
        CategoryRef(category_id=int(row["category_id"]), name=(row["category_name"] or "").strip())
        if row["category_id"] is not None
        else None
    )
    # B2B rows carry their own short text (`shortDescription`); intro/description cover the rest.
    short = row["short_text"] or row["description"]
    return Program(
        program_id=row["program_id"],
        kind=row["kind"],
        title=(row["title"] or "").strip() or row["program_id"],
        slug=(row["slug"] or None) if row["slug"] else None,
        short_description=_text_or_none(short, 300),
        description=_text_or_none(row["description"], 4_000),
        image_url=row["image_url"],
        is_diploma=bool(row["is_diploma"]),
        lesson_count=int(row["lesson_count"] or 0),
        duration_seconds=float(row["duration_seconds"]) if row["duration_seconds"] is not None else None,
        category=category,
        original_course_id=(
            int(row["original_course_id"]) if row["original_course_id"] is not None else None
        ),
        updated_at=row["updated_at"],
    )


def _company(row: Any, *, record: bool = False) -> Company | CompanyRecord:
    if record:
        return CompanyRecord(
            company_id=row["company_id"],
            name=row["name"],
            name_en=row["name_en"],
            industry=row["industry"],
            country=row["country"],
            logo_url=row["logo_url"],
            website_url=row["website_url"],
            quote=row["quote"],
            is_featured=bool(row["is_featured"]),
            legacy_company_id=row["legacy_company_id"],
            is_published=bool(row["is_published"]),
            sort_order=int(row["sort_order"] or 0),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
    return Company(
        company_id=row["company_id"],
        name=row["name"],
        name_en=row["name_en"],
        industry=row["industry"],
        country=row["country"],
        logo_url=row["logo_url"],
        website_url=row["website_url"],
        quote=row["quote"],
        is_featured=bool(row["is_featured"]),
    )


def _story(row: Any, *, record: bool = False) -> Story | StoryRecord:
    company = (
        StoryCompany(
            company_id=row["company_id"],
            name=row["company_name"] or "",
            logo_url=row["company_logo"],
        )
        if row["company_id"] is not None and row.get("company_name")
        else None
    )
    base = dict(
        story_id=row["story_id"],
        kind=row["kind"],
        title=row["title"],
        summary=row["summary"],
        youtube_video_id=row["youtube_video_id"],
        video_url=row["video_url"],
        thumbnail_url=row["thumbnail_url"],
        duration_seconds=row["duration_seconds"],
        views_count=row["views_count"],
        likes_count=row["likes_count"],
        company=company,
        course_title=row["course_title"],
        published_at=row["published_at"],
    )
    if record:
        return StoryRecord(
            **base,
            company_legacy_id=row.get("company_legacy_id"),
            is_featured=bool(row["is_featured"]),
            is_published=bool(row["is_published"]),
            sort_order=int(row["sort_order"] or 0),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
    return Story(**base)


def _stat_row(row: Any, *, record: bool = False) -> StatDefinition | StatRecord:
    if record:
        return StatRecord(
            key=row["stat_key"],
            label=row["label_ar"],
            label_en=row["label_en"],
            source=row["source"],
            value=row["value"],
            suffix=row["suffix"],
            sort_order=int(row["sort_order"] or 0),
            is_published=bool(row["is_published"]),
            updated_at=row["updated_at"],
        )
    return StatDefinition(
        key=row["stat_key"],
        label=row["label_ar"],
        label_en=row["label_en"],
        source=row["source"],
        value=row["value"],
        suffix=row["suffix"],
    )


class SQLB2BReadRepository:
    """Library reads come from the source database (LMS mirror, ``session``); the curated
    showcase comes from the B2B database (``content_session``, default: the same session)."""

    def __init__(
        self, session: AsyncSession, *, currency: str = "SAR", content_session: AsyncSession | None = None
    ) -> None:
        self._session = session
        self._content = content_session or session
        self._currency = currency
        self._visible_libraries: list[SubLibraryRef] | None = None

    # -- readiness -----------------------------------------------------------------
    async def _exists(self, name: str, *, content: bool = False) -> bool:
        cached = _READY.get(name)
        if cached:
            return True
        session = self._content if content else self._session
        row = (await session.execute(text("SELECT OBJECT_ID(:name, N'U')"), {"name": name})).first()
        found = bool(row and row[0] is not None)
        _READY[name] = found
        return found

    async def library_ready(self) -> bool:
        return await self._exists(f"{LEGACY_SCHEMA}.B2B_DEF_Course")

    async def content_ready(self) -> bool:
        return await self._exists(f"{CONTENT_SCHEMA}.b2b_companies", content=True)

    # -- counters ------------------------------------------------------------------
    async def counts(self) -> dict[str, int]:
        counts = {"programs": 0, "categories": 0, "lessons": 0, "consultancies": 0, "companies": 0}
        if await self.library_ready():
            row = (await self._session.execute(text(f"""
                SELECT
                  (SELECT COUNT(DISTINCT originalCourseId) FROM [{LEGACY_SCHEMA}].[B2B_DEF_Course]
                    WHERE active = 1 AND originalCourseId IS NOT NULL) AS programs,
                  (SELECT COUNT(*) FROM [{LEGACY_SCHEMA}].[MAS_COU_Categories]) AS categories,
                  (SELECT COUNT(*) FROM [{LEGACY_SCHEMA}].[B2B_DEF_Course] WHERE active = 1) AS lessons,
                  (SELECT COUNT(*) FROM [{LEGACY_SCHEMA}].[MAS_DEF_Consultancy] WHERE active = 1) AS consultancies
            """))).mappings().one()
            counts.update(
                programs=int(row["programs"] or 0),
                categories=int(row["categories"] or 0),
                lessons=int(row["lessons"] or 0),
                consultancies=int(row["consultancies"] or 0),
            )
        if await self.content_ready():
            row = (await self._content.execute(text(
                f"SELECT COUNT(*) AS companies FROM [{CONTENT_SCHEMA}].[b2b_companies] WHERE is_published = 1"
            ))).mappings().one()
            counts["companies"] = int(row["companies"] or 0)
        return counts

    # -- library -------------------------------------------------------------------
    async def list_visible_sub_libraries(self) -> list[SubLibraryRef]:
        if self._visible_libraries is not None:
            return self._visible_libraries
        if not await self.library_ready():
            self._visible_libraries = []
            return self._visible_libraries
        rows = (await self._session.execute(text(f"""
            SELECT l.Id AS sub_library_id, l.name,
                   COUNT(DISTINCT CASE
                       WHEN b.originalCourseId IS NOT NULL
                           THEN 'p' + CONVERT(NVARCHAR(20), b.originalCourseId)
                       ELSE 'b' + CONVERT(NVARCHAR(20), b.Id)
                   END) AS course_count
            FROM [{LEGACY_SCHEMA}].[MAS_B2B_SubLibrary] l
            JOIN [{LEGACY_SCHEMA}].[MAS_B2B_SUL_Courses] s ON s.subLibraryId = l.Id
            JOIN [{LEGACY_SCHEMA}].[B2B_DEF_Course] b ON b.Id = s.courseId AND b.active = 1
            GROUP BY l.Id, l.name
        """))).mappings().all()
        self._visible_libraries = [
            SubLibraryRef(
                sub_library_id=int(row["sub_library_id"]),
                name=(row["name"] or "").strip(),
                course_count=int(row["course_count"] or 0),
            )
            for row in rows
            if is_visible_sub_library(row["name"], int(row["course_count"] or 0))
        ]
        return self._visible_libraries

    async def _sub_libraries_for(self, programs: list[Program]) -> dict[str, list[SubLibraryRef]]:
        if not programs:
            return {}
        visible = {library.sub_library_id: library for library in await self.list_visible_sub_libraries()}
        if not visible:
            return {}
        row_ids = [parse_program_id(item.program_id) for item in programs]
        placeholders = ", ".join(f":row_{index}" for index in range(len(row_ids)))
        params = {f"row_{index}": value for index, value in enumerate(row_ids)}
        rows = (await self._session.execute(text(f"""
            SELECT DISTINCT b.Id AS b2b_id, s.subLibraryId AS sub_library_id
            FROM [{LEGACY_SCHEMA}].[B2B_DEF_Course] b
            JOIN [{LEGACY_SCHEMA}].[MAS_B2B_SUL_Courses] s ON s.courseId = b.Id
            WHERE b.active = 1 AND b.Id IN ({placeholders})
        """), params)).mappings().all()
        on_page = {item.program_id for item in programs}
        grouped: dict[str, list[SubLibraryRef]] = {}
        for row in rows:
            library = visible.get(int(row["sub_library_id"]))
            if library is None:
                continue
            key = program_id_of(int(row["b2b_id"]))
            if key in on_page:
                grouped.setdefault(key, []).append(library)
        return grouped

    @staticmethod
    def _program_filters(
        *,
        category_ids: Sequence[int] = (),
        match: str = "any",
        sub_library_id: int | None,
        is_diploma: bool | None,
        query: str | None,
        exclude_program_id: str | None,
        kind: str | None = None,
        original_course_id: int | None = None,
    ) -> tuple[str, dict[str, Any]]:
        where = ""
        params: dict[str, Any] = {}
        if kind is not None:
            where += " AND c.kind = :kind"
            params["kind"] = kind
        if category_ids:
            # Categories belong to the parent program (`originalCourseId`); a standalone B2B
            # course has none, so a category filter excludes it — same as the old behaviour.
            placeholders = ", ".join(f":cat_{index}" for index in range(len(category_ids)))
            params.update({f"cat_{index}": int(value) for index, value in enumerate(category_ids)})
            in_categories = f"""
                FROM [{LEGACY_SCHEMA}].[MAS_COU_IN_Categories] ic
                WHERE ic.courseId = c.original_course_id AND ic.categoryId IN ({placeholders})"""
            if match == "all":
                where += f" AND (SELECT COUNT(DISTINCT ic.categoryId) {in_categories}) = :cat_count"
                params["cat_count"] = len(category_ids)
            else:
                where += f" AND EXISTS (SELECT 1 {in_categories})"
        if is_diploma is not None:
            where += " AND c.is_diploma = :is_diploma"
            params["is_diploma"] = 1 if is_diploma else 0
        if query:
            where += " AND (c.title LIKE :query ESCAPE '\\' OR c.description LIKE :query ESCAPE '\\')"
            params["query"] = _like(query)
        if sub_library_id is not None:
            where += f""" AND EXISTS (
                SELECT 1 FROM [{LEGACY_SCHEMA}].[MAS_B2B_SUL_Courses] s2
                WHERE s2.subLibraryId = :sub_library_id AND s2.courseId = c.source_id
            )"""
            params["sub_library_id"] = sub_library_id
        if original_course_id is not None:
            where += " AND c.original_course_id = :original_course_id"
            params["original_course_id"] = original_course_id
        if exclude_program_id is not None:
            where += " AND c.program_id <> :exclude_program_id"
            params["exclude_program_id"] = exclude_program_id
        return where, params

    async def _categories_for(self, programs: list[Program]) -> dict[str, list[CategoryRef]]:
        """All categories of each course's parent program (`originalCourseId`), in display order."""
        parent_ids = sorted(
            {item.original_course_id for item in programs if item.original_course_id is not None}
        )
        if not parent_ids:
            return {}
        placeholders = ", ".join(f":src_{index}" for index in range(len(parent_ids)))
        rows = (await self._session.execute(text(f"""
            SELECT DISTINCT ic.courseId AS source_id, c.Id AS category_id, c.name, c.[order] AS sort_order
            FROM [{LEGACY_SCHEMA}].[MAS_COU_IN_Categories] ic
            JOIN [{LEGACY_SCHEMA}].[MAS_COU_Categories] c ON c.Id = ic.categoryId
            WHERE ic.courseId IN ({placeholders})
            ORDER BY ic.courseId, c.[order], c.Id
        """), {f"src_{index}": value for index, value in enumerate(parent_ids)})).mappings().all()
        by_parent: dict[int, list[CategoryRef]] = {}
        for row in rows:
            name = (row["name"] or "").strip()
            if not name:
                continue
            by_parent.setdefault(int(row["source_id"]), []).append(
                CategoryRef(category_id=int(row["category_id"]), name=name)
            )
        return {
            item.program_id: by_parent[item.original_course_id]
            for item in programs
            if item.original_course_id is not None and item.original_course_id in by_parent
        }

    async def _trainers_for(self, programs: list[Program], *, per_program: int = 3) -> dict[str, list[TrainerRef]]:
        """Public trainer cards (name + avatar) per course. No contact data is ever selected."""
        if not programs or not await self._exists(f"{LEGACY_SCHEMA}.MAS_DEF_Trainers"):
            return {}
        parent_ids = sorted(
            {item.original_course_id for item in programs if item.original_course_id is not None}
        )
        row_ids = [parse_program_id(item.program_id) for item in programs]
        links: list[str] = []
        params: dict[str, Any] = {}
        if parent_ids and await self._exists(f"{LEGACY_SCHEMA}.MAS_COU_Trainers"):
            placeholders = ", ".join(f":parent_{index}" for index in range(len(parent_ids)))
            params.update({f"parent_{index}": value for index, value in enumerate(parent_ids)})
            links.append(f"""
                SELECT 'parent' AS origin, ct.courseId AS source_id, ct.trainerId AS trainer_id,
                       COALESCE(ct.[order], 0) AS sort_order
                FROM [{LEGACY_SCHEMA}].[MAS_COU_Trainers] ct
                WHERE ct.courseId IN ({placeholders}) AND ct.trainerId IS NOT NULL""")
        if row_ids:
            placeholders = ", ".join(f":row_{index}" for index in range(len(row_ids)))
            params.update({f"row_{index}": value for index, value in enumerate(row_ids)})
            links.append(f"""
                SELECT 'row' AS origin, u.courseId AS source_id, u.trainerId AS trainer_id,
                       MIN(COALESCE(u.[order], 0)) AS sort_order
                FROM [{LEGACY_SCHEMA}].[B2B_COU_Units] u
                WHERE u.courseId IN ({placeholders}) AND u.trainerId IS NOT NULL
                GROUP BY u.courseId, u.trainerId""")
        if not links:
            return {}
        # Prefer the B2C instructor avatar (served URL) over the legacy S3 path when it exists.
        if await self._exists(f"{B2C_SCHEMA}.instructors"):
            expert = f"""
                OUTER APPLY (
                    SELECT TOP 1 i.avatar_url, i.lms_instructor_id
                    FROM [{B2C_SCHEMA}].[instructors] i
                    WHERE i.lms_instructor_id = CONVERT(NVARCHAR(20), t.Id)
                ) i"""
            avatar, key = "COALESCE(NULLIF(i.avatar_url, ''), NULLIF(t.profileImage, ''))", "i.lms_instructor_id"
        else:
            expert, avatar, key = "", "NULLIF(t.profileImage, '')", "CAST(NULL AS NVARCHAR(64))"
        rows = (await self._session.execute(text(f"""
            WITH links AS ({" UNION ALL ".join(links)})
            SELECT l.origin, l.source_id, l.sort_order, t.Id AS trainer_id, t.name,
                   {avatar} AS avatar_url, {key} AS expert_key
            FROM links l
            JOIN [{LEGACY_SCHEMA}].[MAS_DEF_Trainers] t ON t.Id = l.trainer_id AND t.active = 1
            {expert}
            ORDER BY l.origin, l.source_id, l.sort_order, t.Id
        """), params)).mappings().all()
        by_parent: dict[int, list[TrainerRef]] = {}
        by_row: dict[int, list[TrainerRef]] = {}
        for row in rows:
            name = (row["name"] or "").strip()
            if not name:
                continue
            bucket = (
                by_parent.setdefault(int(row["source_id"]), [])
                if row["origin"] == "parent"
                else by_row.setdefault(int(row["source_id"]), [])
            )
            if len(bucket) >= per_program or any(item.trainer_id == int(row["trainer_id"]) for item in bucket):
                continue
            bucket.append(TrainerRef(
                trainer_id=int(row["trainer_id"]),
                name=name,
                avatar_url=row["avatar_url"] or None,
                expert_key=str(row["expert_key"]) if row["expert_key"] is not None else None,
            ))
        grouped: dict[str, list[TrainerRef]] = {}
        for item in programs:
            if item.original_course_id is not None:
                trainers = by_parent.get(item.original_course_id, [])
            else:
                trainers = by_row.get(parse_program_id(item.program_id), [])
            if trainers:
                grouped[item.program_id] = trainers
        return grouped

    async def _enrich(self, programs: list[Program]) -> list[Program]:
        libraries = await self._sub_libraries_for(programs)
        categories = await self._categories_for(programs)
        trainers = await self._trainers_for(programs)
        return [
            replace(
                program,
                sub_libraries=libraries.get(program.program_id, []),
                categories=categories.get(program.program_id) or ([program.category] if program.category else []),
                trainers=trainers.get(program.program_id, []),
            )
            for program in programs
        ]

    async def list_track_counts(self, category_groups: Sequence[Sequence[int]]) -> list[int]:
        """Distinct active programs per category group (a program counts once per group)."""
        if not category_groups or not await self.library_ready():
            return [0 for _ in category_groups]
        selects: list[str] = []
        params: dict[str, Any] = {}
        for group_index, group in enumerate(category_groups):
            if not group:
                selects.append(f"SELECT {group_index} AS group_index, 0 AS program_count")
                continue
            placeholders = ", ".join(f":g{group_index}_{index}" for index in range(len(group)))
            params.update({f"g{group_index}_{index}": int(value) for index, value in enumerate(group)})
            selects.append(f"""
                SELECT {group_index} AS group_index, COUNT(DISTINCT ic.courseId) AS program_count
                FROM [{LEGACY_SCHEMA}].[MAS_COU_IN_Categories] ic
                WHERE ic.categoryId IN ({placeholders})
                  AND EXISTS (SELECT 1 FROM [{LEGACY_SCHEMA}].[B2B_DEF_Course] b
                              WHERE b.originalCourseId = ic.courseId AND b.active = 1)""")
        rows = (await self._session.execute(text(" UNION ALL ".join(selects)), params)).mappings().all()
        counts = {int(row["group_index"]): int(row["program_count"] or 0) for row in rows}
        return [counts.get(index, 0) for index in range(len(category_groups))]

    async def list_programs(
        self,
        *,
        category_id: int | None = None,
        category_ids: Sequence[int] = (),
        match: str = "any",
        sub_library_id: int | None = None,
        is_diploma: bool | None = None,
        kind: str | None = None,
        query: str | None = None,
        original_course_id: int | None = None,
        limit: int = 24,
        offset: int = 0,
        exclude_program_id: str | None = None,
    ) -> tuple[list[Program], int]:
        if not await self.library_ready():
            return [], 0
        visible = {library.sub_library_id for library in await self.list_visible_sub_libraries()}
        if sub_library_id is not None and sub_library_id not in visible:
            return [], 0

        ids = list(category_ids)
        if category_id is not None and category_id not in ids:
            ids.append(category_id)
        where, params = self._program_filters(
            category_ids=ids,
            match=match,
            sub_library_id=sub_library_id,
            is_diploma=is_diploma,
            query=query,
            exclude_program_id=exclude_program_id,
            kind=kind,
            original_course_id=original_course_id,
        )
        total = int((await self._session.execute(
            text(f"{_COURSES_CTE} SELECT COUNT(*) AS total FROM courses c WHERE 1 = 1 {where}"), params
        )).mappings().one()["total"] or 0)
        rows = (await self._session.execute(
            text(f"""
                {_COURSES_CTE}
                SELECT {_COURSES_COLUMNS} FROM courses c
                WHERE 1 = 1 {where}
                {_COURSES_ORDER}
                OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """),
            {**params, "offset": offset, "limit": limit},
        )).mappings().all()
        return await self._enrich([_program(row) for row in rows]), total

    async def get_program(self, program_id: str) -> Program | None:
        if not await self.library_ready():
            return None
        try:
            source_id = parse_program_id(program_id)
        except ValueError:
            return None
        row = (await self._session.execute(
            text(f"{_COURSES_CTE} SELECT {_COURSES_COLUMNS} FROM courses c "
                 "WHERE c.source_id = :source_id"),
            {"source_id": source_id},
        )).mappings().first()
        if row is None:
            return None
        return (await self._enrich([_program(row)]))[0]

    async def list_program_sections(self, program_id: str) -> list[ProgramSection]:
        if not await self.library_ready():
            return []
        try:
            source_id = parse_program_id(program_id)
        except ValueError:
            return []
        rows = (await self._session.execute(text(f"""
            SELECT i.header, i.body
            FROM [{LEGACY_SCHEMA}].[B2B_COU_Info] i
            WHERE i.courseId = :source_id
            ORDER BY i.[order], i.Id
        """), {"source_id": source_id})).mappings().all()
        sections: list[ProgramSection] = []
        for row in rows:
            header = _text_or_none(row["header"], 200)
            body = to_section_text(row["body"]) if isinstance(row["body"], str) else None
            if header and body:
                sections.append(ProgramSection(header=header, body=body))
        return sections

    async def list_program_lessons(self, program_id: str) -> list[ProgramLesson]:
        if not await self.library_ready():
            return []
        try:
            source_id = parse_program_id(program_id)
        except ValueError:
            return []
        rows = (await self._session.execute(text(f"""
            SELECT u.Id AS record_id, u.name, u.duration
            FROM [{LEGACY_SCHEMA}].[B2B_COU_Units] u
            WHERE u.courseId = :source_id
            ORDER BY u.[order], u.Id
        """), {"source_id": source_id})).mappings().all()
        return [
            ProgramLesson(
                record_id=int(row["record_id"]),
                title=(row["name"] or "").strip() or f"Lesson {int(row['record_id'])}",
                duration_seconds=float(row["duration"]) if row["duration"] is not None else None,
            )
            for row in rows
        ]

    async def list_trainers(
        self, *, category_ids: Sequence[int] = (), limit: int = 50
    ) -> list[TrainerSummary]:
        """Trainers of the B2B library with course counts (and a track breakdown).

        A program-level B2B record inherits its parent's trainers (`MAS_COU_Trainers`); a
        standalone course reads them from its units. Only public fields are selected.
        """
        if not await self.library_ready() or not await self._exists(f"{LEGACY_SCHEMA}.MAS_DEF_Trainers"):
            return []
        links = f"""
            SELECT b.Id AS b2b_id, ct.trainerId AS trainer_id
            FROM [{LEGACY_SCHEMA}].[B2B_DEF_Course] b
            JOIN [{LEGACY_SCHEMA}].[MAS_COU_Trainers] ct ON ct.courseId = b.originalCourseId
            WHERE b.active = 1 AND ct.trainerId IS NOT NULL
            UNION ALL
            SELECT b.Id, u.trainerId
            FROM [{LEGACY_SCHEMA}].[B2B_DEF_Course] b
            JOIN [{LEGACY_SCHEMA}].[B2B_COU_Units] u ON u.courseId = b.Id
            WHERE b.active = 1 AND u.trainerId IS NOT NULL
        """
        params: dict[str, Any] = {}
        track_sql = ""
        if category_ids:
            placeholders = ", ".join(f":cat_{index}" for index in range(len(category_ids)))
            params.update({f"cat_{index}": int(value) for index, value in enumerate(category_ids)})
            track_sql = f"""
                , track AS (
                    SELECT l.trainer_id, COUNT(DISTINCT l.b2b_id) AS track_count
                    FROM links l
                    JOIN [{LEGACY_SCHEMA}].[B2B_DEF_Course] b ON b.Id = l.b2b_id
                    WHERE EXISTS (
                        SELECT 1 FROM [{LEGACY_SCHEMA}].[MAS_COU_IN_Categories] ic
                        WHERE ic.courseId = b.originalCourseId AND ic.categoryId IN ({placeholders})
                    )
                    GROUP BY l.trainer_id
                )"""
        if await self._exists(f"{B2C_SCHEMA}.instructors"):
            expert = f"""
                OUTER APPLY (
                    SELECT TOP 1 i.avatar_url, i.lms_instructor_id
                    FROM [{B2C_SCHEMA}].[instructors] i
                    WHERE i.lms_instructor_id = CONVERT(NVARCHAR(20), t.Id)
                ) i"""
            avatar, key = "COALESCE(NULLIF(i.avatar_url, ''), NULLIF(t.profileImage, ''))", "i.lms_instructor_id"
        else:
            expert, avatar, key = "", "NULLIF(t.profileImage, '')", "CAST(NULL AS NVARCHAR(64))"
        # `tr` exists only with a track filter; without one every trainer has 0 track courses.
        track_count = "CAST(COALESCE(tr.track_count, 0) AS INT)" if track_sql else "CAST(0 AS INT)"
        rows = (await self._session.execute(text(f"""
            WITH links AS ({links}){track_sql},
            counts AS (
                SELECT trainer_id, COUNT(DISTINCT b2b_id) AS course_count
                FROM links
                GROUP BY trainer_id
            )
            SELECT t.Id AS trainer_id, t.name, {avatar} AS avatar_url, {key} AS expert_key,
                   co.course_count,
                   {track_count} AS track_course_count
            FROM counts co
            JOIN [{LEGACY_SCHEMA}].[MAS_DEF_Trainers] t ON t.Id = co.trainer_id AND t.active = 1
            {"LEFT JOIN track tr ON tr.trainer_id = t.Id" if track_sql else ""}
            {expert}
            ORDER BY track_course_count DESC, co.course_count DESC, t.name
        """), params)).mappings().all()
        top_rows = (await self._session.execute(text(f"""
            WITH links AS ({links}),
            pairs AS (
                SELECT l.trainer_id AS trainer_id, c.Id AS category_id, c.name AS category_name,
                       c.[order] AS sort_order, COUNT(DISTINCT l.b2b_id) AS course_count
                FROM links l
                JOIN [{LEGACY_SCHEMA}].[B2B_DEF_Course] b ON b.Id = l.b2b_id
                JOIN [{LEGACY_SCHEMA}].[MAS_COU_IN_Categories] ic ON ic.courseId = b.originalCourseId
                JOIN [{LEGACY_SCHEMA}].[MAS_COU_Categories] c ON c.Id = ic.categoryId
                GROUP BY l.trainer_id, c.Id, c.name, c.[order]
            ),
            ranked AS (
                SELECT trainer_id, category_name,
                       ROW_NUMBER() OVER (
                           PARTITION BY trainer_id ORDER BY course_count DESC, sort_order, category_id
                       ) AS rn
                FROM pairs
            )
            SELECT trainer_id, category_name FROM ranked WHERE rn = 1
        """), {})).mappings().all()
        top_category = {int(row["trainer_id"]): row["category_name"] for row in top_rows}
        items = [
            TrainerSummary(
                trainer_id=int(row["trainer_id"]),
                name=(row["name"] or "").strip(),
                avatar_url=row["avatar_url"] or None,
                expert_key=str(row["expert_key"]) if row["expert_key"] is not None else None,
                course_count=int(row["course_count"] or 0),
                track_course_count=int(row["track_course_count"] or 0),
                top_category=top_category.get(int(row["trainer_id"])),
            )
            for row in rows
            if (row["name"] or "").strip()
        ]
        return items[:limit]

    async def list_training_areas(self) -> list[TrainingArea]:
        if not await self.library_ready():
            return []
        rows = (await self._session.execute(text(f"""
            WITH grouped AS (
                SELECT b.originalCourseId AS source_id
                FROM [{LEGACY_SCHEMA}].[B2B_DEF_Course] b
                WHERE b.active = 1 AND b.originalCourseId IS NOT NULL
                GROUP BY b.originalCourseId
            )
            SELECT c.Id AS category_id, c.name, c.description, c.image,
                   COUNT(DISTINCT g.source_id) AS program_count
            FROM [{LEGACY_SCHEMA}].[MAS_COU_Categories] c
            JOIN [{LEGACY_SCHEMA}].[MAS_COU_IN_Categories] ic ON ic.categoryId = c.Id
            JOIN grouped g ON g.source_id = ic.courseId
            GROUP BY c.Id, c.name, c.description, c.image, c.[order]
            ORDER BY c.[order], c.Id
        """))).mappings().all()
        return [
            TrainingArea(
                category_id=int(row["category_id"]),
                name=(row["name"] or "").strip(),
                description=_text_or_none(row["description"], 280),
                image_url=row["image"],
                program_count=int(row["program_count"] or 0),
            )
            for row in rows
            if (row["name"] or "").strip() and int(row["program_count"] or 0) > 0
        ]

    async def list_services(self, *, limit: int = 6) -> Services:
        if not await self.library_ready():
            return Services()
        consultancies = (await self._session.execute(text(f"""
            SELECT TOP (:limit) c.Id AS consultancy_id, c.name, c.body, c.image,
                   c.numberOfSessions, c.typeOfSession, c.price
            FROM [{LEGACY_SCHEMA}].[MAS_DEF_Consultancy] c
            WHERE c.active = 1
            ORDER BY c.Id DESC
        """), {"limit": limit})).mappings().all()
        programs = (await self._session.execute(text(f"""
            SELECT TOP (:limit) c.Id AS curriculum_id, c.name, c.description, c.image, c.price
            FROM [{LEGACY_SCHEMA}].[MAS_COU_Curriculum] c
            WHERE c.active = 1
            ORDER BY c.Id DESC
        """), {"limit": limit})).mappings().all()
        return Services(
            consultancies=[
                Consultancy(
                    consultancy_id=int(row["consultancy_id"]),
                    name=(row["name"] or "").strip(),
                    summary=_text_or_none(row["body"], 240),
                    image_url=row["image"],
                    sessions=row["numberOfSessions"],
                    session_type=(row["typeOfSession"] or "").strip() or None,
                    price_amount=float(row["price"]) if row["price"] is not None else None,
                    currency=self._currency,
                )
                for row in consultancies
                if (row["name"] or "").strip()
            ],
            programs=[
                CustomProgram(
                    curriculum_id=int(row["curriculum_id"]),
                    name=(row["name"] or "").strip(),
                    summary=_text_or_none(row["description"], 240),
                    image_url=row["image"],
                    price_amount=float(row["price"]) if row["price"] is not None else None,
                    currency=self._currency,
                )
                for row in programs
                if (row["name"] or "").strip()
            ],
        )

    # -- curated showcase ----------------------------------------------------------
    async def list_companies(
        self, *, featured: bool | None = None, limit: int = 24, offset: int = 0
    ) -> tuple[list[Company], int]:
        if not await self.content_ready():
            return [], 0
        where = "WHERE is_published = 1"
        params: dict[str, Any] = {}
        if featured:
            where += " AND is_featured = 1"
        total = int((await self._content.execute(
            text(f"SELECT COUNT(*) AS total FROM [{CONTENT_SCHEMA}].[b2b_companies] {where}"), params
        )).mappings().one()["total"] or 0)
        rows = (await self._content.execute(
            text(f"""
                SELECT {_COMPANY_COLUMNS}
                FROM [{CONTENT_SCHEMA}].[b2b_companies]
                {where}
                ORDER BY is_featured DESC, sort_order, name
                OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """),
            {**params, "offset": offset, "limit": limit},
        )).mappings().all()
        return [_company(row) for row in rows], total  # type: ignore[misc]

    async def list_stories(
        self, *, kind: str | None = None, limit: int = 12, offset: int = 0
    ) -> tuple[list[Story], int]:
        if not await self.content_ready():
            return [], 0
        where = "WHERE s.is_published = 1"
        params: dict[str, Any] = {}
        if kind:
            where += " AND s.kind = :kind"
            params["kind"] = kind
        total = int((await self._content.execute(
            text(f"SELECT COUNT(*) AS total {_STORY_FROM} {where}"), params
        )).mappings().one()["total"] or 0)
        rows = (await self._content.execute(
            text(f"""
                SELECT {_STORY_COLUMNS}
                {_STORY_FROM}
                {where}
                ORDER BY s.is_featured DESC, s.published_at DESC, s.sort_order, s.title
                OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """),
            {**params, "offset": offset, "limit": limit},
        )).mappings().all()
        return [_story(row) for row in rows], total  # type: ignore[misc]

    async def list_stats(self) -> list[StatDefinition]:
        if not await self.content_ready():
            return []
        rows = (await self._content.execute(text(f"""
            SELECT stat_key, label_ar, label_en, source, value, suffix
            FROM [{CONTENT_SCHEMA}].[b2b_stats]
            WHERE is_published = 1
            ORDER BY sort_order, stat_key
        """))).mappings().all()
        return [_stat_row(row) for row in rows]  # type: ignore[misc]


class SQLB2BContentRepository:
    """Admin reads/writes for `catalog.b2b_companies`, `catalog.b2b_stories`, `catalog.b2b_stats`."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_companies(
        self, *, published: bool | None, query: str | None, limit: int, offset: int
    ) -> tuple[list[CompanyRecord], int]:
        where = "WHERE 1 = 1"
        params: dict[str, Any] = {}
        if published is not None:
            where += " AND is_published = :published"
            params["published"] = 1 if published else 0
        if query:
            where += " AND name LIKE :query ESCAPE '\\'"
            params["query"] = _like(query)
        total = int((await self._session.execute(
            text(f"SELECT COUNT(*) AS total FROM [{CONTENT_SCHEMA}].[b2b_companies] {where}"), params
        )).mappings().one()["total"] or 0)
        rows = (await self._session.execute(
            text(f"""
                SELECT {_COMPANY_COLUMNS} FROM [{CONTENT_SCHEMA}].[b2b_companies]
                {where} ORDER BY is_featured DESC, sort_order, name
                OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """),
            {**params, "offset": offset, "limit": limit},
        )).mappings().all()
        return [_company(row, record=True) for row in rows], total  # type: ignore[misc]

    async def get_company(self, company_id: UUID) -> CompanyRecord | None:
        row = (await self._session.execute(
            text(f"SELECT {_COMPANY_COLUMNS} FROM [{CONTENT_SCHEMA}].[b2b_companies] WHERE company_id = :id"),
            {"id": str(company_id)},
        )).mappings().first()
        return _company(row, record=True) if row is not None else None  # type: ignore[return-value]

    async def create_company(self, values: dict[str, Any]) -> CompanyRecord:
        columns = [key for key in values if key in COMPANY_FIELDS]
        placeholders = ", ".join(f":{key}" for key in columns)
        new_id = (await self._session.execute(
            text(f"""
                INSERT INTO [{CONTENT_SCHEMA}].[b2b_companies] ({", ".join(columns)})
                OUTPUT inserted.company_id
                VALUES ({placeholders})
            """),
            values,
        )).scalar_one()
        await self._session.commit()
        record = await self.get_company(new_id)
        assert record is not None
        return record

    async def update_company(self, company_id: UUID, values: dict[str, Any]) -> CompanyRecord:
        await self._update("b2b_companies", "company_id", company_id, values, COMPANY_FIELDS)
        record = await self.get_company(company_id)
        if record is None:
            raise NotFoundError("Company")
        return record

    async def list_stories(
        self, *, kind: str | None, published: bool | None, limit: int, offset: int
    ) -> tuple[list[StoryRecord], int]:
        where = "WHERE 1 = 1"
        params: dict[str, Any] = {}
        if kind:
            where += " AND s.kind = :kind"
            params["kind"] = kind
        if published is not None:
            where += " AND s.is_published = :published"
            params["published"] = 1 if published else 0
        total = int((await self._session.execute(
            text(f"SELECT COUNT(*) AS total {_STORY_FROM} {where}"), params
        )).mappings().one()["total"] or 0)
        rows = (await self._session.execute(
            text(f"""
                SELECT {_STORY_COLUMNS} {_STORY_FROM} {where}
                ORDER BY s.is_featured DESC, s.published_at DESC, s.sort_order, s.title
                OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """),
            {**params, "offset": offset, "limit": limit},
        )).mappings().all()
        return [_story(row, record=True) for row in rows], total  # type: ignore[misc]

    async def get_story(self, story_id: UUID) -> StoryRecord | None:
        row = (await self._session.execute(
            text(f"SELECT {_STORY_COLUMNS} {_STORY_FROM} WHERE s.story_id = :id"),
            {"id": str(story_id)},
        )).mappings().first()
        return _story(row, record=True) if row is not None else None  # type: ignore[return-value]

    async def create_story(self, values: dict[str, Any]) -> StoryRecord:
        columns = [key for key in values if key in STORY_FIELDS]
        placeholders = ", ".join(f":{key}" for key in columns)
        payload = dict(values)
        if "company_id" in columns and payload["company_id"] is not None:
            payload["company_id"] = str(payload["company_id"])
        new_id = (await self._session.execute(
            text(f"""
                INSERT INTO [{CONTENT_SCHEMA}].[b2b_stories] ({", ".join(columns)})
                OUTPUT inserted.story_id
                VALUES ({placeholders})
            """),
            payload,
        )).scalar_one()
        await self._session.commit()
        record = await self.get_story(new_id)
        assert record is not None
        return record

    async def update_story(self, story_id: UUID, values: dict[str, Any]) -> StoryRecord:
        await self._update("b2b_stories", "story_id", story_id, values, STORY_FIELDS)
        record = await self.get_story(story_id)
        if record is None:
            raise NotFoundError("Story")
        return record

    async def list_stats(self) -> list[StatRecord]:
        rows = (await self._session.execute(text(f"""
            SELECT stat_key, label_ar, label_en, source, value, suffix, sort_order, is_published, updated_at
            FROM [{CONTENT_SCHEMA}].[b2b_stats]
            ORDER BY sort_order, stat_key
        """))).mappings().all()
        return [_stat_row(row, record=True) for row in rows]  # type: ignore[misc]

    async def update_stat(self, key: str, values: dict[str, Any]) -> StatRecord:
        columns = [field for field in values if field in STAT_FIELDS]
        if not columns:
            record = next((stat for stat in await self.list_stats() if stat.key == key), None)
            if record is None:
                raise NotFoundError("Stat")
            return record
        assignments = ", ".join(f"{column} = :{column}" for column in columns)
        result = await self._session.execute(
            text(f"""
                UPDATE [{CONTENT_SCHEMA}].[b2b_stats]
                SET {assignments}, updated_at = SYSUTCDATETIME()
                WHERE stat_key = :stat_key
            """),
            {**values, "stat_key": key},
        )
        await self._session.commit()
        if not result.rowcount:
            raise NotFoundError("Stat")
        record = next((stat for stat in await self.list_stats() if stat.key == key), None)
        if record is None:
            raise NotFoundError("Stat")
        return record

    async def _update(
        self, table: str, key_column: str, key: UUID, values: dict[str, Any], allowed: frozenset[str]
    ) -> None:
        columns = [field for field in values if field in allowed]
        if not columns:
            return
        assignments = ", ".join(f"{column} = :{column}" for column in columns)
        payload = dict(values)
        if "company_id" in payload and payload["company_id"] is not None:
            payload["company_id"] = str(payload["company_id"])
        result = await self._session.execute(
            text(f"""
                UPDATE [{CONTENT_SCHEMA}].[{table}]
                SET {assignments}, updated_at = SYSUTCDATETIME()
                WHERE {key_column} = :row_id
            """),
            {**payload, "row_id": str(key)},
        )
        await self._session.commit()
        if not result.rowcount:
            raise NotFoundError(table)
