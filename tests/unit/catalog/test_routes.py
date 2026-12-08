"""Route registration and response-model checks for the B2B module."""

import pytest
from pydantic import ValidationError

from app.main import create_app
from app.modules.catalog.presentation.schemas import ProgramOut


def test_b2b_routes_are_published() -> None:
    paths = create_app().openapi()["paths"]
    for path in (
        "/api/v1/b2b/overview",
        "/api/v1/b2b/courses",
        "/api/v1/b2b/courses/{program_id}",
        "/api/v1/b2b/trainers",
        "/api/v1/b2b/categories",
        "/api/v1/b2b/tracks",
        "/api/v1/b2b/services",
        "/api/v1/b2b/companies",
        "/api/v1/b2b/stories",
        "/api/v1/b2b/stats",
    ):
        assert "get" in paths[path], path


def test_b2b_admin_routes_are_published() -> None:
    paths = create_app().openapi()["paths"]
    for path, methods in (
        ("/api/v1/admin/b2b/companies", {"get", "post"}),
        ("/api/v1/admin/b2b/companies/{company_id}", {"patch", "delete"}),
        ("/api/v1/admin/b2b/stories", {"get", "post"}),
        ("/api/v1/admin/b2b/stories/{story_id}", {"patch", "delete"}),
        ("/api/v1/admin/b2b/stats", {"get"}),
        ("/api/v1/admin/b2b/stats/{stat_key}", {"patch"}),
    ):
        assert methods <= set(paths[path]), path


def test_overview_exposes_readiness_flags() -> None:
    schemas = create_app().openapi()["components"]["schemas"]
    properties = schemas["OverviewOut"]["properties"]
    assert "library_ready" in properties and "content_ready" in properties


def test_program_out_rejects_unknown_kind() -> None:
    with pytest.raises(ValidationError):
        ProgramOut(
            program_id="b2b-20",
            kind="lesson",
            title="x",
            slug=None,
            short_description=None,
            image_url=None,
            is_diploma=False,
            lesson_count=0,
            duration_seconds=None,
            category=None,
            sub_libraries=[],
            updated_at=None,
        )


def test_program_out_accepts_a_b2b_library_id() -> None:
    program = ProgramOut(
        program_id="b2b-20",
        kind="program",
        title="x",
        slug=None,
        short_description=None,
        image_url=None,
        is_diploma=False,
        lesson_count=1,
        duration_seconds=60,
        original_course_id=20,
        category=None,
        updated_at=None,
    )
    assert program.original_course_id == 20


def test_courses_accepts_combined_category_filters() -> None:
    spec = create_app().openapi()
    parameters = {item["name"]: item for item in spec["paths"]["/api/v1/b2b/courses"]["get"]["parameters"]}
    category = parameters["category_id"]["schema"]
    options = category.get("anyOf", [category])
    assert any(option.get("type") == "array" for option in options)
    assert {"track", "match"} <= set(parameters)


def test_course_ids_are_b2b_only() -> None:
    spec = create_app().openapi()
    detail = spec["paths"]["/api/v1/b2b/courses/{program_id}"]["get"]["parameters"][0]
    assert detail["name"] == "program_id"
    assert detail["schema"]["pattern"] == r"^b2b-\d+$"


def test_program_out_lists_categories_and_public_trainers_only() -> None:
    schemas = create_app().openapi()["components"]["schemas"]
    assert {"categories", "trainers", "original_course_id"} <= set(schemas["ProgramOut"]["properties"])
    assert set(schemas["TrainerRefOut"]["properties"]) == {"trainer_id", "name", "avatar_url", "expert_key"}
    assert {"key", "category_ids", "categories", "program_count"} <= set(schemas["TrackOut"]["properties"])


def test_trainers_endpoint_filters_by_track() -> None:
    spec = create_app().openapi()
    parameters = {item["name"] for item in spec["paths"]["/api/v1/b2b/trainers"]["get"]["parameters"]}
    assert {"track", "limit"} <= parameters
    schemas = spec["components"]["schemas"]
    assert {"course_count", "track_course_count", "top_category"} <= set(
        schemas["TrainerSummaryOut"]["properties"]
    )


def test_courses_cte_reads_only_the_b2b_library() -> None:
    from app.modules.catalog.infrastructure.repositories import _COURSES_CTE

    assert "B2B_DEF_Course" in _COURSES_CTE
    assert "MAS_DEF_Course" not in _COURSES_CTE


def test_b2b_public_reads_are_cacheable() -> None:
    from app.core.public_cache import CACHEABLE_ROUTES

    for path in (
        "/api/v1/b2b/courses",
        "/api/v1/b2b/trainers",
        "/api/v1/b2b/tracks",
        "/api/v1/b2b/courses/b2b-12",
    ):
        assert any(route.match(path) for route in CACHEABLE_ROUTES), path
    assert not any(route.match("/api/v1/b2b/courses/course-12") for route in CACHEABLE_ROUTES)
    assert not any(route.match("/api/v1/admin/b2b/companies") for route in CACHEABLE_ROUTES)
