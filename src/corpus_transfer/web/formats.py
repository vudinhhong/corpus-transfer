"""Which formats a user may choose, and how a choice turns into an adapter and options.

Three kinds of format, all named by a *reference* used in forms and stored with
datasets and runs:

``brat``, ``conll``, ...
    built-in adapters (administrators may hide one);
``sys:<key>``
    system definitions made by administrators: a built-in adapter plus fixed
    options (e.g. "CoNLL-2003, tag in column 4");
``my:<key>``
    definitions a user made for themselves; nobody else sees or uses them.

A run copies the resolved adapter name and options into its ``run.json``, so
editing or deleting a definition later never changes what an existing run did.
"""

from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from ..adapters.base import Capabilities, available_formats, get_adapter
from .store import Store

KEY_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,39}")
MAX_OPTION_LEN = 300
MAX_SCHEMA_LEN = 512 * 1024
#: File name a definition's default schema is saved under, per base adapter (the extension matters).
SCHEMA_FILE = {"labelstudio": "labeling_config.xml", "brat": "annotation.conf"}

#: Short titles and families for the built-in adapters (shown in the format picker).
BUILTIN_TITLES = {
    "brat": ("BRAT standoff", "Annotation tools"),
    "labelstudio": ("Label Studio JSON", "Annotation tools"),
    "inception-xmi": ("INCEpTION / UIMA XMI", "Annotation tools"),
    "doccano": ("doccano JSONL", "Annotation tools"),
    "prodigy": ("Prodigy / spaCy JSONL", "Annotation tools"),
    "conll": ("CoNLL / BIO columns", "NLP datasets"),
    "hf-tokens": ("Hugging Face token JSONL", "NLP datasets"),
    "pubannotation": ("PubAnnotation JSON", "Biomedical"),
    "bioc": ("BioC XML", "Biomedical"),
    "json-spans": ("Generic JSON spans", "Configurable"),
}
#: Adapters whose options make sense to customise in a definition (all of them, really; these first).
DEFINABLE_FIRST = ("json-spans", "conll", "hf-tokens", "doccano", "prodigy", "pubannotation", "bioc")


@cache
def builtin_caps(name: str) -> Capabilities:
    return get_adapter(name).capabilities()


def builtin_names() -> list[str]:
    names = list(available_formats())
    order = list(BUILTIN_TITLES)
    return sorted(names, key=lambda n: (order.index(n) if n in order else len(order), n))


@dataclass
class FormatChoice:
    ref: str
    title: str
    group: str               # "Built-in" | "System" | "Mine"
    base: str
    options: dict[str, str] = field(default_factory=dict)
    description: str = ""
    family: str = ""
    enabled: bool = True
    owner_key: str | None = None
    schema_name: str = ""    # the definition's default schema, used when a run gets no schema file
    schema_text: str = ""

    def write_schema(self, folder: Path) -> Path | None:
        """Save the default schema in ``folder``; ``None`` when the definition has none."""
        if not self.schema_text:
            return None
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (self.schema_name or schema_file_name(self.base, self.schema_text))
        path.write_text(self.schema_text, encoding="utf-8")
        return path

    @property
    def caps(self) -> Capabilities:
        return get_adapter(self.base, **self.options).capabilities()

    def as_dict(self) -> dict[str, Any]:
        c = self.caps
        return {"ref": self.ref, "title": self.title, "group": self.group, "base": self.base,
                "options": self.options, "description": self.description or c.description, "family": self.family,
                "enabled": self.enabled, "key": self.owner_key, "input_hint": c.input_hint,
                "schema_hint": c.schema_hint, "read": [f.value for f in c.read], "write": [f.value for f in c.write],
                "offset_unit": c.offset_unit, "has_schema": bool(self.schema_text),
                "schema_name": self.schema_name}


def disabled_builtins(store: Store) -> set[str]:
    return set(store.setting("disabled_builtin_formats", []) or [])


def builtin_choices(store: Store, include_disabled: bool = False) -> list[FormatChoice]:
    off = disabled_builtins(store)
    out = []
    for n in builtin_names():
        title, family = BUILTIN_TITLES.get(n, (n, "Plug-ins"))
        if n in off and not include_disabled:
            continue
        out.append(FormatChoice(ref=n, title=title, group="Built-in", base=n, family=family, enabled=n not in off))
    return out


def _defined(rows: list[dict[str, Any]], prefix: str, group: str) -> list[FormatChoice]:
    out = []
    for r in rows:
        if r["base"] not in available_formats():
            continue  # the adapter was uninstalled; the definition stays but cannot be used
        out.append(FormatChoice(ref=f"{prefix}:{r['key']}", title=r["title"], group=group, base=r["base"],
                                options=dict(r["options"]), description=r["description"],
                                family=BUILTIN_TITLES.get(r["base"], (r["base"], ""))[0], owner_key=r["key"],
                                schema_name=r.get("schema_name") or "", schema_text=r.get("schema_text") or ""))
    return out


def choices(store: Store, user_id: int) -> list[FormatChoice]:
    """Every format this user may pick: built-in, system, then their own."""
    return builtin_choices(store) + _defined(store.formats(0), "sys", "System") + \
        _defined(store.formats(user_id), "my", "Mine")


def resolve(store: Store, user_id: int, ref: str) -> FormatChoice:
    """The format a reference names, for this user only; ``KeyError`` when unknown or not theirs."""
    ref = (ref or "").strip()
    if ref.startswith("sys:") or ref.startswith("my:"):
        prefix, _, key = ref.partition(":")
        row = store.format_def(0 if prefix == "sys" else user_id, key)
        if row is None:
            raise KeyError(f"unknown format {ref!r}")
        found = _defined([row], prefix, "System" if prefix == "sys" else "Mine")
        if not found:
            raise KeyError(f"format {ref!r} needs the adapter {row['base']!r}, which is not installed")
        return found[0]
    if ref in available_formats() and ref not in disabled_builtins(store):
        title, family = BUILTIN_TITLES.get(ref, (ref, "Plug-ins"))
        return FormatChoice(ref=ref, title=title, group="Built-in", base=ref, family=family)
    raise KeyError(f"unknown format {ref!r}")


def title_of(store: Store, user_id: int, ref: str) -> str:
    try:
        return resolve(store, user_id, ref).title
    except KeyError:
        return ref


def clean_definition(key: str, title: str, base: str, options: dict[str, Any]) -> dict[str, str]:
    """Validate a definition; returns the options that differ from the adapter's defaults."""
    if not KEY_RE.fullmatch(key):
        raise ValueError("the key has 2-40 characters: lower-case letters, digits, . _ - (it starts with a letter "
                         "or digit)")
    if not title.strip():
        raise ValueError("give the format a title")
    if base not in available_formats():
        raise ValueError(f"unknown base adapter {base!r}")
    caps = builtin_caps(base)
    cleaned: dict[str, str] = {}
    for k, v in options.items():
        if k not in caps.options:
            raise ValueError(f"{base} has no option {k!r}")
        v = str(v).strip()
        if len(v) > MAX_OPTION_LEN:
            raise ValueError(f"option {k} is too long")
        if v != caps.defaults.get(k, ""):
            cleaned[k] = v
    try:  # the adapter must accept the options (e.g. a valid offset unit)
        get_adapter(base, **cleaned).capabilities()
    except Exception as e:  # noqa: BLE001 - shown to the user
        raise ValueError(f"the options are not valid for {base}: {e}") from e
    return cleaned


def schema_file_name(base: str, text: str, uploaded: str = "") -> str:
    """A file name whose extension the base adapter recognises."""
    if uploaded:
        suffix = "".join(Path(uploaded).suffixes[-1:]).lower()
        if suffix in (".xml", ".json", ".conf", ".txt"):
            return ("schema" if base not in SCHEMA_FILE else Path(SCHEMA_FILE[base]).stem) + suffix
    if base in SCHEMA_FILE:
        return SCHEMA_FILE[base]
    head = text.lstrip()[:1]
    return "schema.json" if head in "{[" and head else ("schema.xml" if head == "<" else "labels.txt")


def clean_schema(base: str, options: dict[str, str], text: str, uploaded: str = "") -> tuple[str, str]:
    """Validate a default schema with the base adapter; returns (file name, text), or ("", "") when empty."""
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return "", ""
    if len(text.encode("utf-8")) > MAX_SCHEMA_LEN:
        raise ValueError("the default schema is larger than 512 KB")
    name = schema_file_name(base, text, uploaded)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / name
        path.write_text(text + "\n", encoding="utf-8")
        try:
            sch = get_adapter(base, **options).read_schema(path, None)
        except Exception as e:  # noqa: BLE001 - shown to the user
            raise ValueError(f"the default schema is not valid for {base}: {e}") from e
    if not (sch.span_types or sch.relation_types or sch.controls.get("open_vocabulary")):
        raise ValueError("the default schema defines no label")
    return name, text + "\n"
