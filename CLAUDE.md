# backlog-brain

Personal knowledge graph over everything saved to read/watch later (Claude chats, X bookmarks,
YouTube Watch Later, Chrome bookmarks, manual captures). It will grow into an agentic librarian.
**The plan, data model and every design decision live in [docs/SPEC.md](docs/SPEC.md).** Read it
before touching the schema, the capture path, the URL rules or an importer.

Standing instruction from the user: **ask before making any decision not covered by the spec.**
Record answers in SPEC §13 (Decisions) and keep §14 (Open questions) current.

Current phase: **Phase 1 (foundation) is complete.** The Claude *projects* import is deferred
(SPEC D21). Phase 2's scope in SPEC §12 is only a proposal: confirm it with the user before
building. Phase 1 makes no LLM calls and no embeddings.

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
uv run backlog serve                       # API on http://127.0.0.1:8000 (OpenAPI UI at /docs)
Invoke-RestMethod -Method Post http://127.0.0.1:8000/capture -ContentType application/json `
  -Body '{"url": "https://youtu.be/dQw4w9WgXcQ", "source": "manual", "note": "why I saved it"}'
uv run backlog import claude samples/claude/conversations.json   # or the conversations-000.zip
uv run backlog import chrome samples/chrome/bookmarks.html --folder "Read later"
uv run backlog import youtube "samples/youtube/Watch later-videos.csv"
uv run backlog import urls samples/x/bookmarks.csv --source x
uv run backlog stats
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
  capture.py     capture(): the ONE write path for a save (API and every importer)
  jobs.py        Postgres job queue: enqueue / claim (FOR UPDATE SKIP LOCKED) / complete / fail
  events.py      record_event(): append-only event log
  stats.py       counts for `backlog stats`
  api.py         FastAPI app factory (POST /capture, GET /healthz)
  cli.py         Typer app `backlog`
  importers/     pure parsers (file -> ImportRecord) + run_import() driver
migrations/      Alembic, hand-written, numbered 0001_, 0002_, ...
tests/           pytest; tests/fixtures/ holds SYNTHETIC sample exports
samples/         real user exports for manual runs (gitignored, private)
```

Write path: `source file -> parser -> ImportRecord -> capture()`, or `POST /capture -> capture()`.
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
- Claude API work (Phase 2+): models `claude-haiku-5-5` (per-item) and `claude-sonnet-5-5`
  (briefs), chosen by the user. Check current SDK docs before writing API code.
