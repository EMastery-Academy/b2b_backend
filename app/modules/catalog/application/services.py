"""B2B use cases: the public business-page reads and the admin curation surface.

The public service composes the legacy-mirror catalog with the curated showcase tables and
applies the display rules (featured fallbacks, visibility, plain-text legacy HTML). The admin
service validates editorial input before it reaches the repository.
"""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from app.core.errors import NotFoundError, ValidationError
from app.modules.catalog.application.ports import B2BContentPort, B2BReadPort
from app.modules.catalog.domain.models import (
    MAX_FILTER_CATEGORIES,
    STORY_KINDS,
    TRACKS,
    CategoryRef,
    CompanyPage,
    CompanyRecord,
    Overview,
    Program,
    ProgramDetail,
    ProgramPage,
    Services,
    Stat,
    StatRecord,
    StoryPage,
    StoryRecord,
    TrackSummary,
    TrainerSummary,
    TrainingArea,
    merge_category_ids,
    resolve_stat_value,
    track_by_key,
)

MAX_COURSES = 48
MAX_COMPANIES = 100
_URL_RE = re.compile(r"^https?://[^\s]{4,500}$", re.IGNORECASE)
_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,32}$")


class B2BQueryService:
    """Public, unauthenticated reads for `/business` and the landing page."""

    def __init__(self, port: B2BReadPort) -> None:
        self._port = port

    async def overview(self) -> Overview:
        library_ready = await self._port.library_ready()
        content_ready = await self._port.content_ready()

        stats = await self.stats()
        categories = (await self._port.list_training_areas())[:6]
        # The library is one item per B2B record; the overview wants six different programs,
        # not six lessons of the newest program.
        candidates, _ = await self._port.list_programs(
            sub_library_id=None, is_diploma=None, query=None, limit=MAX_COURSES, offset=0
        )
        courses: list[Program] = []
        seen_programs: set[int | str] = set()
        for item in candidates:
            key: int | str = item.original_course_id if item.original_course_id is not None else item.program_id
            if key in seen_programs:
                continue
            seen_programs.add(key)
            courses.append(item)
            if len(courses) == 6:
                break
        companies, _ = await self._port.list_companies(featured=True, limit=12)
        if not companies:
            companies, _ = await self._port.list_companies(featured=None, limit=12)
        stories, _ = await self._port.list_stories(kind=None, limit=3)
        services = await self._port.list_services(limit=4)
        return Overview(
            library_ready=library_ready,
            content_ready=content_ready,
            stats=stats,
            categories=categories,
            courses=courses,
            companies=companies,
            stories=stories,
            services=services,
        )

    async def courses(
        self,
        *,
        category_id: int | None = None,
        category_ids: list[int] | None = None,
        track: str | None = None,
        match: str = "any",
        sub_library_id: int | None = None,
        is_diploma: bool | None = None,
        kind: str | None = None,
        query: str | None = None,
        limit: int = 24,
        offset: int = 0,
    ) -> ProgramPage:
        """Library page. Categories combine: a `track`'s fields ∪ explicit `category_ids`,
        matched `any` (in at least one) or `all` (in every listed field)."""
        if kind is not None and kind not in ("program", "course"):
            raise ValidationError(f"Unknown course kind: {kind}")
        if match not in ("any", "all"):
            raise ValidationError(f"Unknown category match: {match}")
        track_ids: tuple[int, ...] = ()
        if track is not None:
            found = track_by_key(track)
            if found is None:
                raise ValidationError(f"Unknown track: {track}")
            track_ids = found.category_ids
        ids = merge_category_ids(track_ids, category_ids, [category_id] if category_id is not None else None)
        if len(ids) > MAX_FILTER_CATEGORIES:
            raise ValidationError(f"Too many categories (max {MAX_FILTER_CATEGORIES})")
        limit = max(1, min(limit, MAX_COURSES))
        offset = max(0, offset)
        items, total = await self._port.list_programs(
            category_ids=ids,
            match=match,
            sub_library_id=sub_library_id,
            is_diploma=is_diploma,
            kind=kind,
            query=(query or "").strip() or None,
            limit=limit,
            offset=offset,
        )
        return ProgramPage(items=items, total=total, limit=limit, offset=offset)

    async def tracks(self) -> list[TrackSummary]:
        """Curated category groups with their field names and live program counts."""
        names = {area.category_id: area.name for area in await self._port.list_training_areas()}
        counts = await self._port.list_track_counts([track.category_ids for track in TRACKS])
        return [
            TrackSummary(
                track=track,
                categories=[
                    CategoryRef(category_id=category_id, name=names[category_id])
                    for category_id in track.category_ids
                    if category_id in names
                ],
                program_count=count,
            )
            for track, count in zip(TRACKS, counts, strict=True)
        ]

    async def program(self, program_id: str) -> ProgramDetail:
        program = await self._port.get_program(program_id)
        if program is None:
            raise NotFoundError("B2B program")
        sections = await self._port.list_program_sections(program_id)
        lessons = await self._port.list_program_lessons(program_id)

        related: list[Program] = []

        async def collect(
            *, limit: int = 7, sub_library_id: int | None = None, **filters: Any
        ) -> list[Program]:
            items, _ = await self._port.list_programs(
                sub_library_id=sub_library_id,
                is_diploma=None,
                query=None,
                limit=limit,
                offset=0,
                exclude_program_id=program_id,
                **filters,
            )
            return items

        # Sibling records of the same program first, then the field, then the B2B academy.
        if program.original_course_id is not None:
            related += await collect(original_course_id=program.original_course_id)
        if len(related) < 6 and program.category is not None:
            related += await collect(category_ids=[program.category.category_id])
        if len(related) < 6 and program.sub_libraries:
            related += await collect(sub_library_id=program.sub_libraries[0].sub_library_id)

        picked: list[Program] = []
        seen = {program_id}
        for item in related:
            if item.program_id in seen:
                continue
            seen.add(item.program_id)
            picked.append(item)
            if len(picked) == 6:
                break
        return ProgramDetail(
            program=program, description=program.description, sections=sections,
            lessons=lessons, related_programs=picked,
        )

    async def trainers(self, *, track: str | None = None, limit: int = 50) -> list[TrainerSummary]:
        """B2B library trainers with course counts; `track` adds the per-track breakdown."""
        category_ids: tuple[int, ...] = ()
        if track is not None:
            found = track_by_key(track)
            if found is None:
                raise ValidationError(f"Unknown track: {track}")
            category_ids = found.category_ids
        return await self._port.list_trainers(
            category_ids=category_ids, limit=max(1, min(limit, 200))
        )

    async def categories(self) -> list[TrainingArea]:
        return await self._port.list_training_areas()

    async def services(self, *, limit: int = 12) -> Services:
        return await self._port.list_services(limit=max(1, min(limit, 24)))

    async def companies(
        self, *, featured: bool | None = None, limit: int = 24, offset: int = 0
    ) -> CompanyPage:
        limit = max(1, min(limit, MAX_COMPANIES))
        items, total = await self._port.list_companies(featured=featured, limit=limit, offset=max(0, offset))
        return CompanyPage(items=items, total=total)

    async def stories(self, *, kind: str | None = None, limit: int = 12, offset: int = 0) -> StoryPage:
        if kind is not None and kind not in STORY_KINDS:
            raise ValidationError(f"Unknown story kind: {kind}")
        limit = max(1, min(limit, MAX_COURSES))
        offset = max(0, offset)
        items, total = await self._port.list_stories(kind=kind, limit=limit, offset=offset)
        return StoryPage(items=items, total=total, limit=limit, offset=offset)

    async def stats(self) -> list[Stat]:
        rows = await self._port.list_stats()
        if not rows:
            return []
        counts = await self._port.counts()
        return [
            Stat(
                key=row.key,
                label=row.label,
                label_en=row.label_en,
                value=resolve_stat_value(row.source, row.value, counts),
                suffix=row.suffix,
                source=row.source,
            )
            for row in rows
        ]


class B2BContentService:
    """Admin curation of trusted companies, success stories and stat cards."""

    def __init__(self, content: B2BContentPort) -> None:
        self._content = content

    async def list_companies(
        self, *, published: bool | None, query: str | None, limit: int, offset: int
    ) -> tuple[list[CompanyRecord], int]:
        return await self._content.list_companies(
            published=published, query=(query or "").strip() or None,
            limit=max(1, min(limit, 200)), offset=max(0, offset),
        )

    async def get_company(self, company_id: UUID) -> CompanyRecord:
        record = await self._content.get_company(company_id)
        if record is None:
            raise NotFoundError("Company")
        return record

    async def create_company(self, values: dict[str, Any]) -> CompanyRecord:
        values = dict(values)
        _require_text(values, "name", 200)
        _optional_text(values, "name_en", 200)
        _optional_text(values, "industry", 120)
        _optional_text(values, "country", 120)
        _optional_text(values, "quote", 1000)
        _optional_url(values, "logo_url")
        _optional_url(values, "website_url")
        _non_negative_int(values, "sort_order")
        return await self._content.create_company(values)

    async def update_company(self, company_id: UUID, values: dict[str, Any]) -> CompanyRecord:
        values = dict(values)
        if "name" in values:
            _require_text(values, "name", 200)
        for field, limit in (("name_en", 200), ("industry", 120), ("country", 120), ("quote", 1000)):
            if field in values:
                _optional_text(values, field, limit)
        for field in ("logo_url", "website_url"):
            if field in values:
                _optional_url(values, field)
        if "sort_order" in values:
            _non_negative_int(values, "sort_order")
        existing = await self._content.get_company(company_id)
        if existing is None:
            raise NotFoundError("Company")
        return await self._content.update_company(company_id, values)

    async def unpublish_company(self, company_id: UUID) -> CompanyRecord:
        if await self._content.get_company(company_id) is None:
            raise NotFoundError("Company")
        return await self._content.update_company(company_id, {"is_published": False})

    async def list_stories(
        self, *, kind: str | None, published: bool | None, limit: int, offset: int
    ) -> tuple[list[StoryRecord], int]:
        if kind is not None and kind not in STORY_KINDS:
            raise ValidationError(f"Unknown story kind: {kind}")
        return await self._content.list_stories(
            kind=kind, published=published, limit=max(1, min(limit, 200)), offset=max(0, offset)
        )

    async def get_story(self, story_id: UUID) -> StoryRecord:
        record = await self._content.get_story(story_id)
        if record is None:
            raise NotFoundError("Story")
        return record

    async def create_story(self, values: dict[str, Any]) -> StoryRecord:
        values = dict(values)
        _require_story_kind(values)
        _require_text(values, "title", 300)
        _optional_text(values, "summary", 1000)
        _optional_text(values, "course_title", 300)
        _optional_url(values, "video_url")
        _optional_url(values, "thumbnail_url")
        _optional_youtube_id(values)
        _non_negative_int(values, "duration_seconds")
        _non_negative_int(values, "views_count")
        _non_negative_int(values, "likes_count")
        _non_negative_int(values, "sort_order")
        return await self._content.create_story(values)

    async def update_story(self, story_id: UUID, values: dict[str, Any]) -> StoryRecord:
        values = dict(values)
        if "kind" in values:
            _require_story_kind(values)
        if "title" in values:
            _require_text(values, "title", 300)
        if "summary" in values:
            _optional_text(values, "summary", 1000)
        if "course_title" in values:
            _optional_text(values, "course_title", 300)
        for field in ("video_url", "thumbnail_url"):
            if field in values:
                _optional_url(values, field)
        if "youtube_video_id" in values:
            _optional_youtube_id(values)
        for field in ("duration_seconds", "views_count", "likes_count", "sort_order"):
            if field in values:
                _non_negative_int(values, field)
        if await self._content.get_story(story_id) is None:
            raise NotFoundError("Story")
        return await self._content.update_story(story_id, values)

    async def unpublish_story(self, story_id: UUID) -> StoryRecord:
        if await self._content.get_story(story_id) is None:
            raise NotFoundError("Story")
        return await self._content.update_story(story_id, {"is_published": False})

    async def list_stats(self) -> list[StatRecord]:
        return await self._content.list_stats()

    async def update_stat(self, key: str, values: dict[str, Any]) -> StatRecord:
        values = dict(values)
        if "label_ar" in values:
            _require_text(values, "label_ar", 120)
        if "label_en" in values:
            _optional_text(values, "label_en", 120)
        if "suffix" in values:
            _optional_text(values, "suffix", 16)
        if "value" in values and values["value"] is not None:
            _non_negative_int(values, "value")
        if "sort_order" in values:
            _non_negative_int(values, "sort_order")
        if "source" in values and values["source"] not in (
            "static", "programs", "categories", "companies", "consultancies", "lessons"
        ):
            raise ValidationError(f"Unknown stat source: {values['source']}")
        return await self._content.update_stat(key, values)


def _require_text(values: dict[str, Any], field: str, limit: int) -> None:
    value = values.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"`{field}` is required")
    if len(value.strip()) > limit:
        raise ValidationError(f"`{field}` must be at most {limit} characters")
    values[field] = value.strip()


def _optional_text(values: dict[str, Any], field: str, limit: int) -> None:
    if field not in values or values[field] is None:
        return
    value = values[field]
    if not isinstance(value, str):
        raise ValidationError(f"`{field}` must be text")
    if len(value) > limit:
        raise ValidationError(f"`{field}` must be at most {limit} characters")
    values[field] = value.strip() or None


def _optional_url(values: dict[str, Any], field: str) -> None:
    if field not in values or values[field] is None:
        return
    value = str(values[field]).strip()
    if value and not _URL_RE.match(value):
        raise ValidationError(f"`{field}` must be an http(s) URL")
    values[field] = value or None


def _optional_youtube_id(values: dict[str, Any]) -> None:
    if "youtube_video_id" not in values or values["youtube_video_id"] is None:
        return
    value = str(values["youtube_video_id"]).strip()
    if value and not _YOUTUBE_ID_RE.match(value):
        raise ValidationError("`youtube_video_id` must be a YouTube video id")
    values["youtube_video_id"] = value or None


def _non_negative_int(values: dict[str, Any], field: str) -> None:
    if field not in values or values[field] is None:
        return
    try:
        number = int(values[field])
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"`{field}` must be an integer") from exc
    if number < 0:
        raise ValidationError(f"`{field}` must be zero or greater")
    values[field] = number


def _require_story_kind(values: dict[str, Any]) -> None:
    kind = values.get("kind")
    if kind not in STORY_KINDS:
        raise ValidationError(f"`kind` must be one of: {', '.join(STORY_KINDS)}")
