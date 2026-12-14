"""HTTP API (docs/SPEC.md §6) and the local web page (D39). Run with `kipple serve`."""

from __future__ import annotations

import mimetypes
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from backlog_brain import __version__, extension, library
from backlog_brain.capture import API_JOB_PRIORITY, CaptureRequest, capture
from backlog_brain.config import Settings, get_settings
from backlog_brain.db import make_engine, make_session_factory
from backlog_brain.models import Item, ItemStatus, Source
from backlog_brain.urls import InvalidURLError

WEB_DIR = Path(__file__).parent / "web"
LOCAL_HOSTS = ("127.0.0.1", "localhost")
SAVE_PATH = "/api/save"  # the only write the Chrome extension may make (D47)
# Python only knows .woff2 on some systems; without this the fonts are sent as text/plain
mimetypes.add_type("font/woff2", ".woff2")
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# The page builds everything with DOM calls (no inline script or style), so it can be strict.
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; object-src 'none'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
}


class CaptureIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=1, max_length=8192, examples=["https://youtu.be/dQw4w9WgXcQ"])
    source: Source
    title: str | None = Field(default=None, max_length=2000)
    note: str | None = Field(default=None, max_length=20_000, description="Why you saved it")


class CaptureOut(BaseModel):
    item_id: int
    entity_id: int
    canonical_url: str
    created: bool
    status: ItemStatus


class StatusIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ItemStatus


class ExtensionSaveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=1, max_length=8192)
    title: str | None = Field(default=None, max_length=2000, description="The tab's title")
    note: str | None = Field(default=None, max_length=20_000, description="Why you saved it")
    saved_at: AwareDatetime | None = Field(
        default=None, description="When the button was pressed (a save may wait while offline)"
    )
    chat: dict[str, Any] | None = Field(
        default=None, description="On a claude.ai chat: the conversation, as its page loads it"
    )
    page_text: str | None = Field(
        default=None, max_length=2_000_000, description="A chat's text from the screen"
    )


class ExtensionSaveOut(BaseModel):
    item_id: int
    created: bool
    source: Source
    title: str | None
    status: ItemStatus
    read_from: str | None = Field(description="How a chat was read: claude.ai, screen or none")


def _invalid_url(exc: InvalidURLError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=[{"loc": ["body", "url"], "msg": str(exc), "type": "invalid_url"}],
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    model = settings.embedding_model
    extension_origins = frozenset(f"chrome-extension://{i}" for i in settings.extension_ids)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        engine.dispose()

    app = FastAPI(title="Kipple", version=__version__, lifespan=lifespan)

    @app.middleware("http")
    async def same_origin_writes(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """Refuse writes that a browser sends on behalf of another website.

        Browsers always send `Origin` with a cross-site POST; scripts and curl send none. The
        one exception is the "Save to Kipple" extension, and only for its save address.
        """
        if request.method not in SAFE_METHODS:
            origin = request.headers.get("origin")
            if (
                origin is not None
                and urlsplit(origin).netloc != request.headers.get("host")
                and not (request.url.path == SAVE_PATH and origin in extension_origins)
            ):
                return JSONResponse(
                    {"detail": "Cross-site request refused"}, status.HTTP_403_FORBIDDEN
                )
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"  # always pick up a new version
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    # Answer only to this machine's names, so a web page can't reach the API by pointing its
    # own domain at 127.0.0.1 (DNS rebinding).
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=sorted({*LOCAL_HOSTS, settings.api_host})
    )

    @app.post(
        "/capture",
        response_model=CaptureOut,
        status_code=status.HTTP_201_CREATED,
        responses={200: {"model": CaptureOut, "description": "Already saved (idempotent)"}},
    )
    def capture_endpoint(body: CaptureIn, response: Response) -> CaptureOut:
        """Save a URL. Idempotent per (source, canonical URL); enqueues an `enrich` job."""
        try:
            with session_factory.begin() as session:
                result = capture(
                    session,
                    CaptureRequest(
                        url=body.url, source=body.source, title=body.title, note=body.note
                    ),
                    actor="api",
                    job_priority=API_JOB_PRIORITY,
                    log_repeat=True,
                )
        except InvalidURLError as exc:
            raise _invalid_url(exc) from exc
        if not result.created:
            response.status_code = status.HTTP_200_OK
        assert result.canonical_url is not None  # a save with a link
        return CaptureOut(
            item_id=result.item_id,
            entity_id=result.entity_id,
            canonical_url=result.canonical_url,
            created=result.created,
            status=ItemStatus(result.status),
        )

    @app.post(
        SAVE_PATH,
        response_model=ExtensionSaveOut,
        status_code=status.HTTP_201_CREATED,
        responses={200: {"model": ExtensionSaveOut, "description": "Already saved"}},
    )
    def extension_save(body: ExtensionSaveIn, response: Response) -> ExtensionSaveOut:
        """Save from the "Save to Kipple" extension. Kipple decides the kind from the link."""
        save = extension.ExtensionSave(
            url=body.url,
            title=body.title,
            note=body.note,
            saved_at=body.saved_at,
            chat=body.chat,
            page_text=body.page_text,
        )
        try:
            request, refresh = extension.build_request(save)
            with session_factory.begin() as session:
                result = capture(
                    session,
                    request,
                    actor=extension.ACTOR,
                    job_priority=API_JOB_PRIORITY,
                    log_repeat=True,
                    refresh_from_source=refresh,
                )
                title = session.scalar(select(Item.title).where(Item.id == result.item_id))
        except InvalidURLError as exc:
            raise _invalid_url(exc) from exc
        if not result.created:
            response.status_code = status.HTTP_200_OK
        return ExtensionSaveOut(
            item_id=result.item_id,
            created=result.created,
            source=request.source,
            title=title,
            status=ItemStatus(result.status),
            read_from=request.meta.get("read_from"),
        )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "database unreachable"
            ) from exc
        return {"status": "ok"}

    @app.get("/api/overview", response_model=library.Overview)
    def overview() -> library.Overview:
        """Counts, topics, and the loose and waiting piles for the home page."""
        with session_factory() as session:
            return library.overview(session, model)

    @app.get("/api/items", response_model=library.ItemPage)
    def items(
        topic: int | None = None,
        place: library.Place | None = None,
        q: Annotated[str | None, Query(max_length=200)] = None,
        source: Source | None = None,
        status_filter: Annotated[library.StatusFilter, Query(alias="status")] = "open",
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> library.ItemPage:
        """Item cards, filtered. `topic` is a cluster id; `q` matches every word."""
        with session_factory() as session:
            page = library.list_items(
                session,
                model,
                topic=topic,
                place=place,
                q=q,
                source=str(source) if source else None,
                status=status_filter,
                limit=limit,
                offset=offset,
            )
        if page is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No such topic")
        return page

    @app.post("/api/items/{item_id}/status", response_model=library.Card)
    def set_status(item_id: int, body: StatusIn) -> library.Card:
        """Mark an item done (`consumed`) or back; logs a `status_changed` event."""
        with session_factory.begin() as session:
            card = library.set_status(session, model, item_id, body.status, actor="ui")
        if card is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No such item")
        return card

    @app.get("/", include_in_schema=False)
    def page() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html", headers=PAGE_HEADERS)

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
    return app
