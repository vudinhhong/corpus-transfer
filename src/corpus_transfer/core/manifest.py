"""Run manifest: versions and hashes that make a run reproducible."""

from __future__ import annotations

import hashlib
import platform
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .. import __version__


def sha256_path(path: str | Path) -> str:
    """Hash of a file, or of a directory tree (sorted relative paths + contents)."""
    p = Path(path)
    h = hashlib.sha256()
    if p.is_file():
        h.update(p.read_bytes())
        return h.hexdigest()
    for f in sorted(x for x in p.rglob("*") if x.is_file()):
        h.update(f.relative_to(p).as_posix().encode())
        h.update(b"\0")
        h.update(f.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


class RunManifest(BaseModel):
    run_id: str
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    tool: dict[str, str] = Field(default_factory=lambda: {"name": "corpus-transfer", "version": __version__,
                                                          "python": platform.python_version()})
    adapters: dict[str, Any] = Field(default_factory=dict)
    inputs: dict[str, str] = Field(default_factory=dict)  # name -> sha256
    schemas: dict[str, str] = Field(default_factory=dict)
    mapping_sha256: str | None = None
    normalized: dict[str, str] = Field(default_factory=dict)  # canonical corpus hashes
    outputs: dict[str, str] = Field(default_factory=dict)
    counts: dict[str, Any] = Field(default_factory=dict)
    llm_used: bool = False
    verification_level: str = "none"
    target_tool_version: str | None = None

    def save(self, path: str | Path) -> None:
        Path(path).write_text(self.model_dump_json(indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> RunManifest:
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))
