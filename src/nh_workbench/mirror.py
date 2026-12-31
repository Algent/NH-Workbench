"""A read-only copy of every source repo the daily build ships, each on the branch the pack builds it from.

The folder is separate from the checkouts people work in: a sync throws away whatever changed in it (local edits,
commits, other branches), so it always matches the repos' origins. Agents read and search it; nobody works in it.
"""

import asyncio
import contextlib
import json
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from . import config, git, mirror_agents, mirror_extra, pack
from .config import Config
from .models import PackEntry, PackInfo
from .ops import run_all

INDEX_JSON = "repos.json"  # also marks a folder as a mirror: sync refuses to adopt a folder of repos without it
INDEX_MD = "INDEX.md"
AGENT_FILES = ("CLAUDE.md", "AGENTS.md")
REMOVED = "_removed"
PUSH_URL = "READ-ONLY-MIRROR"  # pushing fails with "'READ-ONLY-MIRROR' does not appear to be a git repository"
START = "<!-- nh-workbench mirror: start (rewritten by every sync, write your own notes outside) -->"
END = "<!-- nh-workbench mirror: end -->"
HOSTS = ("github.com", "gitlab.com")
# What git says of an index or refs full of zeros or cut short: it does not flush those to the disk, so a crash or a
# power cut soon after a sync ruins them.
DAMAGED = re.compile(
    r"^(?:error|fatal): "
    r"(?:bad signature 0x|bad index |index file |unterminated line in |unexpected line in |bad object refs/)",
    re.MULTILINE,
)
# rg reads it: the old repos and non-English translations stay out of searches from the root.
IGNORE = [f"{REMOVED}/", "**/lang/*.lang", "!**/lang/en_US.lang", "!**/lang/en_us.lang"]
HOOK = """#!/bin/sh
echo "Read-only mirror kept by nh-workbench mirror sync: commit in your own checkout instead." >&2
exit 1
"""


class MirrorError(Exception):
    pass


@dataclass
class Target:
    """One repo to mirror; a repo can ship several mods."""

    folder: str
    repo: str  # owner/name
    url: str
    branch: str | None  # None: the repository default
    mods: dict[str, str] = field(default_factory=dict)  # mod name -> version in the daily
    private: bool = False
    host: str = "github.com"
    release: dict[str, str] = field(default_factory=dict)  # mod name -> version in the latest release

    @property
    def key(self) -> str:
        return f"{self.host}/{self.repo}".lower()

    @property
    def web_url(self) -> str:
        return f"https://{self.host}/{self.repo}"


@dataclass
class RepoResult:
    target: Target
    kind: str  # cloned | updated | current | failed
    text: str = ""
    branch: str = ""
    commit: str = ""
    commits: int = 0  # new commits since the last sync
    discarded: int = 0  # local changes thrown away
    damaged: bool = False  # failed because git's own files are


@dataclass
class Report:
    results: list[RepoResult] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)  # folders not in the daily any more
    moved: list[str] = field(default_factory=list)  # of those, moved to _removed

    def count(self, kind: str) -> int:
        return sum(1 for r in self.results if r.kind == kind)

    @property
    def failed(self) -> list[RepoResult]:
        return [r for r in self.results if r.kind == "failed"]

    @property
    def summary(self) -> str:
        parts = [f"{self.count(k)} {k}" for k in ("cloned", "updated", "current", "failed") if self.count(k)]
        discarded = sum(1 for r in self.results if r.discarded)
        if discarded:
            parts.append(f"local changes thrown away in {discarded}")
        if self.extra:
            gone = f"{len(self.moved)} moved to {REMOVED}" if self.moved else "kept, --prune moves them"
            parts.append(f"{len(self.extra)} no longer in the daily ({gone})")
        return ", ".join(parts) or "nothing to do"


def targets(entries: Iterable[PackEntry]) -> list[Target]:
    """The repos the daily build ships from public source, one per repository."""
    found: dict[str, Target] = {}
    for e in entries:
        if not e.version or not e.repo or e.closed or e.host not in HOSTS:
            continue
        key = (e.key or "").lower()
        if key not in found:
            name = e.repo.partition("/")[2]
            url = git.clone_url(e.host, e.repo, "https")  # no account needed, and nothing is ever pushed
            found[key] = Target(name, e.repo, url, e.branch, private=e.private, host=e.host)
        found[key].mods[e.name] = e.version
        if e.release_version:
            found[key].release[e.name] = e.release_version
    return sorted(found.values(), key=lambda t: t.folder.lower())


def is_mirror(root: Path) -> bool:
    return last_sync(root) is not None


def _repos_in(root: Path) -> list[Path]:
    try:
        return sorted(p for p in root.iterdir() if p.is_dir() and p.name[0] not in "._" and (p / ".git").exists())
    except OSError:
        return []


def needs_adopt(root: Path) -> bool:
    """The folder holds repos but was never synced: a sync would reset them."""
    return not is_mirror(root) and bool(_repos_in(root))


def sync_state(root: Path) -> str:
    """For the UIs: "last synced <when>, <n> repos" or "not synced yet"."""
    last = last_sync(root)
    return f"last synced {last[0]}, {last[1]} repos" if last else "not synced yet"


def last_sync(root: Path) -> tuple[str, int] | None:
    """When the mirror was last synced (local time) and how many repos it has, from repos.json."""
    try:
        data = json.loads((root / INDEX_JSON).read_text(encoding="utf-8"))
        when = datetime.fromisoformat(data["synced"]).astimezone().strftime("%Y-%m-%d %H:%M")
        return when, len(data["repos"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def check_root(root: Path, work_root: Path | None, adopt: bool = False) -> None:
    """Refuse folders where a sync could destroy work: the checkouts folder, or repos not synced before."""
    if work_root is not None and root.resolve() == work_root.resolve():
        raise MirrorError(f'"{root}" is the folder with your checkouts: the mirror needs a folder of its own')
    if root.exists() and not root.is_dir():
        raise MirrorError(f'"{root}" is not a folder')
    if needs_adopt(root) and not adopt:
        raise MirrorError(
            f'"{root}" holds repos but was never synced as a mirror. A sync resets every repo in it to its origin, '
            "throwing away local changes. Pass --adopt to take it over."
        )


async def _local_keys(paths: list[Path]) -> dict[str, Path]:
    async def one(path: Path) -> tuple[str | None, Path]:
        res = await git.git(path, "config", "--get", "remote.origin.url")
        return (git.remote_key(res.out.strip()) if res.ok else None), path

    return {key: path for key, path in await asyncio.gather(*(one(p) for p in paths)) if key}


async def _guard(path: Path) -> None:
    """Make pushing and committing fail, should anyone try."""
    await git.git(path, "config", "remote.origin.pushurl", PUSH_URL)
    hooks = path / ".git" / "hooks"
    res = await git.git(path, "rev-parse", "--git-path", "hooks")
    if res.ok and (path / res.out.strip()).resolve() != hooks.resolve():  # core.hooksPath: a folder all repos share
        await git.git(path, "config", "core.hooksPath", ".git/hooks")
    try:
        hooks.mkdir(parents=True, exist_ok=True)
        hook = hooks / "pre-commit"
        hook.write_text(HOOK, encoding="utf-8", newline="\n")
        hook.chmod(0o755)  # git skips hooks without the executable bit outside Windows
    except OSError:
        pass


async def _remote_branch(path: Path, target: Target) -> str | None:
    if target.branch:
        return target.branch
    # The default branch can be renamed: ask GitHub each time rather than trusting origin/HEAD from the clone.
    await git.git(path, "remote", "set-head", "origin", "--auto")
    res = await git.git(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    return (res.out.strip().removeprefix("origin/") or None) if res.ok else None


async def _sha(path: Path) -> str:
    res = await git.git(path, "rev-parse", "-q", "--verify", "HEAD")
    return res.out.strip() if res.ok else ""


async def update(target: Target, path: Path, moved_from: str = "") -> RepoResult:
    """Fetch, then put the repo on the pack's branch exactly as origin has it, whatever was there. moved_from: the
    repo the folder held until now, when the pack switched to another one under the same name (a fork taken over
    by the org): origin is pointed at the new one first."""
    if moved_from:
        res = await git.git(path, "remote", "set-url", "origin", target.url)
        if not res.ok:
            return RepoResult(target, "failed", f"could not point origin at {target.repo}: {res.message}")
    await _guard(path)
    res = await git.git(path, "fetch", "--prune", "--prune-tags", "--tags", "--force", "origin", timeout=600)
    if not res.ok:
        return RepoResult(target, "failed", f"fetch: {res.message}", damaged=bool(DAMAGED.search(res.err)))
    branch = await _remote_branch(path, target)
    if not branch or not (await git.git(path, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{branch}")).ok:
        return RepoResult(target, "failed", f"branch {branch or '(default)'} not found on origin")

    before, head = await asyncio.gather(_sha(path), git.git(path, "symbolic-ref", "-q", "--short", "HEAD"))
    status = await git.git(path, "status", "--porcelain")
    discarded = len(status.out.splitlines()) if status.ok else 0
    if op := git.in_progress(path):  # a half-done operation blocks the checkout
        await git.git(path, op, "reset" if op == "bisect" else "--abort")
    res = await git.git(path, "checkout", "--force", "-B", branch, "--track", f"origin/{branch}", timeout=300)
    if not res.ok:
        return RepoResult(target, "failed", f"checkout {branch}: {res.message}")
    await git.git(path, "clean", "-ffd")  # untracked files; ignored ones (build output) stay, rg skips them anyway

    local = await git.git(path, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    others = [b for b in local.out.splitlines() if b and b != branch]
    if others:
        await git.git(path, "branch", "-D", *others)

    after = await _sha(path)
    commits = 0
    if before and before != after:
        count = await git.git(path, "rev-list", "--count", f"{before}..{after}")
        commits = int(count.out) if count.ok and count.out.strip().isdigit() else 0
    moved = before != after or head.out.strip() != branch or bool(moved_from)
    notes = [f"source moved from {moved_from}"] if moved_from else []
    if head.out.strip() != branch:
        notes.append(f"was on {head.out.strip() or 'a detached HEAD'}")
    if others:
        notes.append(f"deleted {len(others)} local branch{'es' if len(others) > 1 else ''}")
    text = ", ".join(([f"+{commits}"] if commits else []) + notes)
    return RepoResult(target, "updated" if moved else "current", text, branch, after, commits, discarded)


async def clone(target: Target, path: Path) -> RepoResult:
    res = await git.clone(target.url, path, target.branch)
    if not res.ok:
        why = git.clone_error(res)
        return RepoResult(
            target, "failed", why + (" (private repo: your account needs access)" if target.private else "")
        )
    await _guard(path)
    branch = await git.git(path, "symbolic-ref", "-q", "--short", "HEAD")
    return RepoResult(target, "cloned", "", branch.out.strip(), await _sha(path))


async def repair(target: Target, path: Path, stop: asyncio.Event | None = None) -> RepoResult | None:
    """Get a damaged copy working again: with a new index, which needs no download, else as a new clone. The old copy
    stays until the clone is there. None: stopped."""
    try:
        (path / ".git" / "index").unlink(missing_ok=True)
        result = await update(target, path)
        if not result.damaged:
            if result.kind != "failed":  # without an index every file counted as a local change
                result.kind, result.discarded = "updated", 0
                result.text = ", ".join(filter(None, [result.text, "repaired its damaged index"]))
            return result
        fresh, old = path.with_name(f"_{path.name}.new"), path.with_name(f"_{path.name}.old")
        for left in (fresh, old):  # by a sync that was cut off
            if left.exists():
                await asyncio.to_thread(git.remove_tree, left)
        result = await _or_stop(clone(target, fresh), stop)
        if result is None or result.kind == "failed":
            if result:
                result.text = f"damaged, and cloning it again failed: {result.text}"
            return result
        try:
            path.rename(old)
            fresh.rename(path)
        except OSError:
            if not path.exists():
                old.rename(path)
            await asyncio.to_thread(git.remove_tree, fresh)
            raise
        result.text = "again, the old copy was damaged"
        with contextlib.suppress(OSError):
            await asyncio.to_thread(git.remove_tree, old)
        return result
    except OSError as e:
        return RepoResult(target, "failed", f"damaged, and could not be replaced: {e}")


async def _or_stop[T](work: Awaitable[T], stop: asyncio.Event | None) -> T | None:
    """Await work, cancelled as soon as stop is set: None then."""
    task = asyncio.ensure_future(work)
    if stop is None:
        return await task
    stopped = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({task, stopped}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopped.cancel()
        if not task.done():
            task.cancel()
            await asyncio.wait({task})  # until what it started is gone
    return None if task.cancelled() else task.result()


async def sync(
    entries: Iterable[PackEntry],
    root: Path,
    concurrency: int = 8,
    prune: bool = False,
    on_done: Callable[[RepoResult], None] | None = None,
    stop: asyncio.Event | None = None,
) -> Report:
    """Clone or update every repo of the daily. Once stop is set, the updates in progress finish, clones are dropped
    and the other repos are left as they are."""
    root.mkdir(parents=True, exist_ok=True)
    wanted = targets(entries)
    local = await _local_keys(_repos_in(root))
    keys = {t.key for t in wanted}
    # Folders holding a repo the daily no longer ships, by name: the pack may now ship another repo of that name.
    stale = {p.name.lower(): (k, p) for k, p in local.items() if k not in keys}
    taken_over: set[str] = set()

    async def one(target: Target) -> RepoResult | None:
        if stop and stop.is_set():
            return None
        path = local.get(target.key)
        old = stale.get(target.folder.lower())
        if path is not None:
            result = await update(target, path)
            if result.damaged:
                result = await repair(target, path, stop)
            target.folder = path.name  # a renamed repo keeps its folder
        elif old is not None:
            taken_over.add(old[0])
            result = await update(target, old[1], old[0].partition("/")[2])
            target.folder = old[1].name
        elif (root / target.folder).exists():
            result = RepoResult(target, "failed", f'folder "{target.folder}" is taken by something else')
        else:
            result = await _or_stop(clone(target, root / target.folder), stop)
        if on_done and result:
            on_done(result)
        return result

    report = Report([r for r in await run_all(wanted, one, concurrency) if r])
    if len(report.results) < len(wanted):  # stopped
        return report  # which old folders are taken over is not known yet
    report.extra = sorted(p.name for k, p in local.items() if k not in keys and k not in taken_over)
    if prune and report.extra:
        (root / REMOVED).mkdir(exist_ok=True)
        for name in report.extra:
            dest = root / REMOVED / name
            if not dest.exists():
                try:
                    (root / name).rename(dest)
                    report.moved.append(name)
                except OSError:
                    pass
    return report


# Files at the root, for people and agents.


def _index_rows(report: Report) -> list[dict]:
    return [
        {
            "folder": r.target.folder,
            "repo": r.target.repo,
            "url": r.target.web_url,
            "branch": r.branch or r.target.branch or "",
            "commit": r.commit,
            "mods": r.target.mods,
            "release": r.target.release,
            "status": r.kind,
            **({"error": r.text} if r.kind == "failed" else {}),
        }
        for r in sorted(report.results, key=lambda r: r.target.folder.lower())
    ]


CORE = (
    "GT5-Unofficial GTNHLib StructureLib ModularUI ModularUI2 NotEnoughItems CodeChickenCore NewHorizonsCoreMod "
    "Applied-Energistics-2-NH Hodgepodge UniMixins"
).split()
PACK_REPO = "GT-New-Horizons-Modpack"


def _extras_guide(root: Path) -> str:
    parts = []
    if (root / mirror_extra.MINECRAFT).is_dir():
        made = mirror_extra.stamp(root)
        how = (
            f" Made by the GTNH buildscript from {made.get('from')}, buildscript {made.get('buildscript')}."
            if made
            else ""
        )
        parts.append(f"""
## Minecraft and Forge

`{mirror_extra.MINECRAFT}/java/` holds Minecraft 1.7.10 with Forge and FML, decompiled with MCP names:
`net/minecraft`, `net/minecraftforge`, `cpw/mods/fml`.{how} Access modifiers are the plain ones: a mod's access
transformer (`accessTransformersFile` in its `gradle.properties`, `META-INF/*_at.cfg`) can widen them in its own
build.
""")
    if (root / mirror_extra.CLOSED).is_dir():
        parts.append(f"""
## Closed-source mods

`{mirror_extra.CLOSED}/` holds the jars of the mods the pack ships without public source. Thaumcraft and IC2 are
their deobfuscated dev jars (MCP names), with Thaumcraft's published sources in `src/`. The others are release
jars, whose Minecraft references use SRG names (`func_`, `field_`). When `src/<jar name>/` exists, read it before
the jar.
""")
    return "".join(parts)


def _guide(info: PackInfo, report: Report, when: str, root: Path) -> str:
    branches = sorted({r.branch for r in report.results if r.branch and r.branch not in ("master", "main")})
    other = f" A few follow another branch ({', '.join(branches)})." if branches else ""
    build = f"daily build {info.daily_build}, " if info.daily_build else ""
    folders = {r.target.folder for r in report.results}
    core = ", ".join(name for name in CORE if name in folders)
    release = f" and in release {info.release}" if info.release else ""
    pack_repo = (
        f"\n- `{PACK_REPO}/` is the pack itself: every mod's config in `config/`, quests in `config/betterquesting/`."
        if PACK_REPO in folders
        else ""
    )
    more = (f"\n- Libraries most mods build on: {core}." if core else "") + pack_repo
    return f"""# GTNH source repos (read-only mirror)

Every public source repo the GT New Horizons daily build ships ({len(report.results)} repos), each checked out on
the branch the pack builds it from: mostly `master` or `main`.{other} Refreshed by `nh-workbench mirror sync`
(last: {when}, {build}config {info.daily_config or "?"}).

## Rules

- **Read only.** Never edit, commit, stash or create branches here: the next sync resets every repo to its origin
  and throws local changes away. To change a mod, work in its checkout in the usual projects folder.
- Use it to read and search code across the whole pack: how mods use an API, who calls a method, where a block,
  item, recipe or config option comes from, how another mod solved the same problem.

## Searching

- Use ripgrep (`rg`), from this folder for the whole pack or from one repo folder. It skips build output (each
  repo's `.gitignore`), `{REMOVED}/` and non-English `.lang` files (`.ignore`; `rg --no-ignore` shows them). Do not
  use `grep -r` or `find` over the whole folder: it is huge. A search of everything takes seconds: narrow it with
  a folder or a glob when you can.
- Examples: `rg -n "implements IWailaDataProvider" -g "*.java"`, `rg -l "GT_Values.RA" --type java`,
  `rg -n "registerBlock\\(" GT5-Unofficial/src`.
- Narrow first with `rg -l` (file names only) or `-g "!**/test/**"`, then read the files.
- Mixins name their target class in `@Mixin(...)`, often as a string (`targets = "..."`), and methods by name:
  search for the target's name to find every mod that patches a class.

## Finding a mod

- `{INDEX_MD}` lists each folder with its repo, branch and its versions in the daily{release}; `{INDEX_JSON}` has
  the same as data. Mod names and folder names differ sometimes: look a mod up there.
- The code here is the branch tip, which can be ahead of what the daily ships. The shipped version is a tag:
  `git -C <folder> diff <version> HEAD --stat`, `git -C <folder> show <version>:path/to/File.java`.
- Full history is here: `git -C <folder> log`, `log -S "text"`, `blame`, `tag --sort=-creatordate`.{more}
{_extras_guide(root)}"""


def _index_md(info: PackInfo, report: Report, when: str) -> str:
    lines = [
        "# Repos in the mirror",
        "",
        f"Synced {when}, daily config {info.daily_config or '?'}. Daily: version the daily ships. Release: version in"
        f" release {info.release or '(latest)'}, empty when it was not in it.",
        "",
        "| Folder | Repo | Branch | Daily | Release |",
        "|---|---|---|---|---|",
    ]
    for row in _index_rows(report):
        names = sorted(row["mods"])
        daily = ", ".join(f"{name} {row['mods'][name]}" for name in names)
        shipped = ", ".join(f"{name} {row['release'][name]}" for name in names if name in row["release"])
        branch = row["branch"] + (" (sync failed)" if row["status"] == "failed" else "")
        lines.append(f"| {row['folder']} | [{row['repo']}]({row['url']}) | {branch} | {daily} | {shipped} |")
    if report.extra:
        lines += ["", "No longer in the daily: " + ", ".join(report.extra)]
    return "\n".join(lines) + "\n"


def _put_managed(path: Path, text: str) -> None:
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    path.write_text(mirror_agents.with_block(old, START, END, text, at_end=False), encoding="utf-8", newline="\n")


def write_index(root: Path, info: PackInfo, report: Report, now: datetime | None = None) -> None:
    when = (now or datetime.now(UTC)).astimezone().strftime("%Y-%m-%d %H:%M")
    data = {
        "synced": (now or datetime.now(UTC)).isoformat(timespec="seconds"),
        "daily_config": info.daily_config,
        "daily_build": info.daily_build,
        "release": info.release,
        "repos": _index_rows(report),
        "not_in_daily": report.extra,
    }
    (root / INDEX_JSON).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    (root / INDEX_MD).write_text(_index_md(info, report, when), encoding="utf-8", newline="\n")
    guide = _guide(info, report, when, root)
    for name in AGENT_FILES:
        _put_managed(root / name, guide)
    ignore = root / ".ignore"
    lines = ignore.read_text(encoding="utf-8").splitlines() if ignore.is_file() else []
    if missing := [line for line in IGNORE if line not in lines]:
        ignore.write_text("\n".join([*lines, *missing]) + "\n", encoding="utf-8", newline="\n")


# A whole sync, as the CLI and both UIs run it.


@dataclass
class Options:
    prune: bool = False
    adopt: bool = False
    closed: bool = True
    minecraft: bool = True
    refresh_minecraft: bool = False


@dataclass
class Outcome:
    report: Report
    lines: list[tuple[str, str]]  # (Rich colour, text): green, cyan, yellow, red (a failure) or dim
    summary: str

    @property
    def failed(self) -> bool:
        return any(colour == "red" for colour, _ in self.lines)


Step = Callable[[str, int, int], None]  # label, done, total (0: no count)


async def run_sync(
    cfg: Config, root: Path, opts: Options, on_step: Step | None = None, stop: asyncio.Event | None = None
) -> Outcome:
    """Check the folder, load the daily manifest, sync the repos, then the jars, and rewrite the files at the root.
    The Minecraft sources are made meanwhile: they need neither. Raises MirrorError or pack.PackError before
    anything changed in the repos. Setting stop ends it early, the next sync does the rest."""
    step = on_step or (lambda label, done, total: None)
    check_root(root, cfg.root, opts.adopt)
    minecraft = None
    if opts.minecraft or opts.refresh_minecraft:
        minecraft = asyncio.create_task(mirror_extra.minecraft_src(root, config.cache_dir(), opts.refresh_minecraft))
    try:
        return await _run_sync(cfg, root, opts, step, minecraft, stop)
    finally:
        if minecraft and not minecraft.done():  # failed before waiting for it: stop gradle too
            minecraft.cancel()
            with contextlib.suppress(asyncio.CancelledError, mirror_extra.ExtraError):
                await minecraft


async def _run_sync(
    cfg: Config,
    root: Path,
    opts: Options,
    step: Step,
    minecraft: asyncio.Task[str] | None,
    stop: asyncio.Event | None,
) -> Outcome:
    step("Loading the daily manifest", 0, 0)
    info = await pack.load(cfg, force=True)
    total = len(targets(info.entries))
    done = 0

    def advance(_: RepoResult) -> None:
        nonlocal done
        done += 1
        step("Syncing repos", done, total)

    step("Syncing repos", 0, total)
    report = await sync(info.entries, root, cfg.concurrency, opts.prune, advance, stop)
    colours = {"cloned": "green", "updated": "cyan", "failed": "red"}
    lines: list[tuple[str, str]] = [("yellow", info.warning)] if info.warning else []
    for r in sorted(report.results, key=lambda r: r.target.folder.lower()):
        if r.kind in colours:
            branch = f" ({r.branch})" if r.branch and r.branch not in ("master", "main") else ""
            lines.append((colours[r.kind], f"{r.kind} {r.target.folder}{branch}{f' {r.text}' if r.text else ''}"))
        if r.discarded:
            lines.append(("yellow", f"reset {r.target.folder}: {r.discarded} local change(s) thrown away"))
    for name in report.extra:
        lines.append(("dim", f"{name}: {f'moved to {REMOVED}' if name in report.moved else 'no longer in the daily'}"))

    if len(report.results) < total:  # stopped
        if report.results and not is_mirror(root):  # its first sync: known as a mirror from now on
            await asyncio.to_thread(write_index, root, info, report)
        return Outcome(report, lines, f"stopped after {len(report.results)} of {total} repos, sync again for the rest")

    closed_folder = mirror_extra.CLOSED
    if opts.closed:
        step("Downloading closed-source jars", 0, 0)
        jars = await mirror_extra.sync_closed(info.entries, root)
        lines += [("green", f"downloaded {closed_folder}/{name}") for name in jars.downloaded]
        lines += [("green", f"unpacked {closed_folder}/src/{name}") for name in jars.extracted]
        lines += [("cyan", f"removed {closed_folder}/{name} (no longer shipped)") for name in jars.removed]
        lines += [("red", f"failed {closed_folder}: {line}") for line in jars.failed]
        lines.append(("dim", f"{closed_folder}: {jars.summary}"))
    if minecraft:
        if not minecraft.done():
            step(f"Waiting for {mirror_extra.MINECRAFT} (a new buildscript takes a few minutes)", 0, 0)
        try:
            text = await _or_stop(minecraft, stop)
            colour = "dim" if not text or text.startswith("kept") else "cyan"
            text = "stopped, the next sync makes it" if text is None else text or "current"
            lines.append((colour, f"{mirror_extra.MINECRAFT}: {text}"))
        except mirror_extra.ExtraError as e:
            lines.append(("red", f"failed {mirror_extra.MINECRAFT}: {e}"))
    step("Writing the index", 0, 0)
    await asyncio.to_thread(write_index, root, info, report)
    return Outcome(report, lines, f"{report.summary} in {root}")
