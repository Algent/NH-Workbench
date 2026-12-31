import asyncio

from nh_workbench import git, github, ops, pack, views
from nh_workbench.models import CloneJob, PackEntry, PackInfo, PrInfo, RepoState
from nh_workbench.workbench import Workbench


def make(sandbox, monkeypatch, answer: asyncio.Event, entries=()):
    """A Workbench whose GitHub answers when told to: branch "done" was merged. Plus what it reported."""
    sandbox.git(sandbox.work, "checkout", "-q", "-b", "done")
    tip = sandbox.commit(sandbox.work, "done")
    steps: list[tuple[str, int, int]] = []
    notes: list[str] = []

    async def fetch_prs(states, on_step=None, org=""):
        on_step(0, 1)
        await answer.wait()
        on_step(1, 1)
        merged = PrInfo(1, "MERGED", False, None, None, tip, "", "")
        return github.PrData(prs={(str(sandbox.work), "done"): merged, (str(sandbox.work), "too"): merged})

    async def nothing(*_):
        return [], None

    async def load_pack(cfg, force=False):
        return PackInfo(entries=list(entries), release="2.9.0")

    monkeypatch.setattr(github, "fetch_prs", fetch_prs)
    monkeypatch.setattr(github, "fetch_mine", nothing)
    monkeypatch.setattr(github, "fetch_reviews", nothing)
    monkeypatch.setattr(pack, "load", load_pack)
    wb = Workbench(
        sandbox.cfg,
        on_repo=lambda st: None,
        on_change=lambda *_: None,
        on_progress=lambda *step: steps.append(step),
        notify=lambda text, severity: notes.append(text),
    )
    return wb, steps, notes


async def until(check) -> None:
    for _ in range(500):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


async def test_cleanup_and_to_main_wait_for_the_prs(sandbox, monkeypatch):
    answer = asyncio.Event()
    wb, steps, _ = make(sandbox, monkeypatch, answer)
    load = asyncio.create_task(wb.load())
    await until(lambda: ("Asking GitHub about PRs", 0, 1) in steps)
    assert steps[steps.index(("Asking GitHub about PRs", 0, 1)) - 1] == ("", 0, 0)  # the repos can be worked on

    before = list(wb.states.values())
    cleanup, to_main = asyncio.create_task(wb.find_cleanup(before)), asyncio.create_task(wb.find_to_main())
    await asyncio.sleep(0.1)
    assert not cleanup.done() and not to_main.done()  # not "nothing to clean up"
    assert steps[-1][0] == "Asking GitHub about PRs"
    answer.set()
    safe, kept = await asyncio.wait_for(cleanup, 10)
    assert [br.name for _, br in safe] == ["done"] and kept == []
    assert list(await asyncio.wait_for(to_main, 10)) == [sandbox.work]
    await load
    assert ("Checking merged branches", 1, 1) in steps and steps[-1] == ("", 0, 0)


async def test_a_batch_hides_the_progress_of_the_pr_lookup(sandbox, monkeypatch):
    answer, go = asyncio.Event(), asyncio.Event()
    wb, steps, notes = make(sandbox, monkeypatch, answer)
    load = asyncio.create_task(wb.load())
    await until(lambda: ("Asking GitHub about PRs", 0, 1) in steps)

    async def worker(path):
        await go.wait()
        return await ops.scan_repo(sandbox.cfg, path)

    batch = asyncio.create_task(wb.batch("Pulling", worker))
    await until(lambda: wb.busy)
    answer.set()
    await load
    assert steps[-1][0] == "Pulling"  # neither the lookup's steps nor its end
    await wb.cleanup([], {}, False)
    assert notes == ["Pulling is still running"]
    go.set()
    assert await batch and steps[-1] == ("", 0, 0)


async def test_pack_commits_are_counted_once_per_load(sandbox, monkeypatch):
    answer = asyncio.Event()
    answer.set()
    entries = [PackEntry("repo", "github", "1.0", repo="o/repo")]
    wb, _, _ = make(sandbox, monkeypatch, answer, entries)
    counted = []

    async def pack_progress(states, branch, limit, on_done):
        counted.extend(st.name for st in states)

    monkeypatch.setattr(ops, "pack_progress", pack_progress)
    await wb.load()
    assert counted == ["repo"]


def test_notes_say_when_github_did_not_answer():
    assert views.no_cleanup_note([]) == "No merged branches to clean up"
    assert "There may be some: gh CLI not found" in views.no_cleanup_note([], "gh CLI not found")
    assert "There may be some: gh CLI not found" in views.no_to_main_note("gh CLI not found")


async def test_stop_lets_git_finish_and_starts_no_other_repo(sandbox, monkeypatch):
    wb, steps, notes = make(sandbox, monkeypatch, asyncio.Event())
    sandbox.cfg.concurrency = 1
    paths = [sandbox.root / name for name in ("one", "two", "three")]
    started, finished = [], []
    go = asyncio.Event()

    async def worker(path):
        started.append(path.name)
        await go.wait()
        finished.append(path.name)
        return RepoState(path=path, name=path.name)

    assert not wb.stop()  # nothing to stop
    batch = asyncio.create_task(wb.batch("Fetching", worker, paths))
    await until(lambda: started)
    assert wb.stop()
    await asyncio.sleep(0.05)
    assert not batch.done()  # not killed halfway
    go.set()
    assert not await batch
    assert started == finished == ["one"] and notes == ["Fetching stopped: 1 of 3 repos done"]
    assert steps[-1] == ("", 0, 0) and not wb.busy and not wb.waiting
    assert await wb.batch("Fetching", worker, paths) and len(finished) == 4  # the next one runs in full


async def test_stop_drops_the_pr_lookup_and_the_cleanup_waiting_for_it(sandbox, monkeypatch):
    wb, steps, notes = make(sandbox, monkeypatch, asyncio.Event())
    load = asyncio.create_task(wb.load())
    await until(lambda: ("Asking GitHub about PRs", 0, 1) in steps)
    cleanup = asyncio.create_task(wb.find_cleanup(list(wb.states.values())))
    await asyncio.sleep(0.05)
    assert wb.stop()
    assert await asyncio.wait_for(cleanup, 5) is None
    await asyncio.wait_for(load, 5)
    assert set(notes) == {"Stopped asking GitHub about PRs", "Stopped looking for merged branches"}
    assert steps[-1] == ("", 0, 0) and not wb.cuttable and wb.prs_loaded.is_set()
    safe, _ = await wb.find_cleanup(list(wb.states.values()))
    assert safe == [] and "lookup was stopped" in views.no_cleanup_note([], wb.prs_error)


async def parked(sandbox, monkeypatch):
    """A Workbench with the checked-out branch "done" and another one, "too", both merged."""
    answer = asyncio.Event()
    answer.set()
    wb, _, notes = make(sandbox, monkeypatch, answer)
    sandbox.git(sandbox.work, "branch", "too", "master")
    await wb.load()
    st = wb.states[str(sandbox.work)]
    return wb, notes, st, [(st, st.branch("too")), (st, st.branch("done"))]


async def test_stop_between_two_deletions(sandbox, monkeypatch):
    wb, notes, st, safe = await parked(sandbox, monkeypatch)
    sandbox.git(sandbox.work, "checkout", "-q", "master")
    wb.states[str(st.path)] = st = await ops.scan_repo(sandbox.cfg, st.path)
    delete = git.delete_branch

    async def stop_after(*args):
        wb.stop()
        return await delete(*args)

    monkeypatch.setattr(git, "delete_branch", stop_after)
    await wb.cleanup(safe, {}, False)
    assert notes[-1].startswith("Stopped. Deleted 1 branches")
    assert sorted(b.name for b in wb.states[str(st.path)].branches) == ["done", "master"]  # scanned again all the same


async def test_stop_while_switching_deletes_nothing(sandbox, monkeypatch):
    wb, notes, st, safe = await parked(sandbox, monkeypatch)
    to_main = ops.to_main

    async def stop_after(*args):
        wb.stop()
        return await to_main(*args)

    monkeypatch.setattr(ops, "to_main", stop_after)
    await wb.cleanup(safe, {st.path: st}, True)
    assert notes[-1] == "Switching stopped: 1 of 1 repos done"
    assert sorted(b.name for b in wb.states[str(st.path)].branches) == ["done", "master", "too"]


async def test_stopped_clones_leave_no_half_a_repo(sandbox, monkeypatch, tmp_path):
    wb, _, notes = make(sandbox, monkeypatch, asyncio.Event())
    jobs = [CloneJob("o/fast", str(sandbox.origin), tmp_path / "fast"), CloneJob("o/slow", "slow", tmp_path / "slow")]
    run = git.run

    async def slow(*args, **kwargs):
        if "slow" not in args:
            return await run(*args, **kwargs)
        (tmp_path / "slow" / ".git").mkdir(parents=True)
        (tmp_path / "slow" / ".git" / "pack").write_text("half")
        (tmp_path / "slow" / ".git" / "pack").chmod(0o444)
        await asyncio.sleep(60)

    monkeypatch.setattr(git, "run", slow)
    cloning = asyncio.create_task(wb.clone_many(jobs))
    await until(lambda: (tmp_path / "slow" / ".git" / "pack").exists())
    await until(lambda: (tmp_path / "fast" / ".git" / "HEAD").exists())
    await asyncio.sleep(0.5)
    wb.stop()
    await asyncio.wait_for(cloning, 10)
    assert notes == ["Stopped: cloned 1 of 2 repos"] and list(wb.states) == [str(tmp_path / "fast")]
    assert not (tmp_path / "slow").exists()

    mine = tmp_path / "slow"  # a folder that was there before is not git's to remove
    mine.mkdir()
    monkeypatch.setattr(git, "run", lambda *a, **k: asyncio.sleep(60))
    task = asyncio.create_task(git.clone("slow", mine))
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.wait({task})
    assert mine.is_dir()


async def test_missing_gh_is_told_once(sandbox, monkeypatch):
    wb, _, notes = make(sandbox, monkeypatch, asyncio.Event())

    async def none(*_, **__):
        return github.PrData(error=github.NO_GH)

    async def nothing(*_):
        return [], github.NO_GH

    monkeypatch.setattr(github, "fetch_prs", none)
    monkeypatch.setattr(github, "fetch_mine", nothing)
    monkeypatch.setattr(github, "fetch_reviews", nothing)
    await wb.load()
    await wb.load()
    assert len(notes) == 1 and "not installed" in notes[0] and "Check the setup" in notes[0]
    assert wb.gh_problem == github.NO_GH

    async def works(*_):
        return [], None

    monkeypatch.setattr(github, "fetch_mine", works)  # fixed since: the tabs stop saying so
    await wb._load_mine()
    assert wb.gh_problem == ""


async def test_a_load_replaced_by_another_ends_first(sandbox, monkeypatch):
    answer = asyncio.Event()
    answer.set()
    wb, steps, notes = make(sandbox, monkeypatch, answer)
    scan, started, go = ops.scan_repo, [], asyncio.Event()

    async def slow(cfg, path):
        started.append(path)
        try:
            await go.wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.1)  # git is given the time to end
            raise
        return await scan(cfg, path)

    monkeypatch.setattr(ops, "scan_repo", slow)
    first = asyncio.create_task(wb.load())
    await until(lambda: started)
    first.cancel()  # as the terminal UI does for a second r
    second = asyncio.create_task(wb.load())
    go.set()
    await asyncio.wait_for(second, 20)
    assert wb.states and wb.prs_loaded.is_set() and notes == []
    assert steps[-1] == ("", 0, 0)


async def test_a_load_can_wait_for_the_batch_in_progress(sandbox, monkeypatch):
    answer, go = asyncio.Event(), asyncio.Event()
    answer.set()
    wb, _, notes = make(sandbox, monkeypatch, answer)

    async def worker(path):
        await go.wait()
        return await ops.scan_repo(sandbox.cfg, path)

    batch = asyncio.create_task(wb.batch("Fetching", worker, [sandbox.work]))
    await until(lambda: wb.busy)
    load = asyncio.create_task(wb.load(wait=True))
    await asyncio.sleep(0.15)
    go.set()
    await asyncio.wait_for(asyncio.gather(batch, load), 20)
    assert notes == [] and wb.states


async def test_the_progress_ends_when_the_pack_data_comes_last(sandbox, monkeypatch):
    answer, pack_data = asyncio.Event(), asyncio.Event()
    answer.set()
    sandbox.git(sandbox.root, "clone", "-q", str(sandbox.origin), str(sandbox.root / "second"))
    wb, steps, _ = make(sandbox, monkeypatch, answer)
    load_pack = pack.load

    async def late(cfg, force=False):
        await pack_data.wait()
        return await load_pack(cfg, force)

    monkeypatch.setattr(pack, "load", late)
    load = asyncio.create_task(wb.load())
    await until(lambda: ("Asking GitHub about PRs", 1, 1) in steps and not wb.depth and wb.prs_loads == 1)
    pack_data.set()
    await asyncio.wait_for(load, 20)
    assert ("Counting commits since the pack", 2, 2) in steps and steps[-1] == ("", 0, 0)


async def test_a_cleanup_cut_off_has_logged_what_it_deleted(sandbox, monkeypatch, tmp_path):
    from nh_workbench import config

    monkeypatch.setattr(config, "cache_dir", lambda: tmp_path / "cache")
    names = [f"b{i}" for i in range(6)]
    for name in names:
        sandbox.git(sandbox.work, "branch", name)
    st = await ops.scan_repo(sandbox.cfg, sandbox.work)
    real, calls = git.delete_branch, []

    async def delete(path, name, sha):
        calls.append(name)
        res = await real(path, name, sha)
        if len(calls) == 3:
            raise asyncio.CancelledError  # closed while git was at it
        return res

    monkeypatch.setattr(git, "delete_branch", delete)
    wb, _, _ = make(sandbox, monkeypatch, asyncio.Event())
    try:
        await wb.cleanup([(st, st.branch(n)) for n in names], {}, False)
    except asyncio.CancelledError:
        pass
    left = sandbox.git(sandbox.work, "branch", "--format=%(refname:short)").split()
    log = (tmp_path / "cache" / "deleted-branches.log").read_text("utf-8").splitlines()
    assert [n for n in names if n not in left] == names[:3] == [line.split()[-2] for line in log]


async def test_a_waiting_load_survives_a_newer_one_and_lets_a_job_end(sandbox, monkeypatch):
    answer, go = asyncio.Event(), asyncio.Event()
    answer.set()
    wb, _, notes = make(sandbox, monkeypatch, answer)
    order = []

    async def job():
        async with wb.job():  # between its steps nothing is busy
            await go.wait()
            assert await wb.batch("Scanning", lambda p: ops.scan_repo(sandbox.cfg, p), [sandbox.work])
            order.append("job")

    running = asyncio.create_task(job())
    await until(lambda: wb.depth)
    waiting = asyncio.create_task(wb.load(wait=True))  # after a setting was saved
    await asyncio.sleep(0.05)
    waiting.cancel()  # r pressed meanwhile
    newer = asyncio.create_task(wb.load())
    await asyncio.sleep(0.15)
    go.set()
    await asyncio.wait_for(asyncio.gather(running, newer), 20)
    assert order == ["job"] and notes == [] and wb.states and not wb.rescan_owed


async def test_a_waiting_load_does_not_hold_up_a_cleanup(sandbox, monkeypatch):
    answer = asyncio.Event()
    wb, steps, _ = make(sandbox, monkeypatch, answer)
    load = asyncio.create_task(wb.load())
    await until(lambda: ("Asking GitHub about PRs", 0, 1) in steps)
    cleanup = asyncio.create_task(wb.find_cleanup(list(wb.states.values())))
    await asyncio.sleep(0.05)
    waiting = asyncio.create_task(wb.load(wait=True))
    await asyncio.sleep(0.05)
    answer.set()
    safe, _ = await asyncio.wait_for(cleanup, 10)
    assert [br.name for _, br in safe] == ["done"]
    await asyncio.wait_for(asyncio.gather(load, waiting), 20)


async def test_after_a_stopped_scan_nothing_to_clean_up_is_not_claimed(sandbox, monkeypatch):
    wb, _, notes = make(sandbox, monkeypatch, asyncio.Event())
    scan = ops.scan_repo

    async def stopped_meanwhile(cfg, path):
        wb.stop()
        return await scan(cfg, path)

    monkeypatch.setattr(ops, "scan_repo", stopped_meanwhile)
    await asyncio.wait_for(wb.load(), 20)
    assert "Scanning stopped: 1 of 1 repos done" in notes and wb.prs_error == "the scan was stopped"


async def test_stopping_a_refresh_says_so(sandbox, monkeypatch):
    wb, _, notes = make(sandbox, monkeypatch, asyncio.Event())
    reload = asyncio.create_task(wb.reload_prs())
    await until(lambda: wb.cuttable)
    await asyncio.sleep(0.05)
    assert wb.stop()
    await asyncio.wait_for(reload, 5)
    assert "Stopped: the PRs shown are the earlier ones" in notes


async def test_a_single_clone_shows_and_can_be_stopped(sandbox, monkeypatch):
    wb, steps, notes = make(sandbox, monkeypatch, asyncio.Event())

    async def stalled(*_):
        await asyncio.sleep(60)

    monkeypatch.setattr(pack, "clone", stalled)
    clone = asyncio.create_task(wb.clone(PackEntry("Mod", "github", "1", repo="o/Mod")))
    await until(lambda: steps)
    assert steps == [("Cloning o/Mod", 0, 1)] and wb.stop()
    await asyncio.wait_for(clone, 5)
    assert notes == ["Stopped cloning o/Mod"] and steps[-1] == ("", 0, 0)
