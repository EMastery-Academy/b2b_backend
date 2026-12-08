"""Public B2B API for the business page (`/business`) and the landing business sections.

Reads the B2B library from the `legacy` mirror — programs are `B2B_DEF_Course` rows grouped by
`originalCourseId`, titled/categorised by `MAS_DEF_Course` + `MAS_COU_Categories` — and the
curated showcase from `b2c.b2b_companies` / `b2c.b2b_stories` / `b2c.b2b_stats`.

Notes for the frontend:

- `library_ready` / `content_ready` say whether the mirror and the showcase migration exist;
  when they are false the arrays are empty and the sections should be hidden, not error.
- "Departments" here are training fields (HR, Sales, Marketing…), never a customer's own
  organisational units: `MAS_B2B_Departments` holds private company data and is not exposed.
- B2B courses have no list price (contract pricing); only consultancies/curriculum programs do.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query

from app.core.errors import ValidationError
from app.modules.catalog.application.services import B2BQueryService
from app.modules.catalog.domain.models import (
    CategoryRef,
    Company,
    Overview,
    Program,
    ProgramDetail,
    Services,
    Stat,
    Story,
    TrackSummary,
    TrainingArea,
)
from app.modules.catalog.presentation.dependencies import get_b2b_service, raise_http
from app.modules.catalog.presentation.schemas import (
    CategoryRefOut,
    CompanyListOut,
    CompanyOut,
    ConsultancyOut,
    CustomProgramOut,
    LessonOut,
    OverviewOut,
    ProgramDetailOut,
    ProgramOut,
    ProgramPageOut,
    SectionOut,
    ServicesOut,
    StatListOut,
    StatOut,
    StoryCompanyOut,
    StoryKind,
    StoryOut,
    StoryPageOut,
    SubLibraryOut,
    TrackListOut,
    TrackOut,
    TrainerListOut,
    TrainerRefOut,
    TrainerSummaryOut,
    TrainingAreaListOut,
    TrainingAreaOut,
)

router = APIRouter(prefix="/b2b", tags=["B2B"])

Limit = Annotated[int, Query(ge=1, le=48, description="Page size.")]
Offset = Annotated[int, Query(ge=0, description="Items to skip.")]


def _category_ref(category: CategoryRef) -> CategoryRefOut:
    return CategoryRefOut(category_id=category.category_id, name=category.name, code=category.code)


def _category(program: Program) -> CategoryRefOut | None:
    return _category_ref(program.category) if program.category is not None else None


def _track(summary: TrackSummary) -> TrackOut:
    return TrackOut(
        key=summary.track.key,
        name=summary.track.name,
        description=summary.track.description,
        category_ids=list(summary.track.category_ids),
        categories=[_category_ref(item) for item in summary.categories],
        program_count=summary.program_count,
    )


def _program(program: Program) -> ProgramOut:
    return ProgramOut(
        program_id=program.program_id,
        kind=program.kind,  # type: ignore[arg-type]
        title=program.title,
        slug=program.slug,
        short_description=program.short_description,
        image_url=program.image_url,
        is_diploma=program.is_diploma,
        lesson_count=program.lesson_count,
        duration_seconds=program.duration_seconds,
        original_course_id=program.original_course_id,
        category=_category(program),
        categories=[_category_ref(item) for item in program.categories],
        trainers=[
            TrainerRefOut(trainer_id=item.trainer_id, name=item.name, avatar_url=item.avatar_url, expert_key=item.expert_key)
            for item in program.trainers
        ],
        sub_libraries=[SubLibraryOut(sub_library_id=item.sub_library_id, name=item.name) for item in program.sub_libraries],
        updated_at=program.updated_at,
    )


def _detail(detail: ProgramDetail) -> ProgramDetailOut:
    base = _program(detail.program)
    return ProgramDetailOut(
        **base.model_dump(),
        description=detail.description,
        sections=[SectionOut(header=item.header, body=item.body) for item in detail.sections],
        lessons=[
            LessonOut(record_id=item.record_id, title=item.title, duration_seconds=item.duration_seconds)
            for item in detail.lessons
        ],
        related_programs=[_program(item) for item in detail.related_programs],
    )


def _area(area: TrainingArea) -> TrainingAreaOut:
    return TrainingAreaOut(
        category_id=area.category_id,
        name=area.name,
        description=area.description,
        image_url=area.image_url,
        program_count=area.program_count,
        code=area.code,
    )


def _services(services: Services) -> ServicesOut:
    return ServicesOut(
        consultancies=[
            ConsultancyOut(
                consultancy_id=item.consultancy_id,
                name=item.name,
                summary=item.summary,
                image_url=item.image_url,
                sessions=item.sessions,
                session_type=item.session_type,
                price_amount=item.price_amount,
                currency=item.currency,
            )
            for item in services.consultancies
        ],
        programs=[
            CustomProgramOut(
                curriculum_id=item.curriculum_id,
                name=item.name,
                summary=item.summary,
                image_url=item.image_url,
                price_amount=item.price_amount,
                currency=item.currency,
            )
            for item in services.programs
        ],
    )


def _company(company: Company) -> CompanyOut:
    return CompanyOut(
        company_id=company.company_id,
        name=company.name,
        name_en=company.name_en,
        industry=company.industry,
        country=company.country,
        logo_url=company.logo_url,
        website_url=company.website_url,
        quote=company.quote,
        is_featured=company.is_featured,
    )


def _story(story: Story) -> StoryOut:
    return StoryOut(
        story_id=story.story_id,
        kind=story.kind,  # type: ignore[arg-type]
        title=story.title,
        summary=story.summary,
        youtube_video_id=story.youtube_video_id,
        video_url=story.video_url,
        thumbnail_url=story.thumbnail_url,
        duration_seconds=story.duration_seconds,
        views_count=story.views_count,
        likes_count=story.likes_count,
        company=(
            StoryCompanyOut(
                company_id=story.company.company_id, name=story.company.name, logo_url=story.company.logo_url
            )
            if story.company is not None
            else None
        ),
        course_title=story.course_title,
        published_at=story.published_at,
    )


def _stat(stat: Stat) -> StatOut:
    return StatOut(
        key=stat.key,
        label=stat.label,
        label_en=stat.label_en,
        value=stat.value,
        suffix=stat.suffix,
        source=stat.source,  # type: ignore[arg-type]
    )


def _overview(overview: Overview) -> OverviewOut:
    return OverviewOut(
        library_ready=overview.library_ready,
        content_ready=overview.content_ready,
        stats=[_stat(item) for item in overview.stats],
        categories=[_area(item) for item in overview.categories],
        courses=[_program(item) for item in overview.courses],
        companies=[_company(item) for item in overview.companies],
        stories=[_story(item) for item in overview.stories],
        services=_services(overview.services),
    )


@router.get("/overview", response_model=OverviewOut, summary="Business page overview")
async def get_overview(service: B2BQueryService = Depends(get_b2b_service)) -> OverviewOut:
    """One call for the business page and the landing business section: counters, fields,
    featured programs, companies, stories and services."""
    return _overview(await service.overview())


@router.get("/courses", response_model=ProgramPageOut, summary="B2B library courses")
async def list_courses(
    service: B2BQueryService = Depends(get_b2b_service),
    category_id: Annotated[
        list[int] | None,
        Query(
            max_length=13,
            description="Legacy category id (`/b2b/categories`). Repeat to combine: `?category_id=3&category_id=27`.",
        ),
    ] = None,
    track: Annotated[
        str | None,
        Query(pattern=r"^[a-z-]{2,40}$", description="Curated category group from `/b2b/tracks`, e.g. `sales-growth`."),
    ] = None,
    match: Annotated[
        Literal["any", "all"],
        Query(description="`any`: in at least one of the categories; `all`: in every one of them."),
    ] = "any",
    sub_library_id: Annotated[int | None, Query(description="B2B academy (sub-library) id.")] = None,
    is_diploma: Annotated[bool | None, Query(description="Only diplomas (`true`) or only courses (`false`).")] = None,
    kind: Annotated[
        Literal["program", "course"] | None,
        Query(
            description=(
                "Record origin: `program` for a B2B record that belongs to a grouped program, "
                "`course` for a standalone B2B course. Omit to return the whole library."
            )
        ),
    ] = None,
    q: Annotated[str | None, Query(max_length=120, description="Search in the course title and description.")] = None,
    limit: Limit = 24,
    offset: Offset = 0,
) -> ProgramPageOut:
    """Every item is a B2B library course (one active `B2B_DEF_Course` row); no B2C
    `MAS_DEF_Course` data is exposed. Categories come from the parent program."""
    try:
        page = await service.courses(
            category_ids=[value for value in (category_id or []) if value > 0],
            track=track,
            match=match,
            sub_library_id=sub_library_id,
            is_diploma=is_diploma,
            kind=kind,
            query=q,
            limit=limit,
            offset=offset,
        )
    except ValidationError as exc:
        raise raise_http(exc) from exc
    return ProgramPageOut(
        items=[_program(item) for item in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/courses/{program_id}", response_model=ProgramDetailOut, summary="B2B course detail")
async def get_course(
    program_id: Annotated[
        str,
        Path(pattern=r"^b2b-\d+$", description="A `program_id` from `/b2b/courses` (always `b2b-<id>`)."),
    ],
    service: B2BQueryService = Depends(get_b2b_service),
) -> ProgramDetailOut:
    try:
        detail = await service.program(program_id)
    except Exception as exc:  # noqa: BLE001 - mapped to HTTP at the edge
        raise raise_http(exc) from exc
    return _detail(detail)


@router.get("/trainers", response_model=TrainerListOut, summary="B2B library trainers")
async def list_trainers(
    service: B2BQueryService = Depends(get_b2b_service),
    track: Annotated[
        str | None,
        Query(pattern=r"^[a-z-]{2,40}$", description="Curated category group from `/b2b/tracks`."),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> TrainerListOut:
    """Trainers of the B2B library, with how many library courses they teach and (when `track`
    is sent) how many of those are in the track."""
    try:
        items = await service.trainers(track=track, limit=limit)
    except ValidationError as exc:
        raise raise_http(exc) from exc
    return TrainerListOut(
        items=[
            TrainerSummaryOut(
                trainer_id=item.trainer_id,
                name=item.name,
                avatar_url=item.avatar_url,
                expert_key=item.expert_key,
                course_count=item.course_count,
                track_course_count=item.track_course_count,
                top_category=item.top_category,
            )
            for item in items
        ]
    )


@router.get("/categories", response_model=TrainingAreaListOut, summary="Training fields (departments)")
async def list_categories(service: B2BQueryService = Depends(get_b2b_service)) -> TrainingAreaListOut:
    """The business fields we train, with their program counts. These are the public answer to
    "departments"; a customer's own departments are private and never exposed."""
    return TrainingAreaListOut(items=[_area(item) for item in await service.categories()])


@router.get("/tracks", response_model=TrackListOut, summary="Curated groups of training fields")
async def list_tracks(service: B2BQueryService = Depends(get_b2b_service)) -> TrackListOut:
    """Named category combinations (e.g. sales + marketing + personal effectiveness) the landing
    can filter by with `/b2b/courses?track=<key>`, with the fields and live program counts."""
    return TrackListOut(items=[_track(item) for item in await service.tracks()])


@router.get("/services", response_model=ServicesOut, summary="Expert consultancies and custom programs")
async def list_services(
    service: B2BQueryService = Depends(get_b2b_service),
    limit: Annotated[int, Query(ge=1, le=24)] = 8,
) -> ServicesOut:
    return _services(await service.services(limit=limit))


@router.get("/companies", response_model=CompanyListOut, summary="Trusted companies")
async def list_companies(
    service: B2BQueryService = Depends(get_b2b_service),
    featured: Annotated[bool | None, Query(description="Only companies featured on the landing page.")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 24,
    offset: Offset = 0,
) -> CompanyListOut:
    page = await service.companies(featured=featured, limit=limit, offset=offset)
    return CompanyListOut(items=[_company(item) for item in page.items], total=page.total)


@router.get("/stories", response_model=StoryPageOut, summary="Success stories and course reviews")
async def list_stories(
    service: B2BQueryService = Depends(get_b2b_service),
    kind: Annotated[StoryKind | None, Query(description="Filter by story type.")] = None,
    limit: Limit = 12,
    offset: Offset = 0,
) -> StoryPageOut:
    try:
        page = await service.stories(kind=kind, limit=limit, offset=offset)
    except Exception as exc:  # noqa: BLE001
        raise raise_http(exc) from exc
    return StoryPageOut(
        items=[_story(item) for item in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/stats", response_model=StatListOut, summary="Landing-page counters")
async def list_stats(service: B2BQueryService = Depends(get_b2b_service)) -> StatListOut:
    return StatListOut(items=[_stat(item) for item in await service.stats()])
