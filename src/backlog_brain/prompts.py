"""Prompt templates, loaded from the repo's `prompts/` folder (user-tunable).

Each prompt is a pair of files: `<name>_system.md` and `<name>_user.md`.

Templates use `string.Template` syntax (`$name`), so prompts can contain braces/JSON freely.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from string import Template

ENRICH = "enrich"
CLUSTER = "cluster"
BRIEF = "brief"


@dataclass(frozen=True, slots=True)
class PromptTemplates:
    system: str
    user: str

    @classmethod
    def load(cls, directory: Path, name: str = ENRICH) -> PromptTemplates:
        system_file, user_file = f"{name}_system.md", f"{name}_user.md"
        missing = [n for n in (system_file, user_file) if not (directory / n).is_file()]
        if missing:
            raise FileNotFoundError(f"missing prompt file(s) in {directory}: {', '.join(missing)}")
        return cls(
            system=(directory / system_file).read_text(encoding="utf-8").strip(),
            user=(directory / user_file).read_text(encoding="utf-8").strip(),
        )

    @property
    def version(self) -> str:
        """Short fingerprint of both templates, recorded on every `enriched` event."""
        digest = hashlib.sha256(f"{self.system}\x00{self.user}".encode()).hexdigest()
        return digest[:12]

    def render_user(self, **values: str) -> str:
        return Template(self.user).safe_substitute(values)
