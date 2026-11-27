"""`backlog` CLI smoke tests against the test database."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine
from typer.testing import CliRunner

from backlog_brain.cli import app
from backlog_brain.config import get_settings

pytestmark = pytest.mark.db


@pytest.fixture
def runner(db: Engine, db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[CliRunner]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    get_settings.cache_clear()
    yield CliRunner()
    get_settings.cache_clear()


def flat(output: str) -> str:
    """Collapse whitespace so assertions don't depend on rich's line wrapping."""
    return " ".join(output.split())


def table_row(output: str, name: str) -> list[str]:
    for line in output.splitlines():
        cells = [c for c in re.split(r"[\s|│┃]+", line) if c]
        if cells and cells[0] == name:
            return cells[1:]
    raise AssertionError(f"no {name!r} row in:\n{output}")


def test_import_and_stats(runner: CliRunner, fixtures_dir: Path) -> None:
    result = runner.invoke(app, ["import", "chrome", str(fixtures_dir / "chrome_bookmarks.html")])
    assert result.exit_code == 0, result.output
    assert "5 new" in flat(result.output)
    assert "2 skipped" in flat(result.output)

    result = runner.invoke(
        app, ["import", "urls", str(fixtures_dir / "x_bookmarks.csv"), "--source", "x"]
    )
    assert result.exit_code == 0, result.output
    assert "2 new" in flat(result.output)

    result = runner.invoke(app, ["stats"])
    assert result.exit_code == 0, result.output
    # columns: saved, triaged, consumed, archived, total
    assert table_row(result.output, "chrome") == ["5", "0", "0", "0", "5"]
    assert table_row(result.output, "x") == ["2", "0", "0", "0", "2"]
    assert table_row(result.output, "youtube") == ["0", "0", "0", "0", "0"]
    assert table_row(result.output, "total") == ["7", "0", "0", "0", "7"]
    assert "entities: 7" in flat(result.output)
    assert "queued: 7" in flat(result.output)


def test_unknown_chrome_folder_lists_available_folders(
    runner: CliRunner, fixtures_dir: Path
) -> None:
    result = runner.invoke(
        app, ["import", "chrome", str(fixtures_dir / "chrome_bookmarks.html"), "--folder", "Nope"]
    )
    assert result.exit_code == 0, result.output
    assert "No bookmarks under a folder matching 'Nope'" in flat(result.output)
    assert "Bookmarks bar/Read later/Deep" in result.output


def test_bad_youtube_file_exits_nonzero(runner: CliRunner, tmp_path: Path) -> None:
    bad = tmp_path / "bad.csv"
    bad.write_text("nothing,here\n", encoding="utf-8")
    result = runner.invoke(app, ["import", "youtube", str(bad)])
    assert result.exit_code == 1
    assert "Could not parse" in flat(result.output)
