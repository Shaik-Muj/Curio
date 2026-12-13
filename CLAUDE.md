# backlog-brain

Personal knowledge graph over everything saved to read/watch later (Claude chats, X bookmarks,
YouTube Watch Later, Chrome bookmarks, manual captures). It will grow into an agentic librarian.
**The plan, data model and every design decision live in [docs/SPEC.md](docs/SPEC.md).** Read it
before touching the schema, the capture path, the URL rules or an importer.

Standing instruction from the user: **ask before making any decision not covered by the spec.**
Record answers in SPEC §13 (Decisions) and keep §14 (Open questions) current.

Current state: **Phase 2 (enrichment worker) is complete and verified on real data** (SPEC §12,
D24–D31). The user's `ANTHROPIC_API_KEY` is in `.env`. Phase 1 is complete; the Claude
*projects* import is deferred (D21). **Phase 3 (topic clustering) is complete** (D37: re-sorted on 2026-12-12
after the YouTube backlog was read, 9 groups over 148 items). **The local web page is
built** (D39): `backlog serve`, then open http://127.0.0.1:8000. **Phase 4 (topic briefs) is
complete** (D42, D43): Groq's free gpt-oss-120b writes one brief per topic; the user's
`GROQ_API_KEY` is in `.env`. **Phase 5 (MCP server) is complete** (D44, D45): Claude Code starts
`backlog mcp` by itself (registered once at local scope, see SPEC §12). "Going online" (hosting,
Google login, sharing from phone and Chrome, a claude.ai connector, pricing; SPEC §14 #14) is
only proposed: ask before starting it.

## Environment (Windows machine, PowerShell 5.1)

- The repo lives in OneDrive; **the virtualenv does not**. uv uses
  `UV_PROJECT_ENVIRONMENT=%LOCALAPPDATA%\venvs\backlog-brain`. It is preset for VS Code terminals
  (`.vscode/settings.json`) and Claude Code (`.claude/settings.local.json`). In any other shell run
  `$env:UV_PROJECT_ENVIRONMENT = "$env:LOCALAPPDATA\venvs\backlog-brain"` first.
  Never create a `.venv` inside the repo.
- `uv` was installed with pip into Python 3.13 (`%APPDATA%\Python\Python313\Scripts`, on the user
  PATH). uv manages its own Python 3.12 for this project.
- Postgres for this project is the docker-compose service on **127.0.0.1:5433**. Port 5432 belongs
  to an unrelated local PostgreSQL 18 Windows service. Never point the app or tests at it.
- Use `127.0.0.1`, never `localhost`, in database URLs. Here `localhost` tries IPv6 `::1` first,
  and that connection hangs instead of failing over. `make_engine()` sets a 10 s connect timeout
  so a dead DB fails fast.
- PowerShell 5.1 has no `&&`; chain commands with `;`. It also strips double quotes from JSON
  passed to native exes (`curl.exe -d '{"a":1}'` arrives broken). Use `Invoke-RestMethod`, or
  `curl.exe --data-binary "@body.json"`.

## Commands

```powershell
uv sync                                    # install/refresh deps from uv.lock
docker compose up -d                       # Postgres 16 + pgvector on 127.0.0.1:5433
uv run alembic upgrade head                # apply migrations to DATABASE_URL
uv run backlog serve                       # the page at http://127.0.0.1:8000 (API docs at /docs)
Invoke-RestMethod -Method Post http://127.0.0.1:8000/capture -ContentType application/json `
  -Body '{"url": "https://youtu.be/dQw4w9WgXcQ", "source": "manual", "note": "why I saved it"}'
uv run backlog import claude samples/claude/conversations.json   # or the conversations-000.zip
uv run backlog import chrome samples/chrome/bookmarks.html --folder "Read later"
uv run backlog import youtube "samples/youtube/Watch later-videos.csv"
uv run backlog import urls samples/x/bookmarks.csv --source x
uv run backlog stats
uv run backlog worker --once               # enrich everything queued, then exit (needs API key;
                                           # YouTube is paced: ~30 s per video + pauses)
uv run backlog enrich --item 3             # enrich one item now and print its card
uv run backlog enrich --all                # re-queue every item (after editing prompts/)
uv run backlog enrich --retry-failed       # re-queue failed enrich jobs
uv run backlog enrich --redo-blocked       # re-queue cards made from the title during a block
uv run backlog cluster --dry-run           # preview topic groups: free, saves nothing
uv run backlog cluster                     # rebuild and name the groups (Haiku, cached)
uv run backlog cluster --incremental       # place new items into existing groups (free)
uv run backlog clusters --items            # list groups and what is in them
uv run backlog briefs --dry-run            # which topic briefs would be written: free, sends nothing
uv run backlog briefs                      # write missing/out-of-date briefs (Groq free plan)
uv run backlog briefs --topic 4            # rewrite one topic's brief now (--all: every topic)
uv run backlog brief 4                     # print topic 4's latest brief as markdown
uv run backlog mcp --check                 # MCP server: list tools, show topics, run one search
uv run backlog mcp --http                  # MCP over HTTP on 127.0.0.1:8765, for testing only
                                           # (Claude Code itself runs `backlog mcp` over stdio)
claude mcp get curio                       # is Claude Code connected to it?
uv run pytest                              # all tests; DB tests need `docker compose up -d`
uv run pytest -m "not db"                  # pure unit tests only (no Postgres needed)
uv run ruff check .                        # lint (must be clean)
uv run ruff format .                       # format
uv run alembic revision -m "add foo" --rev-id 0002   # new migration: hand-edit the generated file
```

## Architecture

```
src/backlog_brain/
  config.py      Settings (pydantic-settings): the only place that reads env/.env
  db.py          engine + session factory
  models.py      SQLAlchemy 2 ORM models; must match migrations/ (tests/test_schema.py enforces it)
  urls.py        canonicalize(): URL normalization = the dedupe key (pure, no network)
  capture.py     capture(): the ONE write path for a save (API, MCP and every importer); a
                 manual save may be a note without a link (url=None, D44)
  jobs.py        Postgres job queue: enqueue / claim (FOR UPDATE SKIP LOCKED) / complete / fail
  events.py      record_event(): append-only event log
  stats.py       counts for `backlog stats`
  api.py         FastAPI app factory: POST /capture, GET /healthz, the page (GET /, /static) and
                 /api/* for it; only local host names, cross-site browser writes refused (D39)
  library.py     web page read side: overview(), list_items() (+ a topic's brief), set_status()
  web/           the page: index.html, app.css, app.js (plain JS, no build step), fonts/ (OFL)
  cli.py         Typer app `backlog`
  importers/     pure parsers (file -> ImportRecord) + run_import() driver
  fetchers.py    Phase 2: article (trafilatura) / YouTube / X fetchers; degrade, except that a real
                 YouTube block raises FetchBlockedError; Pacer spaces YouTube requests out
  llm.py         AnthropicLLM (Haiku, messages.parse) and GroqLLM (Phase 4, strict JSON schema over
                 httpx2); answer schemas, error classes, llm_cache
  embeddings.py  Phase 2: Embedder interface + lazy sentence-transformers implementation
  prompts.py     Phase 2: loads prompts/*.md ($placeholders)
  enrich.py      Phase 2: enrich_item() pipeline fetch -> card -> embed; build_services()
  worker.py      Phase 2: run_worker() loop over enrich jobs
  clustering.py  Phase 3: find_groups() + match_groups() (pure), rebuild(), join_new(), list_clusters()
  briefs.py      Phase 4: topic_states(), write_briefs() (prompt -> Groq -> check -> save a version)
  search.py      Phase 5: search() by meaning (pgvector) and words (full-text), merged by rank
  mcp_server.py  Phase 5: build_server() with the 6 MCP tools for Claude Code; serve()
prompts/         user-tunable prompt templates (enrich_*.md, cluster_*.md, brief_*.md, README)
migrations/      Alembic, hand-written, numbered 0001_, 0002_, ...
tests/           pytest; tests/fixtures/ holds SYNTHETIC sample exports; tests/fakes.py Phase 2 fakes
samples/         real user exports for manual runs (gitignored, private)
```

Write path: `source file -> parser -> ImportRecord -> capture()`, `POST /capture -> capture()`, or
the MCP tool `add_to_backlog -> capture()`.
`capture()` does canonicalize, entity upsert, item insert (or fill blanks), `captured` event, and
`enrich` job, all in the caller's transaction.

## Conventions

- Python 3.12, full type hints, ruff (line length 100) for lint and format. Keep `ruff check` clean.
- Datetimes are always timezone-aware UTC (`datetime.now(UTC)`); DB columns are `timestamptz`.
- **All saves go through `capture.capture()`.** Don't insert into items/entities/events/jobs ad hoc.
- Re-saves are idempotent: same (source, canonical_url) is the same item. Only fill NULL fields,
  never overwrite, never enqueue a second enrich job. The one exception is Claude chats
  (`refresh_from_source=True`, SPEC D20): a *newer* export replaces title and raw_content and
  re-queues enrichment; user-owned fields (why_saved, status) are never overwritten.
- `events` is append-only (a DB trigger rejects UPDATE/DELETE). Event types are snake_case past
  tense (`captured`, `status_changed`); payloads are JSON objects; `actor` says who did it.
- Background work only via `jobs.enqueue()` with a `dedupe_key`. No threads or Redis.
- Schema changes: a new hand-written Alembic migration plus the matching `models.py` change. Never
  edit an applied migration. Prefer `text` + CHECK over Postgres ENUM. Name constraints/indexes
  per the naming convention in `models.py`.
- URL rules: every canonicalization rule gets a case in `tests/test_urls.py`, and `canonicalize`
  must stay idempotent. `url` stores the original; `canonical_url` is only a dedupe key.
- Importers: parsers are pure (path to records, no DB, no network), tolerate bad rows (skip and
  count, never crash the run), and are safe to re-run. Each run is one transaction plus one
  `import_run` event.
- Config only through `Settings`/`.env`. When adding a setting, update `.env.example` and SPEC §9.
- Tests: no network, no LLM calls. DB tests are marked `@pytest.mark.db` and use the
  `backlog_test` database, which `tests/conftest.py` rebuilds from migrations each session.
- Privacy: real exports stay in `samples/` (gitignored). Never copy real content into
  `tests/fixtures/`; fixtures are synthetic. When inspecting a real export, look at structure
  (keys, types, counts) with text redacted, not at chat contents.
- Docker Desktop on this machine is often closed. If DB tests are all *skipped* with "Postgres not
  reachable", start Docker Desktop. The container restarts by itself.
- Git: remote is https://github.com/Shaik-Muj/Curio (public), default branch `master`. Commit or
  push only when the user asks. **Never add `Co-Authored-By` or any AI-attribution trailer to
  commit messages** (user's explicit preference).
- Claude API work: `claude-haiku-5-5` only (SPEC D32). Phase 4's briefs use Groq's free
  `openai/gpt-oss-120b` (D42). Keep costs visible and small.
  The installed SDK is `anthropic` **2.x** (built on `httpx2`).
  Check current SDK docs before writing API code. All Claude calls go through `llm.py`: structured
  outputs via `messages.parse`, effort via `output_config`, no `temperature`/prefill, refusals
  handled in code (Haiku 5.5 has no server-side fallback), every answer stored in `llm_cache`.
- Network I/O happens only in the worker (fetchers, Claude, model download), never in
  `capture()` or the API request path, and never while a DB transaction is open.
- Prompts are user-owned: wording changes go in `prompts/*.md`, the answer's shape in
  `llm.Enrichment`. Don't hard-code prompt text in Python.
- `why_saved` is only ever the user's own note; AI output goes to `why_saved_guess` (D25).
- YouTube blocks an IP that downloads captions too fast (seen after 20 videos in ~75 s). Keep the
  pacing, never work around a block (no proxies), and check every few items, not every batch.
- Clustering: sklearn and umap are imported lazily (slow). A rebuild never wipes saved groups when it
  finds none. Cluster ids are stable on purpose (D35): don't delete and re-create clusters.
- Briefs (D43): Groq is called only by `backlog briefs`, never by the page or the worker, and with
  cards only (no full text: the free plan allows 8,000 tokens a minute). A rewrite adds a `briefs`
  row; never update or delete old ones. Brief tests patch `briefs.build_brief_llm`, so `.env`'s
  real key is never used in pytest.
- Web page: app.js builds the DOM with `h()` and text nodes, never `innerHTML` (titles and
  summaries come from the web); no inline script or style (the CSP forbids it). The page never
  starts the worker. API tests use `base_url="http://127.0.0.1"` because other host names get 400.
  The look is the user's design (D40): fonts are bundled, never loaded from a CDN; a topic's colour
  comes from its id. Check visual changes with headless-Chrome screenshots, not only tests.
- MCP server (D44, D45): in stdio mode stdout belongs to the protocol, so never print to it.
  Tools are thin layers over library / search / capture: no network and no LLM calls in a tool
  (a save is queued for the worker). The embedding model is read from the local cache only.
  Keep heavy imports lazy (anthropic, torch, sentence-transformers, sklearn): startup must stay
  well under Claude Code's MCP timeout (about 10 s now). MCP tests talk to the server through
  the SDK's in-process `Client(server)` with a fake embedder. A note without a link is a manual
  item whose url and canonical_url are both NULL (`ck_items_url_or_note`).
- Phase 2 tests use the fakes in `tests/fakes.py` (`httpx2.MockTransport` web, FakeLLM,
  FakeEmbedder, FakeTranscripts). Live checks against public pages are fine manually, never in
  pytest.
