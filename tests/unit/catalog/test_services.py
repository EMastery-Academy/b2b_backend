"""Unit tests for the B2B query/content services, using an in-memory port."""

from datetime import datetime
from uuid import uuid4

import pytest

from app.core.errors import NotFoundError, ValidationError
from app.modules.catalog.application.services import B2BContentService, B2BQueryService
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
    StoryRecord,
    KNOWN_CATEGORY_IDS,
    TRACKS,
    SubLibraryRef,
    TrainerSummary,
    TrainingArea,
    merge_category_ids,
    track_by_key,
)


def program(
    program_id: str = "b2b-20",
    *,
    kind: str = "program",
    category_id: int | None = 20,
    original_course_id: int | None = None,
    sub_libraries: list[SubLibraryRef] | None = None,
    lesson_count: int = 5,
) -> Program:
    return Program(
        program_id=program_id,
        kind=kind,
        title="برنامج",
        slug="program",
        short_description="وصف",
        description="وصف طويل",
        image_url="https://example.test/a.png",
        is_diploma=True,
        lesson_count=lesson_count,
        duration_seconds=3600,
        category=CategoryRef(category_id=category_id, name="الادارة والأعمال") if category_id else None,
        original_course_id=original_course_id,
        sub_libraries=sub_libraries or [],
    )


class FakeReadPort:
    def __init__(self) -> None:
        self.library = True
        self.content = True
        self.calls: list[tuple[str, dict]] = []
        self.program_items = [program()]
        self.program_total = 1
        self.company_items = [company()]
        self.story_items = [story()]
        self.stat_rows = [
            StatDefinition(key="programs", label="برنامج", label_en=None, source="programs", value=None, suffix="+"),
            StatDefinition(key="learners", label="متدرب", label_en=None, source="static", value=8695, suffix="+"),
        ]
        self.count_values = {"programs": 195, "categories": 13, "lessons": 1488, "companies": 39, "consultancies": 91}
        self.sections = [ProgramSection(header="المقدمة", body="نص")]
        self.lessons = [ProgramLesson(record_id=1, title="درس", duration_seconds=60)]

    async def library_ready(self) -> bool:
        return self.library

    async def content_ready(self) -> bool:
        return self.content

    async def counts(self) -> dict[str, int]:
        return self.count_values

    async def list_visible_sub_libraries(self) -> list[SubLibraryRef]:
        return [SubLibraryRef(sub_library_id=20, name="أكاديمية المبيعات", course_count=178)]

    async def list_programs(self, **kwargs):
        self.calls.append(("list_programs", kwargs))
        return self.program_items, self.program_total

    async def get_program(self, program_id):
        return next((item for item in self.program_items if item.program_id == program_id), None)

    async def list_program_sections(self, program_id):
        return self.sections

    async def list_program_lessons(self, program_id):
        return self.lessons

    async def list_training_areas(self) -> list[TrainingArea]:
        return [
            TrainingArea(
                category_id=index + 1, name=f"مجال {index}", description=None,
                image_url=None, program_count=10,
            )
            for index in range(8)
        ]

    async def list_track_counts(self, category_groups):
        self.calls.append(("list_track_counts", {"category_groups": [tuple(group) for group in category_groups]}))
        return [len(group) * 10 for group in category_groups]

    async def list_services(self, *, limit: int) -> Services:
        return Services(
            consultancies=[Consultancy(1, "استشارة", None, None, 1, "أونلاين", 100.0, "SAR")],
            programs=[CustomProgram(1, "دبلوم", None, None, 0.0, "SAR")],
        )

    async def list_companies(self, *, featured, limit, offset=0):
        self.calls.append(("list_companies", {"featured": featured, "limit": limit, "offset": offset}))
        items = [item for item in self.company_items if not featured or item.is_featured]
        return items, len(items)

    async def list_stories(self, *, kind, limit, offset=0):
        self.calls.append(("list_stories", {"kind": kind, "limit": limit, "offset": offset}))
        items = [item for item in self.story_items if kind is None or item.kind == kind]
        return items, len(items)

    async def list_trainers(self, *, category_ids=(), limit=50):
        self.calls.append(("list_trainers", {"category_ids": list(category_ids), "limit": limit}))
        return [
            TrainerSummary(trainer_id=1, name="مدرب", course_count=4, track_course_count=2, top_category="المبيعات")
        ][:limit]

    async def list_stats(self):
        return self.stat_rows


def company(name: str = "شركة", *, featured: bool = False) -> Company:
    return Company(
        company_id=uuid4(), name=name, name_en=None, industry=None, country="السعودية",
        logo_url="https://example.test/logo.png", website_url=None, quote=None, is_featured=featured,
    )


def story(kind: str = "video_review") -> Story:
    return Story(
        story_id=uuid4(), kind=kind, title="رأي", summary=None, youtube_video_id="3djOhQNEtnw",
        video_url=None, thumbnail_url=None, duration_seconds=150, views_count=10, likes_count=1,
        company=None, course_title=None, published_at=datetime(2026, 1, 1),
    )


@pytest.mark.anyio
async def test_stats_resolve_live_counts_and_static_values() -> None:
    service = B2BQueryService(FakeReadPort())
    stats = await service.stats()
    assert [(stat.key, stat.value) for stat in stats] == [("programs", 195), ("learners", 8695)]


@pytest.mark.anyio
async def test_overview_falls_back_when_nothing_is_featured() -> None:
    port = FakeReadPort()
    overview = await B2BQueryService(port).overview()
    companies_calls = [call for call in port.calls if call[0] == "list_companies"]
    assert [call[1]["featured"] for call in companies_calls] == [True, None]
    assert overview.library_ready is True and overview.content_ready is True
    assert len(overview.categories) == 6
    assert len(overview.stories) <= 3


@pytest.mark.anyio
async def test_overview_keeps_featured_companies_without_a_second_query() -> None:
    port = FakeReadPort()
    port.company_items = [company("مميزة", featured=True)]
    await B2BQueryService(port).overview()
    companies_calls = [call for call in port.calls if call[0] == "list_companies"]
    assert len(companies_calls) == 1


@pytest.mark.anyio
async def test_courses_clamps_paging_and_passes_filters() -> None:
    port = FakeReadPort()
    page = await B2BQueryService(port).courses(
        category_id=20, sub_library_id=19, is_diploma=True, kind="program", query="  تسويق  ", limit=500, offset=-5
    )
    assert page.limit == 48 and page.offset == 0
    filters = port.calls[-1][1]
    assert filters["query"] == "تسويق"
    assert filters["kind"] == "program"
    assert filters["is_diploma"] is True


@pytest.mark.anyio
async def test_courses_combines_track_and_explicit_categories() -> None:
    port = FakeReadPort()
    await B2BQueryService(port).courses(track="sales-growth", category_ids=[27, 20], category_id=3, match="all")
    filters = port.calls[-1][1]
    # Track ids first (3, 27, 4), then the extra explicit id; duplicates collapse.
    assert filters["category_ids"] == [3, 27, 4, 20]
    assert filters["match"] == "all"


@pytest.mark.anyio
async def test_courses_without_categories_passes_an_empty_filter() -> None:
    port = FakeReadPort()
    await B2BQueryService(port).courses()
    assert port.calls[-1][1]["category_ids"] == []
    assert port.calls[-1][1]["match"] == "any"


@pytest.mark.anyio
@pytest.mark.parametrize("kwargs", [{"track": "nope"}, {"match": "some"}, {"category_ids": list(range(1, 20))}])
async def test_courses_rejects_bad_category_filters(kwargs) -> None:
    with pytest.raises(ValidationError):
        await B2BQueryService(FakeReadPort()).courses(**kwargs)


@pytest.mark.anyio
async def test_tracks_resolve_names_and_counts() -> None:
    port = FakeReadPort()
    summaries = await B2BQueryService(port).tracks()
    assert [item.track.key for item in summaries] == [track.key for track in TRACKS]
    sales = summaries[0]
    assert sales.program_count == 30  # fake: 10 per category in the group
    # The fake training areas cover ids 1..8 only: id 3 and 4 resolve, 27 is skipped.
    assert [ref.category_id for ref in sales.categories] == [3, 4]


def test_tracks_are_unique_and_use_known_categories() -> None:
    keys = [track.key for track in TRACKS]
    assert len(keys) == len(set(keys))
    for track in TRACKS:
        assert track.category_ids and set(track.category_ids) <= KNOWN_CATEGORY_IDS, track.key
        assert track_by_key(track.key) is track
    assert track_by_key("missing") is None


def test_merge_category_ids_dedupes_and_drops_invalid() -> None:
    assert merge_category_ids((3, 27), [27, 0, -1, 5], None, [3]) == [3, 27, 5]


@pytest.mark.anyio
async def test_courses_rejects_unknown_kind() -> None:
    with pytest.raises(ValidationError):
        await B2BQueryService(FakeReadPort()).courses(kind="lesson")


@pytest.mark.anyio
async def test_program_detail_raises_not_found() -> None:
    with pytest.raises(NotFoundError):
        await B2BQueryService(FakeReadPort()).program("b2b-999")


@pytest.mark.anyio
async def test_program_detail_uses_siblings_first() -> None:
    port = FakeReadPort()
    port.program_items = [
        program("b2b-20", original_course_id=20),
        program("b2b-21", original_course_id=20),
    ]
    await B2BQueryService(port).program("b2b-20")
    related_call = [call for call in port.calls if call[0] == "list_programs"][0]
    assert related_call[1]["original_course_id"] == 20
    assert related_call[1]["exclude_program_id"] == "b2b-20"


@pytest.mark.anyio
async def test_program_detail_returns_sections_lessons_and_related() -> None:
    port = FakeReadPort()
    port.program_items = [program("b2b-20", category_id=20), program("b2b-21", category_id=20)]
    detail = await B2BQueryService(port).program("b2b-20")
    assert detail.program.program_id == "b2b-20"
    assert detail.sections[0].header == "المقدمة"
    assert detail.lessons[0].record_id == 1
    related_call = [call for call in port.calls if call[0] == "list_programs"][-1]
    assert related_call[1]["exclude_program_id"] == "b2b-20"
    assert related_call[1]["category_ids"] == [20]


@pytest.mark.anyio
async def test_standalone_course_related_uses_its_academy() -> None:
    port = FakeReadPort()
    port.program_items = [
        program("b2b-500", kind="course", category_id=None,
                sub_libraries=[SubLibraryRef(sub_library_id=20, name="أكاديمية المبيعات", course_count=178)])
    ]
    await B2BQueryService(port).program("b2b-500")
    related_call = [call for call in port.calls if call[0] == "list_programs"][-1]
    assert related_call[1]["sub_library_id"] == 20
    assert not related_call[1].get("category_ids")


@pytest.mark.anyio
async def test_trainers_resolve_the_track_and_clamp_the_limit() -> None:
    port = FakeReadPort()
    items = await B2BQueryService(port).trainers(track="sales-growth", limit=5_000)
    assert items[0].trainer_id == 1
    trainer_call = port.calls[-1]
    assert trainer_call[0] == "list_trainers"
    assert trainer_call[1]["limit"] == 200
    assert trainer_call[1]["category_ids"] == [3, 27, 4]


@pytest.mark.anyio
async def test_trainers_reject_an_unknown_track() -> None:
    with pytest.raises(ValidationError):
        await B2BQueryService(FakeReadPort()).trainers(track="nope")


@pytest.mark.anyio
async def test_stories_rejects_unknown_kind() -> None:
    with pytest.raises(ValidationError):
        await B2BQueryService(FakeReadPort()).stories(kind="podcast")


@pytest.mark.anyio
async def test_companies_clamp_limit() -> None:
    port = FakeReadPort()
    await B2BQueryService(port).companies(limit=10_000)
    assert port.calls[-1][1]["limit"] == 100


@pytest.mark.anyio
async def test_library_not_ready_yields_empty_overview() -> None:
    port = FakeReadPort()
    port.library = False
    port.content = False
    port.program_items = []
    port.company_items = []
    port.story_items = []
    port.stat_rows = []
    overview = await B2BQueryService(port).overview()
    assert overview.library_ready is False
    assert overview.courses == [] and overview.companies == [] and overview.stats == []


# --- admin service ----------------------------------------------------------------
class FakeContentPort:
    def __init__(self) -> None:
        self.companies: list[CompanyRecord] = []
        self.stories: list[StoryRecord] = []
        self.stats: list[StatRecord] = [
            StatRecord(
                key="episodes", label="حلقة", label_en=None, source="static", value=31,
                suffix=None, sort_order=80, is_published=True,
            )
        ]
        self.writes: list[dict] = []

    async def list_companies(self, *, published, query, limit, offset):
        return self.companies, len(self.companies)

    async def get_company(self, company_id):
        return next((item for item in self.companies if item.company_id == company_id), None)

    async def create_company(self, values):
        self.writes.append(values)
        record = CompanyRecord(
            company_id=uuid4(), name=values["name"], name_en=values.get("name_en"),
            industry=None, country=None, logo_url=values.get("logo_url"), website_url=None,
            quote=None, is_featured=bool(values.get("is_featured")), is_published=False,
            legacy_company_id=None, sort_order=0,
        )
        self.companies.append(record)
        return record

    async def update_company(self, company_id, values):
        self.writes.append(values)
        record = next(item for item in self.companies if item.company_id == company_id)
        return record

    async def list_stories(self, *, kind, published, limit, offset):
        return self.stories, len(self.stories)

    async def get_story(self, story_id):
        return next((item for item in self.stories if item.story_id == story_id), None)

    async def create_story(self, values):
        self.writes.append(values)
        raise AssertionError("not expected")

    async def update_story(self, story_id, values):
        self.writes.append(values)
        return next(item for item in self.stories if item.story_id == story_id)

    async def list_stats(self):
        return self.stats

    async def update_stat(self, key, values):
        self.writes.append({"key": key, **values})
        return next(item for item in self.stats if item.key == key)


@pytest.mark.anyio
async def test_company_create_validates_name_and_urls() -> None:
    service = B2BContentService(FakeContentPort())
    with pytest.raises(ValidationError):
        await service.create_company({"name": "  "})
    with pytest.raises(ValidationError):
        await service.create_company({"name": "شركة", "logo_url": "javascript:alert(1)"})


@pytest.mark.anyio
async def test_company_create_trims_and_normalises() -> None:
    port = FakeContentPort()
    await B2BContentService(port).create_company({"name": "  شركة  ", "logo_url": "https://x.test/a.png"})
    assert port.writes[0]["name"] == "شركة"
    assert port.writes[0]["logo_url"] == "https://x.test/a.png"


@pytest.mark.anyio
async def test_story_create_requires_known_kind() -> None:
    service = B2BContentService(FakeContentPort())
    with pytest.raises(ValidationError):
        await service.create_story({"kind": "podcast", "title": "x"})


@pytest.mark.anyio
async def test_story_youtube_id_is_validated() -> None:
    service = B2BContentService(FakeContentPort())
    with pytest.raises(ValidationError):
        await service.create_story({"kind": "video_review", "title": "x", "youtube_video_id": "bad id!"})


@pytest.mark.anyio
async def test_unpublish_unknown_company_raises_not_found() -> None:
    with pytest.raises(NotFoundError):
        await B2BContentService(FakeContentPort()).unpublish_company(uuid4())


@pytest.mark.anyio
async def test_update_stat_rejects_unknown_source() -> None:
    with pytest.raises(ValidationError):
        await B2BContentService(FakeContentPort()).update_stat("episodes", {"source": "podcast"})
