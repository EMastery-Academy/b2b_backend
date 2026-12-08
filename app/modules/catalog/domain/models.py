"""Framework-independent models and rules for the B2B showcase (public business page).

Two data families feed these models:

- the B2B library catalog, read from the legacy mirror (`legacy.B2B_DEF_Course`,
  `legacy.MAS_B2B_SubLibrary`, `legacy.MAS_B2B_SUL_Courses`, plus the already-mirrored
  `MAS_DEF_Course` / `MAS_COU_Categories` / `MAS_COU_Info` / `MAS_DEF_Consultancy`);
- editorial content owned by this module in `b2c.b2b_companies`, `b2c.b2b_stories`
  and `b2c.b2b_stats`.

No customer/company PII flows through these models by design: the legacy
`MAS_B2B_Subscription` / `MAS_B2B_Departments` tables are never mirrored or exposed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Mapping
from uuid import UUID

STORY_KINDS = ("company_case", "video_review", "graduate_review", "review")
STAT_SOURCES = ("static", "programs", "categories", "companies", "consultancies", "lessons")

# A sub-library is shown only when it is a real academy, not an admin test/demo entry.
MIN_VISIBLE_SUB_LIBRARY_COURSES = 20
_HIDDEN_SUB_LIBRARY_MARKERS = ("test", "demo")


def catalog_code(category_id: int) -> str:
    """The B2C catalog category code that mirrors a legacy category id."""
    return f"legacy-category-{category_id}"


def is_visible_sub_library(name: str | None, course_count: int) -> bool:
    """Keep test/demo libraries and one-off groupings out of the public page."""
    if course_count < MIN_VISIBLE_SUB_LIBRARY_COURSES:
        return False
    lowered = (name or "").strip().lower()
    if not lowered:
        return False
    return not any(marker in lowered for marker in _HIDDEN_SUB_LIBRARY_MARKERS)


def resolve_stat_value(source: str, static_value: int | None, counts: Mapping[str, int]) -> int:
    """A stat is either a stored number (`static`) or a live count from the mirror."""
    if source == "static":
        return max(0, int(static_value or 0))
    return max(0, int(counts.get(source, 0)))


@dataclass(frozen=True)
class CategoryRef:
    category_id: int
    name: str

    @property
    def code(self) -> str:
        return catalog_code(self.category_id)


@dataclass(frozen=True)
class TrainerRef:
    """Public trainer card on a program: name + avatar only — never email/phone/CV."""

    trainer_id: int
    name: str
    avatar_url: str | None = None
    expert_key: str | None = None


@dataclass(frozen=True)
class TrainerSummary(TrainerRef):
    """A B2B library trainer with how many library courses they teach."""

    course_count: int = 0
    track_course_count: int = 0
    top_category: str | None = None


@dataclass(frozen=True)
class Track:
    """A curated group of training fields (legacy category ids) served as one filter.

    Lets the landing ask for e.g. "sales & growth" (sales + marketing + personal
    effectiveness) without knowing the category ids.
    """

    key: str
    name: str
    description: str
    category_ids: tuple[int, ...]


# Legacy `MAS_COU_Categories` ids (13 top-level fields, see docs/b2b_catigores.json).
KNOWN_CATEGORY_IDS = frozenset({3, 4, 5, 6, 20, 21, 27, 29, 30, 32, 33, 34, 35})
MAX_FILTER_CATEGORIES = len(KNOWN_CATEGORY_IDS)

TRACKS: tuple[Track, ...] = (
    Track(
        key="sales-growth",
        name="المبيعات والنمو",
        description="المبيعات وخدمة العملاء، التسويق المتكامل، والفاعلية الشخصية.",
        category_ids=(3, 27, 4),
    ),
    Track(
        key="leadership-people",
        name="القيادة والإدارة",
        description="الإدارة والأعمال، الموارد البشرية والتدريب، والحوكمة.",
        category_ids=(20, 5, 35),
    ),
    Track(
        key="financial-sectors",
        name="المالية والقطاعات المالية",
        description="المالية والمحاسبة، القطاع المصرفي، وقطاع التأمين.",
        category_ids=(29, 34, 30),
    ),
    Track(
        key="digital-media",
        name="التقنية والإعلام",
        description="الذكاء الاصطناعي وتقنية المعلومات، الميديا والتصميم، والعلاقات العامة.",
        category_ids=(21, 6, 32),
    ),
    Track(
        key="compliance-safety",
        name="الحوكمة والسلامة",
        description="الحوكمة، والصحة والسلامة المهنية.",
        category_ids=(35, 33),
    ),
)


def track_by_key(key: str) -> Track | None:
    return next((track for track in TRACKS if track.key == key), None)


def merge_category_ids(*groups: tuple[int, ...] | list[int] | None) -> list[int]:
    """Union of category id groups, order kept, duplicates and non-positive ids dropped."""
    merged: list[int] = []
    for group in groups:
        for value in group or ():
            if value > 0 and value not in merged:
                merged.append(value)
    return merged


@dataclass(frozen=True)
class SubLibraryRef:
    sub_library_id: int
    name: str
    course_count: int = 0


@dataclass(frozen=True)
class ProgramLesson:
    record_id: int
    title: str
    duration_seconds: float | None


@dataclass(frozen=True)
class ProgramSection:
    header: str
    body: str


@dataclass(frozen=True)
class Program:
    """One course of the B2B library: an active `B2B_DEF_Course` row.

    Every item is a B2B course and its display fields come from the B2B row itself — never from
    the B2C `MAS_DEF_Course`. `kind = "program"` marks a lesson-level B2B record that belongs to
    a grouped program (`original_course_id` set); `kind = "course"` is a standalone B2B course.
    `program_id` is the opaque public id, always `b2b-<id>`.
    """

    program_id: str
    kind: str
    title: str
    slug: str | None
    short_description: str | None
    description: str | None
    image_url: str | None
    is_diploma: bool
    lesson_count: int
    duration_seconds: float | None
    category: CategoryRef | None
    original_course_id: int | None = None
    sub_libraries: list[SubLibraryRef] = field(default_factory=list)
    updated_at: datetime | None = None
    categories: list[CategoryRef] = field(default_factory=list)
    trainers: list[TrainerRef] = field(default_factory=list)


def program_id_of(source_id: int) -> str:
    """Public id of a B2B library course (`B2B_DEF_Course.Id`)."""
    return f"b2b-{source_id}"


def parse_program_id(value: str) -> int:
    """Reverse of `program_id_of`; raises ValueError for anything but `b2b-<id>`."""
    prefix, _, raw = value.partition("-")
    if prefix != "b2b" or not raw.isdigit():
        raise ValueError(value)
    return int(raw)


@dataclass(frozen=True)
class ProgramDetail:
    program: Program
    description: str | None
    sections: list[ProgramSection]
    lessons: list[ProgramLesson]
    related_programs: list[Program]


@dataclass(frozen=True)
class TrainingArea:
    """A business field we train (HR, Sales, Marketing…), derived from the course categories.

    This is the public, privacy-safe answer to "departments": the legacy
    `MAS_B2B_Departments` table holds each customer's own org units and is never exposed.
    """

    category_id: int
    name: str
    description: str | None
    image_url: str | None
    program_count: int

    @property
    def code(self) -> str:
        return catalog_code(self.category_id)


@dataclass(frozen=True)
class TrackSummary:
    track: Track
    categories: list[CategoryRef]
    program_count: int


@dataclass(frozen=True)
class Consultancy:
    consultancy_id: int
    name: str
    summary: str | None
    image_url: str | None
    sessions: int | None
    session_type: str | None
    price_amount: float | None
    currency: str


@dataclass(frozen=True)
class CustomProgram:
    curriculum_id: int
    name: str
    summary: str | None
    image_url: str | None
    price_amount: float | None
    currency: str


@dataclass(frozen=True)
class Services:
    consultancies: list[Consultancy] = field(default_factory=list)
    programs: list[CustomProgram] = field(default_factory=list)


@dataclass(frozen=True)
class Company:
    company_id: UUID
    name: str
    name_en: str | None
    industry: str | None
    country: str | None
    logo_url: str | None
    website_url: str | None
    quote: str | None
    is_featured: bool


@dataclass(frozen=True)
class CompanyRecord(Company):
    """Admin view: adds the editorial fields the public payload hides."""

    legacy_company_id: int | None = None
    is_published: bool = False
    sort_order: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class StoryCompany:
    company_id: UUID
    name: str
    logo_url: str | None


@dataclass(frozen=True)
class Story:
    story_id: UUID
    kind: str
    title: str
    summary: str | None
    youtube_video_id: str | None
    video_url: str | None
    thumbnail_url: str | None
    duration_seconds: int | None
    views_count: int | None
    likes_count: int | None
    company: StoryCompany | None
    course_title: str | None
    published_at: datetime | None


@dataclass(frozen=True)
class StoryRecord(Story):
    """Admin view: adds the editorial fields."""

    company_legacy_id: int | None = None
    is_featured: bool = False
    is_published: bool = False
    sort_order: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class StatDefinition:
    key: str
    label: str
    label_en: str | None
    source: str
    value: int | None
    suffix: str | None


@dataclass(frozen=True)
class Stat:
    key: str
    label: str
    label_en: str | None
    value: int
    suffix: str | None
    source: str


@dataclass(frozen=True)
class StatRecord(StatDefinition):
    sort_order: int = 0
    is_published: bool = True
    updated_at: datetime | None = None


@dataclass(frozen=True)
class ProgramPage:
    items: list[Program]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True)
class StoryPage:
    items: list[Story]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True)
class CompanyPage:
    items: list[Company]
    total: int


@dataclass(frozen=True)
class Overview:
    library_ready: bool
    content_ready: bool
    stats: list[Stat]
    categories: list[TrainingArea]
    courses: list[Program]
    companies: list[Company]
    stories: list[Story]
    services: Services
