"""Pydantic request/response models for the B2B module."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

StoryKind = Literal["company_case", "video_review", "graduate_review", "review"]
StatSource = Literal["static", "programs", "categories", "companies", "consultancies", "lessons"]


# --- public: catalog ---------------------------------------------------------------
class CategoryRefOut(BaseModel):
    category_id: int
    name: str
    code: str = Field(description="B2C catalog code that mirrors the legacy category, e.g. `legacy-category-20`.")


class TrainerRefOut(BaseModel):
    trainer_id: int
    name: str
    avatar_url: str | None
    expert_key: str | None = Field(
        default=None, description="Key for `/catalog/experts/{key}` when the trainer has a B2C profile."
    )


class SubLibraryOut(BaseModel):
    sub_library_id: int
    name: str


class ProgramOut(BaseModel):
    program_id: str = Field(
        description="Opaque id of a B2B library course: always `b2b-<id>` (a `B2B_DEF_Course` row)."
    )
    kind: Literal["program", "course"] = Field(
        description=(
            "`program` when the B2B record belongs to a grouped program (`original_course_id` set); "
            "`course` for a standalone B2B course."
        )
    )
    title: str
    slug: str | None
    short_description: str | None
    image_url: str | None
    is_diploma: bool
    lesson_count: int
    duration_seconds: float | None
    original_course_id: int | None = Field(
        default=None,
        description="`B2B_DEF_Course.originalCourseId`: the parent course of a program record; null for standalone courses.",
    )
    category: CategoryRefOut | None = Field(description="Primary category (first by display order).")
    categories: list[CategoryRefOut] = Field(default=[], description="Every category the parent program belongs to.")
    trainers: list[TrainerRefOut] = Field(default=[], description="Up to 3 trainers (name + avatar).")
    sub_libraries: list[SubLibraryOut] = []
    updated_at: datetime | None


class TrainerSummaryOut(BaseModel):
    trainer_id: int
    name: str
    avatar_url: str | None
    expert_key: str | None
    course_count: int = Field(description="B2B library courses taught.")
    track_course_count: int = Field(description="Courses in the requested track; 0 when no track was sent.")
    top_category: str | None


class TrainerListOut(BaseModel):
    items: list[TrainerSummaryOut]


class SectionOut(BaseModel):
    header: str
    body: str


class LessonOut(BaseModel):
    record_id: int
    title: str
    duration_seconds: float | None


class ProgramPageOut(BaseModel):
    items: list[ProgramOut]
    total: int
    limit: int
    offset: int


class ProgramDetailOut(ProgramOut):
    description: str | None
    sections: list[SectionOut]
    lessons: list[LessonOut]
    related_programs: list[ProgramOut]


class TrainingAreaOut(BaseModel):
    category_id: int
    name: str
    description: str | None
    image_url: str | None
    program_count: int
    code: str


class TrainingAreaListOut(BaseModel):
    items: list[TrainingAreaOut]


class TrackOut(BaseModel):
    key: str = Field(description="Pass as `/b2b/courses?track=<key>`.")
    name: str
    description: str
    category_ids: list[int]
    categories: list[CategoryRefOut]
    program_count: int = Field(description="Distinct programs in at least one of the track's categories.")


class TrackListOut(BaseModel):
    items: list[TrackOut]


class ConsultancyOut(BaseModel):
    consultancy_id: int
    name: str
    summary: str | None
    image_url: str | None
    sessions: int | None
    session_type: str | None
    price_amount: float | None
    currency: str


class CustomProgramOut(BaseModel):
    curriculum_id: int
    name: str
    summary: str | None
    image_url: str | None
    price_amount: float | None
    currency: str


class ServicesOut(BaseModel):
    consultancies: list[ConsultancyOut]
    programs: list[CustomProgramOut]


# --- public: curated showcase ------------------------------------------------------
class CompanyOut(BaseModel):
    company_id: UUID
    name: str
    name_en: str | None
    industry: str | None
    country: str | None
    logo_url: str | None
    website_url: str | None
    quote: str | None
    is_featured: bool


class CompanyListOut(BaseModel):
    items: list[CompanyOut]
    total: int


class StoryCompanyOut(BaseModel):
    company_id: UUID
    name: str
    logo_url: str | None


class StoryOut(BaseModel):
    story_id: UUID
    kind: StoryKind
    title: str
    summary: str | None
    youtube_video_id: str | None
    video_url: str | None
    thumbnail_url: str | None
    duration_seconds: int | None
    views_count: int | None
    likes_count: int | None
    company: StoryCompanyOut | None
    course_title: str | None
    published_at: datetime | None


class StoryPageOut(BaseModel):
    items: list[StoryOut]
    total: int
    limit: int
    offset: int


class StatOut(BaseModel):
    key: str
    label: str
    label_en: str | None
    value: int
    suffix: str | None
    source: StatSource


class StatListOut(BaseModel):
    items: list[StatOut]


class OverviewOut(BaseModel):
    library_ready: bool = Field(
        description="False until the B2B catalog mirror tables exist; catalog sections are then empty."
    )
    content_ready: bool = Field(
        description="False until `migrations/20261212_b2b_showcase.sql` has been applied."
    )
    stats: list[StatOut]
    categories: list[TrainingAreaOut]
    courses: list[ProgramOut]
    companies: list[CompanyOut]
    stories: list[StoryOut]
    services: ServicesOut


# --- admin -------------------------------------------------------------------------
class CompanyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    name_en: str | None = Field(default=None, max_length=200)
    industry: str | None = Field(default=None, max_length=120)
    country: str | None = Field(default=None, max_length=120)
    logo_url: str | None = Field(default=None, max_length=1000)
    website_url: str | None = Field(default=None, max_length=500)
    quote: str | None = Field(default=None, max_length=1000)
    is_featured: bool = False
    is_published: bool = False
    sort_order: int = Field(default=0, ge=0)


class CompanyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    name_en: str | None = Field(default=None, max_length=200)
    industry: str | None = Field(default=None, max_length=120)
    country: str | None = Field(default=None, max_length=120)
    logo_url: str | None = Field(default=None, max_length=1000)
    website_url: str | None = Field(default=None, max_length=500)
    quote: str | None = Field(default=None, max_length=1000)
    is_featured: bool | None = None
    is_published: bool | None = None
    sort_order: int | None = Field(default=None, ge=0)


class CompanyAdminOut(CompanyOut):
    legacy_company_id: int | None
    is_published: bool
    sort_order: int
    created_at: datetime | None
    updated_at: datetime | None


class CompanyAdminPage(BaseModel):
    items: list[CompanyAdminOut]
    total: int
    limit: int
    offset: int


class StoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: StoryKind
    title: str = Field(min_length=1, max_length=300)
    summary: str | None = Field(default=None, max_length=1000)
    youtube_video_id: str | None = Field(default=None, max_length=32)
    video_url: str | None = Field(default=None, max_length=500)
    thumbnail_url: str | None = Field(default=None, max_length=1000)
    duration_seconds: int | None = Field(default=None, ge=0)
    views_count: int | None = Field(default=None, ge=0)
    likes_count: int | None = Field(default=None, ge=0)
    company_id: UUID | None = None
    course_title: str | None = Field(default=None, max_length=300)
    is_featured: bool = False
    is_published: bool = False
    sort_order: int = Field(default=0, ge=0)
    published_at: datetime | None = None


class StoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: StoryKind | None = None
    title: str | None = Field(default=None, min_length=1, max_length=300)
    summary: str | None = Field(default=None, max_length=1000)
    youtube_video_id: str | None = Field(default=None, max_length=32)
    video_url: str | None = Field(default=None, max_length=500)
    thumbnail_url: str | None = Field(default=None, max_length=1000)
    duration_seconds: int | None = Field(default=None, ge=0)
    views_count: int | None = Field(default=None, ge=0)
    likes_count: int | None = Field(default=None, ge=0)
    company_id: UUID | None = None
    course_title: str | None = Field(default=None, max_length=300)
    is_featured: bool | None = None
    is_published: bool | None = None
    sort_order: int | None = Field(default=None, ge=0)
    published_at: datetime | None = None


class StoryAdminOut(StoryOut):
    company_legacy_id: int | None
    is_featured: bool
    is_published: bool
    sort_order: int
    created_at: datetime | None
    updated_at: datetime | None


class StoryAdminPage(BaseModel):
    items: list[StoryAdminOut]
    total: int
    limit: int
    offset: int


class StatAdminOut(StatOut):
    sort_order: int
    is_published: bool
    updated_at: datetime | None


class StatAdminListOut(BaseModel):
    items: list[StatAdminOut]


class StatUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label_ar: str | None = Field(default=None, min_length=1, max_length=120)
    label_en: str | None = Field(default=None, max_length=120)
    source: StatSource | None = None
    value: int | None = Field(default=None, ge=0)
    suffix: str | None = Field(default=None, max_length=16)
    sort_order: int | None = Field(default=None, ge=0)
    is_published: bool | None = None
