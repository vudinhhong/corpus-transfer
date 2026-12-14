"""Command line interface.

Exit codes: 0 = no blocking issue and no unexpected difference;
1 = blocking issues or differences found; 2 = invalid input / usage error.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer

from . import __version__
from .adapters.base import available_formats, get_adapter
from .core.report import Report

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Convert annotated corpora between annotation tools and verify what survived.")


def _opts(values: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for v in values or []:
        if "=" not in v:
            raise typer.BadParameter(f"expected key=value, got {v!r}")
        k, _, val = v.partition("=")
        out[k.strip()] = val.strip()
    return out


def _summary(rep: Report, run_dir: Path | None = None, as_json: bool = False) -> None:
    s = rep.finalize().summary
    if as_json:
        typer.echo(json.dumps({"run_id": rep.run_id, "verification_level": rep.verification_level, **s},
                              ensure_ascii=False, indent=2))
        return
    typer.echo(f"verification level : {rep.verification_level}")
    typer.echo(f"annotations        : {s['annotations_by_status'] or '-'}")
    typer.echo(f"intended changes   : {s['changes_by_kind'] or '-'}")
    typer.echo(f"issues             : {s['issues_by_code'] or '-'}")
    typer.echo(f"blocking           : {s['blocking']}")
    if run_dir:
        typer.echo(f"report             : {run_dir / 'report.html'}")


def _fail(e: Exception) -> None:
    typer.secho(f"error: {e}", fg="red", err=True)
    raise typer.Exit(2)


@app.command()
def inspect(
    source: Path = typer.Option(..., exists=True, help="source corpus (directory or file)"),
    source_format: str = typer.Option("brat", help="source format"),
    source_schema: Path | None = typer.Option(None, exists=True, help="source schema (e.g. annotation.conf)"),
    target_schema: Path | None = typer.Option(None, exists=True, help="target schema (e.g. Label Studio XML)"),
    target_format: str = typer.Option("labelstudio", help="target format"),
    out: Path = typer.Option(..., help="run directory to create"),
    source_option: list[str] | None = typer.Option(None, "--source-option", "-s", help="adapter option key=value"),
    target_option: list[str] | None = typer.Option(None, "--target-option", "-t", help="adapter option key=value"),
    json_out: bool = typer.Option(False, "--json", help="print summary as JSON"),
) -> None:
    """Read and check the source, read the target schema, write a mapping draft."""
    from .runstore.run import Run

    try:
        _, rep = Run.inspect(out, source, source_format, target_format, target_schema, source_schema,
                             _opts(source_option), _opts(target_option))
    except (ValueError, KeyError, FileNotFoundError) as e:
        _fail(e)
    _summary(rep, out, json_out)
    if not json_out:
        typer.echo(f"mapping draft      : {out / 'mapping.draft.json'} (review, then save as mapping.approved.json)")
    raise typer.Exit(1 if rep.summary["blocking"] else 0)


@app.command()
def suggest(
    run: Path = typer.Option(..., exists=True, file_okay=False, help="run directory"),
    guideline: list[str] | None = typer.Option(None, help="label guideline as id=path.md (repeatable)"),
    llm_base_url: str | None = typer.Option(None, envvar="LLM_BASE_URL", help="OpenAI-compatible endpoint"),
    llm_model: str | None = typer.Option(None, envvar="LLM_MODEL"),
    out: Path | None = typer.Option(None, help="output (default <run>/mapping.suggested.json)"),
) -> None:
    """Draft a mapping with an LLM (optional). Without an endpoint, keeps the deterministic draft."""
    from .assist import suggest_mapping
    from .core.mapping import Mapping
    from .runstore.run import Run, _dump

    r = Run(run)
    draft = Mapping.load(r.p("mapping.draft.json"))
    guides = {k: Path(v) for k, v in _opts(guideline).items()}
    mapping, issues, trace = suggest_mapping(r.source_schema(), r.target_schema(), guides, llm_base_url, llm_model,
                                             draft=draft)
    target = out or r.p("mapping.suggested.json")
    mapping.save(target)
    if trace:
        _dump(r.p("llm_trace.json"), trace)
    for i in issues:
        typer.echo(f"[{i.severity}] {i.message}")
    typer.echo(f"suggested mapping  : {target} (a person must review it before 'convert')")


@app.command()
def convert(
    run: Path = typer.Option(..., exists=True, file_okay=False),
    mapping: Path = typer.Option(..., exists=True, help="approved mapping JSON"),
    draft: bool = typer.Option(False, help="write a draft package even if issues block"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Apply the approved mapping, write the import package and verify it by reading it back."""
    from .runstore.run import Run

    try:
        r = Run(run)
        rep, _ = r.convert(mapping, draft=draft)
    except (ValueError, FileNotFoundError) as e:
        _fail(e)
    _summary(rep, run, json_out)
    if not json_out:
        pkg = rep.stats.get("package")
        typer.echo(("import package     : " if rep.stats.get("official_package") else "DRAFT package      : ") + str(pkg))
    raise typer.Exit(rep.exit_code)


@app.command()
def verify(
    run: Path = typer.Option(..., exists=True, file_okay=False),
    observed: Path = typer.Option(..., exists=True, help="full export from the target tool"),
    tool_version: str | None = typer.Option(None, help="version of the target tool (recorded)"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Compare the export of the target tool with the expected result."""
    from .runstore.run import Run

    try:
        rep = Run(run).verify(observed, tool_version)
    except (ValueError, FileNotFoundError) as e:
        _fail(e)
    _summary(rep, run, json_out)
    raise typer.Exit(rep.exit_code)


@app.command()
def diff(
    a: Path = typer.Option(..., exists=True), a_format: str = typer.Option("brat"),
    b: Path = typer.Option(..., exists=True), b_format: str = typer.Option("brat"),
    a_schema: Path | None = typer.Option(None, exists=True), b_schema: Path | None = typer.Option(None, exists=True),
    mapping: Path | None = typer.Option(None, exists=True, help="mapping applied to A before comparing"),
    a_option: list[str] | None = typer.Option(None, "--a-option"),
    b_option: list[str] | None = typer.Option(None, "--b-option"),
    out: Path | None = typer.Option(None, help="directory for report.json / report.html"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Compare two corpora (any formats), e.g. two versions of a corpus or two annotators."""
    from .api import diff as _diff
    from .api import load

    try:
        ca, ia = load(a, a_format, (a_format, a_schema) if a_schema else None, **_opts(a_option))
        cb, ib = load(b, b_format, (b_format, b_schema) if b_schema else None, **_opts(b_option))
    except (ValueError, KeyError) as e:
        _fail(e)
    rep = _diff(ca, cb, mapping)
    rep.issues = ia + ib + rep.issues
    rep.stats = {"a": str(a), "a_format": a_format, "b": str(b), "b_format": b_format}
    rep.tool_version = __version__
    if out:
        out.mkdir(parents=True, exist_ok=True)
        rep.save(out / "report.json")
        rep.to_html(out / "report.html", title="corpus-transfer diff")
    _summary(rep, out, json_out)
    raise typer.Exit(rep.exit_code)


@app.command()
def roundtrip(
    run: Path = typer.Option(..., exists=True, file_okay=False),
    url: str = typer.Option(..., envvar="TARGET_URL", help="base URL of the target tool"),
    token: str | None = typer.Option(None, envvar="LS_TOKEN", help="Label Studio API token"),
    user: str | None = typer.Option(None, envvar="INCEPTION_USER"),
    password: str | None = typer.Option(None, envvar="INCEPTION_PASSWORD"),
    keep: bool = typer.Option(False, help="keep the temporary project in the tool"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """(Testing/reproduction) import the package into a running tool, export it and verify.

    Uses a throw-away project.  End users can do the same by hand in the tool's UI.
    """
    from .runstore.run import Run

    try:
        _roundtrip(Run(run), url, token, user, password, keep, json_out)
    except typer.Exit:
        raise
    except (RuntimeError, TimeoutError, OSError) as e:
        _fail(e)


def _roundtrip(r, url, token, user, password, keep, json_out) -> None:
    run = r.dir
    pkg = r.p("target")
    if not pkg.exists():
        _fail(FileNotFoundError("no official package in this run (target/ missing); resolve blocking issues first"))
    sch = r.target_schema()
    if r.config.target_format == "labelstudio":
        from .integration.labelstudio import roundtrip as rt

        # the project's config, or the one generated with the package when none was given
        config = Path(r.config.target_schema) if r.config.target_schema else pkg / "labeling_config.xml"
        if not token or not config.exists():
            _fail(ValueError("--token and a labeling config (target schema or generated) are required"))
        info = rt(pkg / "target_import.json", config, r.p("observed_export.json"), url, token, keep)
        observed = r.p("observed_export.json")
    elif r.config.target_format == "inception-xmi":
        from .integration.inception import roundtrip as rt

        if not user or not password:
            _fail(ValueError("--user and --password are required for INCEpTION"))
        info = rt(pkg, r.p("observed_export"), url, user, password, sorted(sch.span_types),
                  sorted(sch.relation_types), keep)
        from .integration.inception import InceptionClient

        info["tool_version"] = InceptionClient(url, user, password).version()
        observed = r.p("observed_export")
    else:
        _fail(ValueError(f"no automated round trip for {r.config.target_format}"))
    rep = r.verify(observed, str(info.get("tool_version")))
    if not json_out:
        typer.echo(f"round trip         : {info}")
    _summary(rep, run, json_out)
    raise typer.Exit(rep.exit_code)


@app.command()
def capabilities(fmt: str | None = typer.Argument(None, help="format name (default: all)")) -> None:
    """Show what each adapter can read and write."""
    names = [fmt] if fmt else sorted(available_formats())
    rows = []
    for n in names:
        try:
            rows.append(get_adapter(n).capabilities().model_dump(mode="json"))
        except Exception as e:  # noqa: BLE001
            rows.append({"format": n, "error": str(e)})
    typer.echo(json.dumps(rows, indent=2, ensure_ascii=False))


@app.command()
def schema(kind: str = typer.Argument("mapping", help="mapping | report")) -> None:
    """Print the JSON Schema of the mapping or report file."""
    from .core.mapping import mapping_json_schema

    if kind == "mapping":
        typer.echo(json.dumps(mapping_json_schema(), indent=2))
    elif kind == "report":
        typer.echo(json.dumps(Report.model_json_schema(), indent=2))
    else:
        _fail(ValueError("kind must be 'mapping' or 'report'"))


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000,
          data: Path = typer.Option(Path("ct-data"), envvar="CT_DATA",
                                    help="directory for accounts, datasets, runs and tasks"),
          runs: Path | None = typer.Option(None, hidden=True, help="deprecated alias of --data"),
          workers: int = typer.Option(2, envvar="CT_WORKERS", help="background task threads (without Redis)"),
          redis: str = typer.Option("", envvar="CT_REDIS_URL",
                                    help="Redis URL: queue tasks for 'corpus-transfer worker' processes"),
          allow_signup: bool = typer.Option(False, envvar="CT_ALLOW_SIGNUP", help="let visitors create accounts")) -> None:
    """Start the multi-user web interface with uvicorn (one process).

    Without Redis, tasks run in background threads of this process.  For production use gunicorn
    (several web workers, ``corpus_transfer.web.asgi:app``) with Redis and 'corpus-transfer worker'.
    """
    try:
        import uvicorn

        from .web.app import create_app
    except ImportError:
        _fail(RuntimeError("the web interface needs: pip install 'corpus-transfer[web]'"))
    data = runs or data
    data.mkdir(parents=True, exist_ok=True)
    web = create_app(data, workers=workers, allow_signup=allow_signup, redis_url=redis)
    if web.state.store.count_users() == 0:
        typer.echo("no account yet: create one with 'corpus-transfer user add NAME --admin "
                   f"--data {data}' or set CT_ADMIN_USER/CT_ADMIN_PASSWORD", err=True)
    if redis:
        typer.echo("tasks are queued in Redis: start 'corpus-transfer worker' to run them", err=True)
    uvicorn.run(web, host=host, port=port, workers=1, proxy_headers=True, forwarded_allow_ips="*")


@app.command()
def worker(data: Path = typer.Option(Path("ct-data"), envvar="CT_DATA", help="data directory of the web server"),
           redis: str = typer.Option(..., envvar="CT_REDIS_URL", help="Redis URL, e.g. redis://localhost:6379/0"),
           concurrency: int = typer.Option(2, "--concurrency", "-c", envvar="CT_WORKER_CONCURRENCY",
                                           help="tasks run at the same time (one child process each)"),
           name: str = typer.Option("", envvar="CT_WORKER_NAME", help="worker name (default: host-pid)")) -> None:
    """Run queued web tasks (inspect, convert, verify, LLM) with heartbeats; stops cleanly on SIGTERM."""
    try:
        from .web.worker import main as worker_main
    except ImportError:
        _fail(RuntimeError("the worker needs: pip install 'corpus-transfer[server]'"))
    data.mkdir(parents=True, exist_ok=True)
    worker_main(str(data), redis, concurrency, name or None)


user_app = typer.Typer(help="Manage web accounts (run on the server).", no_args_is_help=True)
app.add_typer(user_app, name="user")
_DATA_OPT = typer.Option(Path("ct-data"), envvar="CT_DATA", help="data directory of the web server")


def _store(data: Path):
    from .web.store import Store

    return Store(data)


def _ask_password() -> str:
    import os

    return os.environ.get("CT_NEW_PASSWORD") or typer.prompt("password", hide_input=True, confirmation_prompt=True)


@user_app.command("add")
def user_add(name: str, admin: bool = typer.Option(False, "--admin", help="administrator (manages accounts)"),
             data: Path = _DATA_OPT) -> None:
    """Create an account (password from the prompt or CT_NEW_PASSWORD)."""
    try:
        u = _store(data).create_user(name, _ask_password(), admin)
    except ValueError as e:
        _fail(e)
    typer.echo(f"created {'administrator' if u.is_admin else 'user'} {u.username}")


@user_app.command("list")
def user_list(data: Path = _DATA_OPT) -> None:
    """List accounts."""
    for u in _store(data).list_users():
        typer.echo(f"{u.username}\t{'admin' if u.is_admin else 'user'}\t{'disabled' if u.disabled else 'active'}")


@user_app.command("passwd")
def user_passwd(name: str, data: Path = _DATA_OPT) -> None:
    """Set a new password (signs the user out everywhere)."""
    st = _store(data)
    u = st.find_user(name)
    if u is None:
        _fail(ValueError(f"no user {name!r}"))
    try:
        st.set_password(u.id, _ask_password())
    except ValueError as e:
        _fail(e)
    typer.echo(f"password changed for {name}")


@user_app.command("disable")
def user_disable(name: str, enable: bool = typer.Option(False, "--enable", help="enable instead"),
                 data: Path = _DATA_OPT) -> None:
    """Disable (or re-enable) an account."""
    st = _store(data)
    u = st.find_user(name)
    if u is None:
        _fail(ValueError(f"no user {name!r}"))
    st.set_disabled(u.id, not enable)
    typer.echo(f"{name} {'enabled' if enable else 'disabled'}")


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


def main() -> None:  # pragma: no cover
    try:
        app()
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":  # pragma: no cover
    main()
