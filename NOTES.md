# Notes

I focused on the two areas that give the strongest signal for how this codebase
would evolve day-to-day: **developer experience** and **performance**. I went
deep on both rather than touching production-readiness shallowly (see "What I
didn't do").

An AI agent (Claude) was used throughout — pairing on diagnosis, edits, and
measurement. See [`TRANSCRIPT.md`](TRANSCRIPT.md) for the session record.
Everything below was verified by running it against the seeded
100k-post / 500k-comment dataset.

---

## 1. Developer experience — `docker compose up` and nothing else

**Problem.** A fresh clone required installing `mise`, a matching Python, `uv`,
and a *local Postgres 16* configured with a specific database, user, and
password — plus a manual `createdb`. That's a lot of yak-shaving before the app
runs, and every one of those steps is a place a new teammate gets stuck.

**What I did.**

- Added a **`docker-compose.yml`** that brings up Postgres 16 (with a healthcheck)
  and the app. The app waits for the DB to be healthy, runs migrations on boot,
  and starts the server. **The entire onboarding is now:**

  ```sh
  cp .env.example .env
  docker compose up            # Postgres + migrations + server
  docker compose exec web python manage.py seed
  ```

  No local Postgres, no local Python, no `mise`. Only Docker.

- Added a **`Dockerfile`** (uv base image, layer-cached deps, bytecode-compiled).
  The venv lives at `/opt/venv` *outside* `/app` so the dev bind-mount (`.:/app`,
  which gives live reload) doesn't shadow it — a subtle gotcha I hit and fixed.

- **Config now comes from the environment** (`core/settings.py`): `DJANGO_DEBUG`,
  `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, and all `POSTGRES_*` vars, each with
  a working default so a clone runs out of the box. `.env.example` documents them.
  This is also the first step toward prod-readiness (secrets/DEBUG stop being
  hardcoded), even though I didn't build out the full deploy target.

- The db host port is configurable (`POSTGRES_HOST_PORT`) so it doesn't collide
  with a Postgres someone already runs locally.

---

## 2. Performance — measure, fix, re-measure

I seeded the full dataset and profiled every endpoint. Three distinct problems,
each fixed and verified with `EXPLAIN ANALYZE` and Django query counts.

### 2a. Missing indexes → sequential scans

The initial migration created **no indexes** beyond PKs/uniques. The list
endpoints filter `is_published` and sort by `created_at DESC`; user lookup
filters by `email` — all unindexed.

Added (migration `0002`):
- `Post(is_published, -created_at)` composite — satisfies both the filter and the
  sort of the list/by-tag endpoints from one index.
- `User.email` `db_index` — for `/api/users/find`.
- `Comment(post, created_at)` composite — covers the post-detail comment sort.

`EXPLAIN ANALYZE`, full dataset:

| Query (page of 20)                     | Before                          | After                     |
| -------------------------------------- | ------------------------------- | ------------------------- |
| `list_posts` (filter + sort)           | **69.6 ms** — Parallel Seq Scan of 100k + top-N heapsort | **0.15 ms** — Index Scan  |
| `users/find` by email                  | 0.09 ms — Seq Scan (O(n))       | 0.065 ms — Index Scan (O(1)) |
| comments for a post                    | 3.33 ms                         | 0.56 ms                   |

`users/find` was already fast *only* because there are 1,000 users; the seq scan
made it linear in user count. The index makes it constant.

### 2b. N+1 queries on the list/detail endpoints

`_serialize_post_list` touched `post.author` and `post.tags.all()` per row, with
no `select_related`/`prefetch_related`. Measured with `CaptureQueriesContext`:

| Serializing 20 posts | Queries |
| -------------------- | ------- |
| Original code path   | **41**  |
| `select_related("author").prefetch_related("tags")` | **2** |

And the list endpoints had **no pagination** — they serialized *every* published
post (~90k) per request. Added django-ninja `@paginate`, and the endpoints now
**return the QuerySet** (not a materialized list) so `LIMIT`/`OFFSET` is pushed
down to Postgres. One page reads ~20 rows instead of 90k.

> Note: pagination changes the list response shape to `{"items": [...], "count": N}`.
> I updated the one smoke test that asserted the old flat-list shape.

### 2c. `search` — `ILIKE '%q%'` can't use an index

`icontains` compiles to `ILIKE '%q%'`; a leading wildcard means no B-tree can
help, so a rare term scanned all 100k rows.

`EXPLAIN ANALYZE`, no-match term:

| `search` for a rare term | Result |
| ------------------------ | ------ |
| `ILIKE '%q%'` (before)   | **654 ms** — Seq Scan, 100k rows removed by filter |
| Postgres FTS + GIN index (after) | **0.22 ms** — Bitmap Index Scan on `post_search_gin_idx` |

The README hinted at "full-text-ish", so I switched `search` to Postgres
full-text search (`django.contrib.postgres`, already installed): a **GIN index**
over `to_tsvector(title, body)` (migration `0003`) and `SearchQuery`/`SearchVector`
in the view. The annotation matches the index expression exactly so the planner
uses the GIN index. (FTS is also more correct — stemming, stop-words — than
substring matching; a side effect is that stop-words like "the" now return no
matches, which is expected FTS behaviour.)

### 2d. `view_count` write on every detail GET

`get_post` did `post.view_count += 1; post.save()` — a full-row UPDATE that also
bumped `updated_at` (via `auto_now`) on a *read*. Changed to an atomic
`UPDATE ... SET view_count = view_count + 1` (via `F()`), which avoids the
read-modify-write race, rewrites only one column, and leaves `updated_at` alone.

### End-to-end HTTP timings (dev server, full dataset)

| Endpoint | Time |
| -------- | ---- |
| `GET /api/posts?limit=20`        | ~17 ms |
| `GET /api/posts/search?q=<rare>` | ~11 ms |
| `GET /api/posts/by-tag/python`   | ~50 ms |
| `GET /api/posts/{id}`            | ~22 ms |
| `GET /api/users/find?email=`     | ~11 ms |

(`runserver` is single-threaded; absolute numbers include that overhead. The
relative before/after and the SQL-level `EXPLAIN` numbers are the real signal.)

---

## What I deliberately didn't do

- **Full production deployment (area 3).** The prompt says depth over breadth, so
  I stopped at the pieces that overlap with DX: env-driven config, a
  production-capable image (gunicorn is the default `CMD`), and a healthcheck-gated
  compose. I did **not** write the Helm chart / ECS task-def / K8s manifests. What
  I'd reach for: a small K8s Deployment + Service + HPA, gunicorn behind the
  ingress, `collectstatic` to object storage or WhiteNoise, readiness/liveness
  probes hitting a `/healthz` endpoint, and secrets from the platform's secret
  store rather than `.env`.
- **Auth/authz** — explicitly a non-goal. If added: an auth service or JWT
  middleware in django-ninja, and per-object checks on the write endpoints.
- **Reshaping the domain model** — left as-is; the perf fixes only needed indexes,
  not schema changes.
- **`CREATE INDEX CONCURRENTLY`.** The index migrations take a brief lock, which is
  fine for this dataset but would block writes in prod. A real rollout would use
  `AddIndexConcurrently` (non-atomic migration) to build them without locking.
- **Broad test coverage** — a non-goal; I only kept the existing smoke tests green.

## What I'd do next with another day

1. **Finish the deploy target** — the K8s manifests + `/healthz` endpoint above,
   and swap the dev server for gunicorn in a `docker-compose.prod.yml`.
2. **Keyset (cursor) pagination** for `/api/posts`. `LIMIT/OFFSET` is O(offset);
   deep pages still scan-and-discard. Cursor pagination on `(created_at, id)`
   stays flat and pairs perfectly with the composite index already added.
3. **Cache `view_count` increments** — a write on every read is a hot path. Buffer
   in Redis and flush periodically, or move to an async task, so reads don't
   contend on row locks.
4. **Rank search results** (`SearchRank`) and expose a relevance sort, and consider
   a stored `SearchVectorField` + trigger if the on-the-fly vector ever shows up
   in profiles.
5. **Observability** — structured logging, request timing middleware, and slow-query
   logging so the next regression is caught from a dashboard, not by hand.

---

## Files changed

- `core/settings.py` — env-driven config + `CONN_MAX_AGE` connection reuse.
- `blog/api.py` — `select_related`/`prefetch_related`, pagination, FTS search, `F()` view_count.
- `blog/models.py` — composite indexes + GIN full-text index.
- `blog/migrations/0002_*`, `0003_*` — the indexes.
- `docker-compose.yml`, `Dockerfile`, `.dockerignore`, `.env.example` — one-command dev env.
- `pyproject.toml` / `uv.lock` — added gunicorn.
- `blog/tests/test_posts.py` — updated for the paginated response shape.
- `bench.sh` — throwaway endpoint timing helper.
- `README.md` — new quickstart.
