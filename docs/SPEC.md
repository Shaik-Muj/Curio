# Kipple: specification

Kipple ("Read later, now.") was called Curio until 2026-12-14 (D51). The code and database keep
the working name backlog-brain (`backlog_brain`, database `backlog`).

Status: **Phase 1 complete** (Claude *projects* import deferred, D21). **Phase 2 (enrichment)
complete and verified on real data**: the user's 4 Claude chats were enriched with
claude-haiku-5-5 for about ₹0.15 in total (§12). **Phase 3 (topic clustering) complete.** A
local web page shows the library (D39, redesigned D40). **Phase 4 (topic briefs) complete**:
written by Groq's free gpt-oss-120b (D42, D43) and shown on each topic's page. **Phase 5 (MCP
server) complete**: Claude Code can search the library, read briefs, mark items and save links
or notes (D44, D45). **Phase 6 (the librarian) started**: the "Save to Kipple" Chrome extension
is built (D46, D47), and so is merging saves that lead to the same page, with one card per thing
(D48, D49, D52; `kipple merge`). Licence: AGPL-3.0 (D50). "Going online" is proposed, not
decided (§14 #14).
Last updated 2026-12-16.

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
| CLI / API | Typer CLI (`kipple`), FastAPI |
| Database | Postgres 16 + pgvector via docker-compose (local now, cloud later). All config in `.env` |
| ORM / migrations | SQLAlchemy 2 + Alembic |
| Background jobs | Postgres `jobs` table claimed with `SELECT … FOR UPDATE SKIP LOCKED`. No Redis |
| LLM (Phase 2+) | Anthropic SDK: `claude-haiku-5-5` for per-item summaries/tags; the cluster-brief model is open (D32) |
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
| url | text NULL | the original URL as received; NULL only for a manual note saved without a link (0005, D44) |
| canonical_url | text NULL | output of `canonicalize(url)`; the dedupe key; NULL exactly when url is |
| title | text NULL | |
| saved_at | timestamptz NOT NULL | when the user saved it (source timestamp if known, else capture time) |
| raw_content | text NULL | source-provided content (Claude chat transcript), else the text the worker fetched (article text, video transcript, post text) |
| summary | text NULL | Phase 2: Haiku's 3 lines, newline-separated |
| tags | text[] NOT NULL DEFAULT '{}' | Phase 2: 3–6 lowercase hyphenated topic tags; GIN-indexed |
| est_minutes | integer NULL, CHECK ≥ 0 | Phase 2: video length when known (D26), else Haiku's estimate; at least 1 |
| status | text NOT NULL DEFAULT `saved`, CHECK in (`saved`,`triaged`,`consumed`,`archived`) | |
| why_saved | text NULL | the user's own note; never written by AI |
| why_saved_guess | text NULL | Phase 2 (0002): Haiku's guess of why it was saved (D25) |
| content_meta | jsonb NOT NULL DEFAULT '{}' | Phase 2 (0002): what the fetcher learned (fetcher, kind, ok, author, duration_seconds, final_url, chars, error, fetched_at) |
| enriched_at | timestamptz NULL | Phase 2 (0002): last successful enrichment |
| entity_id | bigint NOT NULL → entities | |
| created_at / updated_at | timestamptz | row bookkeeping, distinct from saved_at |

Constraints: **UNIQUE (source, canonical_url)**, which makes re-saves idempotent **(default; see §5)**.
`ck_items_url_or_note` (0005): both URL columns are empty together, and only for `manual` items.
A note without a link is a re-save when its title and text are the same as an earlier note's.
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

UNIQUE (entity_id, model). ANN search uses a per-model partial expression index, created in
migration 0002: `ix_embeddings_bge_small_hnsw USING hnsw ((vector::vector(384)) vector_cosine_ops)
WHERE model = 'BAAI/bge-small-en-v1.5'`. A new embedding model gets its own index in a new
migration. These indexes live only in migrations (Alembic's autogenerate and the schema test
ignore them via `models.include_in_autogenerate`).

What gets embedded (user): title + summary + the first `EMBED_CONTENT_CHARS` (2,000) characters
of content, once per entity, normalized vectors. Re-embedding is skipped when `content_hash`
matches.

### llm_cache (Phase 2, migration 0002)

| Column | Type | Notes |
|---|---|---|
| key | text PK | sha256 of model + params (effort, max_tokens) + both rendered prompts + the output schema |
| model | text NOT NULL | |
| response | jsonb NOT NULL | the validated structured answer |
| input_tokens / output_tokens | int NULL | as billed on the original call |
| created_at | timestamptz | |

"Cache by content hash so re-runs don't re-bill" **(user)**: identical content with identical
prompts is answered from this table; any change to content, prompt files, model or settings is a
new key.

### clusters, cluster_members, briefs (user; columns extended in migration 0003)

- **clusters**: id, label, description (Haiku's one line), method (algorithm + params description),
  embedding_model, centroid vector, join_similarity, created_at, updated_at. The last three data
  columns are set by a full rebuild and frozen until the next one (D36).
- **cluster_members**: (cluster_id → clusters CASCADE, entity_id → entities CASCADE) PK, score (cosine
  similarity to the centroid), added_at (kept across rebuilds while the entity stays in the same
  cluster). `entity_id` is UNIQUE: an entity is in at most one cluster.
- **briefs** (extended in migration 0004): id, cluster_id → clusters (NULL, ON DELETE SET NULL so
  briefs survive re-clustering), cluster_label (the topic's name when written), model, content
  (markdown, what `kipple brief` prints), body (jsonb: overview, key_ideas, agreements,
  disagreements, read_in_full, skip, with item ids), entity_ids (the members it was written from),
  request_key (its `llm_cache` key: the same key again means nothing changed), prompt_version,
  input_tokens, output_tokens, created_at. A rewrite adds a row, so a topic's rows are its version
  history; the newest one is shown.

### events: append-only log (user)

| Column | Type | Notes |
|---|---|---|
| id | bigint PK | |
| occurred_at | timestamptz NOT NULL DEFAULT now() | |
| type | text NOT NULL | snake_case, past tense |
| item_id | bigint NULL | **no FK**, so the log survives deletes and merges |
| entity_id | bigint NULL | **no FK** |
| actor | text NOT NULL | who did it: `api`, `ui`, `mcp`, `import:chrome`, `cli`, `worker`, later `librarian` |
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
| `content_fetched` | the worker fetched content (Phase 2) | content_meta + filled (fields it filled) |
| `fetch_failed` | fetching failed. Usually enrichment continues with URL + title; when `blocked` is true (D33) the item keeps waiting instead | content_meta (with error) + filled, or error, blocked, will_retry |
| `enriched` | Haiku's card was stored | model, prompt_version, cache_hit, input_tokens, output_tokens, content_truncated, est_minutes_from, tags |
| `embedded` | the entity's embedding was created, updated or found unchanged | model, dim, state, chars |
| `enrich_failed` | an enrich job failed (it may be retried) | job_id, attempt, error, will_retry |
| `clusters_rebuilt` | `kipple cluster` saved a full rebuild (Phase 3) | method, embedding_model, clusters, ungrouped (entity ids), kept, removed, naming (calls, tokens, error) |
| `cluster_joined` | `kipple cluster --incremental` placed a new entity | cluster_id, similarity, needed |
| `status_changed` | an item's status changed, e.g. "Mark as done" on the web page (D39) or `mark_status` from Claude Code (D45) | from, to, note (the user's words, MCP only, when given) |
| `brief_generated` | `kipple briefs` saved a topic brief (Phase 4) | brief_id, cluster_id, label, reason (new, grew, asked), model, prompt_version, items, shown, cache_hit, input_tokens, output_tokens, dropped (points left out because they cited no listed item) |
| `entity_merged` | the librarian joined two things that lead to the same page (D48, D52): by the worker after reading a link, or by `kipple merge`. `entity_id` is the survivor, `item_id` the save that was being read (worker only) | merged (the entity that became a tombstone), into, page, items (the saves moved over) |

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
`max_attempts`, then marks the job `failed`; `fail(permanent=True)` marks it failed at once.
`release()` hands a claimed job back without counting the attempt; `requeue_stale()` re-queues
jobs a dead worker left `running` for over 15 minutes; `retry_failed()` re-queues the newest
failed job per dedupe key with a fresh attempt budget.

Worker outcomes (Phase 2, `kipple worker`):

| Outcome | Examples | What happens to the job |
|---|---|---|
| success | | `done` |
| temporary error | rate limit, overload, 5xx, network | re-queued with backoff |
| permanent error | refusal, bad request, unknown model, answer cut off, item deleted | `failed` now; `kipple enrich --retry-failed` re-queues |
| bad or missing credentials | no API key, 401, 403 | released untouched and the worker **stops**, so a bad key can't fail the whole queue |
| the site blocks us (D33) | YouTube `IpBlocked` / `RequestBlocked` / HTTP 429 | released untouched and the worker **stops**; the item keeps waiting and no card is made |
| Ctrl+C mid-job | | released untouched |

Any other fetch failure is not a job failure: enrichment carries on with URL + title.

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
- **(default, D39)** Requests must name a local host (`127.0.0.1`, `localhost` or `API_HOST`);
  anything else gets **400**, which stops DNS rebinding. A browser write sent from another website
  (an `Origin` that isn't this server) gets **403**. Scripts and curl send no `Origin` and are not
  affected. The one exception is the "Save to Kipple" extension (D47): its origin
  (`chrome-extension://` plus an ID in `EXTENSION_IDS`) may write to `POST /api/save` and nothing
  else.

### Saves from the Chrome extension (Phase 6, D46, D47)

`POST /api/save`

```json
{"url": "...", "title": "the tab's title", "note": "optional", "saved_at": "2026-12-14T09:00:00Z",
 "chat": {"uuid": "...", "chat_messages": []}, "page_text": "optional"}
```

- Kipple decides the kind from the canonical link (`extension.classify`): a YouTube video is
  `youtube`, an X post `x`, a claude.ai chat `claude`, any other page `chrome`. So the same video
  from the extension and from Watch Later is one item. Tab titles lose what the site adds ("(3)
  ... - YouTube", "... / X", "... - Claude").
- `chat` (claude.ai only): the conversation as claude.ai's page loads it, trimmed by the extension
  to what the Claude importer reads. It goes through `importers.claude.conversation_to_record`, so
  the item matches one from a data export, and it is saved with `refresh_from_source` (D19): a
  newer copy replaces an older one, whichever way it arrives. When the chat couldn't be loaded,
  `page_text` (the text on screen) is kept instead and `meta.read_from` says `screen`.
- `saved_at` is when the button was pressed (a save may have waited offline); a time in the
  future becomes now. `note` is the user's own words (`why_saved`). Events have actor `extension`
  and `meta.via` = `extension`.
- **201** new, **200** already saved; the answer is `{"item_id", "created", "source", "title",
  "status", "read_from"}`. **422** for anything that isn't a web link, or unknown fields.

### Local web page (D39)

`GET /` serves one page: plain HTML, CSS and JavaScript from `src/backlog_brain/web/`, with no build
step and a strict Content-Security-Policy. It reads and writes only through:

- `GET /api/overview`: totals, topics (number, count, done, minutes left, sources, and `parts`: counts and
  minutes per source and status, so the page can filter its topic tiles without asking again), the
  loose pile (count and the 5 newest) and the waiting pile (queued, title only, not read, sources).
- `GET /api/items?topic=ID | place=loose|waiting, q, source, status=open|done|all, limit, offset`:
  cards. `q` must match every word somewhere in title, summary, note, tags or link (`%` and `_`
  are literal). A topic lists its most central items first; other lists are newest first. Each
  page also returns counts per source (ignoring the source filter), per status (`open`, `done`,
  `all`, ignoring the status filter) and the minutes left to read, for the page's pills and tabs.
- `POST /api/items/{id}/status` with `{"status": "consumed"}`: "Mark as done", and undo. It logs a
  `status_changed` event; setting the status an item already has changes nothing.
- "Save a link" uses `POST /capture` with source `manual`.

Every item is in exactly one place: a topic, "not in a topic yet" (read, in no cluster) or
"waiting to be read" (not ready in the D34 sense). The page never starts the worker: YouTube
batches stay a command (D33).

The look follows the user's own design (D40). Its fonts (Bricolage Grotesque, JetBrains Mono) are
bundled in `web/fonts/` under the SIL Open Font License, with the licence texts beside them, so
the page loads nothing from the internet.

## 7. Importers (user: each idempotent, safe to re-run)

Contract **(default)**: a *parser* is a pure function `path -> Iterator[ImportRecord]` (no DB, no
network). `run_import()` feeds records through the same `capture()` path as the API, in one
transaction per run (all-or-nothing), and prints counts: `created`, `existing`, `updated`
(blanks filled), `skipped` (unsupported/invalid URL). Each run writes one `import_run` event.
Imported items get `enrich` jobs at priority 0.

| Command | Input | Mapping |
|---|---|---|
| `kipple import claude PATH` | Claude data export: `conversations.json`, or the `conversations-000.zip` it arrives in (the export is a manifest plus per-category zips downloaded in a logged-in browser) | One item per conversation, **including empty ones** (D18). url=`https://claude.ai/chat/{uuid}`. raw_content = **conversation only** (D19): user/assistant text; consecutive tool calls collapsed to `[Claude used: Bash x2, Read x1]`; thinking, tool inputs/outputs and system-injected blocks dropped; images and attachments become `[image]` / `[attached: name]` markers. Only the current branch is rendered (`current_leaf_message_uuid`, else the newest leaf). title = name, else an 80-char snippet of the first user message, else `Untitled chat (date)`. saved_at = created_at; updated_at drives refresh (D20). meta: conversation_uuid, messages, branches, tools. Older exports (no blocks, no parent pointers) are supported. Projects: deferred (D21) |
| `kipple import chrome PATH [--folder F]` | Chrome "Export bookmarks" HTML (Netscape format) | url=HREF, title=link text, saved_at=ADD_DATE, meta.folder="Bookmarks bar/AI/Papers". `--folder` matches a contiguous run of folder names, case-insensitive (`Read later` or `Bookmarks bar/Read later`); subfolders included. `javascript:`, `chrome://`, `file:` entries are skipped |
| `kipple import youtube PATH…` | Google Takeout playlist CSV, both layouts: legacy (playlist metadata block, then `Video Id,Time Added`) and current (`Video ID,Playlist Video Creation Timestamp`) | url=`https://www.youtube.com/watch?v=ID`, saved_at=time added, meta.playlist from the metadata block or file name (`Watch later-videos.csv` → "Watch later"). Titles arrive with Phase 2 enrichment |
| `kipple import urls PATH [--source S]` | `.txt` (first URL on each line; `#` comments) or `.csv` (URL column detected by header: url/link/href/tweet url…, else the first URL-looking cell; optional title, text→raw_content, note→why_saved, saved_at/bookmarked_at/date_added columns) | default source `manual`; use `--source x` for X bookmark exports until a real X importer exists |

Chrome **Reading List** is not part of the bookmarks HTML export and needs its own importer later.

## 8. CLI

```
kipple import {claude|chrome|youtube|urls} …
kipple stats                  # counts by source × status, entities, jobs, enriched, embeddings
kipple serve                  # the local page + API on API_HOST:API_PORT (http://127.0.0.1:8000)
kipple worker [--once] [--max-jobs N]   # process enrich jobs (Phase 2)
kipple enrich --item ID       # enrich one item now and print its card (prompt tuning, D27)
kipple enrich --all           # queue every item again (e.g. after editing prompts/, D27)
kipple enrich --retry-failed  # queue failed enrich jobs again (user)
kipple enrich --redo-blocked  # queue again cards made from the title during a block (D41)
kipple cluster [--dry-run] [--min-size N] [--selection eom|leaf] [--umap-dims N]   # full rebuild
kipple cluster --incremental  # only place new entities into existing groups (free, no Claude)
kipple clusters [--items]     # list groups, largest first
```

## 9. Configuration

Everything comes from environment variables or `.env` (see `.env.example`), read in exactly one
place (`backlog_brain.config.Settings`). Phase 1 keys: `POSTGRES_USER`, `POSTGRES_PASSWORD`,
`POSTGRES_DB`, `POSTGRES_PORT` (used by docker-compose), `DATABASE_URL`, `TEST_DATABASE_URL`,
`API_HOST`, `API_PORT`, `LOG_LEVEL`. Phase 2 keys: `ANTHROPIC_API_KEY` (optional when an
`ant auth login` profile exists), `ENRICH_MODEL` (claude-haiku-5-5), `ENRICH_EFFORT` (low),
`ENRICH_MAX_TOKENS` (4096), `ENRICH_MAX_CHARS` (300000), `EMBEDDING_MODEL`
(BAAI/bge-small-en-v1.5), `EMBED_CONTENT_CHARS` (2000), `FETCH_TIMEOUT_SECONDS` (20),
`FETCH_MAX_BYTES` (5000000), `WORKER_POLL_SECONDS` (2), `YOUTUBE_GAP_SECONDS` (30),
`YOUTUBE_PAUSE_EVERY` (10), `YOUTUBE_PAUSE_SECONDS` (600, the maximum), `PROMPTS_DIR` (repo
`prompts/`). Phase 3 keys: `CLUSTER_MIN_SIZE` (4), `CLUSTER_MIN_SAMPLES` (1),
`CLUSTER_SELECTION` (leaf), `CLUSTER_UMAP_DIMS` (0 = off), `CLUSTER_UMAP_NEIGHBORS` (5),
`CLUSTER_SEED` (42). Phase 4 keys: `GROQ_API_KEY`, `BRIEF_MODEL` (openai/gpt-oss-120b),
`BRIEF_EFFORT` (medium), `BRIEF_MAX_TOKENS` (4096), `BRIEF_MAX_ITEMS` (25), `BRIEF_MIN_NEW` (3).
Phase 6 keys: `EXTENSION_IDS` (a JSON list; default: the ID pinned by `extension/manifest.json`).

## 10. Testing

- Pure unit tests: canonicalization (table-driven), parsers (synthetic fixtures in `tests/fixtures/`).
- DB tests (`@pytest.mark.db`) run against a separate `backlog_test` database on the compose
  Postgres. The database is dropped and recreated from migrations at the start of each session
  (upgrade → downgrade → upgrade, so downgrades are tested too), and tables are truncated
  between tests. DB tests are skipped with a clear message if Postgres is unreachable.
- A schema test asserts `models.py` matches the migrated database (no drift).
- No network and no LLM calls in tests. Phase 2 tests use fakes (`tests/fakes.py`): a fake web via
  `httpx2.MockTransport`, a fake transcript source, a fake LLM and a fake embedder.
- The extension's JavaScript is tested with Node's built-in runner (`tests/js/`, run by
  `tests/test_extension_js.py`, skipped without Node), with stand-ins for Chrome's storage, fetch
  and the claude.ai page. A live check in a real Chrome (loading the extension through Chrome's
  debugging pipe, saving to a Kipple on the test database) is manual, not part of pytest.

## 11. Phase 1 scope and done criteria (user)

1. Project scaffold, docker-compose, Alembic migrations for all tables above.
2. URL canonicalization + dedupe with thorough unit tests.
3. `POST /capture`: idempotent, < 100 ms, enqueues an enrich job.
4. CLI importers: Claude export (after sample inspection), Chrome bookmarks HTML (optional
   folder), Google Takeout YouTube playlist CSV, generic `.txt`/`.csv` of URLs.
5. `kipple stats`.

**Done =** `docker compose up`, migrations run, importers work on sample files, tests pass.

Status (2026-11-23): **complete.** 253 tests pass. `POST /capture` measures 12 ms median and
14 ms p95 in-process. Every importer was run end to end against a scratch database (synthetic
fixtures, re-run for idempotency), and `kipple serve` answered real HTTP calls as specified.
The user's real Claude export imported cleanly (4 chats; a second run was a no-op). Real
Chrome/YouTube exports have not been imported yet.
Sample data **(user)**: synthetic Chrome/YouTube fixtures now; real exports go in `samples/`
(gitignored) for the end-to-end run. The Claude importer waits for the user's sample.

## 12. Roadmap

| Phase | Scope | Status |
|---|---|---|
| 1 | Foundation (above) | complete |
| 2 | Enrichment worker (user, D24; details below) | complete; verified live 2026-11-29 |
| 3 | Topic clustering (user, scoped below) | complete; first real run 2026-12-01 (a draft on 56 items; redo once the YouTube backlog is in) |
| 4 | Synthesized briefs per cluster; Groq gpt-oss-120b, free (user, D42; scoped below) | complete; all 9 topics briefed 2026-12-12/13 (D43) |
| 5 | MCP server (official SDK v2), stdio for Claude Code (user, D44; scoped below) | complete 2026-12-13; connected to Claude Code and checked on real data (D45) |
| UI | Local web page: topics, lists, word search, mark as done, save a link (user, D39) | complete 2026-12-07; redesigned 2026-12-08 (D40) |
| 6 | **Librarian (user, D46):** merge saves only when the link is the same; a "Save to Kipple" Chrome extension for every site, claude.ai chats included. Still proposed: stale-item follow-ups, weekly "what I learned" notes (§14 #15) | chosen 2026-12-14; the extension is built (D47) and checked in a real Chrome; merging and one card per thing built 2026-12-16 (D48, D49, D52); the rest is open |
| Online | **Kipple for other people (user idea, 2026-12-13):** hosted, Google login, the page fitted to phones and installable, saving with no effort (a Chrome extension, the phone's share menu, "save this chat" from claude.ai as a connector), pricing. See §14 #14 | proposed; decide after Phase 5 |

### Phases 3–5 as scoped by the user (2026-11-29)

**Phase 3: topic clustering.**
- `kipple cluster` does a full rebuild: UMAP (to ~10 dims), then HDBSCAN over entity embeddings.
- Haiku names each cluster (a short label plus a one-line description) from its top members.
- Incremental mode: a new entity joins the nearest cluster centroid if it is within a threshold;
  otherwise it stays "unclustered" until the next full rebuild.
- Cluster IDs stay stable across rebuilds where membership mostly overlaps (Jaccard match).
- `kipple clusters` lists clusters with counts, sorted by size.
- Tune `min_cluster_size` to the user's data and report the choice and the reasoning. This needs
  a real corpus, so import Chrome/YouTube first.

How it works (`backlog_brain.clustering`):
1. **Load** every live entity with an embedding and real content behind its card (D34).
2. **Group** (pure): unit vectors → optional UMAP → scikit-learn's HDBSCAN.
3. **Match** new groups to saved ones: Jaccard ≥ 0.5 keeps the id (D35).
4. **Name** new, changed or nameless groups: one Haiku call each, from the 12 most central members
   (title, summary, tags), the current name and the names already taken. Prompts are
   `prompts/cluster_*.md`; answers go through `llm_cache`. A naming failure still saves the groups.
5. **Save** in one transaction under an advisory lock. If the saved groups changed meanwhile, or no
   group was found at all, nothing is saved.

Incremental joins compare with the frozen centroids in the original 384 dimensions, never in UMAP
space (D36). Entities the last rebuild left ungrouped are skipped until the next rebuild; their ids
come from the last `clusters_rebuilt` event.

Measured on the user's 56 ready entities (2026-12-01; "steadiness" = adjusted Rand agreement with
the full result when 6 random items are dropped, mean of 15 tries; 1.0 = identical):

| Setting | Groups | Ungrouped | Steadiness |
|---|---|---|---|
| HDBSCAN eom, min size 3–6, no UMAP | 2 (34, 14) | 8 | 0.96 |
| HDBSCAN leaf, min size 3 or 4, no UMAP | 4 (18, 14, 4, 4) | 16 | 0.76 |
| UMAP 10d (5 neighbours) + HDBSCAN leaf, min size 4 | 8 (10 to 4) | 0 | 0.63 |
| UMAP 10d + HDBSCAN eom, min size ≥ 4 | almost always 2 (38, 18) | 0 | not run |

Changing only UMAP's seed gives 0.4–0.8 agreement with itself in leaf mode. So UMAP is built in but
off by default.

Re-measured on 86 ready entities (2026-12-03, 47 of them videos; 8 items dropped per try):

| Setting | Groups | Ungrouped | Steadiness |
|---|---|---|---|
| HDBSCAN eom, min size 3, no UMAP | 5 | 30 | 0.51 |
| HDBSCAN leaf, min size 3, no UMAP | 7 (the 14-item self-improvement group splits) | 40 | 0.78 |
| **HDBSCAN leaf, min size 4, no UMAP** | **6 (19, 16, 5, 5, 4, 4)** | **33** | **0.82** |
| HDBSCAN leaf, min size 5, no UMAP | 4 | 34 | 0.76 |
| UMAP 10d + HDBSCAN leaf, min size 4 / 5 | 12 / 7 | 9 / 0 | 0.55 / 0.64 |
| UMAP 10d + HDBSCAN eom, min size 4 | 9 | 2 | 0.59 |

Re-sorted on 148 ready entities (2026-12-12, after the YouTube backlog was read; previews only, no
steadiness runs):

| Setting | Groups | Ungrouped |
|---|---|---|
| **HDBSCAN leaf, min size 4, no UMAP** | **9 (19, 8, 7, 7, 6, 5, 5, 4, 4)** | **83** |
| HDBSCAN leaf, min size 3, no UMAP | 14 (the extra 5 have 3 items each, one of them a mixed bag) | 72 |

**Phase 4: synthesized briefs per cluster.**
- **Model: Groq's free `openai/gpt-oss-120b`** (user, D42; not Sonnet, D32).
- The model writes one brief per cluster: key ideas, where sources agree or disagree, what's worth
  reading in full (max 3 items, with reasons), and what can be skipped because the summary is
  enough.
- Every claim links back to source items by id/url.
- Regenerate only when a cluster gains ≥3 new members, or on demand.
- Briefs are stored with version history; `kipple brief <cluster>` prints one as markdown.

How it works (`backlog_brain.briefs`, D43):
1. **Plan**: every topic with no brief, or with at least `BRIEF_MIN_NEW` (3) members that are not
   in its latest brief, gets one. `--topic N` rewrites one topic and `--all` every topic on demand,
   but a request whose `llm_cache` key equals the latest brief's (same items, prompts, model and
   settings) is skipped as "unchanged". `--dry-run` only shows the plan.
2. **Prompt**: the topic's name and description, then its `BRIEF_MAX_ITEMS` (25) most typical
   members, numbered [1], [2] ... in score order: title, kind (video and channel, or bookmark and
   site), minutes, summary and tags. Never the full text: Groq's free plan allows 8,000 tokens a
   minute (the largest topic, 19 items, is about 3,800 tokens in). Prompts are
   `prompts/brief_*.md`.
3. **Call** `GroqLLM` (`llm.py`): Groq's OpenAI-compatible chat API over httpx2 with a strict JSON
   schema (`llm.BriefAnswer`), `reasoning_effort` and `include_reasoning: false`, through
   `llm_cache`. A 429 waits as long as Groq's `retry-after` says (plus 1 s), up to 3 tries; a wait
   over 90 s means a daily limit and stops the run, as a missing or refused key does. Other errors
   fail that topic and the run moves on. No fallback to a paid model.
4. **Check**: prompt numbers become item ids; numbers that are not in the list are dropped, and so
   is a point left without any item. At most 6 key ideas, 3 agreements, 3 disagreements, 3 to
   read in full; nothing is both "read" and "skip". No overview or no key idea fails the topic.
5. **Save** under the cluster lock, only if the topic's members did not change meanwhile: a new
   `briefs` row (body with item ids, markdown, members, request key, tokens) and a
   `brief_generated` event.

On the page, a topic's cards are numbered by their place in the topic (`rank`), the same in every
tab, so a brief's "03" is always card 03: it scrolls to the card, or opens the item when the card
is not on screen. The page shows the newest brief, its date, and how many items joined since. It
never calls Groq itself; without a brief it shows the `kipple briefs` command.

First run (2026-12-12): 9 briefs in about 4 minutes with short waits between topics; about
19,400 tokens in and 19,600 out (the model's reasoning counts as output), free.

**Phase 5: MCP server** using the official Python MCP SDK, version 2 (its `MCPServer` class is
the renamed FastMCP) (D44).
- Tools: `add_to_backlog(url?, title?, note)`, `search_backlog(query, source?, status?)` (hybrid:
  pgvector similarity + Postgres full-text), `list_clusters()`, `get_brief(cluster)`,
  `get_item(id)`, `mark_status(id, status, note?)`.
- Runs over stdio, started by Claude Code (the user's only client; no Claude Desktop). Streamable
  HTTP is there for local testing only (127.0.0.1). Using Kipple from claude.ai as a custom
  connector needs it online behind a login, so that waits for the "going online" phase (D44, §14).
- `add_to_backlog` called from a chat with no URL stores the note as a `manual` item, so
  `items.url` may be NULL for manual notes (D44).
- Deliverables include the Claude Code config snippet and a short check command.

How it works (`backlog_brain.mcp_server`, `backlog_brain.search`; D45):
- **Running.** Claude Code starts `uv run kipple mcp` itself (stdio) and keeps it for the
  session; Docker must be running. stdout belongs to the protocol, so nothing else prints to it.
  `kipple mcp --http` serves on 127.0.0.1:8765 for testing; `kipple mcp --check` lists the
  tools, shows the topics and runs one search in-process, then exits.
- **Tools** are thin layers over existing code: `search_backlog` → `search.search()`,
  `list_clusters` → `library.overview()` plus brief dates, `get_brief` → `library.topic_brief()`
  rendered as markdown that cites item ids, `get_item` → the card plus 8,000 characters of text
  per call (`content_from` pages through long ones), `mark_status` → `library.set_status()`
  (`to_do`, `done`, `archived`; an optional note goes into the event only), `add_to_backlog` →
  `capture()` with `actor="mcp"` and API priority. Statuses read "to do", "done", "archived".
  Read-only tools are marked read-only. A dead database gives a plain "start Docker Desktop"
  error. Nothing calls Claude, Groq or the web: a save is queued for the worker.
- **Notes without a link.** `add_to_backlog` without a url needs a title and `content` (what to
  keep, e.g. what the chat covered); `note` is only the user's own words. The note is a manual
  item with no URL; the worker skips fetching and cards it from its text. `content` with a url
  is refused (Kipple reads the page itself).
- **Search.** Two lists of up to 50: by meaning (cosine similarity to the query's embedding, BGE
  query prefix, at least 0.62) and by words (`websearch_to_tsquery` over title, summary, tags
  and the user's note, English stemming). Merged by reciprocal rank fusion (k = 60), then one
  item per entity; filters for source and status (open / done / all). If the model can't load,
  it searches by words only and says so. The model is read from the local cache only, never
  downloaded here.
- **Speed (measured 2026-12-13).** Ready about 10 s after Claude Code starts it. The first
  search then loads the model libraries (about 40 s on this laptop); later searches take about
  0.3 s. Anthropic's SDK is now imported only when Claude is called, which cut startup by 15 s
  and speeds up every `kipple` command.
- **Connecting** (once, from the repo folder; local scope keeps personal paths out of git):

  ```powershell
  claude mcp add kipple --scope local `
    -e "UV_PROJECT_ENVIRONMENT=$env:LOCALAPPDATA\venvs\backlog-brain" -e PYTHONIOENCODING=utf-8 `
    -- "<path to uv.exe>" run --directory "<path to this repo>" kipple mcp
  claude mcp get kipple      # Status: Connected
  ```

### Phase 2: the enrichment worker (user)

Scope as given by the user:
- `kipple worker` processes jobs from the queue with retries and backoff.
- Content fetchers by source: articles via trafilatura; YouTube via youtube-transcript-api, plus
  title/channel from oEmbed; X posts via fxtwitter, then oEmbed, degrading gracefully to URL +
  title if blocked; Claude chats from the imported text.
- Haiku generates a 3-line summary, 3–6 topic tags, est_minutes and a guessed why_saved, as
  structured output, cached by content hash so re-runs don't re-bill.
- Embed summary + title + first ~2k characters of content into `embeddings`.
- Log events for every step. Add `kipple enrich --retry-failed`.
- The prompt templates live in `prompts/` so the user can tune them.

Pipeline per item (`backlog_brain.enrich.enrich_item`), each step its own short transaction and
never holding one during network I/O:
1. **Fetch**, only when the item has no content yet and isn't a Claude chat. It fills
   `raw_content`/`title` only where empty, stores `content_meta`, and logs
   `content_fetched`/`fetch_failed`.
2. **Card**: renders `prompts/enrich_system.md` + `prompts/enrich_user.md` (`$placeholders`),
   cuts content at `ENRICH_MAX_CHARS` and says so in the prompt, calls Haiku through
   `llm_cache`, normalizes tags, applies D26 for video minutes, writes summary / tags /
   est_minutes / why_saved_guess / enriched_at, and logs `enriched`.
3. **Embed** at entity level; skipped when the text is unchanged. Logs `embedded`.

Claude API usage (checked against the SDK docs and the installed `anthropic` 2.14):
`client.messages.parse(model="claude-haiku-5-5", output_format=Enrichment,
output_config={"effort": ENRICH_EFFORT}, max_tokens=ENRICH_MAX_TOKENS, ...)`. Haiku 5.5 runs
adaptive thinking by default, and thinking counts toward `max_tokens` (hence 4096). It rejects
`temperature` and prefill and has no server-side refusal fallback, so a `refusal` stop reason is
handled in code as a permanent job failure. Typed SDK errors map onto the worker outcomes in §4.

Live checks done without an API key (2026-11-29): the article fetcher (Wikipedia), YouTube
(oEmbed + transcript, length from captions) and X (fxtwitter) all worked against public pages,
and the bge-small model loaded and produced normalized 384-d vectors. 301 tests pass.

First real run (2026-11-29, user's API key): `kipple enrich --item 2` produced a sensible card
(2,796 + 214 tokens), and `kipple worker --once` enriched the remaining chats with 0 failures. A
re-run of item 2 was a cache hit. Observation for tuning: an empty chat yields generic tags
("ai-chat, unknown-topic"). Skipping items with neither content nor title is an open question
(§14).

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
| D22 | Claude: render only the current branch (`current_leaf_message_uuid`, else newest leaf); untitled chats get an 80-char first-message snippet, else `Untitled chat (date)`; saved_at = created_at; `.zip` input accepted | default |
| D23 | Git repo on GitHub named **curio** (public; supersedes D5). Only the repo was named that: the code kept `backlog_brain` / the `backlog` command. Commits use the user's normal git identity, with no AI co-author trailer. Name and command changed by D51 | user |
| D24 | Phase 2 = the enrichment worker exactly as specified in §12 | user |
| D25 | Claude's "why saved" guess goes in a separate `why_saved_guess` column; `why_saved` stays the user's own note | user |
| D26 | Video length (est_minutes) from the transcript's last caption, else `lengthSeconds` on the public watch page (oEmbed has no duration); it overrides Haiku's estimate | user |
| D27 | `kipple enrich --item ID` (run one now, print the card) and `--all` (re-queue everything), alongside `--retry-failed` | user |
| D28 | Effort `low`, max_tokens 4096, content cut at 300k characters (stays under Haiku 5.5's 100k-token price step) and marked as cut; all configurable | default |
| D29 | Fetching: generic user agent with no personal details, 20 s timeout, 5 MB cap; fetched text fills `raw_content` only when empty; YouTube transcript prefers English, else the first one offered; PDFs not yet supported; page text under 50 characters doesn't count; authors over 80 characters are discarded | default |
| D30 | One `enrich` job runs fetch → card → embed; the worker stops (instead of failing jobs) on bad credentials; stale running jobs re-queued after 15 min | default |
| D31 | Cache key includes model, params, both rendered prompts and the output schema, so editing `prompts/` re-bills only items that are re-run | default |
| D33 | YouTube pacing and stop-on-block: 30 s between videos, a 10 min pause after every 10, and on the first refusal the worker stops, hands the job back and makes no card. The exact numbers are guesses, since YouTube publishes no limit | user (the approach), default (the numbers) |
| D34 | Only entities with real content behind their card are clustered (title-only cards are left out) | user |
| D35 | A group keeps its old cluster id from Jaccard 0.5 up, measured only among entities that were in a cluster before, so growth alone never changes an id. Unmatched old clusters are deleted (their briefs survive with cluster_id NULL; the event keeps their label and size) | user (Jaccard), default (details) |
| D36 | Incremental join threshold: a new entity must be at least as close to the centroid as the cluster's outermost 10% of members. Leave-one-out on real data: 0 of 40 went to a wrong group and 1 of 16 ungrouped items was pulled in. Joining runs only on `--incremental`, not in the worker | default |
| D37 | Clustering settings: HDBSCAN `leaf`, no UMAP (chosen over `eom` and over UMAP + `leaf` from the measured previews). Min size 3 on 56 items (2026-12-01: 4 groups, 16 ungrouped), changed to **4** on 86 items (2026-12-03: 6 groups, 33 ungrouped; all 4 old ids kept, 5 naming calls). Kept at **4** on 148 items (2026-12-12: 9 groups, 83 ungrouped; 5 old ids kept, 4 new, the 16-item mindset group split into three; 8 naming calls) | user |
| D38 | Jev (TypeSafe's decision model) looked at and not used: it picks from given choices, so it can't find or name groups. Possible later use: placing items into existing groups, if D36's free method turns out poor | user asked; default |
| D39 | Local web page at http://127.0.0.1:8000, served by `kipple serve`: plain HTML/CSS/JS, nothing new to install. Home (topics, loose and waiting piles), topic and filtered lists, word search, "Mark as done" (status `consumed`; undo restores the previous status; `status_changed` event), "Save a link" via `/capture`. Left out: a button that starts the next YouTube batch (stays a command, D33), topic briefs (Phase 4), search by meaning. Claude chats are shown, since the page is local. Mockup approved 2026-12-05, plan approved 2026-12-07 | user (scope), default (host and origin checks, CSP) |
| D40 | Page redesigned to the user's own mockup (final version, 2026-12-08): dark page with one lime accent; "the shelf" on the home page draws one spine per saved thing (in a topic, not in a topic, waiting); a bright tile per topic (the colour follows the topic id, so it never changes; topics are numbered 01, 02 ... by size); topic pages with one progress brick per item, All / To do / Done tabs, numbered tick boxes (with Undo) and an empty box where the Phase 4 brief will go. The home page's source and status filters narrow the topic tiles in place; list pages open on All. The "Read the next 20" button is left out (user's choice): the waiting panel shows the worker command, with a Copy button, only when something is queued. Fonts (Bricolage Grotesque, JetBrains Mono) bundled locally under the SIL OFL | user (design; no button), default (local fonts, colours by id, tabs open on All) |
| D41 | Videos Kipple could not read. (a) Cards made from the title while YouTube was blocking us (23 on 2026-11-30) are re-read: `kipple enrich --redo-blocked` queues items that have no text and a recorded block error (`IpBlocked`, `RequestBlocked`), then `kipple worker --once --max-jobs 20` reads them in a small batch. On 2026-12-11 a batch of 20 went through, and a second batch the same day was refused at the first video: one batch of up to 20 a day. (b) Videos with captions turned off or that are gone (13) are not transcribed (no Gemini, no local speech-to-text): the page shows them as a plain card (title, channel, length, Open) with no summary guessed from the title; the guess stays in the database. A summary from title + description would also be acceptable; not built. Videos only: title-only bookmarks keep their card | user (2026-12-11) |
| D32 | No Sonnet (overrides the brief's "claude-sonnet-5-5 for cluster briefs"). Phase 4 uses Haiku, Gemini free, Groq free or local Phi-3.5, decided when Phase 4 starts | user |
| D42 | Phase 4 briefs use **Groq's free plan with `openai/gpt-oss-120b`** (chosen 2026-12-12 over Haiku). Checked that day: free plan 30 requests/min, 1,000/day, 8,000 tokens/min, 200,000/day; strict JSON-schema output supported; Groq keeps no inputs/outputs by default (logs up to 30 days only for troubleshooting or abuse; Zero Data Retention can be switched on). The Llama models were shut down on 2026-08-16. The key lives in a gitignored file (`*.key.txt`) | user (model), default (details) |
| D43 | Phase 4 as built (plan approved 2026-12-12): briefs are written from the cards only (title, summary, tags), never full text, to fit the free plan; at most the 25 most typical members are sent; `kipple briefs` is run by hand (not by the worker, never from the page); `--topic N` and `--all` rewrite on demand, skipping requests that did not change; a topic page numbers its cards by their place in the topic so a brief's numbers match; on a rate limit it waits as Groq says, and stops at a daily limit or a bad key, with no paid fallback. Prompt wording after reading the first briefs: at most 5 "skip" items, only real disagreements, numbers never written inside sentences. The key moved into `.env` as `GROQ_API_KEY` | user (plan), default (details) |
| D44 | Phase 5 as decided by the user (2026-12-13). Claude Code is the only client (no Claude Desktop): the server runs over stdio on the laptop and Claude Code starts and stops it, so no terminal is needed (Docker must be running). The claude.ai connector waits for the "going online" phase, because claude.ai connects from Anthropic's cloud and Kipple would have to be public behind a login. Built with the official `mcp` SDK v2 (`MCPServer`, the renamed FastMCP), not the separate `fastmcp` package, which adds login helpers we may want when going online. Saved Claude chats may come up in search results. `add_to_backlog` can save a note without a link (`items.url` NULL for manual notes). The worker refuses links that point at the user's own computer or private network (§14 #8) | user |
| D45 | Phase 5 as built (2026-12-13). Search merges two lists (meaning and words) by reciprocal rank fusion (k = 60, 50 candidates each, one item per entity, BGE query prefix); the meaning cutoff is 0.62, measured on the real library (queries about nothing saved peak at 0.60–0.61). `get_item` returns 8,000 characters per call. `mark_status` takes `to_do` / `done` / `archived`; its note is kept in the event only. A note without a link is a re-save when its title and text match an earlier note. The server reads the embedding model from the local cache only and falls back to word search. Anthropic's SDK is imported only when Claude is called (startup 25 s → 10 s). Claude Code is connected at local scope, so personal paths stay out of git. The model is **not** preloaded when the server starts (user, 2026-12-13): the first search after Claude Code starts waits about 40 s, later ones about 0.3 s | default; user (no preload) |
| D46 | Phase 6, the librarian, chosen 2026-12-14. Two saves are merged **only when they have the same link**, never because of a similar title or the same topic. Four bookmarks carry another page's title (§14 #11), so title matching would join different articles. On 2026-12-14 the library had no same-link duplicates (165 items, 165 entities): `capture()` already joins the same canonical link across sources. "Save this chat" from claude.ai, and saving from anywhere else, goes through **one Chrome extension, "Save to Kipple"**, that works on every site (claude.ai, YouTube, X, any page) and sends to Kipple on the laptop: no tunnel and no hosting | user |
| D47 | The extension as approved (2026-12-14) and built. A toolbar button (shortcut Alt+Shift+S) opens a small box with the title and an optional "why I saved it"; right-click offers "Save link to Kipple" and "Save this page to Kipple". Saves wait in the extension's storage while Kipple or Docker is off and are sent by themselves (every minute, and when Chrome starts); a link Kipple refuses (not a web link) is listed, not retried. Installed unpacked from `extension/`, not the Chrome Web Store. Details (default): Manifest V3; it may read a page only when the user clicks (`activeTab`) and talks only to `http://127.0.0.1` (port 8000 fixed in `extension/kipple.js`); its ID is pinned by a public `key` in the manifest so Kipple accepts that one extension (`EXTENSION_IDS`). On claude.ai it loads the chat the way claude.ai's own page does (`/api/organizations/{org}/chat_conversations/{id}`, the user's session), because claude.ai only draws the messages on screen; that address is not an official API and may change, and the text on screen is the fallback. Only what the Claude importer reads leaves the page: never tool outputs, thinking or attached files' text. The title of a chat is its own name (read-only in the box) so a later export matches. Saves need `kipple serve` running | user (plan); default (details) |
| D48 | A short link (bit.ly, t.co) or a redirect counts as **the same link** when the page it opens is already saved, and the two are merged (user, 2026-12-14). Only the worker can tell, because it sees the final address when it reads the page (`content_meta.final_url`). Checked that day: of 167 saved links, 1 redirects (to another address on the same site) and no two end on the same page, so nothing would merge yet | user |
| D49 | What a merge looks like (user, 2026-12-14): the page and Claude Code show **one card per thing** (entity), saying where it was saved from ("Saved from YouTube and Chrome"); the user's notes from every save are kept; marking it done, or to do again, applies to every save of it. Items stay one row per save underneath | user |
| D50 | Licence: **GNU AGPL-3.0** (user, 2026-12-14), so the project is open source and anyone may self-host it, while anyone who runs a changed copy as an online service must publish their changes; the plan is to earn from a hosted version. The SPDX id is `AGPL-3.0-only` (default: later licence versions need a deliberate choice). The fonts keep their own SIL Open Font License | user; default (`-only`) |
| D51 | Renamed **Curio → Kipple**, tagline "Read later, now." (user, 2026-12-14). "Curio" is also a paid Mac notes app by Zengobi, a trademark risk once Kipple is sold. Names checked and dropped that day: Unpile, Tsundoku, Dogear, Lector, Shelve, Backlog Brain, Laterbase, Pith, Yomu, Steep, PileX (a well-known piles medicine), Kipp (a notes app), Now (ServiceNow's registered mark). Kipple is Philip K. Dick's word for the useless things that pile up by themselves. Renamed everywhere users see it: the page, the extension ("Save to Kipple"), the MCP server (`kipple`), the CLI command (`backlog` → `kipple`, superseding D23), the docs and the GitHub repo. Kept on purpose: the Python package `backlog_brain`, the database and Docker names (`backlog`, `backlog-brain`; Docker names the data volume after the project, so renaming it would hide the saved library) | user; default (what is kept) |
| D52 | Merging as built (plan approved by the user, 2026-12-16; `librarian.py`). **Where:** the worker, after it reads a link, joins every thing that leads to the same page (`merge_same_page`); `kipple merge` (`--dry-run` to preview) does the same for what was read before. Free: no AI, no network, only the addresses the worker stored. **Which page a save stands for** (`landing_page`): where its link ended up, unless that ended in an HTTP error, or on a site's front page (also `/en`, `/home`, any query) or a sign-in, consent or paywall page (path words like `login`, `authwall`, `consent`, `subscribe`; hosts like `accounts.`), because dead links and paywalls end there and would glue different articles together; then its own link. **Two short links to the same page merge** even when the page itself was never saved. **The survivor** is the thing saved under the page's own address, else the oldest; the merged entity becomes a tombstone (`merged_into_id`, older tombstones re-pointed), its saves move over, and its embedding and topic move only when the survivor has none. **The card** follows its main save: the oldest one Kipple could read, else the oldest; it gives the title, summary, tags, minutes and kind, and the home page counts and source filters use that kind, so nothing is counted twice. "N saved" counts things. **Status:** a thing is to do while any of its saves is, done when none is to do and one is done; marking it applies to every save, one `status_changed` event per save that changed. Search by Claude filters by the whole thing's status. On 2026-12-16, `kipple merge --dry-run` on the real library found nothing to merge | user (plan); default (details) |

## 14. Open questions

1. **Claude projects**: how should projects map to items? Decide after inspecting a
   `projects-000.zip` from a future export (D21).
2. API auth (bearer token from `.env`) before moving to the cloud.
3. **Resolved (D42, D43).** Phase 4 scope above is a proposal.
4. Should some items (e.g. personal Claude chats) be excluded from being sent to Claude?
   Currently every item is enriched (D24). Briefs also send the cards of a topic's members to
   Groq; on 2026-12-12 no Claude chat was in any topic (only YouTube videos and bookmarks).
5. PDF links: extract text (would need a PDF library), or keep URL + title only?
6. Skip enrichment for items with neither content nor a real title (empty chats, deleted or
   private videos)? They get meaningless cards today (4 videos so far) that could pollute Phase 3.
7. Other LLM providers (local Phi-3.5/Qwen on the user's GPU, Groq, Gemini, OpenRouter) as a
   setting next to Claude: discussed 2026-11-29. Briefs now use Groq (D42, `llm.GroqLLM`); cards
   and topic names stay on Haiku. Moving those too is not decided. `llm.LLM` is the seam.
8. **Resolved (D44).** The worker opens any http(s) link, including localhost and private network addresses. Raised
   2026-11-30 and set aside by the user, because the real data contains none. Revisit before
   Phase 5, when links could arrive from a chat. Since 2026-12-13 every request the worker
   sends, redirects included, is refused when its host is on this computer or a private
   network (`fetchers.refuse_private_addresses`). Known limit: DNS rebinding.
9. **Resolved (D41).** 23 videos enriched on 2026-11-30 from title only, because YouTube blocked
   captions, need to be re-queued once the block clears. The first block cleared after about 70 hours. On 2026-12-03,
   33 videos worked at the D33 pace and the 34th was blocked again (about 67 minutes in), so pace
   alone isn't enough: 44 are still queued. Proposed: a small daily batch with `--max-jobs`.
10. Lost refresh: if a Claude chat is refreshed while its enrich job is already *running*, the
    dedupe key suppresses the new job and the new text isn't enriched. Rare with one user; not fixed.
11. Some Chrome bookmarks carry the previous page's title (4 of 39 so far: items 27, 31, 37, 40). The
    card's summary is right, the stored title is wrong, and it is part of the embedded text. Prefer
    the fetched page's own title? Not decided. Since Phase 4 the wrong titles also show in briefs
    (e.g. two different articles under one title in the agents topic).
12. Should the worker run the incremental join by itself after each enrichment? Not decided (D36).
13. YouTube sometimes serves a caption track in another language: 2 videos (items 120, 128) were
    read from Arabic captions, most likely an auto-translated track, so their cards say
    "Arabic-language". The fetcher takes whatever track it gets. Prefer the original language?
    Not decided.
14. **Going online** (roadmap "Online", raised 2026-12-13; the user will decide after Phase 5).
    Known hard parts: every table needs an owner (a large schema change, best done early);
    YouTube refuses captions to cloud servers even faster than to the laptop, and D33 rules out
    workarounds; per-user AI cost (Haiku cards; Groq's free limits are per key); privacy duties
    (a privacy policy, deleting a user's data, India's DPDP Act). Facts checked that day: iPhones
    can't show an installed web page in the share menu (Android can); YouTube's API has not given
    access to Watch Later since 2016; X charges for its API; claude.ai connectors reach the server
    from Anthropic's cloud, so it must be public, with OAuth or a fixed header (the free plan
    allows one custom connector).
15. **Phase 6 details** (D46, raised 2026-12-14). Decided and built: short links and redirects
    (D48), what a merge looks like (D49), the details (D52). Not decided: are the other proposed librarian jobs
    (stale-item reminders, weekly "what I learned" notes) in? Should `kipple serve` start by
    itself with Windows, so the extension's saves never wait? (The extension itself: D47.)
16. **Outside contributions** (raised 2026-12-14, with D50). As the only author the user can sell
    the code under other terms too; once others' code is merged, that needs their permission. Ask
    contributors to sign a contributor licence agreement (CLA) before the first outside pull
    request? Not decided.
