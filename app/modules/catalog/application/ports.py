"""Ports the B2B application layer depends on.

The public page reads the legacy mirror; the admin surface edits the module-owned
`b2c.b2b_*` tables. Both are separate ports so the service layer stays free of SQL
and can be tested with in-memory fakes.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol
from uuid import UUID

from app.modules.catalog.domain.models import (
    Company,
    CompanyRecord,
    Program,
    ProgramLesson,
    ProgramSection,
    Services,
    StatDefinition,
    StatRecord,
    Story,
    StoryRecord,
    SubLibraryRef,
    TrainerSummary,
    TrainingArea,
)


class B2BReadPort(Protocol):
    """Read-only access to the B2B library (legacy mirror) and published showcase content."""

    async def library_ready(self) -> bool:
        """True when the B2B catalog mirror tables exist (they are opt-in)."""
        ...

    async def content_ready(self) -> bool:
        """True when the `b2c.b2b_*` tables exist (showcase migration applied)."""
        ...

    async def counts(self) -> dict[str, int]:
        """Live counters for the stat cards: programs, categories, lessons, companies, consultancies."""
        ...

    async def list_visible_sub_libraries(self) -> list[SubLibraryRef]:
        ...

    async def list_programs(
        self,
        *,
        category_id: int | None = None,
        category_ids: Sequence[int] = (),
        match: str = "any",
        sub_library_id: int | None,
        is_diploma: bool | None,
        query: str | None,
        kind: str | None = None,
        original_course_id: int | None = None,
        limit: int,
        offset: int,
        exclude_program_id: str | None = None,
    ) -> tuple[list[Program], int]:
        ...

    async def list_trainers(
        self, *, category_ids: Sequence[int] = (), limit: int = 50
    ) -> list[TrainerSummary]:
        """Trainers of the B2B library, with course counts and an optional track breakdown."""
        ...

    async def get_program(self, program_id: str) -> Program | None:
        ...

    async def list_program_sections(self, program_id: str) -> list[ProgramSection]:
        ...

    async def list_program_lessons(self, program_id: str) -> list[ProgramLesson]:
        ...

    async def list_training_areas(self) -> list[TrainingArea]:
        ...

    async def list_track_counts(self, category_groups: Sequence[Sequence[int]]) -> list[int]:
        """Distinct active programs whose categories intersect each group, in input order."""
        ...

    async def list_services(self, *, limit: int) -> Services:
        ...

    async def list_companies(
        self, *, featured: bool | None, limit: int, offset: int = 0
    ) -> tuple[list[Company], int]:
        ...

    async def list_stories(
        self, *, kind: str | None, limit: int, offset: int = 0
    ) -> tuple[list[Story], int]:
        ...

    async def list_stats(self) -> list[StatDefinition]:
        ...


class B2BContentPort(Protocol):
    """Admin read/write access to the curated showcase tables."""

    async def list_companies(
        self, *, published: bool | None, query: str | None, limit: int, offset: int
    ) -> tuple[list[CompanyRecord], int]:
        ...

    async def get_company(self, company_id: UUID) -> CompanyRecord | None:
        ...

    async def create_company(self, values: dict[str, Any]) -> CompanyRecord:
        ...

    async def update_company(self, company_id: UUID, values: dict[str, Any]) -> CompanyRecord:
        ...

    async def list_stories(
        self, *, kind: str | None, published: bool | None, limit: int, offset: int
    ) -> tuple[list[StoryRecord], int]:
        ...

    async def get_story(self, story_id: UUID) -> StoryRecord | None:
        ...

    async def create_story(self, values: dict[str, Any]) -> StoryRecord:
        ...

    async def update_story(self, story_id: UUID, values: dict[str, Any]) -> StoryRecord:
        ...

    async def list_stats(self) -> list[StatRecord]:
        ...

    async def update_stat(self, key: str, values: dict[str, Any]) -> StatRecord:
        ...

