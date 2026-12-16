"""Hugging Face Hub: search datasets and bring them into the dataset library.

Three ways in, tried in this order for each dataset:

1. the dataset viewer API: rows are fetched one page (100 rows) at a time and
   written out as they arrive;
2. the Parquet copy that the Hub keeps on the ``refs/convert/parquet`` branch,
   which still exists for many datasets the viewer no longer reads (those with
   a loading script, e.g. ``eriktks/conll2003``): the files are read over HTTP
   one row group at a time with ``huggingface_hub`` and ``pyarrow``;
3. the repository's own data files (e.g. a ZIP of BioC XML), downloaded with
   ``huggingface_hub`` and then read by one of the built-in formats.

Ways 1 and 2 need a list of tokens and a list of tags per row (the usual NER /
token classification layout); integer tags are written as their class names,
so the result is read by the ``hf-tokens`` format with no options.  Ways 2 and
3 need the optional ``hub`` dependencies.  A loading script is never run.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, BinaryIO

HUB = "https://huggingface.co/api"
VIEWER = "https://datasets-server.huggingface.co"
PAGE = 100  # the most rows the viewer returns per request
SAMPLE = 20  # rows read to check that tokens and tags line up
DATASET_ID = re.compile(r"^[A-Za-z0-9][\w.-]{0,95}(/[\w.-]{1,96})?$")
NAME = re.compile(r"^[\w.-]{1,128}$")
TOKEN_FIELDS = ("tokens", "words", "token", "sentence")
TAG_FIELDS = ("ner_tags", "tags", "labels", "ner", "fine_ner_tags", "ner_labels")
PARQUET_REV = "refs/convert/parquet"
NOT_DATA = (".py", ".md", ".gitattributes", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ipynb", ".lock",
            ".cfg", ".toml", ".yaml", ".yml")


class HubError(Exception):
    """A request to the Hub failed in a way the user should see."""


def check_id(ds: str) -> str:
    if not DATASET_ID.match(ds or "") or ".." in ds:
        raise HubError("not a Hugging Face dataset id (expected owner/name)")
    return ds


def check_name(v: str, what: str) -> str:
    if not NAME.match(v or ""):
        raise HubError(f"invalid {what}")
    return v


def _get(url: str, token: str | None, timeout: float = 30, tries: int = 5) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "corpus-transfer"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    wait = 2.0
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed https hosts
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = json.loads(e.read().decode("utf-8", "replace")).get("error", "")
            except (ValueError, AttributeError):
                pass
            if e.code in (429, 500, 502, 503, 504) and attempt < tries - 1:
                time.sleep(wait)
                wait *= 2
                continue
            if e.code in (401, 403):
                raise HubError("access denied: the dataset is gated or private; accept its terms on "
                               "huggingface.co and add your Hugging Face token in Settings") from e
            if e.code == 404:
                raise HubError(body or "not found on the Hub") from e
            raise HubError(f"Hub answered {e.code}: {body or e.reason}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < tries - 1:
                time.sleep(wait)
                wait *= 2
                continue
            raise HubError(f"cannot reach the Hub: {getattr(e, 'reason', e)}") from e
    raise HubError("the Hub did not answer")


def search(query: str, token: str | None, token_classification: bool = True, limit: int = 20) -> list[dict]:
    q = {"search": query.strip()[:100], "limit": str(limit), "sort": "downloads", "direction": "-1"}
    if token_classification:
        q["filter"] = "task_categories:token-classification"
    out = []
    for d in _get(f"{HUB}/datasets?{urllib.parse.urlencode(q)}", token):
        tags = d.get("tags") or []
        out.append({"id": d["id"], "downloads": d.get("downloads") or 0, "likes": d.get("likes") or 0,
                    "gated": bool(d.get("gated")), "private": bool(d.get("private")),
                    "tasks": [t.split(":", 1)[1] for t in tags if t.startswith(("task_categories:", "task_ids:"))][:4],
                    "languages": [t.split(":", 1)[1] for t in tags if t.startswith("language:")][:6]})
    return out


def _seq(f: dict) -> dict | None:
    """The item type of a list feature, else None."""
    if isinstance(f, list):
        return f[0] if f else None
    if isinstance(f, dict) and f.get("_type") in ("Sequence", "List", "LargeList"):
        return f.get("feature")
    return None


def _fields(features: dict) -> tuple[list[str], list[dict]]:
    """Candidate token fields, and tag fields with their class names (empty when tags are strings)."""
    toks, tags = [], []
    for name, f in features.items():
        item = _seq(f)
        if not isinstance(item, dict):
            continue
        if item.get("_type") == "ClassLabel":
            tags.append({"name": name, "names": item.get("names") or []})
        elif item.get("_type") == "Value" and item.get("dtype") == "string":
            toks.append(name)
            if any(k in name for k in ("tag", "label", "ner")):
                tags.append({"name": name, "names": []})
    toks.sort(key=lambda n: TOKEN_FIELDS.index(n) if n in TOKEN_FIELDS else 99)
    tags.sort(key=lambda t: TAG_FIELDS.index(t["name"]) if t["name"] in TAG_FIELDS else 99)
    return [t for t in toks if t not in {x["name"] for x in tags}], tags


def describe(ds: str, token: str | None, config: str | None = None, via: str | None = None) -> dict[str, Any]:
    """How a dataset can be imported, with its configs, splits and fields (or its data files).

    ``via="files"`` asks for the repository files even when rows could be read.
    """
    check_id(ds)
    if via == "files":
        if not has_hub_library():
            raise HubError("downloading repository files needs the hub extra on the server")
        return _describe_files(ds, token, "files chosen")
    try:
        return _describe_viewer(ds, token, config)
    except HubError as viewer_error:
        if "access denied" in str(viewer_error) or not has_hub_library():
            raise
        reason = str(viewer_error)
    try:
        return _describe_parquet(ds, token, config, reason)
    except HubError:
        pass
    return _describe_files(ds, token, reason)


def _describe_viewer(ds: str, token: str | None, config: str | None) -> dict[str, Any]:
    sp = _get(f"{VIEWER}/splits?{urllib.parse.urlencode({'dataset': ds})}", token)
    configs: dict[str, list[str]] = {}
    for s in sp.get("splits", []):
        configs.setdefault(s["config"], []).append(s["split"])
    if not configs:
        raise HubError("the dataset viewer lists no split for this dataset")
    config = config if config in configs else next(iter(configs))
    info = _get(f"{VIEWER}/info?{urllib.parse.urlencode({'dataset': ds, 'config': config})}", token)
    di = info.get("dataset_info") or {}
    sizes = {k: v.get("num_examples") for k, v in (di.get("splits") or {}).items()}
    toks, tags = _fields(di.get("features") or {})
    mismatch = None
    if toks and tags:
        q = urllib.parse.urlencode({"dataset": ds, "config": config, "split": configs[config][0],
                                    "offset": 0, "length": SAMPLE})
        sample = [r["row"] for r in (_get(f"{VIEWER}/rows?{q}", token).get("rows") or [])]
        kept_t, kept_g = _aligned(sample, toks, tags)
        if not (kept_t and kept_g):
            mismatch = f"{toks[0]} and {tags[0]['name']}"
        toks, tags = kept_t, kept_g
    return {"id": ds, "source": "viewer", "fields": list(di.get("features") or {}), "configs": list(configs),
            "config": config,
            "splits": [{"name": n, "rows": sizes.get(n)} for n in configs[config]],
            "token_fields": toks, "tag_fields": tags, "partial": bool(info.get("partial")),
            "usable": bool(toks and tags), "mismatch": mismatch}


def _aligned(sample: list[dict], toks: list[str], tags: list[dict]) -> tuple[list[str], list[dict]]:
    """Keep the token and tag fields that pair up: one tag per token in every sampled row.

    Two lists of strings are not enough to tell; a list of keywords next to a list of facets
    (ghananlpcommunity/ghana-named-entities) has the right types and nothing to do with tokens.
    """
    def fits(a: str, b: str) -> bool:
        return all(isinstance(r.get(a), list) and isinstance(r.get(b), list) and len(r[a]) == len(r[b])
                   for r in sample)
    if not sample:
        return toks, tags
    ok = {(a, b["name"]) for a in toks for b in tags if fits(a, b["name"])}
    return [a for a in toks if any(x == a for x, _ in ok)], [b for b in tags if any(y == b["name"] for _, y in ok)]


# --- huggingface_hub (Parquet copy and repository files)
def has_hub_library() -> bool:
    try:
        import huggingface_hub  # noqa: F401
        import pyarrow  # noqa: F401
    except ImportError:
        return False
    return True


def _hub_call(fn: Callable[[], Any]) -> Any:
    """Run a huggingface_hub call, turning its errors into messages for the user."""
    from huggingface_hub import errors as E

    try:
        return fn()
    except (E.GatedRepoError, E.DisabledRepoError) as e:
        raise HubError("access denied: the dataset is gated or disabled; accept its terms on huggingface.co "
                       "and add your Hugging Face token in Settings") from e
    except (E.RepositoryNotFoundError, E.RevisionNotFoundError, E.EntryNotFoundError) as e:
        raise HubError("not found on the Hub (or private: add your Hugging Face token in Settings)") from e
    except E.HfHubHTTPError as e:
        raise HubError(f"Hub error: {str(e).splitlines()[0][:300]}") from e
    except OSError as e:
        raise HubError(f"cannot reach the Hub: {e}") from e


def _tree(ds: str, token: str | None, revision: str | None) -> list[tuple[str, int]]:
    from huggingface_hub import HfApi

    api = HfApi(token=token or False)
    items = _hub_call(lambda: list(api.list_repo_tree(ds, repo_type="dataset", revision=revision, recursive=True)))
    return [(f.path, int(getattr(f, "size", 0) or 0)) for f in items if hasattr(f, "size") and f.path]


def _open(ds: str, path: str, token: str | None, revision: str | None = None) -> BinaryIO:
    from huggingface_hub import HfFileSystem

    rev = f"@{urllib.parse.quote(revision, safe='')}" if revision else ""
    fs = HfFileSystem(token=token or False, skip_instance_cache=True)
    return _hub_call(lambda: fs.open(f"datasets/{ds}{rev}/{path}", "rb", block_size=1 << 20))


def parquet_layout(ds: str, token: str | None) -> dict[str, dict[str, list[str]]]:
    """``{config: {split: [parquet paths]}}`` of the Parquet copy."""
    out: dict[str, dict[str, list[str]]] = {}
    for path, _ in _tree(ds, token, PARQUET_REV):
        parts = path.split("/")
        if len(parts) == 3 and parts[2].endswith(".parquet"):
            split = parts[1].removeprefix("partial-")
            out.setdefault(parts[0], {}).setdefault(split, []).append(path)
    for c in out.values():
        for files in c.values():
            files.sort()
    return out


def _parquet_meta(ds: str, path: str, token: str | None) -> tuple[int, dict]:
    import pyarrow.parquet as pq

    with _open(ds, path, token, PARQUET_REV) as fh:
        pf = pq.ParquetFile(fh)
        meta = pf.schema_arrow.metadata or {}
        try:
            feats = json.loads(meta[b"huggingface"])["info"]["features"]
        except (KeyError, ValueError):
            feats = {}
        return pf.metadata.num_rows, feats


def _describe_parquet(ds: str, token: str | None, config: str | None, reason: str) -> dict[str, Any]:
    layout = parquet_layout(ds, token)
    if not layout:
        raise HubError("no Parquet copy")
    config = config if config in layout else next(iter(layout))
    splits, feats = [], {}
    for split, files in layout[config].items():
        rows, f = _parquet_meta(ds, files[0], token)
        feats = feats or f
        splits.append({"name": split, "rows": rows if len(files) == 1 else None})
    splits.sort(key=lambda x: ("train", "validation", "test").index(x["name"])
                if x["name"] in ("train", "validation", "test") else 9)
    toks, tags = _fields(feats)
    return {"id": ds, "source": "parquet", "fields": list(feats), "configs": list(layout), "config": config,
            "splits": splits,
            "token_fields": toks, "tag_fields": tags, "partial": False, "usable": bool(toks and tags),
            "reason": reason}


def data_files(ds: str, token: str | None) -> list[dict[str, Any]]:
    return [{"path": p, "size": n} for p, n in _tree(ds, token, None)
            if not p.lower().endswith(NOT_DATA) and not p.split("/")[-1].startswith(".")]


def _describe_files(ds: str, token: str | None, reason: str) -> dict[str, Any]:
    files = data_files(ds, token)
    scripts = [p for p, _ in _tree(ds, token, None) if p.endswith(".py")]
    if not files:
        raise HubError("the repository holds no data files" + (
            f" (its loading script {scripts[0]} fetches the data from elsewhere; get the data from the "
            "source named in the dataset card and upload it)" if scripts else ""))
    return {"id": ds, "source": "files", "files": files, "reason": reason, "usable": True,
            "can_rows": reason == "files chosen"}


def rows(ds: str, config: str, split: str, token: str | None, start: int = 0) -> Iterator[tuple[int, int, dict]]:
    """``(row index, total rows, row)`` page by page, starting at ``start``."""
    offset, total = start, None
    while total is None or offset < total:
        q = urllib.parse.urlencode({"dataset": ds, "config": config, "split": split,
                                    "offset": offset, "length": PAGE})
        page = _get(f"{VIEWER}/rows?{q}", token)
        total = int(page.get("num_rows_total") or 0)
        got = page.get("rows") or []
        if not got:
            return
        for r in got:
            if r.get("truncated_cells"):
                raise HubError(f"row {r['row_idx']} is too large for the dataset viewer "
                               f"(truncated: {', '.join(r['truncated_cells'])})")
            yield r["row_idx"], total, r["row"]
        offset += len(got)


def _line(split: str, idx: int, toks: Any, tags: Any, tag_names: list[str]) -> str:
    if not isinstance(toks, list) or not isinstance(tags, list):
        raise HubError(f"row {idx}: the tokens and tags fields must be lists")
    if len(toks) != len(tags):
        raise HubError(f"row {idx}: {len(toks)} tokens but {len(tags)} tags; the two fields chosen do not hold "
                       "one tag per token")
    if tag_names:
        try:
            tags = [tag_names[t] if isinstance(t, int) and t >= 0 else "O" for t in tags]
        except IndexError as e:
            raise HubError(f"row {idx}: tag number outside the class names") from e
    return json.dumps({"id": f"{split}-{idx}", "tokens": [str(t) for t in toks],
                       "ner_tags": [str(t) for t in tags]}, ensure_ascii=False) + "\n"


def import_split(ds: str, config: str, split: str, tokens_field: str, tags_field: str, tag_names: list[str],
                 out: Path, token: str | None, limit: int,
                 progress: Callable[[str, float | None], None]) -> int:
    """Stream one split from the dataset viewer into ``out`` (JSONL, string tags); returns the rows written."""
    n = 0
    with out.open("w", encoding="utf-8") as f:
        for idx, total, row in rows(ds, config, split, token):
            f.write(_line(split, idx, row.get(tokens_field), row.get(tags_field), tag_names))
            n += 1
            goal = min(total, limit) if limit else total
            if n % PAGE == 0 or n == goal:
                progress(f"{split}: {n:,} of {goal:,} rows converted", n / goal if goal else None)
            if limit and n >= limit:
                break
    return n


def import_parquet_split(ds: str, files: list[str], split: str, tokens_field: str, tags_field: str,
                         tag_names: list[str], out: Path, token: str | None, limit: int,
                         progress: Callable[[str, float | None], None]) -> int:
    """Read one split of the Parquet copy row group by row group into ``out``; returns the rows written."""
    import pyarrow.parquet as pq

    total = sum(_parquet_meta(ds, p, token)[0] for p in files) if len(files) > 1 else None
    n = 0
    with out.open("w", encoding="utf-8") as f:
        for path in files:
            with _open(ds, path, token, PARQUET_REV) as fh:
                pf = pq.ParquetFile(fh)
                total = total or pf.metadata.num_rows
                goal = min(total, limit) if limit else total
                for batch in pf.iter_batches(batch_size=1000, columns=[tokens_field, tags_field]):
                    cols = batch.to_pydict()
                    for toks, tags in zip(cols[tokens_field], cols[tags_field], strict=True):
                        f.write(_line(split, n, toks, tags, tag_names))
                        n += 1
                        if limit and n >= limit:
                            break
                    progress(f"{split}: {n:,} of {goal:,} rows converted", n / goal if goal else None)
                    if limit and n >= limit:
                        return n
    return n


def download(ds: str, paths: list[str], sizes: dict[str, int], dest: Path, token: str | None,
             progress: Callable[[str, float | None], None]) -> list[Path]:
    """Copy repository files into ``dest`` in 1 MiB chunks, reporting the bytes done."""
    root = dest.resolve()
    total, done, out = sum(sizes[p] for p in paths) or 1, 0, []
    for path in paths:
        target = (dest / path).resolve()
        if root not in target.parents:
            raise HubError(f"unsafe file path: {path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with _open(ds, path, token) as src, target.open("wb") as dst:
            while chunk := src.read(1 << 20):
                dst.write(chunk)
                done += len(chunk)
                progress(f"downloading {path}: {done / 2**20:,.1f} of {total / 2**20:,.1f} MB", min(done / total, 1))
        out.append(target)
    return out
