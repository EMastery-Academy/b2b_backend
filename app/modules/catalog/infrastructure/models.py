"""Persistence models for the B2B module.

Two groups:

- Read-only SQLModel mappings over the `legacy` mirror. The LMS owns this data; the
  module never writes to it. Only the catalog columns the public business page needs
  are mapped — `B2B_DEF_Course.notificationEmail` and the company/department tables
  are deliberately absent.
- Marketing-owned tables in `b2c` (companies, stories, stats), created by
  `migrations/20261212_b2b_showcase.sql`.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, Boolean, Column, DateTime, Float, Integer, Unicode, UnicodeText, Uuid, text
from sqlmodel import Field, SQLModel


class B2BCourse(SQLModel, table=True):
    """Read-only mirror of legacy ``B2B_DEF_Course`` (one row per lesson-level B2B record).

    Rows sharing `originalCourseId` are the lessons of one program; the B2B service
    groups them and joins `MAS_DEF_Course` for the program title/category.
    """

    __tablename__ = "B2B_DEF_Course"
    __table_args__ = {"schema": "legacy"}

    Id: int = Field(sa_column=Column("Id", Integer(), primary_key=True, nullable=False))
    name: str | None = Field(default=None, sa_column=Column("name", UnicodeText(), nullable=True))
    linkName: str | None = Field(default=None, sa_column=Column("linkName", UnicodeText(), nullable=True))
    description: str | None = Field(default=None, sa_column=Column("description", UnicodeText(), nullable=True))
    featured: bool | None = Field(default=None, sa_column=Column("featured", Boolean(), nullable=True))
    totalHours: int | None = Field(default=None, sa_column=Column("totalHours", Integer(), nullable=True))
    showInListing: bool | None = Field(default=None, sa_column=Column("showInListing", Boolean(), nullable=True))
    keywords: str | None = Field(default=None, sa_column=Column("keywords", UnicodeText(), nullable=True))
    isDiploma: bool = Field(sa_column=Column("isDiploma", Boolean(), nullable=False))
    intro: str | None = Field(default=None, sa_column=Column("intro", UnicodeText(), nullable=True))
    duration: float | None = Field(default=None, sa_column=Column("duration", Float(), nullable=True))
    originalCourseId: int | None = Field(default=None, sa_column=Column("originalCourseId", Integer(), nullable=True))
    shortDescription: str | None = Field(
        default=None, sa_column=Column("shortDescription", UnicodeText(), nullable=True)
    )
    courseInfo: str | None = Field(default=None, sa_column=Column("courseInfo", UnicodeText(), nullable=True))
    courseGoals: str | None = Field(default=None, sa_column=Column("courseGoals", UnicodeText(), nullable=True))
    courseTargets: str | None = Field(default=None, sa_column=Column("courseTargets", UnicodeText(), nullable=True))
    active: bool = Field(sa_column=Column("active", Boolean(), nullable=False))
    image: str | None = Field(default=None, sa_column=Column("image", UnicodeText(), nullable=True))
    squareImage: str | None = Field(default=None, sa_column=Column("squareImage", UnicodeText(), nullable=True))
    addedDate: datetime | None = Field(default=None, sa_column=Column("addedDate", DateTime(), nullable=True))
    updateAt: datetime | None = Field(default=None, sa_column=Column("updateAt", DateTime(), nullable=True))


class B2BSubLibrary(SQLModel, table=True):
    """Read-only mirror of legacy ``MAS_B2B_SubLibrary`` (B2B academies grouping library rows)."""

    __tablename__ = "MAS_B2B_SubLibrary"
    __table_args__ = {"schema": "legacy"}

    Id: int = Field(sa_column=Column("Id", Integer(), primary_key=True, nullable=False))
    name: str | None = Field(default=None, sa_column=Column("name", UnicodeText(), nullable=True))
    description: str | None = Field(default=None, sa_column=Column("description", UnicodeText(), nullable=True))
    createdAt: datetime | None = Field(default=None, sa_column=Column("createdAt", DateTime(), nullable=True))
    updatedAt: datetime | None = Field(default=None, sa_column=Column("updatedAt", DateTime(), nullable=True))


class B2BSubLibraryCourse(SQLModel, table=True):
    """Read-only mirror of legacy ``MAS_B2B_SUL_Courses`` (sub-library → B2B course row)."""

    __tablename__ = "MAS_B2B_SUL_Courses"
    __table_args__ = {"schema": "legacy"}

    Id: int = Field(sa_column=Column("Id", Integer(), primary_key=True, nullable=False))
    subLibraryId: int | None = Field(default=None, sa_column=Column("subLibraryId", Integer(), nullable=True))
    courseId: int | None = Field(default=None, sa_column=Column("courseId", Integer(), nullable=True))


class B2BCompany(SQLModel, table=True):
    """A trusted company shown on the business page (curated, consent-managed)."""

    __tablename__ = "b2b_companies"
    __table_args__ = {"schema": "catalog"}

    company_id: UUID | None = Field(
        default=None,
        sa_column=Column(
            "company_id", Uuid(as_uuid=True), server_default=text("NEWID()"), primary_key=True, nullable=False
        ),
    )
    legacy_company_id: int | None = Field(
        default=None, sa_column=Column("legacy_company_id", Integer(), nullable=True)
    )
    name: str = Field(sa_column=Column("name", Unicode(200), nullable=False))
    name_en: str | None = Field(default=None, sa_column=Column("name_en", Unicode(200), nullable=True))
    industry: str | None = Field(default=None, sa_column=Column("industry", Unicode(120), nullable=True))
    country: str | None = Field(default=None, sa_column=Column("country", Unicode(120), nullable=True))
    logo_url: str | None = Field(default=None, sa_column=Column("logo_url", Unicode(1000), nullable=True))
    website_url: str | None = Field(default=None, sa_column=Column("website_url", Unicode(500), nullable=True))
    quote: str | None = Field(default=None, sa_column=Column("quote", Unicode(1000), nullable=True))
    is_featured: bool = Field(
        default=False, sa_column=Column("is_featured", Boolean(), server_default=text("0"), nullable=False)
    )
    is_published: bool = Field(
        default=False, sa_column=Column("is_published", Boolean(), server_default=text("0"), nullable=False)
    )
    sort_order: int = Field(
        default=0, sa_column=Column("sort_order", Integer(), server_default=text("0"), nullable=False)
    )
    created_at: datetime | None = Field(
        default=None, sa_column=Column("created_at", DateTime(), server_default=text("SYSUTCDATETIME()"), nullable=False)
    )
    updated_at: datetime | None = Field(
        default=None, sa_column=Column("updated_at", DateTime(), server_default=text("SYSUTCDATETIME()"), nullable=False)
    )


class B2BStory(SQLModel, table=True):
    """A success story, company case, or graduate review (usually a YouTube video)."""

    __tablename__ = "b2b_stories"
    __table_args__ = {"schema": "catalog"}

    story_id: UUID | None = Field(
        default=None,
        sa_column=Column(
            "story_id", Uuid(as_uuid=True), server_default=text("NEWID()"), primary_key=True, nullable=False
        ),
    )
    kind: str = Field(sa_column=Column("kind", Unicode(32), nullable=False))
    title: str = Field(sa_column=Column("title", Unicode(300), nullable=False))
    summary: str | None = Field(default=None, sa_column=Column("summary", Unicode(1000), nullable=True))
    youtube_video_id: str | None = Field(
        default=None, sa_column=Column("youtube_video_id", Unicode(32), nullable=True)
    )
    video_url: str | None = Field(default=None, sa_column=Column("video_url", Unicode(500), nullable=True))
    thumbnail_url: str | None = Field(default=None, sa_column=Column("thumbnail_url", Unicode(1000), nullable=True))
    duration_seconds: int | None = Field(default=None, sa_column=Column("duration_seconds", Integer(), nullable=True))
    views_count: int | None = Field(default=None, sa_column=Column("views_count", Integer(), nullable=True))
    likes_count: int | None = Field(default=None, sa_column=Column("likes_count", Integer(), nullable=True))
    company_id: UUID | None = Field(default=None, sa_column=Column("company_id", Uuid(as_uuid=True), nullable=True))
    course_title: str | None = Field(default=None, sa_column=Column("course_title", Unicode(300), nullable=True))
    is_featured: bool = Field(
        default=False, sa_column=Column("is_featured", Boolean(), server_default=text("0"), nullable=False)
    )
    is_published: bool = Field(
        default=False, sa_column=Column("is_published", Boolean(), server_default=text("0"), nullable=False)
    )
    sort_order: int = Field(
        default=0, sa_column=Column("sort_order", Integer(), server_default=text("0"), nullable=False)
    )
    published_at: datetime | None = Field(default=None, sa_column=Column("published_at", DateTime(), nullable=True))
    created_at: datetime | None = Field(
        default=None, sa_column=Column("created_at", DateTime(), server_default=text("SYSUTCDATETIME()"), nullable=False)
    )
    updated_at: datetime | None = Field(
        default=None, sa_column=Column("updated_at", DateTime(), server_default=text("SYSUTCDATETIME()"), nullable=False)
    )


class B2BStat(SQLModel, table=True):
    """A landing-page counter; `source` makes it live (computed) or static (stored value)."""

    __tablename__ = "b2b_stats"
    __table_args__ = {"schema": "catalog"}

    stat_key: str = Field(sa_column=Column("stat_key", Unicode(60), primary_key=True, nullable=False))
    label_ar: str = Field(sa_column=Column("label_ar", Unicode(120), nullable=False))
    label_en: str | None = Field(default=None, sa_column=Column("label_en", Unicode(120), nullable=True))
    source: str = Field(
        default="static", sa_column=Column("source", Unicode(24), server_default=text("N'static'"), nullable=False)
    )
    value: int | None = Field(default=None, sa_column=Column("value", BigInteger(), nullable=True))
    suffix: str | None = Field(default=None, sa_column=Column("suffix", Unicode(16), nullable=True))
    sort_order: int = Field(
        default=0, sa_column=Column("sort_order", Integer(), server_default=text("0"), nullable=False)
    )
    is_published: bool = Field(
        default=True, sa_column=Column("is_published", Boolean(), server_default=text("1"), nullable=False)
    )
    updated_at: datetime | None = Field(
        default=None, sa_column=Column("updated_at", DateTime(), server_default=text("SYSUTCDATETIME()"), nullable=False)
    )


class B2BCourseInfo(SQLModel, table=True):
    """Read-only mirror of legacy ``B2B_COU_Info``: ordered sections of a standalone B2B course."""

    __tablename__ = "B2B_COU_Info"
    __table_args__ = {"schema": "legacy"}

    Id: int = Field(sa_column=Column("Id", Integer(), primary_key=True, nullable=False))
    courseId: int | None = Field(default=None, sa_column=Column("courseId", Integer(), nullable=True))
    order: int = Field(sa_column=Column("order", Integer(), nullable=False))
    header: str | None = Field(default=None, sa_column=Column("header", UnicodeText(), nullable=True))
    body: str | None = Field(default=None, sa_column=Column("body", UnicodeText(), nullable=True))
    videoId: int | None = Field(default=None, sa_column=Column("videoId", Integer(), nullable=True))


class B2BCourseUnit(SQLModel, table=True):
    """Read-only mirror of legacy ``B2B_COU_Units``: lessons of a standalone B2B course."""

    __tablename__ = "B2B_COU_Units"
    __table_args__ = {"schema": "legacy"}

    Id: int = Field(sa_column=Column("Id", Integer(), primary_key=True, nullable=False))
    courseId: int | None = Field(default=None, sa_column=Column("courseId", Integer(), nullable=True))
    name: str | None = Field(default=None, sa_column=Column("name", UnicodeText(), nullable=True))
    image: str | None = Field(default=None, sa_column=Column("image", UnicodeText(), nullable=True))
    order: int = Field(sa_column=Column("order", Integer(), nullable=False))
    trainerId: int | None = Field(default=None, sa_column=Column("trainerId", Integer(), nullable=True))
    video: str | None = Field(default=None, sa_column=Column("video", UnicodeText(), nullable=True))
    description: str | None = Field(default=None, sa_column=Column("description", UnicodeText(), nullable=True))
    duration: float | None = Field(default=None, sa_column=Column("duration", Float(), nullable=True))
