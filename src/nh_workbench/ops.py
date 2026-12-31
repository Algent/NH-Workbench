import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from . import git
from .config import Config
from .models import Branch, CloneJob, Outcome, PrHead, Remote, RepoState


def _is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _subdirs(folder: Path) -> list[Path]:
    try:
        return [p for p in folder.iterdir() if _is_dir(p)]
    except OSError:  # missing or unreadable: nothing to list
        return []


def _is_repo(path: Path) -> bool:
    try:
        return (path / ".git").exists()
    except OSError:  # not ours to read, like lost+found
        return False


def discover(cfg: Config) -> list[Path]:
    """Repos directly under the root, plus one level down inside plain folders (which act as groups).

    Dot folders count only when they are repos themselves (like .github); they are never searched as groups.
    """
    found = []
    for child in _subdirs(cfg.root):
        if child == cfg.mirror_root:
            continue  # the source mirror's repos are not to work in
        if _is_repo(child):
            found.append(child)
        elif not child.name.startswith("."):
            found += [p for p in _subdirs(child) if _is_repo(p)]
    return sorted((p for p in found if not cfg.repo(p.name).ignore), key=lambda p: p.name.lower())


def by_repo(st: RepoState) -> tuple[str, bool, str]:
    """Sort key by name that keeps linked working trees right under the repo they belong to."""
    return (st.repo_root.name.lower(), st.worktree_of is not None, st.name.lower())


def group_of(cfg: Config, st: RepoState) -> str:
    explicit = cfg.repo(st.name).group
    if explicit:
        return explicit
    if st.path.parent != cfg.root:
        return st.path.parent.name
    owner = (st.origin.owner if st.origin else None) or ""
    return "gtnh" if owner.lower() == cfg.org.lower() else "other"


async def run_all[T, R](
    items: Iterable[T], worker: Callable[[T], Awaitable[R]], limit: int, on_done: Callable[[R], None] | None = None
) -> list[R]:
    sem = asyncio.Semaphore(limit)

    async def one(item: T) -> R:
        async with sem:
            result = await worker(item)
        if on_done:
            on_done(result)
        return result

    return list(await asyncio.gather(*(one(i) for i in items)))


def tree_names(st: RepoState) -> list[str]:
    """Folder names of all the working trees of a repo, the main one first: they share their branches."""
    return list(dict.fromkeys([st.repo_root.name, st.name, *(w.path.name for w in st.worktrees)]))


def kept_branches(cfg: Config, st: RepoState) -> list[str]:
    """Branches protected from the cleanup, whichever working tree of the repo they were protected from."""
    return list(dict.fromkeys(b for name in tree_names(st) for b in cfg.repo(name).keep_branches))


def keep_settings(
    cfg: Config, st: RepoState, branches: list[str], states: Iterable[RepoState] = ()
) -> list[tuple[tuple[str, ...], list[str] | None]]:
    """The settings to save for protecting these branches of a repo and no other: all under its main folder.
    states: every repo, as another one can have a working tree of the same name, whose setting stays."""
    main, *others = tree_names(st)
    elsewhere = {name for o in states if o.repo_root != st.repo_root for name in tree_names(o)}
    mine = [name for name in others if name not in elsewhere and cfg.repo(name).keep_branches]
    moved = [(("repos", name, "keep_branches"), None) for name in mine]
    return [*moved, (("repos", main, "keep_branches"), branches or None)]


async def scan_repo(cfg: Config, path: Path) -> RepoState:
    st = await git.read_state(path, cfg.repo(path.name).tracked_branch, cfg.slug_branches)
    st.group = group_of(cfg, st)
    keep = kept_branches(cfg, st)
    for br in st.branches:
        br.keep = br.name in keep
    return st


_fetch_locks: dict[tuple[int, str], asyncio.Lock] = {}


def _fetch_lock(st: RepoState) -> asyncio.Lock:
    """Working trees of one repo share their refs, so their fetches must not overlap."""
    key = (id(asyncio.get_running_loop()), str(st.repo_root.resolve()).lower())
    return _fetch_locks.setdefault(key, asyncio.Lock())


async def fetch_repo(cfg: Config, path: Path) -> RepoState:
    st = await scan_repo(cfg, path)
    if st.error:
        return st
    async with _fetch_lock(st):
        outcome = await git.fetch(st, cfg.prune)
    st = await scan_repo(cfg, path)
    st.note = outcome
    return st


async def pull_repo(cfg: Config, path: Path, dry_run: bool = False) -> RepoState:
    """Fetch, then fast-forward what is safe. A dry run touches nothing, not even remote-tracking refs."""
    st = await scan_repo(cfg, path) if dry_run else await fetch_repo(cfg, path)
    if st.error or (st.note and st.note.kind in ("failed", "skipped")):
        return st
    warning = st.note.text if st.note and st.note.text != "fetched" else ""
    outcome = await git.safe_pull(st, dry_run)
    if outcome.kind == "updated":
        st = await scan_repo(cfg, path)
    if warning:
        outcome = Outcome(outcome.kind, f"{outcome.text} ({warning})", outcome.commits)
    st.note = outcome
    return st


async def pack_progress(
    states: Iterable[RepoState],
    release_branch: str = "",
    limit: int = 8,
    on_done: Callable[[object], None] | None = None,
) -> None:
    """Measure each repo against the pack, as of the last fetch.

    daily_ahead: commits on main that the version in the daily lacks (merged, not in a daily yet).
    release_ahead / release_commits: what the release branch gained since the compared version.
    compared_delta: commits on main since the compared version (how far a backport has to reach).
    """

    async def one(st: RepoState) -> None:
        st.daily_ahead = st.release_ahead = st.compared_delta = None
        st.release_commits = []
        if not st.tracked:
            return
        main = st.branch(st.tracked)
        upstream = main.upstream if main and main.upstream and not main.gone else f"origin/{st.tracked}"
        if st.daily:
            st.daily_ahead = await git.commits_not_in(st.path, f"refs/tags/{st.daily}", f"refs/remotes/{upstream}")
        if st.compared:
            st.compared_delta = await git.commits_not_in(
                st.path, f"refs/tags/{st.compared}", f"refs/remotes/{upstream}"
            )
        if st.compared and release_branch in st.release_branches:
            tip = f"refs/remotes/origin/{release_branch}"
            subjects = await git.subjects_between(st.path, f"refs/tags/{st.compared}", tip)
            if subjects is not None:
                st.release_ahead, st.release_commits = len(subjects), subjects

    await run_all(states, one, limit, on_done)


def to_main_candidates(states: Iterable[RepoState]) -> list[RepoState]:
    """Repos parked on a branch whose PR is merged, with nothing uncommitted in the way."""
    return [
        st
        for st in states
        if st.off_main
        and not st.dirty
        and st.current
        and st.current.pr
        and st.current.pr.state == "MERGED"
        and not st.checked_out_elsewhere(st.tracked)
    ]


async def _rescan(cfg: Config, st: RepoState) -> RepoState:
    """The repo as it is now: files can have changed since the last scan."""
    new = await scan_repo(cfg, st.path)
    new.canonical = st.canonical
    return new


async def to_main(cfg: Config, st: RepoState) -> RepoState:
    """Check out the main branch, then fetch and fast-forward it. The old branch is left for cleanup."""
    now = await _rescan(cfg, st)
    if now.error:
        return now
    if now.dirty or now.head != st.head:
        why = "uncommitted changes" if now.dirty else f"now on {now.head or 'a detached HEAD'}"
        now.note = Outcome("failed", f"{why}, not switched")
        return now
    res = await git.switch(st.path, st.tracked)
    if not res.ok:
        new = await scan_repo(cfg, st.path)
        new.note = Outcome("failed", f"switch failed: {res.message}")
        return new
    new = await pull_repo(cfg, st.path)
    if new.note and new.note.kind != "failed":
        new.note = Outcome("updated", f"on {st.tracked}, {new.note.text}", new.note.commits)
    return new


def org_jobs(repos: Iterable, states: Iterable[RepoState], root: Path, protocol: str = "ssh") -> list[CloneJob]:
    """Clone jobs for the given github.OrgRepo list, minus the ones checked out here or whose folder is taken."""
    have = local_slugs(states)
    jobs = [
        CloneJob(r.slug, git.clone_url("github.com", r.slug, protocol), root / r.slug.partition("/")[2])
        for r in repos
        if r.slug.lower() not in have
    ]
    return [j for j in jobs if not j.dest.exists()]


async def clone_all(
    jobs: list[CloneJob], limit: int = 4, on_done: Callable[[CloneJob, str | None], None] | None = None
) -> list[tuple[CloneJob, str]]:
    """Clone every job, a few at a time. Returns the failed ones with why."""
    failed: list[tuple[CloneJob, str]] = []

    async def one(job: CloneJob) -> None:
        res = await git.clone(job.url, job.dest, job.branch)
        why = None if res.ok else git.clone_error(res)
        if why and job.private:
            why += " (a private repo: your GitHub account needs access)"
        if why:
            failed.append((job, why))
        if on_done:
            on_done(job, why)

    await run_all(jobs, one, limit)
    return failed


def in_org(st: RepoState, org: str) -> bool:
    """The repo belongs to the org through any remote (a fork checkout counts too)."""
    org = org.lower()
    return (st.slug or "").lower().startswith(org + "/") or any(
        (r.owner or "").lower() == org for r in st.remotes.values()
    )


def built_jars(states: Iterable[RepoState], org: str) -> list[tuple[RepoState, list[Path]]]:
    """Jars Gradle left in build/libs of the org's checkouts (worktrees included), per repo."""
    found = []
    for st in sorted(states, key=by_repo):
        if st.error or not in_org(st, org):
            continue
        try:
            jars = sorted(
                p for p in (st.path / "build" / "libs").iterdir() if p.suffix.lower() == ".jar" and p.is_file()
            )
        except OSError:
            continue
        if jars:
            found.append((st, jars))
    return found


def file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def delete_files(paths: Iterable[Path]) -> tuple[int, list[str]]:
    """Delete each file. Returns the bytes freed and why some could not go (a running game may hold one)."""
    freed, failed = 0, []
    for path in paths:
        size = file_size(path)
        try:
            path.unlink()
            freed += size
        except FileNotFoundError:
            pass
        except OSError as e:
            failed.append(f"{path.name}: {e.strerror or e}")
    return freed, failed


def local_slugs(states: Iterable[RepoState]) -> set[str]:
    """Lower-case owner/name of every GitHub repo checked out here, through any remote."""
    slugs = {(st.canonical or "").lower() for st in states}
    slugs |= {r.slug.lower() for st in states for r in st.remotes.values() if r.slug}
    return slugs - {""}


def _remote_for(st: RepoState, slug: str | None, url: str = "") -> Remote | None:
    key = git.remote_key(url) or url
    for r in st.remotes.values():
        if (slug and (r.slug or "").lower() == slug.lower()) or (url and (git.remote_key(r.url) or r.url) == key):
            return r
    if slug and st.origin and (st.canonical or "").lower() == slug.lower():
        return st.origin
    return None


async def checkout_pr(cfg: Config, st: RepoState, head: PrHead) -> RepoState:
    """Switch to a PR's branch, creating it when needed.

    A branch from origin keeps its name; one from a fork becomes PR-<n>, tracking the fork's branch through a
    remote named after its owner, so it shows behind/gone like any other and the cleanup can drop both later.
    """

    async def finish(kind: str, text: str) -> RepoState:
        new = await scan_repo(cfg, st.path)
        new.note = Outcome(kind, text)
        return new

    st = await _rescan(cfg, st)
    if st.error:
        return st
    if st.dirty:
        return await finish("failed", "uncommitted changes, PR not checked out")
    pr_name = f"PR-{head.number}"
    if not head.slug:  # head repo deleted: GitHub still serves the commits on the base repo
        base = _remote_for(st, head.base) or st.origin
        if not st.branch(pr_name):
            res = await git.git(st.path, "fetch", "--no-tags", base.name, f"refs/pull/{head.number}/head:{pr_name}")
            if not res.ok:
                return await finish("failed", f"fetch failed: {res.message}")
        failed = await _switch_to(st, pr_name)
        return await finish("failed", failed) if failed else await finish("updated", f"on {pr_name}, fork deleted")

    remote = _remote_for(st, head.slug, head.url)
    added = None
    if not remote:
        added = head.owner if head.owner not in st.remotes else head.slug.replace("/", "-")
        res = await git.git(st.path, "remote", "add", added, head.url)
        if not res.ok:
            return await finish("failed", f"could not add remote {added}: {res.message}")
        remote = git.parse_remote(added, head.url)
    upstream = f"{remote.name}/{head.ref}"
    res = await git.git(
        st.path, "fetch", "--no-tags", remote.name, f"+refs/heads/{head.ref}:refs/remotes/{upstream}", timeout=600
    )
    if not res.ok:
        if added:
            await git.remove_remote(st.path, added)
        return await finish("failed", f"fetch failed: {res.message}")
    note = f", new remote {added}" if added else ""

    existing = next((b for b in st.branches if b.upstream == upstream), None)
    if existing:
        if failed := await _switch_to(st, existing.name):
            return await finish("failed", failed)
        await git.git(st.path, "merge", "--ff-only", "-q", upstream)  # fine if diverged: shown as such
        return await finish("updated", f"on {existing.name}{note}")
    name = head.ref if st.origin and remote.name == st.origin.name and not st.branch(head.ref) else pr_name
    if st.branch(name):
        return await finish("failed", f"branch {name} already exists, tracking {st.branch(name).upstream or 'nothing'}")
    res = await git.git(st.path, "switch", "--no-track", "-c", name, upstream, timeout=300)
    if not res.ok:
        return await finish("failed", f"switch failed: {res.message}")
    await git.git(st.path, "config", f"branch.{name}.remote", remote.name)
    await git.git(st.path, "config", f"branch.{name}.merge", f"refs/heads/{head.ref}")
    return await finish("updated", f"on {name}, tracking {upstream}{note}")


async def _switch_to(st: RepoState, name: str) -> str | None:
    """Check out an existing branch. Returns why it failed, or None."""
    if elsewhere := st.checked_out_elsewhere(name):
        return f"{name} is checked out in {elsewhere.path}"
    if st.head != name and not (res := await git.switch(st.path, name)).ok:
        return f"switch failed: {res.message}"
    return None


async def cleanup_candidates(
    states: Iterable[RepoState],
    parked: bool = False,
    limit: int = 8,
    on_step: Callable[[int, int], None] | None = None,
) -> tuple[list[tuple[RepoState, Branch]], list[tuple]]:
    """Split merged-PR branches into safe to delete and kept ones.

    With parked, the checked-out branch counts too when the repo can switch back to main first (see to_main).
    Kept entries are (repo, branch, n): n local commits are not in the PR, or None if that could not be checked.
    on_step: merged branches checked so far, out of how many; some need a fetch.
    """
    states = list(states)
    switchable = {st.path for st in to_main_candidates(states)} if parked else set()
    merged, seen = [], set()
    for st in states:
        for br in st.branches:
            pr = br.pr
            current = br.name == st.head and st.path not in switchable
            in_use = current or br.name == st.tracked or st.checked_out_elsewhere(br.name)
            if in_use or br.keep or not pr or pr.state != "MERGED":
                continue
            if (key := (st.repo_root, br.name)) not in seen:  # its worktrees have the same branches
                seen.add(key)
                merged.append((st, br))

    async def extra_commits(item: tuple[RepoState, Branch]) -> int | None:
        st, br = item
        pr = br.pr
        if br.sha == pr.head_sha:
            return 0
        # The PR may have moved on after the last local fetch of its branch.
        if not await git.has_commit(st.path, pr.head_sha) and st.origin:
            async with _fetch_lock(st):
                await git.fetch_pr_head(st.path, st.origin.name, pr.number)
        return await git.commits_not_in(st.path, pr.head_sha, br.sha)

    done = 0

    def on_done(_extra: int | None) -> None:
        nonlocal done
        done += 1
        if on_step:
            on_step(done, len(merged))

    if on_step and merged:
        on_step(0, len(merged))
    extras = await run_all(merged, extra_commits, limit, on_done)
    found = list(zip(merged, extras, strict=True))
    return [item for item, extra in found if extra == 0], [(*item, extra) for item, extra in found if extra != 0]


def orphaned_remotes(doomed: Iterable[tuple[RepoState, Branch]]) -> list[tuple[RepoState, Remote]]:
    """Fork remotes that no local branch tracks any more once the given branches are deleted."""
    by_repo: dict[Path, tuple[RepoState, set[str]]] = {}
    for st, br in doomed:
        by_repo.setdefault(st.path, (st, set()))[1].add(br.name)
    orphans = []
    for st, names in by_repo.values():
        primary = st.origin.name if st.origin else None
        used = {st.remote_of(b) for b in st.branches if b.name in names} - {None, primary}
        still_used = {st.remote_of(b) for b in st.branches if b.name not in names}
        orphans += [(st, st.remotes[name]) for name in sorted(used - still_used)]
    return orphans


@dataclass
class CleanupReport:
    branches: int = 0
    remotes: int = 0
    restore: list[str] = field(default_factory=list)  # commands that undo each deletion
    failed: list[str] = field(default_factory=list)


async def cleanup(
    safe: Iterable[tuple[RepoState, Branch]], log: Callable[[str], object] = lambda undo: None
) -> CleanupReport:
    """Delete branches, and the fork remotes left without one. log: called with the undo command of each deletion as
    it happens, so that none is missing when the tool is closed halfway."""
    report = CleanupReport()
    deleted = []

    async def delete(work: Awaitable[git.Result], undo: str) -> git.Result:
        try:
            res = await work
        except asyncio.CancelledError:  # git finished it all the same
            log(undo)
            raise
        if res.ok:
            log(undo)
            report.restore.append(undo)
        return res

    for st, br in safe:
        undo = f'git -C "{st.path}" branch {br.name} {br.sha}'
        res = await delete(git.delete_branch(st.path, br.name, br.sha), undo)
        if res.ok:
            deleted.append((st, br))
        else:
            report.failed.append(f"{st.name} {br.name}: {res.message}")
    report.branches = len(deleted)
    for st, remote in orphaned_remotes(deleted):
        undo = f'git -C "{st.path}" remote add {remote.name} {remote.url}'
        res = await delete(git.remove_remote(st.path, remote.name), undo)
        if res.ok:
            report.remotes += 1
        else:
            report.failed.append(f"{st.name} remote {remote.name}: {res.message}")
    return report
