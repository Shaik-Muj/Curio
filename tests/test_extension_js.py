"""Runs the extension's JavaScript tests (tests/js) with Node's built-in test runner."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "extension"


@pytest.fixture(scope="module")
def node() -> str:
    path = shutil.which("node")
    if path is None:
        pytest.skip("Node.js is not installed")
    return path


def test_extension_js(node: str) -> None:
    run = subprocess.run(
        [node, "--test", str(ROOT / "tests" / "js" / "extension.test.mjs")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize("name", ["background.js", "kipple.js", "popup.js", "queue.js"])
def test_extension_js_parses(node: str, name: str) -> None:
    run = subprocess.run(
        [node, "--check", str(EXTENSION / name)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert run.returncode == 0, run.stderr
