"""HTTP API (docs/SPEC.md §6). Run with `backlog serve`."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from backlog_brain import __version__
from backlog_brain.capture import API_JOB_PRIORITY, CaptureRequest, capture
from backlog_brain.config import Settings, get_settings
from backlog_brain.db import make_engine, make_session_factory
from backlog_brain.models import ItemStatus, Source
from backlog_brain.urls import InvalidURLError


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


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        engine.dispose()

    app = FastAPI(title="backlog-brain", version=__version__, lifespan=lifespan)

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
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=[{"loc": ["body", "url"], "msg": str(exc), "type": "invalid_url"}],
            ) from exc
        if not result.created:
            response.status_code = status.HTTP_200_OK
        return CaptureOut(
            item_id=result.item_id,
            entity_id=result.entity_id,
            canonical_url=result.canonical_url,
            created=result.created,
            status=ItemStatus(result.status),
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

    return app
