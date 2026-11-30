import asyncio
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn

from . import config, github, mirror, mirror_extra, ops, pack, render, spark
from .config import Config
from .models import PackInfo, RepoState

app = typer.Typer(add_completion=False, help="NH Workbench: keep track of many GTNH mod checkouts.")
out = Console()
err = Console(stderr=True)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    root: Annotated[Path | None, typer.Option("--root", help="Folder holding the checkouts.")] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Log every command that is run.")] = False,
) -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream.encoding and stream.encoding.lower().replace("-", "") != "utf8":
            stream.reconfigure(encoding="utf-8", errors="replace")
    moved = config.move_old_dirs()  # the tool was called gtnh-devenv-tools before
    for old, new in moved:
        err.print(f'[dim]Moved "{old}" to "{new}" (gtnh-devenv-tools is now NH Workbench)')
    if moved:
        from . import skill

        skill.refresh_installed()  # an installed skill from before the rename only knows the old name
    try:
        cfg = config.load(root)
    except config.ConfigError as e:
        err.print(f"[bold red]{e}")
        raise typer.Exit(2) from e
    # The UI asks for the folder itself; commands need it up front.
    if not cfg.root.is_dir() and ctx.invoked_subcommand not in (None, "tools", "gui", "web", "mirror"):
        err.print(f'[bold red]Folder with your checkouts not found: "{cfg.root}"')
        err.print(
            f'Pass --root PATH, set root in "{config.config_path()}",'
            " or start nh-workbench without a command to pick it."
        )
        raise typer.Exit(2)
    ctx.obj = cfg

    if ctx.invoked_subcommand is None:
        if verbose:
            config.cache_dir().mkdir(parents=True, exist_ok=True)
            logging.basicConfig(filename=config.cache_dir() / "tui.log", level=logging.DEBUG)
        from .tui import RepoApp

        RepoApp(cfg, root_override=root).run()
    elif verbose:
        logging.basicConfig(stream=sys.stderr, level=logging.DEBUG, format="%(levelname)-7s %(message)s")


async def _each(cfg: Config, label: str, worker: Callable[[Path], Awaitable[RepoState]]) -> list[RepoState]:
    paths = ops.discover(cfg)
    columns = (TextColumn("{task.description}"), BarColumn(), MofNCompleteColumn())
    with Progress(*columns, console=err, transient=True) as progress:
        task = progress.add_task(label, total=len(paths))
        states = await ops.run_all(paths, worker, cfg.concurrency, lambda _: progress.advance(task))
    return sorted(states, key=ops.by_repo)


def _show(states: list[RepoState], shown: list[RepoState] | None = None, info: PackInfo | None = None) -> None:
    out.print(render.repo_table(states if shown is None else shown, release=info.release if info else None))
    out.print()
    if info:
        out.print(render.pack_header(info))
    out.print(render.summary(states))


async def _attach_pack(cfg: Config, states: list[RepoState], refresh: bool = False) -> PackInfo:
    """Load pack data and copy versions and release-branch progress onto the local repos."""
    with err.status("Loading pack data..."):
        info = await pack.load(cfg, force=refresh)
    pack.link_local(info.entries, states)
    branch = pack.release_branch(info.release) if info.release else ""
    await ops.pack_progress(states, branch, cfg.concurrency)
    return info


@app.command()
def reviews(
    team: Annotated[bool, typer.Option("--team", help="Also list requests that reach you through a team.")] = False,
) -> None:
    """Open pull requests waiting on your review."""
    with err.status("Asking GitHub for review requests..."):
        items, error = asyncio.run(github.fetch_reviews(team))
    if error and not items:
        err.print(f"[bold red]Review requests unavailable: {error}")
        raise typer.Exit(1)
    if error:
        err.print(f"[yellow]Team review requests are incomplete: {error}")
    direct = sum(1 for item in items if item.direct)
    out.print(render.reviews_table([i for i in items if team or i.direct], width=max(30, out.width - 90)))
    more = f"{len(items) - direct} more through teams" if team else "--team also lists requests through teams"
    out.print(f"\n[dim]{direct} asked of you · {more}")


@app.command()
def prs(
    ctx: typer.Context,
    mine: Annotated[bool, typer.Option("--mine", help="Your own open PRs.")] = False,
    org: Annotated[bool, typer.Option("--org", help="Every open PR of the org (saved for 30 minutes).")] = False,
    team: Annotated[bool, typer.Option("--team", help="Review requests: also the ones through a team.")] = False,
    max_size: Annotated[int, typer.Option("--max-size", help="Only PRs under this many changed lines.")] = 0,
    sort: Annotated[str, typer.Option("--sort", help="updated, small, large or repo.")] = "updated",
    local: Annotated[bool, typer.Option("--local", help="Only repos checked out here.")] = False,
    in_pack: Annotated[bool, typer.Option("--pack", help="Only pack mods.")] = False,
    unreviewed: Annotated[bool, typer.Option("--unreviewed", help="Only PRs without any review.")] = False,
    stale: Annotated[
        bool, typer.Option("--stale", help=f"Only PRs not updated for {github.STALE_DAYS}+ days.")
    ] = False,
    drafts: Annotated[bool, typer.Option("--drafts", help="With --org: include drafts.")] = False,
    refresh: Annotated[bool, typer.Option("--refresh", help="With --org: search again even if recent.")] = False,
    limit: Annotated[int, typer.Option("--limit", help="Show at most this many, 0 for all.")] = 0,
) -> None:
    """Open pull requests: review requests by default, or yours, or the whole org's; sorted and filtered."""
    cfg: Config = ctx.obj
    if mine and org:
        err.print("[bold red]Pick one of --mine and --org")
        raise typer.Exit(2)
    if sort not in render.PR_SORTS:
        err.print(f"[bold red]Unknown sort {sort!r}, use one of: {', '.join(render.PR_SORTS)}")
        raise typer.Exit(2)
    reviewed: set[str] = set()
    if org:
        found = None if refresh else github.cached_org(cfg.org)
        if found is None or time.time() - found.fetched > github.ORG_MAX_AGE:
            with err.status(f"Searching all open PRs of {cfg.org}, about 20 seconds..."):
                found = asyncio.run(github.fetch_org(cfg.org))
        items, error, reviewed = found.items, found.error, found.reviewed
        if not drafts:
            items = [i for i in items if not i.pr.draft]
    elif mine:
        with err.status("Asking GitHub for your PRs..."):
            items, error = asyncio.run(github.fetch_mine())
    else:
        with err.status("Asking GitHub for review requests..."):
            items, error = asyncio.run(github.fetch_reviews(team))
    if error and not items:
        err.print(f"[bold red]PRs unavailable: {error}")
        raise typer.Exit(1)
    if error:
        err.print(f"[yellow]List may be incomplete: {error}")

    wanted = [f for f, on in (("local", local), ("pack", in_pack), ("unreviewed", unreviewed), ("stale", stale)) if on]
    slugs, pack_slugs = set(), set()
    if local or in_pack:
        states = asyncio.run(_each(cfg, "Scanning", lambda p: ops.scan_repo(cfg, p))) if local else []
        slugs = ops.local_slugs(states)
        if in_pack:
            with err.status("Loading pack data..."):
                info = asyncio.run(pack.load(cfg))
            pack.link_local(info.entries, states)
            pack_slugs = pack.pack_slugs(info.entries)
    if wanted:
        if unreviewed and any(i.pr.reviews is None for i in items):
            err.print("[yellow]Some PRs have no review count yet (older saved search): --refresh gets them")
        items = github.filter_prs(items, wanted, slugs, pack_slugs)
    if max_size:
        items = [i for i in items if i.pr.size < max_size]
    key = render.PR_SORTS[sort][1]
    items = sorted(items, key=key) if key else items
    total = len(items)
    items = items[:limit] if limit else items

    width = max(30, out.width - 90)
    if org:
        rows = (render.org_row(i, "reviewed" if i.pr.url in reviewed else "", width) for i in items)
        out.print(render.pr_table(render.ORG_COLUMNS, rows))
    elif mine:
        out.print(render.pr_table(render.MINE_COLUMNS, (render.mine_row(i, width=width) for i in items)))
    else:
        out.print(render.reviews_table(items, width))
    shown = f"{len(items)} of {total}" if len(items) < total else str(total)
    out.print(f"\n[dim]{shown} PRs")


async def _with_prs(states: list[RepoState]) -> None:
    with err.status("Asking GitHub about branches..."):
        data = await github.fetch_prs(states)
    github.attach(states, data)
    if data.error:
        err.print(f"[yellow]PR status unavailable: {data.error}")


@app.command()
def status(
    ctx: typer.Context,
    off_main: Annotated[bool, typer.Option("--off-main", help="Only repos not on their main branch.")] = False,
    behind: Annotated[bool, typer.Option("--behind", help="Only repos behind their upstream.")] = False,
    dirty: Annotated[bool, typer.Option("--dirty", help="Only repos with uncommitted tracked changes.")] = False,
    group: Annotated[str | None, typer.Option("--group", help="Only this group (gtnh, other, a subfolder).")] = None,
    fetch: Annotated[bool, typer.Option("--fetch", help="Fetch every repo first.")] = False,
    with_pack: Annotated[
        bool, typer.Option("--pack", help="Add the version in the daily and in the latest release.")
    ] = False,
) -> None:
    """One line per repo: branch, working tree state, ahead/behind, last commit."""
    cfg: Config = ctx.obj
    worker = ops.fetch_repo if fetch else ops.scan_repo

    async def collect() -> tuple[list[RepoState], PackInfo | None]:
        states = await _each(cfg, "Fetching" if fetch else "Scanning", lambda p: worker(cfg, p))
        try:
            return states, await _attach_pack(cfg, states) if with_pack else None
        except pack.PackError as e:
            err.print(f"[yellow]Pack data unavailable: {e}")
            return states, None

    states, info = asyncio.run(collect())
    shown = [
        st
        for st in states
        if (not off_main or st.off_main)
        and (not behind or st.is_behind)
        and (not dirty or st.dirty)
        and (not group or st.group.lower() == group.lower())
    ]
    for st in states:
        if st.note and st.note.text == "fetched":
            st.note = None
    _show(states, shown, info)


@app.command()
def fetch(ctx: typer.Context) -> None:
    """Fetch all remotes of every repo (no branch is moved)."""
    cfg: Config = ctx.obj
    states = asyncio.run(_each(cfg, "Fetching", lambda p: ops.fetch_repo(cfg, p)))
    _show(states)
    raise typer.Exit(1 if any(st.note and st.note.kind == "failed" for st in states) else 0)


@app.command()
def pull(
    ctx: typer.Context,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show what would move, based on the last fetch. Touches nothing.")
    ] = False,
) -> None:
    """Fetch, then fast-forward the main branch of every repo where that is safe."""
    cfg: Config = ctx.obj
    label = "Checking" if dry_run else "Pulling"
    states = asyncio.run(_each(cfg, label, lambda p: ops.pull_repo(cfg, p, dry_run)))
    _show(states)
    if dry_run:
        out.print("[dim]Dry run: nothing was fetched or moved, counts are as of the last fetch.")
    raise typer.Exit(1 if any(st.note and st.note.kind == "failed" for st in states) else 0)


@app.command()
def branches(
    ctx: typer.Context,
    cleanup: Annotated[bool, typer.Option("--cleanup", help="Offer to delete branches whose PR is merged.")] = False,
) -> None:
    """Local branches other than main, with the state of their pull request."""
    cfg: Config = ctx.obj

    async def collect() -> tuple[list[RepoState], list, list]:
        states = await _each(cfg, "Scanning", lambda p: ops.scan_repo(cfg, p))
        await _with_prs(states)
        safe, unpushed = await ops.cleanup_candidates(states) if cleanup else ([], [])
        return states, safe, unpushed

    states, safe, unpushed = asyncio.run(collect())
    if not cleanup:
        with_branches = [st for st in states if st.extra_branches]
        out.print(render.branches_table(with_branches, width=max(24, out.width - 130)))
        count = sum(len(st.extra_branches) for st in with_branches)
        out.print(f"\n[dim]{count} branches in {len(with_branches)} repos")
        return

    for st, br, extra in unpushed:
        why = "could not be compared with it" if extra is None else f"has {extra} local commits not in it"
        out.print(f"[yellow]kept[/] {st.name} {br.name}: PR #{br.pr.number} merged, but the branch {why}")
    if not safe:
        out.print("Nothing to clean up.")
        return
    out.print("Merged and fully contained in their PR:")
    for st, br in safe:
        out.print(f"  {st.name} [bold]{br.name}[/] [dim]{br.sha[:10]} PR #{br.pr.number}")
    remotes = ops.orphaned_remotes(safe)
    if remotes:
        out.print("Fork remotes nothing else would track afterwards (removed too):")
        for st, remote in remotes:
            out.print(f"  {st.name} [bold]{remote.name}[/] [dim]{remote.url}")
    if not typer.confirm(f"Delete these {len(safe)} local branches?"):
        raise typer.Exit(0)

    report = asyncio.run(ops.cleanup(safe))
    out.print(f"[green]Deleted {report.branches} branches and {report.remotes} remotes.[/] To undo:")
    for line in report.restore:
        out.print(f"  [dim]{line}", soft_wrap=True)
    for line in report.failed:
        out.print(f"[red]failed[/] {line}")


@app.command(name="to-main")
def to_main(ctx: typer.Context) -> None:
    """Switch repos parked on a merged PR branch back to main, then fast-forward it."""
    cfg: Config = ctx.obj

    async def collect() -> list[RepoState]:
        states = await _each(cfg, "Scanning", lambda p: ops.scan_repo(cfg, p))
        await _with_prs(states)
        return ops.to_main_candidates(states)

    candidates = asyncio.run(collect())
    if not candidates:
        out.print("No repo is parked on a merged branch with a clean working tree.")
        return
    for st in candidates:
        out.print(f"  {st.name} [bold]{st.head}[/] → {st.tracked} [dim]PR #{st.current.pr.number} merged")
    if not typer.confirm(f"Switch these {len(candidates)} repos back to main?"):
        raise typer.Exit(0)

    async def switch() -> list[RepoState]:
        return await ops.run_all(candidates, lambda st: ops.to_main(cfg, st), cfg.concurrency)

    done = asyncio.run(switch())
    out.print(render.repo_table(done))
    out.print("\n[dim]The merged branches are still there: `nh-workbench branches --cleanup` removes them.")
    raise typer.Exit(1 if any(st.note and st.note.kind == "failed" for st in done) else 0)


async def _load_pack(cfg: Config, refresh: bool) -> tuple[PackInfo, list[RepoState]]:
    states = await _each(cfg, "Scanning", lambda p: ops.scan_repo(cfg, p))
    await _with_prs(states)  # canonical names, so renamed repos still match
    return await _attach_pack(cfg, states, refresh), states


@app.command(name="pack")
def pack_command(
    ctx: typer.Context,
    missing: Annotated[bool, typer.Option("--missing", help="Only mods that are not checked out.")] = False,
    refresh: Annotated[
        bool, typer.Option("--refresh", help="Re-download pack data now (otherwise at most once an hour).")
    ] = False,
) -> None:
    """Mods of the current daily and the latest release, and whether you have them checked out."""
    cfg: Config = ctx.obj
    try:
        info, states = asyncio.run(_load_pack(cfg, refresh))
    except pack.PackError as e:
        err.print(f"[bold red]{e}")
        raise typer.Exit(1) from e
    entries = info.entries
    out.print(render.pack_table([e for e in entries if not missing or not e.local], info))
    out.print()
    out.print(render.pack_header(info))
    counts = {s: sum(1 for e in entries if e.status == s) for s in ("cloned", "missing", "closed", "unknown")}
    daily = sum(1 for e in entries if e.version)
    extra = sum(1 for st in states if not st.in_pack)
    out.print(
        f"[dim]{daily} mods in daily, {len(entries) - daily} only in {info.release or 'the release'} · "
        f"{counts['cloned']} cloned · {counts['missing']} missing · {counts['closed']} closed source · "
        f"{counts['unknown']} source unknown · {extra} local repos not in the pack"
    )


@app.command()
def jars(ctx: typer.Context) -> None:
    """Download the jars of closed-source pack mods into _GTNH_Closed_Source under the root."""
    cfg: Config = ctx.obj

    async def work() -> pack.JarReport:
        info = await pack.load(cfg)
        with err.status("Downloading jars..."):
            return await pack.download_closed(info.entries, cfg.root / pack.JAR_FOLDER)

    try:
        report = asyncio.run(work())
    except pack.PackError as e:
        err.print(f"[bold red]{e}")
        raise typer.Exit(1) from e
    for name in report.downloaded:
        out.print(f"[green]downloaded[/] {name}")
    for line in report.failed:
        out.print(f"[red]failed[/] {line}")
    out.print(f"[dim]{report.summary} in {cfg.root / pack.JAR_FOLDER}")
    raise typer.Exit(1 if report.failed else 0)


@app.command()
def clone(
    ctx: typer.Context,
    names: Annotated[list[str], typer.Argument(help="Pack mod or repository names.")],
) -> None:
    """Clone pack mods into the root folder."""
    cfg: Config = ctx.obj

    async def work() -> int:
        entries = (await pack.load(cfg)).entries
        failed = 0
        for name in names:
            entry = pack.find(entries, name)
            if not entry:
                err.print(f"[red]{name}: not a mod of the daily or the latest release")
                failed += 1
                continue
            with err.status(f"Cloning {entry.repo or entry.name}..."):
                res = await pack.clone(entry, cfg.root, cfg.clone_protocol)
            if res.ok:
                out.print(f"[green]cloned[/] {entry.repo}")
            else:
                out.print(f"[red]failed[/] {entry.name}: {res.message}")
                failed += 1
        return failed

    try:
        failed = asyncio.run(work())
    except pack.PackError as e:
        err.print(f"[bold red]{e}")
        raise typer.Exit(1) from e
    raise typer.Exit(1 if failed else 0)


@app.command()
def gui(ctx: typer.Context) -> None:
    """Open the desktop UI (needs the desktop extra: uv sync --extra desktop)."""
    try:
        from . import gui as desktop
    except ImportError as e:
        err.print("[bold red]The desktop UI needs PySide6: uv sync --extra desktop")
        raise typer.Exit(2) from e
    params = ctx.find_root().params
    raise typer.Exit(desktop.run(ctx.obj, params.get("root"), bool(params.get("verbose"))))


@app.command()
def web(
    ctx: typer.Context,
    port: Annotated[int, typer.Option("--port", help="Port to serve on.")] = 8740,
    no_browser: Annotated[bool, typer.Option("--no-browser", help="Do not open the browser.")] = False,
) -> None:
    """Show the UI in a browser tab instead of the terminal (needs the web extra)."""
    try:
        from textual_serve.server import Server
    except ImportError as e:
        err.print("[bold red]The web UI needs textual-serve: uv sync --extra web")
        raise typer.Exit(2) from e
    import shlex
    import subprocess
    import threading
    import webbrowser

    # Each browser tab gets its own copy of the UI, started with this command.
    args = [sys.executable, "-m", "nh_workbench"]
    root = ctx.find_root().params.get("root")
    if root:
        args += ["--root", str(root)]
    command = subprocess.list2cmdline(args) if sys.platform == "win32" else shlex.join(args)
    url = f"http://localhost:{port}"
    out.print(f"NH Workbench is at {url} (Ctrl+C to stop)")
    if not no_browser:
        threading.Timer(1.0, webbrowser.open, [url]).start()
    Server(command, port=port, title="NH Workbench").serve()


tools_app = typer.Typer(help="Tools that do not need the checkouts.", no_args_is_help=True)
spark_app = typer.Typer(
    help="Read spark profiles (spark.lucko.me links) as short text reports, for people and LLMs.",
    no_args_is_help=True,
)
app.add_typer(tools_app, name="tools")
tools_app.add_typer(spark_app, name="spark")

Source = Annotated[str, typer.Argument(help="spark.lucko.me link, its code, or a .sparkprofile file.")]
Method = Annotated[str, typer.Argument(help="Part of Class.method, any case, e.g. makeCrater.")]
ThreadOpt = Annotated[
    str | None, typer.Option("--thread", help="Thread name (part of it); default: the server thread.")
]
WindowOpt = Annotated[
    list[int] | None, typer.Option("--window", help="Only this minute (id from the summary); repeatable.")
]
RefreshOpt = Annotated[bool, typer.Option("--refresh", help="Download again instead of using the saved copy.")]


def _profile(source: str, refresh: bool, loader: Callable = spark.load_profile) -> tuple:
    try:
        return loader(source, refresh)
    except spark.ProfileError as e:
        err.print(f"[bold red]{e}")
        raise typer.Exit(1) from e


def _emit(make: Callable[[], str]) -> None:
    try:
        typer.echo(make())
    except spark.ProfileError as e:
        err.print(f"[bold red]{e}")
        raise typer.Exit(1) from e


@spark_app.command("summary")
def spark_summary(
    source: Source,
    thread: ThreadOpt = None,
    window: WindowOpt = None,
    top: Annotated[int, typer.Option("--top", help="Entries per list.")] = 15,
    min_pct: Annotated[float, typer.Option("--min", help="Hide call paths under this % of the thread.")] = 1.0,
    lines: Annotated[int, typer.Option("--lines", help="Most call path lines.")] = 60,
    refresh: RefreshOpt = False,
) -> None:
    """Server stats, the worst minutes, entities, and where the time goes; for a heap summary, what fills memory."""
    upload, name = _profile(source, refresh, spark.load)
    if isinstance(upload, spark.Heap):
        _emit(lambda: spark.heap_report(upload, name, max(top, 25)))
    else:
        _emit(lambda: spark.summary(upload, name, thread, window, top, min_pct, lines))


@spark_app.command("tree")
def spark_tree(
    source: Source,
    method: Method,
    thread: ThreadOpt = None,
    window: WindowOpt = None,
    min_pct: Annotated[float, typer.Option("--min", help="Hide branches under this % of the thread.")] = 0.5,
    lines: Annotated[int, typer.Option("--lines", help="Most lines.")] = 80,
    refresh: RefreshOpt = False,
) -> None:
    """What a method calls and where its time goes, all its call sites merged."""
    profile, name = _profile(source, refresh)
    _emit(lambda: spark.focus_report(profile, name, method, False, thread, window, min_pct, lines))


@spark_app.command("callers")
def spark_callers(
    source: Source,
    method: Method,
    thread: ThreadOpt = None,
    window: WindowOpt = None,
    min_pct: Annotated[float, typer.Option("--min", help="Hide branches under this % of the thread.")] = 0.5,
    lines: Annotated[int, typer.Option("--lines", help="Most lines.")] = 80,
    refresh: RefreshOpt = False,
) -> None:
    """Who calls a method, weighted by the time spent in it."""
    profile, name = _profile(source, refresh)
    _emit(lambda: spark.focus_report(profile, name, method, True, thread, window, min_pct, lines))


@spark_app.command("compare")
def spark_compare(
    before: Annotated[str, typer.Argument(help="The earlier heap summary: link, code or file.")],
    after: Annotated[str, typer.Argument(help="The later one.")],
    top: Annotated[int, typer.Option("--top", help="Classes listed.")] = 25,
    refresh: RefreshOpt = False,
) -> None:
    """What grew in memory between two heap summaries (/spark heapsummary): the leak suspects."""
    a, a_name = _profile(before, refresh, spark.load_heap)
    b, b_name = _profile(after, refresh, spark.load_heap)
    _emit(lambda: spark.heap_compare(a, a_name, b, b_name, top))


@tools_app.command("install-skill")
def install_skill(
    agent: Annotated[
        str | None,
        typer.Option("--for", help="claude, codex, opencode or all; default: the agents found in your home folder."),
    ] = None,
    dest: Annotated[
        Path | None, typer.Option("--dest", help="Skills folder to install into instead of the agent's own.")
    ] = None,
) -> None:
    """Install the spark-profile skill for Claude Code, Codex and/or OpenCode, to read spark links with this tool."""
    from . import skill

    if agent not in (None, "all", *skill.AGENTS):
        err.print(f"[bold red]--for takes claude, codex, opencode or all, not {agent!r}")
        raise typer.Exit(2)
    agents = list(skill.AGENTS) if agent == "all" else [agent] if agent else skill.detected()
    for name in agents[:1] if dest else agents:
        try:
            folder, checkout = skill.install(dest, name)
        except OSError as e:
            err.print(f"[bold red]Could not install the skill for {skill.AGENTS[name]}: {e}")
            raise typer.Exit(1) from e
        out.print(f"Installed the {skill.SKILL} skill for {skill.AGENTS[name]} in {folder}")
        if not dest and skill.commands_dir(name) and (skill.commands_dir(name) / skill.COMMAND).is_file():
            out.print("  and /spark, to call it on a link or file: /spark https://spark.lucko.me/...")
    if checkout:
        out.print(f"It runs this checkout: {checkout}")
    elif (folder / "checkout.txt").is_file():
        out.print("It keeps running the checkout chosen earlier.")
    else:
        out.print("It runs the published version from GitHub until a checkout is set (the agent asks on first use).")
    out.print("New sessions pick it up.")


mirror_app = typer.Typer(
    help="A read-only copy of every repo of the daily build, on the pack's branches, for reading and searching.",
    no_args_is_help=True,
)
app.add_typer(mirror_app, name="mirror")
MirrorPath = Annotated[
    Path | None, typer.Option("--path", help="The mirror folder; default: mirror_root in the config.")
]


def _mirror_root(cfg: Config, path: Path | None) -> Path:
    chosen = path or cfg.mirror_root
    if chosen is None:
        err.print("[bold red]No mirror folder given.")
        err.print(f'Pass --path PATH or set mirror_root in "{config.config_path()}" (not your checkouts folder).')
        raise typer.Exit(2)
    return chosen.expanduser()


@mirror_app.command("sync")
def mirror_sync(
    ctx: typer.Context,
    path: MirrorPath = None,
    prune: Annotated[
        bool, typer.Option("--prune", help=f"Move repos the daily no longer ships to {mirror.REMOVED}.")
    ] = False,
    adopt: Annotated[
        bool, typer.Option("--adopt", help="Take over a folder of repos that was never synced as a mirror.")
    ] = False,
    closed: Annotated[
        bool,
        typer.Option("--closed/--no-closed", help=f"Download the jars of closed-source mods to {mirror_extra.CLOSED}."),
    ] = True,
    minecraft: Annotated[
        bool,
        typer.Option(
            "--minecraft/--no-minecraft",
            help=f"Make {mirror_extra.MINECRAFT} (Minecraft and Forge sources) when missing or outdated; needs a JDK.",
        ),
    ] = True,
    refresh_minecraft: Annotated[
        bool, typer.Option("--refresh-minecraft", help=f"Make {mirror_extra.MINECRAFT} again, whatever is there.")
    ] = False,
) -> None:
    """Clone what is missing and reset every repo to the pack's branch on GitHub, throwing local changes away."""
    cfg: Config = ctx.obj
    root = _mirror_root(cfg, path)
    try:
        mirror.check_root(root, cfg.root, adopt)
    except mirror.MirrorError as e:
        err.print(f"[bold red]{e}")
        raise typer.Exit(2) from e

    extras: list[tuple[str, str]] = []  # (colour, line)

    async def work() -> tuple[PackInfo, mirror.Report]:
        with err.status("Loading the daily manifest..."):
            info = await pack.load(cfg, force=True)
        total = len(mirror.targets(info.entries))
        columns = (TextColumn("{task.description}"), BarColumn(), MofNCompleteColumn())
        with Progress(*columns, console=err, transient=True) as progress:
            task = progress.add_task("Syncing", total=total)
            report = await mirror.sync(info.entries, root, cfg.concurrency, prune, lambda _: progress.advance(task))
        if closed:
            with err.status("Closed-source jars..."):
                jars = await mirror_extra.sync_closed(info.entries, root)
            for name in jars.downloaded:
                extras.append(("green", f"downloaded {mirror_extra.CLOSED}/{name}"))
            for name in jars.extracted:
                extras.append(("green", f"unpacked {mirror_extra.CLOSED}/src/{name}"))
            for name in jars.removed:
                extras.append(("cyan", f"removed {mirror_extra.CLOSED}/{name} (no longer shipped)"))
            extras.extend(("red", f"failed {mirror_extra.CLOSED}: {line}") for line in jars.failed)
            extras.append(("dim", f"{mirror_extra.CLOSED}: {jars.summary}"))
        if minecraft or refresh_minecraft:
            with err.status(f"{mirror_extra.MINECRAFT}: checking the buildscript (a new one takes a few minutes)..."):
                try:
                    text = await mirror_extra.minecraft_src(root, config.cache_dir(), refresh_minecraft)
                    colour = "dim" if not text or text.startswith("kept") else "cyan"
                    extras.append((colour, f"{mirror_extra.MINECRAFT}: {text or 'current'}"))
                except mirror_extra.ExtraError as e:
                    extras.append(("red", f"failed {mirror_extra.MINECRAFT}: {e}"))
        return info, report

    try:
        info, report = asyncio.run(work())
    except pack.PackError as e:
        err.print(f"[bold red]{e}")
        raise typer.Exit(1) from e
    mirror.write_index(root, info, report)
    colours = {"cloned": "green", "updated": "cyan", "failed": "red"}
    for r in sorted(report.results, key=lambda r: r.target.folder.lower()):
        if r.kind in colours:
            branch = f" ({r.branch})" if r.branch and r.branch not in ("master", "main") else ""
            text = f" {r.text}" if r.text else ""
            out.print(f"[{colours[r.kind]}]{r.kind}[/] {r.target.folder}{branch}{text}")
        if r.discarded:
            out.print(f"[yellow]reset[/] {r.target.folder}: {r.discarded} local change(s) thrown away")
    for name in report.extra:
        where = f"moved to {mirror.REMOVED}" if name in report.moved else "no longer in the daily"
        out.print(f"[dim]{name}: {where}")
    for colour, line in extras:
        out.print(f"[{colour}]{line}[/]")
    out.print(f"[dim]{report.summary} in {root}")
    if not path and not cfg.mirror_root:
        out.print(f'[dim]Set mirror_root = "{root.as_posix()}" in "{config.config_path()}" to drop --path.')
    raise typer.Exit(1 if report.failed or any(c == "red" for c, _ in extras) else 0)


@mirror_app.command("setup-claude")
def mirror_setup_claude(
    ctx: typer.Context,
    path: MirrorPath = None,
    memory: Annotated[
        bool, typer.Option("--memory/--no-memory", help="Also point your user CLAUDE.md at the mirror.")
    ] = True,
) -> None:
    """Make the mirror an extra working directory of Claude Code in every project, so it reads it without asking."""
    from . import skill

    root = _mirror_root(ctx.obj, path)
    if not mirror.is_mirror(root):
        err.print(f'[bold red]"{root}" is not a mirror yet: run nh-workbench mirror sync first')
        raise typer.Exit(2)
    try:
        changed = mirror.setup_claude(root, skill.skills_dir("claude").parent, memory)
    except (mirror.MirrorError, OSError) as e:
        err.print(f"[bold red]{e}")
        raise typer.Exit(1) from e
    for line in changed:
        out.print(line)
    out.print("New sessions pick it up." if changed else "Already set up, nothing changed.")
