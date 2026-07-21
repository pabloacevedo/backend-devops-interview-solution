# AI agent transcript

The README allows using AI agents provided it's disclosed and a transcript is
included. This work was done pairing with an AI agent (Claude Code). Below is a
faithful, chronological record of the session — the reasoning, the commands run,
the measurements taken, and the decisions made. It is a session log rather than a
verbatim chat dump, but nothing material is omitted.

---

## 0. Framing

- Cloned the repo, read every file (`README.md`, `pyproject.toml`, `mise.toml`,
  `core/settings.py`, `blog/models.py`, `blog/api.py`, `blog/schemas.py`,
  `blog/management/commands/seed.py`, migration `0001`, the tests).
- Restated the assignment: take a working prototype and improve it across
  Developer Experience, Performance, and Production Readiness — **depth over
  breadth**, pick 2–3 things.
- Decision (from the user): **prioritize Performance and DX**, go deep on both.
  Production readiness (area 3) intentionally left for NOTES.md as future work.

## 1. Diagnosis (read-only, before touching anything)

Problems identified from the code alone:

- **No indexes** beyond PKs/uniques in migration `0001`. `list_posts` filters
  `is_published` and sorts by `created_at DESC`; `users/find` filters `email` —
  all unindexed → sequential scans.
- **N+1 queries**: `_serialize_post_list` touched `post.author` and
  `post.tags.all()` per row with no `select_related`/`prefetch_related`.
- **No pagination**: list/search endpoints serialized *every* published post per
  request.
- **`search`** used `icontains` → `ILIKE '%q%'`, which can't use a B-tree index.
  README hinted "full-text-ish".
- **`get_post`** did `post.view_count += 1; post.save()` — a full-row write (and an
  `updated_at` bump) on a read.
- **DX**: onboarding required mise + local Python + a hand-configured local
  Postgres + manual `createdb`. Config (`SECRET_KEY`, `DEBUG`, DB creds) hardcoded
  in `settings.py`.

## 2. Developer experience

Environment/tooling check: `docker`, `uv`, `psql` present; `mise` absent; Docker
daemon running; Compose v2 available.

Work, in order:

1. `core/settings.py` → read all config from env (`DJANGO_DEBUG`,
   `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, `POSTGRES_*`) with working
   defaults. Added `CONN_MAX_AGE` + `CONN_HEALTH_CHECKS` for connection reuse.
2. `.env.example`, `Dockerfile` (uv base image, layer-cached deps,
   bytecode-compiled), `.dockerignore`.
3. Added `gunicorn` to `pyproject.toml`; regenerated `uv.lock` (`uv lock`).
4. `docker-compose.yml`: Postgres 16 with a healthcheck + the app; app waits for
   DB health, runs migrations on boot, then starts the server.

Two real gotchas hit and fixed during bring-up (visible in the session):

- **Port 5432 already allocated** on the host (another `metrics-postgres`
  container). Fix: made the host port configurable via `POSTGRES_HOST_PORT`
  (used 5433 locally); did not touch the unrelated container.
- **`ModuleNotFoundError: No module named 'django'`** after first `up`. Cause: the
  dev bind-mount `.:/app` shadowed the in-image `.venv`. Fix: moved the venv to
  `/opt/venv` (`UV_PROJECT_ENVIRONMENT`), outside `/app`.
- Also fixed a `$` in the placeholder `SECRET_KEY` that broke compose variable
  interpolation (replaced with a `$`-free dev placeholder).

Result verified: `docker compose up` → migrations auto-applied → `GET /api/posts`
returns HTTP 200. No local Postgres/Python/mise needed.

## 3. Performance — measure, fix, re-measure

Seeded the full dataset in the background (100k posts, 500k comments; the comment
phase is slow because the seed uses weighted `random.choices` per row). Verified
final counts via `psql`: posts=100000, comments=500000, users=1000.

Everything below was measured with `EXPLAIN ANALYZE` (SQL-level, code-independent)
and Django's `CaptureQueriesContext` (query counts).

### 3a. Indexes (migration `0002`)

- `Post(is_published, -created_at)` composite, `User.email` `db_index`,
  `Comment(post, created_at)` composite.

| Query (page of 20)       | Before                               | After                    |
| ------------------------ | ------------------------------------ | ------------------------ |
| `list_posts`             | 69.6 ms (Parallel Seq Scan + heapsort) | 0.15 ms (Index Scan)   |
| `users/find` by email    | 0.09 ms (Seq Scan, O(n))             | 0.065 ms (Index Scan)    |
| comments for a post      | 3.33 ms                              | 0.56 ms                  |

### 3b. N+1 + pagination (`blog/api.py`)

- `select_related("author").prefetch_related("tags")`; list endpoints now return
  the QuerySet (not a list) so `@paginate` pushes `LIMIT/OFFSET` to Postgres.

| Serializing 20 posts | Queries |
| -------------------- | ------- |
| Original             | 41      |
| Optimized            | 2       |

Pagination changed the list response shape to `{"items": [...], "count": N}`;
updated the one smoke test that asserted the old flat-list shape.

### 3c. Full-text search (migration `0003`)

- `EXPLAIN ANALYZE` of the worst case (rare/no-match term) with `ILIKE '%q%'`:
  **654 ms**, Seq Scan, 100k rows removed by filter.
- Switched to Postgres FTS: a **GIN index** over `to_tsvector(title, body)` +
  `SearchQuery`/`SearchVector` annotation matching the index expression.
- Confirmed via `EXPLAIN ANALYZE` that Django's query uses
  `Bitmap Index Scan on post_search_gin_idx` → **0.22 ms** for the rare term.
- Debugging note: an initial hand-written SQL `EXPLAIN` did *not* use the GIN
  index (planner chose the `created_at` index for the `ORDER BY ... LIMIT` and
  recomputed `to_tsvector` per row → 5.9 s). The Django-generated query, whose
  expression matches the functional index exactly, uses the GIN index correctly.
  Verified through the real HTTP endpoint (rare term ~11 ms end-to-end).

### 3d. view_count (`blog/api.py`)

- Replaced `post.view_count += 1; post.save()` with an atomic
  `Post.objects.filter(id=...).update(view_count=F("view_count") + 1)`, mirroring
  the increment locally for the response. Avoids the read-modify-write race, the
  full-row rewrite, and the `updated_at` bump on a read.

## 4. Verification

- `pytest`: 3 passed (after updating the paginated-shape assertion).
- `ruff check` on all hand-written files: clean (E501s remained only in
  Django-autogenerated migrations).
- End-to-end HTTP smoke: post detail returns comments + embedded author/tags,
  `view_count` increments across two calls (3844 → 3845), pagination metadata
  correct (`count=90082`), `by-tag` works.
- Full `docker compose down` → `up` cycle: all three migrations applied on boot,
  endpoint returns HTTP 200 in ~21 ms.

## 5. Delivery hygiene

- Work committed on branch `perf-and-dx` (the original repo's remote left
  untouched — README says do not open a PR against it).
- `.env` added to `.gitignore` and removed from the index; `.env.example` kept.
- Commit message intentionally omits any AI-tool attribution (a personal
  convention); this file is the AI-usage disclosure the README asks for.

---

*If a verbatim chat log is required in addition to this session record, it can be
exported from the Claude Code client and appended below.*
