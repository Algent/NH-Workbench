"""What both UIs keep besides their widgets: repo states, PR and pack data, and the batches that update them.

Runs on an asyncio loop: Textual's own in the terminal UI, a background thread's in the desktop UI. The callbacks are
called from that loop, so the desktop UI brings them over to the Qt thread.
"""

import asyncio
import contextlib
import contextvars
import time
from collections.abc import Awaitable, Callable, Iterator
from functools import partial
from pathlib import Path

from sparknh_reader import skill_install as skill

from . import config, github, mirror, ops, pack, render, setup_check, spark_update, views
from .config import Config
from .models import Branch, CloneJob, PackEntry, PackInfo, RepoState, ReviewItem

FAILURES_SHOWN = 5  # failures told one by one before the summary
# notify's severity, as Textual names it: "information", "warning" or "error".
Notify = Callable[[str, str], None]
_in_job = contextvars.ContextVar("in_job", default=False)  # this task is inside a step of a job


class Stopped(Exception):
    """The user stopped the job. Its text says how far it got."""


class Workbench:
    def __init__(
        self,
        cfg: Config,
        on_repo: Callable[[RepoState], None],
        on_change: Callable[[list[RepoState], list[PackEntry], dict[str, list[ReviewItem]]], None],
        on_progress: Callable[[str, int, int], None],
        notify: Notify,
        name_of: Callable[[str], str] | None = None,
    ) -> None:
        """on_repo: one repo was scanned. on_change: the lists changed (repos, pack mods, PR tab -> its PRs).
        on_progress: label, done, total (done is 0 as a batch starts); an empty label when the job is over.
        name_of: how a message names an action of keys.ACTIONS, with its key, as in "Settings (x)"."""
        self.cfg = cfg
        self.on_repo, self.on_change, self.on_progress, self.notify = on_repo, on_change, on_progress, notify
        self.name_of = name_of or (lambda action: action)
        self.states: dict[str, RepoState] = {}
        self.prs = github.PrData()
        self.prs_error: str | None = None  # why GitHub did not tell the PRs of some branches, last time
        self.gh_problem = ""  # gh is missing or logged out: no PRs until that is fixed
        self.prs_loads = 0  # loads that will bring the PRs of the local branches
        self.prs_loaded = asyncio.Event()  # none of them is still to come
        self.prs_loaded.set()
        self.pack_info: PackInfo | None = None
        self.mine: list[ReviewItem] = []
        self.reviews: list[ReviewItem] = []
        self.team_reviews = False  # also the requests that reach you through a team (slow to search)
        self.org: github.OrgPrs | None = None  # every open PR of the org, searched when All PRs opens
        self.org_searching = False
        self.busy = ""  # the batch running now; one at a time
        self.depth = 0  # steps of the job in progress: a cleanup scans, a clone too
        self.waiting: set[str] = set()  # repos (paths) the batch has yet to start on
        self.working: set[str] = set()  # repos it is on now
        self.unlinked = False  # pack data came in during a batch: link it to every repo when the batch ends
        self.rescan_owed = False  # a load waits for the job in progress; one that replaces it waits too
        self.loading = asyncio.Lock()  # held by a load until it has ended, also when a newer one cancelled it
        self.stopping = asyncio.Event()  # stop() was called: the job in progress starts nothing more
        self.cuttable: set[asyncio.Future] = set()  # work that stop() can cancel halfway
        self.stopping_mirror = asyncio.Event()
        self.tool: RepoState | None = None  # the tool's own checkout, once fetched at start
        self.tool_updated = False
        self.reader: spark_update.ReaderState | None = None  # the spark tool against PyPI, once checked at start
        self.mirroring = False

    @property
    def entries(self) -> list[PackEntry]:
        return self.pack_info.entries if self.pack_info else []

    @contextlib.asynccontextmanager
    async def job(self):
        """A step of what a UI started. The UI hears that the job is over once, when its outermost step ends:
        a cleanup's switch and scan must not hand the toolbar back halfway. A stop ends all its steps."""
        inner = _in_job.get()
        token = _in_job.set(True)
        self.depth += 1
        try:
            yield
        except Stopped as e:
            if inner:
                raise
            self.notify(str(e), "information")
        finally:
            _in_job.reset(token)
            self.depth -= 1
            if not self.depth:
                self.stopping.clear()
                self.on_progress("", 0, 0)

    def stop(self) -> bool:
        """Stop what is running (not a mirror sync). False when nothing is.

        No other repo is started, but git finishes the ones it is on: killed halfway through a fetch, a merge or a
        switch it can leave a lock or half a checkout behind. What only reads, and clones, are cut off at once."""
        if not self.depth and not self.cuttable:
            return False
        if self.depth:
            self.stopping.set()
        for work in self.cuttable:
            work.cancel()
        return True

    def stop_mirror(self) -> bool:
        """Let a mirror sync finish the repos it is on and end there. False when none is running."""
        if self.mirroring:
            self.stopping_mirror.set()
        return self.mirroring

    async def _cuttable[T](self, work: Awaitable[T], stopped: str) -> T:
        """Await work that stop() may cancel at any point; that raises Stopped with this text."""
        task = asyncio.ensure_future(work)
        self.cuttable.add(task)
        if self.stopping.is_set():
            task.cancel()
        try:
            return await task
        except asyncio.CancelledError:
            if task.cancelled() and not asyncio.current_task().cancelling():  # by stop(), not with its caller
                raise Stopped(stopped) from None
            raise
        finally:
            self.cuttable.discard(task)

    def _step(self, label: str, done: int, total: int) -> None:
        """Progress of work that lets the UI start a batch meanwhile, whose own progress then goes first."""
        if not self.busy:
            self.on_progress(label, done, total)

    @contextlib.contextmanager
    def _loading_prs(self):
        """Around a load that ends with the PRs of the local branches: what needs them waits for prs_loaded."""
        self.prs_loads += 1
        self.prs_loaded.clear()
        try:
            yield
        finally:
            self.prs_loads -= 1
            if not self.prs_loads:
                self.prs_loaded.set()

    def _changed(self) -> None:
        org = list(self.org.items) if self.org else []
        prs = {"mine": list(self.mine), "reviews": list(self.reviews), "org": org}  # PR tab -> its PRs
        self.on_change(sorted(self.states.values(), key=ops.by_repo), list(self.entries), prs)

    # --- loading -------------------------------------------------------------

    async def load(self, fetch: bool = False, wait: bool = False) -> None:
        """Scan (or fetch) every repo and load the PRs and the pack data.

        The pack data, your PRs and review requests do not need the repos: they load during the scan. The PRs of
        local branches do, and wait for it. wait: for the job in progress too, instead of being refused."""
        worker = ops.fetch_repo if fetch else ops.scan_repo
        label = "Fetching" if fetch else "Scanning"
        self.rescan_owed = self.rescan_owed or wait
        while self.rescan_owed and self.depth:  # not in _loading_prs: the job may be waiting for the PRs
            await asyncio.sleep(0.1)
        with self._loading_prs():
            async with self.loading:
                while self.rescan_owed and self.busy:
                    await asyncio.sleep(0.1)
                # Independent sources: none of them should hold the others up.
                early = asyncio.gather(self._load_pack(), self._load_mine(), self._load_reviews(quiet=True))
                try:
                    scanned = await self.batch(label, lambda p: worker(self.cfg, p), reset=True)
                except BaseException:
                    early.cancel()
                    raise
                if scanned is not False:
                    self.rescan_owed = False
                if scanned is None:
                    self.prs_error = "the scan was stopped"
                await (asyncio.gather(early, self._load_prs()) if scanned else early)
        if not self.depth:  # the pack data can come last, and count commits
            self.on_progress("", 0, 0)

    async def batch(
        self,
        label: str,
        worker: Callable[[Path], Awaitable[RepoState]],
        paths: list[Path] | None = None,
        reset: bool = False,
        finish: bool = False,
    ) -> bool | None:
        """Run worker on each repo (all of them when paths is None). False when another batch is running, None when
        it was stopped (inside a job, that raises Stopped and ends the job).

        reset: drop the repos that are gone from the root. finish: do it even in a job that was stopped."""
        async with self.job():
            if self.busy:
                self.notify(f"{self.busy} is still running", "warning")
                return False
            self.busy = label
            try:
                if paths is None:
                    paths = ops.discover(self.cfg)
                if reset:
                    keep = {str(p) for p in paths}
                    self.states = {k: v for k, v in self.states.items() if k in keep}
                    self._changed()
                done = 0

                def on_done(st: RepoState | None) -> None:
                    nonlocal done
                    if st is None:
                        return
                    done += 1
                    github.attach([st], self.prs)
                    old = self.states.get(str(st.path))
                    if old:  # keep the pack columns steady until they are recomputed after the batch
                        st.daily, st.release, st.compared = old.daily, old.release, old.compared
                        st.daily_ahead, st.release_ahead = old.daily_ahead, old.release_ahead
                        st.release_commits, st.compared_delta = old.release_commits, old.compared_delta
                    self.states[str(st.path)] = st
                    self.on_repo(st)
                    self.on_progress(label, done, len(paths))

                async def tracked(path: Path) -> RepoState | None:
                    key = str(path)
                    self.waiting.discard(key)
                    if self.stopping.is_set() and not finish:
                        return None
                    self.working.add(key)
                    try:
                        return await worker(path)
                    finally:
                        self.working.discard(key)

                self.waiting = {str(p) for p in paths}
                self.on_progress(label, 0, len(paths))
                await ops.run_all(paths, tracked, self.cfg.concurrency, on_done)
            finally:
                self.busy = ""
                self.waiting.clear()
                self.working.clear()
            await self._relink(None if self.unlinked else paths)
            self.unlinked = False
            self._changed()
            if self.stopping.is_set() and not finish:
                raise Stopped(f"{label} stopped: {done} of {len(paths)} repos done")
            return True

    async def _load_prs(self) -> None:
        """The PRs of the local branches. Not a job: the repos can be worked on while GitHub answers."""
        replaced = False
        try:
            with self._loading_prs():
                await self._find_prs()
        except Stopped as e:
            self.prs_error = "the GitHub lookup was stopped"
            self.notify(str(e), "information")
        except asyncio.CancelledError:  # by a newer load, whose progress shows already
            replaced = True
            raise
        finally:
            if not self.depth and not replaced:  # a job of its own tells when it is over
                self.on_progress("", 0, 0)

    async def _find_prs(self) -> None:
        step = partial(self._step, "Asking GitHub about PRs")
        lookup = github.fetch_prs(self.states.values(), on_step=step, org=self.cfg.org)
        data = await self._cuttable(lookup, "Stopped asking GitHub about PRs")
        known = data.error == self.prs_error and bool(data.canonical)  # a repo without access stays so: told once
        self.prs_error = data.error
        self._tell_gh("PR status unavailable", data.error, quiet=known)
        if data.prs or data.canonical or not data.error:
            self.prs = data
            github.attach(self.states.values(), data)
            await self._relink([])  # canonical names can change which pack mod a repo matches
            self._changed()

    def _tell_gh(self, what: str, error: str | None, quiet: bool = False) -> None:
        """Say that a GitHub query failed. That gh is missing or logged out is told once, not by every query."""
        if error in github.SETUP_ERRORS:
            if error != self.gh_problem:
                self.gh_problem = error
                self._changed()  # the PR tabs say so
                need = f"PRs, reviews and Cleanup need GitHub, but {error}"
                self.notify(f"{need}: Tools tab, Check the setup", "warning")
        elif error and not quiet:
            self.notify(f"{what}: {error}", "warning")

    async def _load_mine(self, quiet: bool = True) -> None:
        items, error = await github.fetch_mine()
        self._tell_gh("Your PRs", error, quiet)
        if error not in github.SETUP_ERRORS:  # the one query every load makes
            self.gh_problem = ""
        if items or not error:
            self.mine = items
            self._changed()

    async def _load_reviews(self, quiet: bool = False) -> None:
        items, error = await github.fetch_reviews(self.team_reviews)
        self._tell_gh("Review requests", error, quiet)
        if items or not error:
            self.reviews = items
            self._changed()

    async def reload_prs(self) -> None:
        """Load your PRs, review requests and branch PRs again, without rescanning the repos."""

        async def loads() -> None:
            await asyncio.gather(self._load_prs(), self._load_mine(quiet=False), self._load_reviews())

        async with self.job():
            await self._cuttable(loads(), "Stopped: the PRs shown are the earlier ones")

    async def toggle_team(self, on: bool) -> None:
        """Show or hide the review requests that reach you through a team."""
        async with self.job():
            self.team_reviews = on
            await self._load_reviews()

    async def open_org(self) -> None:
        """Show the saved org search at once; search again only when it is missing or old."""
        if self.org_searching:
            return
        if self.org is None:
            self.org = github.cached_org(self.cfg.org)
            if self.org:
                self._changed()
        if self.org is None or time.time() - self.org.fetched > github.ORG_MAX_AGE:
            await self.reload_org()

    async def reload_org(self) -> None:
        if self.org_searching:
            self.notify(f"Still searching the PRs of {self.cfg.org}", "information")
            return
        self.org_searching = True
        self.notify(f"Searching all open PRs of {self.cfg.org}, this takes a while...", "information")
        try:
            found = await github.fetch_org(self.cfg.org)
        finally:
            self.org_searching = False
        self._tell_gh("Org PRs", found.error)
        if found.items or not found.error:
            self.org = found
            self._changed()
            if not found.error:
                self.notify(f"Searched all open PRs of {self.cfg.org}", "information")

    async def _load_pack(self, force: bool = False) -> None:
        told = self.pack_info.warning if self.pack_info and not force else ""
        try:
            self.pack_info = await pack.load(self.cfg, force)
            if self.pack_info.warning not in ("", told):  # once, not at every auto-refresh
                self.notify(self.pack_info.warning, "warning")
        except pack.PackError as e:
            self.notify(str(e), "warning")
        if self.busy:  # half the repos are not scanned yet: the batch links them all when it ends
            self.unlinked = True
        else:
            await self._relink()
        self._changed()

    async def refresh_pack(self) -> None:
        """Download the pack data again instead of using the copy cached for an hour."""
        async with self.job():
            await self._load_pack(force=True)

    async def compare(self) -> None:
        """The second version column shows another build now (cfg.compare): read it from the copy here."""
        async with self.job():
            await self._load_pack()

    async def _relink(self, paths: list[Path] | None = None) -> None:
        """Copy pack versions onto the repos, and count commits against them for the given ones (None: for all),
        and for those whose versions changed."""
        if not self.pack_info:
            return
        before = {k: (st.daily, st.compared) for k, st in self.states.items()}
        pack.link_local(self.pack_info.entries, self.states.values())
        given = set(self.states) if paths is None else {str(p) for p in paths}
        states = [st for k, st in self.states.items() if k in given or (st.daily, st.compared) != before[k]]
        branch = pack.release_branch(self.pack_info.compared_name)
        done = 0

        def on_done(_: object) -> None:
            nonlocal done
            done += 1
            if len(states) > 1:
                self._step("Counting commits since the pack", done, len(states))

        with contextlib.suppress(Stopped):  # the counts are missing until the next scan, the versions are there
            await self._cuttable(ops.pack_progress(states, branch, self.cfg.concurrency, on_done), "")

    # --- actions -------------------------------------------------------------

    async def checkout(self, item: ReviewItem, st: RepoState) -> None:
        """Check out a pull request in its local repo."""
        async with self.job():
            self.on_progress(f"Asking GitHub about #{item.pr.number}", 0, 1)
            asked = github.pr_head(item.repo, item.pr.number, self.cfg.clone_protocol)
            head, error = await self._cuttable(asked, f"Stopped: #{item.pr.number} is not checked out")
            if not head:
                self.notify(f"#{item.pr.number}: {error}", "error")
                return
            if not await self.batch("Checking out", lambda p: ops.checkout_pr(self.cfg, st, head), [st.path]):
                return
            new = self.states.get(str(st.path))
            if new and new.note:
                failed = new.note.kind == "failed"
                if not failed and new.head:
                    self.prs.prs[(str(new.path), new.head)] = item.pr  # link the PR now, not at the next PR reload
                    github.attach([new], self.prs)
                    self._changed()
                self.notify(f"{st.name}: {new.note.text}", "error" if failed else "information")

    async def find_cleanup(self, states: list[RepoState]) -> tuple[list[tuple[RepoState, Branch]], list] | None:
        """Merged branches safe to delete, and the merged ones kept for their local commits. None when stopped."""

        async def find() -> tuple[list[tuple[RepoState, Branch]], list]:
            await self.prs_loaded.wait()
            latest = [self.states[str(st.path)] for st in states if str(st.path) in self.states]  # as scanned last
            step = partial(self._step, "Checking merged branches")
            return await ops.cleanup_candidates(latest, True, self.cfg.concurrency, step)

        async with self.job():
            return await self._cuttable(find(), "Stopped looking for merged branches")

    async def find_to_main(self) -> dict[Path, RepoState] | None:
        """Repos parked on a merged branch that can go back to main. None when stopped."""
        async with self.job():
            await self._cuttable(self.prs_loaded.wait(), "Stopped looking for parked repos")
            return {st.path: st for st in ops.to_main_candidates(self.states.values())}

    async def cleanup(self, safe: list[tuple[RepoState, Branch]], parked: dict[Path, RepoState], switch: bool) -> None:
        """Delete merged branches; with switch, the parked repos go back to main first so theirs can go too."""
        async with self.job():
            if self.busy:
                self.notify(f"{self.busy} is still running", "warning")
                return
            if parked and switch:
                await self.batch("Switching", lambda p: ops.to_main(self.cfg, parked[p]), list(parked))
            # Whatever is still checked out (unticked, or the switch failed) stays.
            safe = [(st, br) for st, br in safe if self.states.get(str(st.path), st).head != br.name]
            if not safe:
                self.notify("Nothing deleted: the merged branches are still checked out", "information")
                return

            def until_stopped() -> Iterator[tuple[RepoState, Branch]]:
                for item in safe:
                    if self.stopping.is_set():
                        return
                    yield item

            report = await ops.cleanup(until_stopped(), views.log_undo)
            note, failed = views.cleanup_note(report)
            if self.stopping.is_set():
                note = f"Stopped. {note}"
            touched = list({st.path for st, _ in safe})
            await self.batch("Scanning", lambda p: ops.scan_repo(self.cfg, p), touched, finish=True)
            self.notify(note, "warning" if failed else "information")

    async def to_main_many(self, candidates: dict[Path, RepoState]) -> None:
        if await self.batch("Switching", lambda p: ops.to_main(self.cfg, candidates[p]), list(candidates)):
            self.notify(f"Switched. {self.name_of('cleanup')} deletes the merged branches.", "information")

    async def clone(self, entry: PackEntry) -> None:
        """Clone a pack mod into the root, then scan it so it shows up with the other checkouts."""
        async with self.job():
            self.on_progress(f"Cloning {entry.repo}", 0, 1)
            clone = pack.clone(entry, self.cfg.root, self.cfg.clone_protocol)
            res = await self._cuttable(clone, f"Stopped cloning {entry.repo}")
            if not res.ok:
                self.notify(f"{entry.name}: {res.message}", "error")
                return
            job = pack.clone_job(entry, self.cfg.root, self.cfg.clone_protocol)
            await self.batch("Scanning", lambda p: ops.scan_repo(self.cfg, p), [job.dest])
            self.notify(f"Cloned {entry.repo} into {job.dest}", "information")

    async def org_jobs(self) -> list[CloneJob] | None:
        """Clone jobs for the org repos not checked out here, archived ones left out. None when GitHub failed."""
        org = self.cfg.org
        self.notify(f"Listing the repos of {org}...", "information")
        repos, error = await github.org_repos(org)
        if error:
            self.notify(f"{org} repos: {error}", "error")
            if not repos:
                return None
        repos = [r for r in repos if not r.archived]
        return ops.org_jobs(repos, self.states.values(), self.cfg.root, self.cfg.clone_protocol)

    async def clone_many(self, jobs: list[CloneJob]) -> None:
        """Clone a few at a time, then scan what was cloned so it shows up with the other checkouts."""
        async with self.job():
            if self.busy:
                self.notify(f"{self.busy} is still running", "warning")
                return
            self.busy = "Cloning"
            done, cloned, failed, stopped = 0, [], [], False

            def on_done(job: CloneJob, why: str | None) -> None:
                nonlocal done
                done += 1
                if why:
                    failed.append((job, why))
                elif job.dest.is_dir():
                    cloned.append(job.dest)
                self.on_progress("Cloning", done, len(jobs))

            try:
                self.on_progress("Cloning", 0, len(jobs))
                await self._cuttable(ops.clone_all(jobs, min(4, self.cfg.concurrency), on_done), "")
            except Stopped:
                stopped = True
            finally:
                self.busy = ""
            for job, why in failed[:FAILURES_SHOWN]:
                self.notify(f"{job.name}: {why}", "error")
            if cloned:
                await self.batch("Scanning", lambda p: ops.scan_repo(self.cfg, p), cloned, finish=True)
            more = f", {len(failed)} failed" if failed else ""
            count = f"Stopped: cloned {len(cloned)} of {len(jobs)}" if stopped else f"Cloned {len(cloned)}"
            self.notify(f"{count} repos{more}", "warning" if failed else "information")

    async def download_jars(self) -> None:
        """The jars of closed-source pack mods, into the folder DreamAssemblerXXL expects."""
        async with self.job():
            if not any(e.closed for e in self.entries):
                self.notify("Pack data not loaded yet", "warning")
                return
            folder = self.cfg.root / pack.JAR_FOLDER
            self.notify("Downloading closed-source jars...", "information")
            report = await pack.download_closed(self.entries, folder)
            for line in report.failed:
                self.notify(line, "error")
            self.notify(f"{report.summary} in {folder}", "warning" if report.failed else "information")

    async def sync_mirror(
        self, root: Path, opts: mirror.Options, on_step: mirror.Step | None = None
    ) -> mirror.Outcome | None:
        """Sync the source mirror, failures and the summary told as messages. Progress goes to on_step, else to
        the UI's progress strip. None when another one is running; a refusal or a manifest that does not load
        comes back as an outcome with that one failure line."""
        if self.mirroring:
            self.notify("The mirror sync is still running", "warning")
            return None
        self.mirroring = True
        self.stopping_mirror.clear()
        try:
            async with self.job() if on_step is None else contextlib.nullcontext():
                step = on_step or self.on_progress
                outcome = await mirror.run_sync(self.cfg, root, opts, step, self.stopping_mirror)
        except (mirror.MirrorError, pack.PackError) as e:
            self.notify(f"Mirror: {e}", "error")
            return mirror.Outcome(mirror.Report(), [("red", str(e))], "nothing synced")
        finally:
            self.mirroring = False
        failures = [text for colour, text in outcome.lines if colour == "red"]
        for text in failures[:FAILURES_SHOWN]:
            self.notify(f"Mirror: {text}", "error")
        self.notify(f"Mirror: {outcome.summary}", "warning" if failures else "information")
        return outcome

    async def delete_jars(self, files: list[Path]) -> None:
        async with self.job():
            freed, failed = await asyncio.to_thread(ops.delete_files, files)
            for line in failed[:FAILURES_SHOWN]:
                self.notify(line, "error")
            more = f", {len(failed)} could not be deleted (in use?)" if failed else ""
            self.notify(f"Freed {render.megabytes(freed)}{more}", "warning" if failed else "information")

    async def check_setup(self) -> list[setup_check.Check] | None:
        async with self.job():
            self.on_progress("Checking the setup", 0, 1)
            return await self._cuttable(setup_check.run_checks(self.cfg), "Stopped checking the setup")

    async def install_skill(self, agents: list[str]) -> None:
        async with self.job():
            done = []
            for agent in agents:
                try:
                    folder, _ = await asyncio.to_thread(skill.install, None, agent)
                except OSError as e:
                    self.notify(f"{skill.AGENTS[agent]}: {e}", "error")
                    continue
                done.append(f"{skill.AGENTS[agent]} in {folder}")
            if done:
                self.notify(f"Skill installed for {', '.join(done)}; new sessions pick it up", "information")

    # --- the tool's own checkout ---------------------------------------------

    async def check_tool(self) -> None:
        """Fetch the tool's own checkout and ask PyPI for the spark tool once per start, and say what is new."""
        path = views.tool_checkout()
        if path is None:
            self.reader = await spark_update.check(None)
        else:
            self.tool, self.reader = await asyncio.gather(ops.fetch_repo(self.cfg, path), spark_update.check(path))
            behind = views.tool_behind(self.tool)
            if behind:
                self.notify(
                    f"NH Workbench has {behind} new commit(s): {self.name_of('extras')} updates it", "information"
                )
        reader = self.reader
        wanted = config.reader_checkout()
        if wanted and not reader.checkout:
            text = f"No spark reader checkout at {wanted}: the installed {reader.installed} runs instead"
            self.notify(f"{text} ({self.name_of('extras')} changes it)", "warning")
        if reader.behind:
            how = f"{self.name_of('extras')} updates it" if path else "uv tool upgrade or uvx --refresh updates it"
            self.notify(f"The spark tool {reader.latest} is out (you have {reader.installed}): {how}", "information")

    async def update_tool(self) -> None:
        async with self.job():
            self.tool, message, updated = await views.update_tool(self.cfg, self.tool)
            self.tool_updated = self.tool_updated or updated
            if message:
                self.notify(message, "warning")
            if self.reader:
                self.reader.locked = spark_update.locked(views.tool_checkout())

    async def update_reader(self) -> None:
        path = views.tool_checkout()
        if path is None or self.reader is None or self.reader.checkout:
            return
        async with self.job():
            self.reader, message = await spark_update.update(path, self.reader)
            self.notify(message, "information" if self.reader.pending and not self.reader.behind else "warning")
