"""Minimal Label Studio REST client used to automate the import/export round trip
in integration tests and in the reproducibility scripts.

End users can keep doing this step by hand in the Label Studio UI.
Authentication uses a (legacy) API token: ``Authorization: Token <token>``.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


class LabelStudioClient:
    def __init__(self, url: str, token: str, timeout: float = 60.0) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _req(self, method: str, path: str, body: Any = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Authorization": f"Token {self.token}",
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {e.read()[:500]!r}") from e
        return json.loads(raw) if raw else None

    def wait(self, seconds: float = 180) -> None:
        end = time.time() + seconds
        while time.time() < end:
            try:
                urllib.request.urlopen(self.url + "/health", timeout=5)  # noqa: S310
                return
            except (urllib.error.URLError, OSError):
                time.sleep(2)
        raise TimeoutError(f"Label Studio at {self.url} did not become healthy")

    def version(self) -> str:
        v = self._req("GET", "/api/version")
        return str(v.get("release") or v.get("label-studio-os-package", {}).get("version"))

    def create_project(self, title: str, label_config: str) -> int:
        return int(self._req("POST", "/api/projects", {"title": title, "label_config": label_config})["id"])

    def import_tasks(self, project: int, tasks: list[dict[str, Any]]) -> dict[str, Any]:
        return self._req("POST", f"/api/projects/{project}/import", tasks)

    def export_json(self, project: int) -> list[dict[str, Any]]:
        return self._req("GET", f"/api/projects/{project}/export?exportType=JSON&download_all_tasks=true")

    def delete_project(self, project: int) -> None:
        self._req("DELETE", f"/api/projects/{project}")


def roundtrip(import_file: Path, label_config: Path, export_file: Path, url: str, token: str,
              keep: bool = False) -> dict[str, Any]:
    """Create a project, import ``import_file``, export the full JSON to ``export_file``."""
    cl = LabelStudioClient(url, token)
    cl.wait()
    pid = cl.create_project(f"corpus-transfer {int(time.time())}", label_config.read_text(encoding="utf-8"))
    try:
        info = cl.import_tasks(pid, json.loads(import_file.read_text(encoding="utf-8")))
        exported = cl.export_json(pid)
        export_file.parent.mkdir(parents=True, exist_ok=True)
        export_file.write_text(json.dumps(exported, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"project": pid, "import": info, "tool_version": cl.version(), "tasks": len(exported)}
    finally:
        if not keep:
            cl.delete_project(pid)
