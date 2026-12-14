"""Minimal INCEpTION AERO remote-API client used to automate the round trip in
integration tests and reproducibility scripts.

Requirements on the INCEpTION side (``settings.properties``)::

    remote-api.enabled=true
    security.default-admin-remote-access=true
    security.default-admin-password={bcrypt}<hash>

Because layers cannot be created through the API, :func:`prepare_project`
creates an empty project, exports it, adds a custom relation layer
(``webanno.custom.Relation`` with feature ``label``, attached to
``NamedEntity``) plus the tag sets of the target schema, and imports the result
as a new project.
"""

from __future__ import annotations

import base64
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any

NE = "de.tudarmstadt.ukp.dkpro.core.api.ner.type.NamedEntity"
REL = "webanno.custom.Relation"


class InceptionClient:
    def __init__(self, url: str, user: str, password: str, timeout: float = 120.0) -> None:
        self.base = url.rstrip("/") + "/api/aero/v1"
        self.url = url.rstrip("/")
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self.timeout = timeout

    def _req(self, method: str, path: str, params: dict[str, Any] | None = None,
             files: dict[str, tuple[str, bytes]] | None = None, raw: bool = False) -> Any:
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        headers = {"Authorization": self.auth}
        data = None
        if files:
            boundary = uuid.uuid4().hex
            buf = io.BytesIO()
            for field, (fname, content) in files.items():
                buf.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
                          f"filename=\"{fname}\"\r\nContent-Type: application/octet-stream\r\n\r\n".encode())
                buf.write(content)
                buf.write(b"\r\n")
            buf.write(f"--{boundary}--\r\n".encode())
            data = buf.getvalue()
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                body = resp.read()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {e.read()[:500]!r}") from e
        if raw:
            return body
        out = json.loads(body) if body else {}
        for m in out.get("messages", []):
            if m.get("level") == "ERROR":
                raise RuntimeError(f"{method} {path}: {m.get('message')}")
        return out.get("body")

    def wait(self, seconds: float = 300) -> None:
        end = time.time() + seconds
        while time.time() < end:
            try:
                self._req("GET", "/projects")
                return
            except (RuntimeError, urllib.error.URLError, OSError, json.JSONDecodeError):
                time.sleep(3)
        raise TimeoutError("INCEpTION remote API not reachable")

    def version(self) -> str | None:
        """INCEpTION version, read from the export of a temporary project."""
        pid = self.create_project(f"version-probe-{uuid.uuid4().hex[:6]}")
        try:
            data = json.loads(zipfile.ZipFile(io.BytesIO(self.export_project(pid))).read("exportedproject.json"))
            return data.get("application_version")
        finally:
            self.delete_project(pid)

    def create_project(self, name: str) -> int:
        return int(self._req("POST", "/projects", {"name": name})["id"])

    def export_project(self, pid: int) -> bytes:
        return self._req("GET", f"/projects/{pid}/export.zip", raw=True)

    def import_project(self, zip_bytes: bytes) -> int:
        return int(self._req("POST", "/projects/import", files={"file": ("project.zip", zip_bytes)})["id"])

    def delete_project(self, pid: int) -> None:
        self._req("DELETE", f"/projects/{pid}")

    def upload_document(self, pid: int, name: str, content: bytes, fmt: str = "xmi") -> int:
        return int(self._req("POST", f"/projects/{pid}/documents", {"name": name, "format": fmt},
                             files={"content": (name, content)})["id"])

    def documents(self, pid: int) -> list[dict[str, Any]]:
        return self._req("GET", f"/projects/{pid}/documents")

    def upload_annotations(self, pid: int, did: int, user: str, content: bytes, fmt: str = "xmi",
                           state: str = "IN-PROGRESS") -> None:
        self._req("POST", f"/projects/{pid}/documents/{did}/annotations/{user}", {"format": fmt, "state": state},
                  files={"content": ("annotations.xmi", content)})

    def export_annotations(self, pid: int, did: int, user: str, fmt: str = "xmi") -> bytes:
        return self._req("GET", f"/projects/{pid}/documents/{did}/annotations/{user}", {"format": fmt}, raw=True)


def _tagset(name: str, tags: list[str]) -> dict[str, Any]:
    return {"name": name, "description": "created by corpus-transfer", "language": None, "create_tag": False,
            "tags": [{"tag_name": t, "tag_description": None} for t in tags]}


def _feature(name: str, ftype: str, tagset: dict | None, ui: str) -> dict[str, Any]:
    return {"curatable": True, "description": None, "enabled": True, "hideUnconstraintFeature": False,
            "include_in_hover": False, "link_mode": "NONE", "link_type_name": None,
            "link_type_role_feature_name": None, "link_type_target_feature_name": None, "multi_value_mode": "NONE",
            "name": name, "rank": 0, "remember": False, "required": False, "tag_set": tagset, "traits": None,
            "type": ftype, "uiName": ui, "visible": True}


def patch_project(zip_bytes: bytes, name: str, span_labels: list[str], relation_labels: list[str]) -> bytes:
    zin = zipfile.ZipFile(io.BytesIO(zip_bytes))
    proj = json.loads(zin.read("exportedproject.json"))
    proj["name"] = proj["slug"] = name
    span_ts = _tagset(f"{name} span labels", span_labels)
    rel_ts = _tagset(f"{name} relation labels", relation_labels)
    proj["tag_sets"] += [span_ts, rel_ts]
    for layer in proj["layers"]:
        if layer["name"] == NE:
            layer["overlap_mode"] = "ANY_OVERLAP"
            layer["anchoring_mode"] = "CHARACTERS"
            for f in layer["features"]:
                if f["name"] == "value":
                    f["tag_set"] = {k: span_ts[k] for k in ("name", "description", "language", "create_tag")} | {"tags": []}
    rel_tag_ref = {k: rel_ts[k] for k in ("name", "description", "language", "create_tag")} | {"tags": []}
    proj["layers"].append({
        "allow_stacking": True, "anchoring_mode": "CHARACTERS", "attach_feature": None, "attach_type": {"name": NE},
        "built_in": False, "cross_sentence": True, "description": "binary relation between named entities",
        "enabled": True, "linked_list_behavior": False, "lock_to_token_offset": False, "multiple_tokens": True,
        "name": REL, "on_click_javascript_action": None, "overlap_mode": "ANY_OVERLAP", "readonly": False,
        "show_hover": True, "traits": None, "type": "relation", "uiName": "Relation", "validation_mode": "ALWAYS",
        "features": [_feature("label", "uima.cas.String", rel_tag_ref, "label"),
                     _feature("Governor", f"rel-source:{NE}", None, "Source"),
                     _feature("Dependent", f"rel-target:{NE}", None, "Target")],
    })
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "exportedproject.json":
                data = json.dumps(proj).encode()
            zout.writestr(item, data)
    return out.getvalue()


def prepare_project(cl: InceptionClient, name: str, span_labels: list[str], relation_labels: list[str]) -> int:
    tmp = cl.create_project(f"{name}-tmpl")
    try:
        patched = patch_project(cl.export_project(tmp), name, span_labels, relation_labels)
    finally:
        cl.delete_project(tmp)
    return cl.import_project(patched)


def roundtrip(package_dir: Path, export_dir: Path, url: str, user: str, password: str,
              span_labels: list[str], relation_labels: list[str], keep: bool = False,
              fmt: str = "xmi") -> dict[str, Any]:
    """Upload every ``*.xmi`` of ``package_dir`` as document + user annotations, export them back."""
    cl = InceptionClient(url, user, password)
    cl.wait()
    name = f"ct-{int(time.time())}"
    pid = prepare_project(cl, name, span_labels, relation_labels)
    export_dir.mkdir(parents=True, exist_ok=True)
    try:
        n = 0
        for f in sorted(package_dir.glob("*.xmi")):
            content = f.read_bytes()
            did = cl.upload_document(pid, f.name, content, fmt)
            cl.upload_annotations(pid, did, user, content, fmt)
            data = cl.export_annotations(pid, did, user, fmt)
            _extract_xmi(data, export_dir, f.stem)
            n += 1
        return {"project": pid, "documents": n}
    finally:
        if not keep:
            cl.delete_project(pid)


def _extract_xmi(data: bytes, out: Path, stem: str) -> None:
    if data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for n in z.namelist():
                if n.endswith(".xmi"):
                    (out / f"{stem}.xmi").write_bytes(z.read(n))
                elif n.lower().endswith("typesystem.xml"):
                    (out / "TypeSystem.xml").write_bytes(z.read(n))
    else:
        (out / f"{stem}.xmi").write_bytes(data)
