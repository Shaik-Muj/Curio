# backlog-brain: specification

Status: **Phase 1 complete** (the Claude *projects* import is deferred, D21).
Last updated 2026-11-23.

This document captures the plan. Everything marked **(user)** came from the original brief or a
direct answer. Everything marked **(default)** is a choice made while implementing that the user
has not explicitly confirmed. Review those first. See [§13 Decisions](#13-decisions) and
[§14 Open questions](#14-open-questions).

---

## 1. Purpose

A personal knowledge graph over everything I save to read or watch later:

- Claude chats (Claude data export)
- X bookmarks
- YouTube Watch Later
- Chrome bookmarks / Reading List
- anything I tell Claude to add (manual capture)

It will grow into an **agentic librarian** that dedupes, follows up on stale items, and writes
weekly "what I learned" notes. The Phase 1 schema is designed for that future **(user)**:

- *Dedupe* needs a separation between a **save** (item) and the **thing saved** (entity), plus a
  way to merge entities without losing history (`entities.merged_into_id`, events without FKs).
- *Stale follow-ups* need `saved_at`, `status`, and a history of status changes (events).
- *Weekly notes* need to know what was consumed when (`status_changed` events) and what was saved
  (`captured` events).

## 2. Stack (user)

| Concern | Choice |
|---|---|
| Language / tooling | Python 3.12, uv, ruff, pytest |
| CLI / API | Typer CLI (`backlog`), FastAPI |
| Database | Postgres 16 + pgvector via docker-compose (local now, cloud later). All config in `.env` |
| ORM / migrations | SQLAlchemy 2 + Alembic |
| Background jobs | Postgres `jobs` table claimed with `SELECT … FOR UPDATE SKIP LOCKED`. No Redis |
| LLM (Phase 2+) | Anthropic SDK: `claude-haiku-5-5` for per-item summaries/tags, `claude-sonnet-5-5` for cluster briefs |
| Embeddings (Phase 2+) | Local sentence-transformers `BAAI/bge-small-en-v1.5` (384-d), behind an interface so it is swappable |

Implementation details **(default)**: sync SQLAlchemy with psycopg 3 (FastAPI runs sync endpoints
in its threadpool, which is far below the 100 ms budget); pydantic-settings for config; rich (via
Typer) for CLI tables; uv's `uv_build` backend with a `src/` layout.

Local machine notes **(user)**: the repo stays in its OneDrive folder, but the virtualenv lives
outside OneDrive (`%LOCALAPPDATA%\venvs\backlog-brain`, via `UV_PROJECT_ENVIRONMENT`). The
compose Postgres listens on host port **5433** because 5432 is taken by an unrelated local
PostgreSQL 18 service. Database URLs use `127.0.0.1`, not `localhost`: on this machine
`localhost` resolves to IPv6 first, and that connection hangs.

## 3. Core concepts

| Concept | Meaning |
|---|---|
| **Item** | One *save*: "I saved URL U from source S". Many items can point at one entity. |
| **Entity** | The canonical *thing* (a paper, a video, an article, a chat). |
| **Event** | Append-only record of something that happened (captured, enriched, status_changed…). |
| **Job** | A unit of background work in the Postgres queue (e.g. `enrich` an item). |

Example: the same paper saved as an X post, a YouTube explainer and the arXiv page is three items.
In Phase 1 they are three entities, because their canonical URLs differ. The librarian will later
merge them into one entity.

## 4. Data model

All tables use `BIGINT GENERATED ALWAYS AS IDENTITY` primary keys **(default; short ids are easier
for an LLM librarian to reference than UUIDs)** and `timestamptz` columns (UTC). Enumerations are
`text` + `CHECK` constraints rather than Postgres ENUMs, so adding a value is a one-line migration
**(default)**.

### items: one row per save (user)

| Column | Type | Notes |
|---|---|---|
| id | bigint PK | |
| source | text, CHECK in (`claude`,`x`,`youtube`,`chrome`,`manual`) | |
| url | text NOT NULL | the original URL as received |
| canonical_url | text NOT NULL | output of `canonicalize(url)`; the dedupe key |
| title | text NULL | |
| saved_at | timestamptz NOT NULL | when the user saved it (source timestamp if known, else capture time) |
| raw_content | text NULL | source-provided content (e.g. Claude chat transcript); fetched page text comes in Phase 2 |
| summary | text NULL | Phase 2 (Haiku) |
| tags | text[] NOT NULL DEFAULT '{}' | Phase 2 (Haiku); GIN-indexed |
| est_minutes | integer NULL, CHECK ≥ 0 | Phase 2 |
| status | text NOT NULL DEFAULT `saved`, CHECK in (`saved`,`triaged`,`consumed`,`archived`) | |
| why_saved | text NULL | user's note |
| entity_id | bigint NOT NULL → entities | |
| created_at / updated_at | timestamptz | row bookkeeping, distinct from saved_at |

Constraints: **UNIQUE (source, canonical_url)**, which makes re-saves idempotent **(default; see §5)**.
Indexes: entity_id, status, saved_at, GIN(tags).

### entities: the canonical thing (user)

| Column | Type | Notes |
|---|---|---|
| id | bigint PK | |
| canonical_url | text NULL, UNIQUE | primary URL of the thing. NULL allowed for future non-URL entities |
| title | text NULL | best known title |
| merged_into_id | bigint NULL → entities | **(default)** tombstone pointer set when the librarian merges this entity into another; lookups follow it |
| created_at / updated_at | timestamptz | |

Phase 1 rule **(user)**: 1 item = 1 entity, unless the canonical URL matches an existing entity.

### embeddings (user)

| Column | Type | Notes |
|---|---|---|
| id | bigint PK | |
| entity_id | bigint NOT NULL → entities ON DELETE CASCADE | |
| model | text NOT NULL | e.g. `BAAI/bge-small-en-v1.5` |
| dim | integer NOT NULL | CHECK `vector_dims(vector) = dim` |
| vector | `vector` (no fixed dimension) | **(default)** untyped so several models can coexist during a model swap |
| content_hash | text NULL | **(default)** hash of the embedded text, so re-embedding is skipped when unchanged |
| created_at | timestamptz | |

UNIQUE (entity_id, model). The ANN index is added in Phase 2 as a per-model partial expression
index, e.g. `USING hnsw ((vector::vector(384)) vector_cosine_ops) WHERE model = 'BAAI/bge-small-en-v1.5'`.

### clusters, cluster_members, briefs (user: tables only; logic in Phase 3)

- **clusters**: id, label, method (algorithm + params description), created_at, updated_at
- **cluster_members**: (cluster_id → clusters CASCADE, entity_id → entities CASCADE) PK, score real NULL, added_at
- **briefs**: id, cluster_id → clusters (NULL, ON DELETE SET NULL so briefs survive re-clustering), model, content (markdown), created_at

These are deliberately minimal and expected to change in Phase 3.

### events: append-only log (user)

| Column | Type | Notes |
|---|---|---|
| id | bigint PK | |
| occurred_at | timestamptz NOT NULL DEFAULT now() | |
| type | text NOT NULL | snake_case, past tense |
| item_id | bigint NULL | **no FK**, so the log survives deletes and merges |
| entity_id | bigint NULL | **no FK** |
| actor | text NOT NULL | who did it: `api`, `import:chrome`, `cli`, later `librarian`, `worker` |
| payload | jsonb NOT NULL DEFAULT '{}' | |

A trigger rejects UPDATE and DELETE on `events` **(default; enforces "append-only")**. Indexes:
item_id, entity_id, (type, occurred_at).

Event types defined so far:

| type | when | payload |
|---|---|---|
| `captured` | a new item was created | source, url, canonical_url, title, note, saved_at, meta (source-specific details, e.g. Chrome folder path, YouTube playlist) |
| `recaptured` | an existing item was saved again via the API, or a re-import filled blank fields | url, changed (list of fields), note |
| `source_updated` | a re-import replaced source-owned content with a newer version (Claude chats, D20) | source_updated_at, previous_source_updated_at, changed, meta |
| `import_run` | an importer finished (one per run) | importer, path, options, counts |
| `enriched`, `status_changed`, `brief_generated`, `entity_merged` | Phase 2+ | to be defined with their phase |

Source-specific metadata lives in the `captured` payload rather than a new `items` column
**(default)**. If the librarian needs to query it often, promote it to an `items.source_meta jsonb`
column and backfill from events.

### jobs: the queue (user)

| Column | Type | Notes |
|---|---|---|
| id | bigint PK | |
| kind | text NOT NULL | `enrich` (Phase 1 only enqueues it) |
| payload | jsonb NOT NULL | e.g. `{"item_id": 42}` |
| status | text, CHECK in (`queued`,`running`,`done`,`failed`) | |
| priority | smallint NOT NULL DEFAULT 0 | higher runs first. **(default)** API captures use 10, imports 0, so a live save is enriched before a 5,000-item backfill |
| attempts / max_attempts | int, default 0 / 5 | |
| run_after | timestamptz NOT NULL DEFAULT now() | retry backoff |
| locked_at / locked_by | timestamptz / text NULL | claim bookkeeping |
| last_error | text NULL | |
| dedupe_key | text NULL | partial UNIQUE where status in (`queued`,`running`), e.g. `enrich:item:42` |
| created_at / updated_at / finished_at | timestamptz | |

Claim query (one statement, safe with many concurrent workers):

```sql
WITH next AS (
  SELECT id FROM jobs
  WHERE status = 'queued' AND run_after <= now() AND kind = ANY(:kinds)
  ORDER BY priority DESC, run_after, id
  FOR UPDATE SKIP LOCKED
  LIMIT 1
)
UPDATE jobs SET status = 'running', attempts = attempts + 1, locked_at = now(), locked_by = :worker
FROM next WHERE jobs.id = next.id
RETURNING jobs.*;
```

`fail()` re-queues with exponential backoff (30 s · 2^(attempts-1), capped at 1 h) until
`max_attempts`, then marks the job `failed`. Phase 1 ships the queue primitives
(enqueue/claim/complete/fail) with tests. The worker loop and the `enrich` handler are Phase 2.

## 5. Identity and dedupe

### Item identity
**(default)** An item is identified by **(source, canonical_url)**. Saving the same canonical URL
from the same source again is the *same* item (idempotent). The same URL from a *different*
source is a separate item that points at the *same* entity.

### Entity resolution (Phase 1)
1. `INSERT INTO entities (canonical_url, …) ON CONFLICT (canonical_url) DO NOTHING`, then fetch the row.
2. Follow `merged_into_id` to the surviving entity (no-op until the librarian merges things).

### Re-save / re-import policy (default)
When an item already exists:
- **Never overwrite.** Only fill fields that are currently NULL (`title`, `why_saved`, `raw_content`).
  `saved_at` becomes the earlier of the two timestamps.
- Never enqueue a second enrich job.
- API re-captures always log a `recaptured` event, because a repeat save is a useful interest
  signal. Importers log `recaptured` only when they actually filled something, so re-running an
  importer on the same file is a pure no-op.
- **Exception (user, D20): Claude chats.** When a newer export has a later `updated_at` than the
  version stored in the item's `captured` / `source_updated` events, the source-owned `title` and
  `raw_content` are replaced (entity title follows), a `source_updated` event is logged, and a
  fresh enrich job is queued. An *older* export never overwrites newer content. `why_saved` and
  `status` are never touched. Implemented as `capture(refresh_from_source=True)`; every other
  importer and the API keep the never-overwrite rule.

### URL canonicalization (`backlog_brain.urls.canonicalize`)
`url` keeps the original. `canonical_url` is a dedupe key and need not be the prettiest link.
`canonicalize` is idempotent (`c(c(u)) == c(u)`), never does network I/O, and raises
`InvalidURLError` for anything that is not http(s).

General rules:
- Trim; add `https://` to scheme-less inputs that look like domains (`example.com/x`).
- Only `http`/`https` accepted; `http` is upgraded to `https`.
- Host: lowercase, IDNA, strip trailing dot and leading `www.`, drop userinfo and default ports.
- Path: resolve `.`/`..`, collapse `//`, normalize percent-encoding (uppercase hex, decode
  unreserved chars), drop the trailing slash (the root stays `/`).
- Query: drop tracking params, sort by key (stable for repeated keys), consistent encoding; an
  empty query is dropped.
  - Global tracking set: `utm_*`, `mc_*`, `pk_*`, `mtm_*`, `hsa_*`, `_hs*`, `__hs*`, `oly_*`,
    `vero_*`, `fbclid`, `gclid`, `gclsrc`, `dclid`, `gbraid`, `wbraid`, `msclkid`, `yclid`,
    `twclid`, `ttclid`, `li_fat_id`, `igshid`, `igsh`, `mkt_tok`, `_ga`, `_gl`, `srsltid`, `spm`,
    `scm`, `ref_src`, `ref_url`, `ref` (except on GitHub/GitLab), `cmpid`, `ncid`, `s_cid`,
    `sc_cid`, `rb_clickid`, `_branch_match_id`, `_branch_referrer`, `wickedid`, `soc_src`,
    `soc_trk`.
- Fragment: dropped, except SPA-style routes (`#/…`, `#!…`).
- Redirect wrappers are unwrapped: `google.com/url?q=`, `l.facebook.com/l.php?u=`,
  `youtube.com/redirect?q=`, `linkedin.com/safety/go?url=`, Google AMP `google.com/amp/s/…`.

Site rules:
- **YouTube**: `youtu.be/ID`, `m.`/`music.` hosts, `youtube-nocookie.com`, and `/shorts/ID`,
  `/embed/ID`, `/v/ID`, `/live/ID`, `/e/ID` all become `https://youtube.com/watch?v=ID` (only `v`
  kept; `t`, `list`, `si`, `feature`, `pp` dropped). `/playlist` keeps only `list`. Channel subpages
  (`/@handle/videos` and the like) collapse to the channel; handles are lowercased.
- **X / Twitter**: `twitter.com`, `mobile.*`, `fxtwitter.com`, `vxtwitter.com`, `fixupx.com`,
  `fixvx.com`, `nitter.net` become `x.com`. Any tweet URL (`/{user}/status/{id}[/photo/1…]`,
  `/i/web/status/{id}`, `/statuses/`) becomes `https://x.com/i/status/{id}`, so a handle change
  can't split a tweet. Profile handles are lowercased. `s`, `t`, `src`, `cn` are dropped.
  `t.co` links are left as is (resolving needs the network, Phase 2).
- **arXiv**: `/abs`, `/pdf` (with or without `.pdf`), `/html`, `/format` and version suffixes
  become `https://arxiv.org/abs/{id}`; `export.arxiv.org` becomes `arxiv.org`.
- **GitHub**: owner/repo lowercased, `.git` suffix dropped.
- **Reddit**: `old.`/`new.`/`np.`/`m.`/`i.` hosts become `reddit.com`; post URLs (with or without
  slug, and `redd.it/{id}`) become `https://reddit.com/comments/{id}`; subreddit names are
  lowercased; `share_id`, `rdt`, `ref_source` are dropped.
- **Wikipedia**: `xx.m.wikipedia.org` becomes `xx.wikipedia.org`.
- **Medium**: `source` param dropped. **Substack** (`*.substack.com`): `r`, `s`, `showWelcome`,
  `triedRedirect` dropped. **LinkedIn**: `trk`, `trackingId`, `lipi`, `lici`, `refId`, `midToken`,
  `midSig`, `trkEmail`, `eid`, `otpToken`, `original_referer`, `rcm` dropped. **Spotify**: `si`
  dropped. **Amazon**: any `/dp/ASIN` or `/gp/product/ASIN` URL becomes `https://amazon.<tld>/dp/ASIN`.

## 6. Capture API (user)

`POST /capture`

```json
{"url": "https://youtu.be/abc123XYZ_0?si=x", "source": "manual", "title": "optional", "note": "optional"}
```

- Idempotent per (source, canonical_url). Returns **201** with `created: true` for a new item,
  **200** with `created: false` for an existing one.
- Response: `{"item_id", "entity_id", "canonical_url", "created", "status"}`.
- **422** for invalid input, including non-http(s) URLs.
- Must return in **< 100 ms**. It does no network I/O; it runs one transaction (entity upsert,
  item insert, `captured` event, `enrich` job) and enqueues the job for the worker.
- `GET /healthz` returns `{"status": "ok"}` after a DB round-trip.
- **(default)** Phase 1 has no auth. The server binds to `127.0.0.1`. A bearer token must be added
  before any cloud deploy (§14).

## 7. Importers (user: each idempotent, safe to re-run)

Contract **(default)**: a *parser* is a pure function `path -> Iterator[ImportRecord]` (no DB, no
network). `run_import()` feeds records through the same `capture()` path as the API, in one
transaction per run (all-or-nothing), and prints counts: `created`, `existing`, `updated`
(blanks filled), `skipped` (unsupported/invalid URL). Each run writes one `import_run` event.
Imported items get `enrich` jobs at priority 0.

| Command | Input | Mapping |
|---|---|---|
| `backlog import claude PATH` | Claude data export: `conversations.json`, or the `conversations-000.zip` it arrives in (the export is a manifest plus per-category zips downloaded in a logged-in browser) | One item per conversation, **including empty ones** (D18). url=`https://claude.ai/chat/{uuid}`. raw_content = **conversation only** (D19): user/assistant text; consecutive tool calls collapsed to `[Claude used: Bash x2, Read x1]`; thinking, tool inputs/outputs and system-injected blocks dropped; images and attachments become `[image]` / `[attached: name]` markers. Only the current branch is rendered (`current_leaf_message_uuid`, else the newest leaf). title = name, else an 80-char snippet of the first user message, else `Untitled chat (date)`. saved_at = created_at; updated_at drives refresh (D20). meta: conversation_uuid, messages, branches, tools. Older exports (no blocks, no parent pointers) are supported. Projects: deferred (D21) |
| `backlog import chrome PATH [--folder F]` | Chrome "Export bookmarks" HTML (Netscape format) | url=HREF, title=link text, saved_at=ADD_DATE, meta.folder="Bookmarks bar/AI/Papers". `--folder` matches a contiguous run of folder names, case-insensitive (`Read later` or `Bookmarks bar/Read later`); subfolders included. `javascript:`, `chrome://`, `file:` entries are skipped |
| `backlog import youtube PATH…` | Google Takeout playlist CSV, both layouts: legacy (playlist metadata block, then `Video Id,Time Added`) and current (`Video ID,Playlist Video Creation Timestamp`) | url=`https://www.youtube.com/watch?v=ID`, saved_at=time added, meta.playlist from the metadata block or file name (`Watch later-videos.csv` → "Watch later"). Titles arrive with Phase 2 enrichment |
| `backlog import urls PATH [--source S]` | `.txt` (first URL on each line; `#` comments) or `.csv` (URL column detected by header: url/link/href/tweet url…, else the first URL-looking cell; optional title, text→raw_content, note→why_saved, saved_at/bookmarked_at/date_added columns) | default source `manual`; use `--source x` for X bookmark exports until a real X importer exists |

Chrome **Reading List** is not part of the bookmarks HTML export and needs its own importer later.

## 8. CLI

```
backlog import {claude|chrome|youtube|urls} …
backlog stats            # counts by source × status, plus entity and job-queue totals
backlog serve            # run the API (uvicorn) on API_HOST:API_PORT
```

## 9. Configuration

Everything comes from environment variables or `.env` (see `.env.example`), read in exactly one
place (`backlog_brain.config.Settings`). Phase 1 keys: `POSTGRES_USER`, `POSTGRES_PASSWORD`,
`POSTGRES_DB`, `POSTGRES_PORT` (used by docker-compose), `DATABASE_URL`, `TEST_DATABASE_URL`,
`API_HOST`, `API_PORT`, `LOG_LEVEL`. Phase 2 adds `ANTHROPIC_API_KEY`, model names, and the
embedding model.

## 10. Testing

- Pure unit tests: canonicalization (table-driven), parsers (synthetic fixtures in `tests/fixtures/`).
- DB tests (`@pytest.mark.db`) run against a separate `backlog_test` database on the compose
  Postgres. The database is dropped and recreated from migrations at the start of each session
  (upgrade → downgrade → upgrade, so downgrades are tested too), and tables are truncated
  between tests. DB tests are skipped with a clear message if Postgres is unreachable.
- A schema test asserts `models.py` matches the migrated database (no drift).
- No network and no LLM calls in tests.

## 11. Phase 1 scope and done criteria (user)

1. Project scaffold, docker-compose, Alembic migrations for all tables above.
2. URL canonicalization + dedupe with thorough unit tests.
3. `POST /capture`: idempotent, < 100 ms, enqueues an enrich job.
4. CLI importers: Claude export (after sample inspection), Chrome bookmarks HTML (optional
   folder), Google Takeout YouTube playlist CSV, generic `.txt`/`.csv` of URLs.
5. `backlog stats`.

**Done =** `docker compose up`, migrations run, importers work on sample files, tests pass.

Status (2026-11-23): **complete.** 253 tests pass. `POST /capture` measures 12 ms median and
14 ms p95 in-process. Every importer was run end to end against a scratch database (synthetic
fixtures, re-run for idempotency), and `backlog serve` answered real HTTP calls as specified.
The user's real Claude export imported cleanly (4 chats; a second run was a no-op). Real
Chrome/YouTube exports have not been imported yet.
Sample data **(user)**: synthetic Chrome/YouTube fixtures now; real exports go in `samples/`
(gitignored) for the end-to-end run. The Claude importer waits for the user's sample.

## 12. Roadmap

| Phase | Scope | Status |
|---|---|---|
| 1 | Foundation (above) | in progress |
| 2 | **Enrichment (proposed):** worker loop over `jobs`; fetch and extract page text (respecting the 100 ms capture path, so only in the worker); resolve `t.co` and other shorteners; YouTube metadata (title, duration → est_minutes); Haiku per-item summary + tags + est_minutes via structured outputs; bge-small embeddings per entity + HNSW index; `enriched` events; Message Batches API (50% cost) for the import backlog | proposed, not confirmed |
| 3 | Clusters + Sonnet cluster briefs (user) | planned |
| 4 | **Librarian (proposed):** entity merging/dedupe (embeddings + title similarity), stale-item follow-ups, weekly "what I learned" notes, status-change commands, more importers (X API, Chrome Reading List) | proposed, not confirmed |

Phase 2+ Claude API notes (from current docs, re-verify when implementing): `claude-haiku-5-5` and
`claude-sonnet-5-5` run adaptive thinking by default and reject `budget_tokens`. Control depth with
`output_config.effort`; Haiku 5.5 defaults to `medium`. Use structured outputs
(`client.messages.parse()` / `output_config.format`) for summary/tags JSON rather than prefill,
which these models reject.

## 13. Decisions

| # | Decision | By |
|---|---|---|
| D1 | Stack, data model, Phase 1 scope as in the brief | user |
| D2 | uv installed via pip into Python 3.13 user scripts; Python 3.12 managed by uv | user |
| D3 | Repo stays in OneDrive; venv at `%LOCALAPPDATA%\venvs\backlog-brain` via `UV_PROJECT_ENVIRONMENT` | user |
| D4 | Synthetic Chrome/YouTube fixtures now, real exports later in `samples/` | user |
| D5 | No git repo yet ("later") | user |
| D6 | Compose Postgres on host port 5433 (5432 is taken by a local PostgreSQL 18), bound to 127.0.0.1 | default (environment) |
| D7 | bigint identity PKs; text+CHECK instead of ENUMs | default |
| D8 | Item key = (source, canonical_url); re-saves fill blanks only, never overwrite | default |
| D9 | Untyped `vector` column + `dim` + `model` so embedding models can coexist | default |
| D10 | `entities.merged_into_id` tombstones; events have no FKs; DB trigger makes events append-only | default |
| D11 | Source metadata in the `captured` event payload, not a new column | default |
| D12 | Job priority (API 10, imports 0) and `dedupe_key`; Phase 1 ships queue primitives, no worker | default |
| D13 | Canonicalization rules in §5 (www/http stripping, tweet → `/i/status/{id}`, arXiv version stripping, …) | default |
| D14 | No API auth in Phase 1; localhost bind | default |
| D15 | Imports are one transaction per run (all-or-nothing) | default |
| D16 | compose runs only Postgres; the app runs on the host via `uv run` | default (reading of "Postgres via docker-compose") |
| D17 | DB URLs use `127.0.0.1`; every engine has a 10 s connect timeout | default (environment: `localhost` → IPv6 hang) |
| D18 | Every Claude conversation becomes an item, even empty ones | user |
| D19 | Claude `raw_content` = visible conversation only (tool runs collapsed to a line; no thinking, tool I/O or injected blocks) | user |
| D20 | A newer Claude export replaces title/raw_content, logs `source_updated`, re-queues enrichment; older exports never overwrite | user |
| D21 | Claude projects import skipped for now | user |
| D23 | Git repo on GitHub named **curio** (public). Only the repo is named that: the code keeps `backlog_brain` / the `backlog` command. Commits use the user's normal git identity | user |
| D22 | Claude: render only the current branch (`current_leaf_message_uuid`, else newest leaf); untitled chats get an 80-char first-message snippet, else `Untitled chat (date)`; saved_at = created_at; `.zip` input accepted | default |

## 14. Open questions

1. **Claude projects**: how should projects map to items? Decide after inspecting a
   `projects-000.zip` from a future export (D21).
2. API auth (bearer token from `.env`) before moving to the cloud.
3. Phase 2 and Phase 4 scope above are proposals.
