"""Prompt templates for enrichment, loaded from the repo's `prompts/` folder (user-tunable).

Templates use `string.Template` syntax (`$name`), so prompts can contain braces/JSON freely.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from string import Template

SYSTEM_FILE = "enrich_system.md"
USER_FILE = "enrich_user.md"


@dataclass(frozen=True, slots=True)
class PromptTemplates:
    system: str
    user: str

    @classmethod
    def load(cls, directory: Path) -> PromptTemplates:
        missing = [n for n in (SYSTEM_FILE, USER_FILE) if not (directory / n).is_file()]
        if missing:
            raise FileNotFoundError(f"missing prompt file(s) in {directory}: {', '.join(missing)}")
        return cls(
            system=(directory / SYSTEM_FILE).read_text(encoding="utf-8").strip(),
            user=(directory / USER_FILE).read_text(encoding="utf-8").strip(),
        )

    @property
    def version(self) -> str:
        """Short fingerprint of both templates, recorded on every `enriched` event."""
        digest = hashlib.sha256(f"{self.system}\x00{self.user}".encode()).hexdigest()
        return digest[:12]

    def render_user(self, **values: str) -> str:
        return Template(self.user).safe_substitute(values)
