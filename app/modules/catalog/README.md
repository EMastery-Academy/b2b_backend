# B2B Module

Public data for the business page (`/business`) and the landing-page business sections, plus the
admin curation of its editorial content.

The B2B catalog itself is **not** re-authored here: it is read from the legacy LMS mirror. The
module owns only the showcase content (trusted companies, success stories, stat cards).

**Status:** Core (public + admin routers)

## Responsibilities

- Serve the B2B library: **one item per active `B2B_DEF_Course` row** (1,488 in production;
  1,309 are lesson-level records of **195 programs**, 179 are **standalone B2B courses** usually
  inside a B2B academy). Every display field comes from the B2B row — never from the B2C
  `MAS_DEF_Course`. Public ids are always `b2b-<id>`; `kind` is provenance (`program`/`course`)
  and `original_course_id` exposes the parent program. Marketing counters stay program-level.
- Serve the training fields ("departments" we train), derived from the 13 legacy categories with
  their program counts. A customer's own departments (`MAS_B2B_Departments`) are private company
  data and are **never** exposed.
- Serve expert consultancies (`MAS_DEF_Consultancy`) and custom programs (`MAS_COU_Curriculum`).
- Serve the curated showcase: trusted companies, success-story/review videos (YouTube), and the
  landing-page counters.
- Give admins read/write access to companies, stories and stat cards.

## Layers

```text
presentation/router.py          # /b2b (public)
presentation/admin_router.py    # /admin/b2b (admin:marketing:read|write)
presentation/schemas.py         # response models; StoryKind/StatSource enums
presentation/dependencies.py    # session -> repository -> service, domain error mapping
application/services.py         # B2BQueryService, B2BContentService (validation, display rules)
application/ports.py            # B2BReadPort, B2BContentPort
domain/models.py                # programs, training areas, services, companies, stories, stats
domain/text.py                  # legacy HTML -> plain text (no raw HTML in public payloads)
infrastructure/repositories.py  # raw T-SQL over legacy.* and b2c.b2b_*
infrastructure/models.py        # read-only legacy mirror mappings + owned b2c tables
```

## Owned Data

Created by `migrations/20261212_b2b_showcase.sql`:

| Table | Purpose |
| --- | --- |
| `b2c.b2b_companies` | Trusted companies (name/logo/website/quote), editorial `is_published`/`is_featured`/`sort_order`. |
| `b2c.b2b_stories` | Success stories and course reviews; YouTube id/thumbnail/counts, optional company link. |
| `b2c.b2b_stats` | Landing counters. `source` makes a counter live (`programs`, `categories`, `lessons`, `companies`, `consultancies`) or `static` (stored `value`, e.g. learners, كرسي ماستري episodes). |

## Read Data (legacy mirror, read-only)

`B2B_DEF_Course`, `B2B_COU_Info`, `B2B_COU_Units`, `MAS_B2B_SubLibrary`, `MAS_B2B_SUL_Courses`,
plus already-mirrored `MAS_DEF_Course`, `MAS_COU_Categories`, `MAS_COU_IN_Categories`,
`MAS_COU_Info`, `MAS_DEF_Consultancy`, `MAS_CON_IN_Categories`, `MAS_COU_Curriculum`.

These mirror tables are opt-in:

```bash
sqlcmd -S 127.0.0.1 -U sa -d mastery_b2c_dev -C -i scripts/b2b_mirror_tables.sql
python scripts/sync_legacy_admin_tables.py \
  --tables B2B_DEF_Course,B2B_COU_Info,B2B_COU_Units,MAS_B2B_SubLibrary,MAS_B2B_SUL_Courses
```

Production is only `SELECT`ed. `B2B_DEF_Course.notificationEmail` and the customer/company tables
(`MAS_B2B_Subscription`, `MAS_B2B_Departments`, `MAS_B2B_In_Departments`, `MAS_B2B_Templates`) are
deliberately **not** mirrored: the public page reads curated `b2c.b2b_companies` instead.

## API

| Endpoint | Notes |
| --- | --- |
| `GET /api/v1/b2b/overview` | One call: `library_ready`, `content_ready`, stats, fields, 6 programs, 12 companies, 3 stories, services. |
| `GET /api/v1/b2b/courses` | One item per active `B2B_DEF_Course` row (no `MAS_DEF_Course` join). Filters: `category_id` (repeatable, combined), `track`, `match=any\|all`, `sub_library_id`, `is_diploma`, `kind` (provenance), `q`; paging (`limit` ≤ 48). Items carry `original_course_id`, all parent-program `categories` and up to 3 public `trainers` (name + avatar). |
| `GET /api/v1/b2b/tracks` | Curated category groups (`TRACKS` in `domain/models.py`) with field names and live program counts; use with `/courses?track=<key>`. |
| `GET /api/v1/b2b/trainers` | Library trainers with `course_count`, `track_course_count` (when `track` is sent) and `top_category`; replaces paging the whole course list client-side. |
| `GET /api/v1/b2b/courses/{program_id}` | Detail: plain-text `sections` (`B2B_COU_Info`), `lessons` (`B2B_COU_Units`) and related items (siblings → field → academy). Id pattern `^b2b-\d+$`. |
| `GET /api/v1/b2b/categories` | Training fields with `program_count` and `code` (`legacy-category-<id>`). |
| `GET /api/v1/b2b/services` | Active consultancies and custom programs (list price + `LEGACY_ORDER_CURRENCY`). |
| `GET /api/v1/b2b/companies` | Published companies only; `featured` filter. |
| `GET /api/v1/b2b/stories` | Published stories; `kind` filter. |
| `GET /api/v1/b2b/stats` | Stat cards in display order. |
| `GET/POST/PATCH/DELETE /api/v1/admin/b2b/companies` | `admin:marketing:read` / `write`; deletes unpublish. |
| `GET/POST/PATCH/DELETE /api/v1/admin/b2b/stories` | `admin:marketing:write`; deletes unpublish. |
| `GET/PATCH /api/v1/admin/b2b/stats` | `admin:marketing:read` / `write`. |

Readiness: until the mirror is synced, catalog endpoints return `200` with empty arrays and
`library_ready = false`; until the migration runs, showcase endpoints are empty and
`content_ready = false`. The frontend hides empty sections instead of erroring.

Category filters match **every** category of the parent program (`MAS_COU_IN_Categories`, joined
through `original_course_id`), not only the primary one; standalone `b2b-*` courses have no
category and drop out of category/track filters. Trainers come from `MAS_COU_Trainers` (program
records) and `B2B_COU_Units.trainerId` (standalone courses; empty in the current mirror —
`B2B_COU_Trainers` is not mirrored). `/b2b/trainers` aggregates both. Public `/b2b/*` reads are in
the Redis `PublicResponseCacheMiddleware` allow-list.

## Seeding

`scripts/seed_b2b_showcase.py` populates companies (signed contracts with a logo from production),
the 13 curated success stories (docs/b2b_youtube_videos.txt), and the default stat cards. It is
idempotent by `legacy_company_id` / `youtube_video_id` / `stat_key` and never resets editorial
flags unless `--refresh-flags` is passed.

## Depends On

- `legacy_sync` for the mirror tables (`SYNC_TABLES`).
- `admin` for `require_permissions` and the audit service (admin router only).

## Depended On By

- The storefront `/business` page (via HTTP, not imports).
