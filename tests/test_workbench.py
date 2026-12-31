import asyncio

from nh_workbench import github, ops, pack, views
from nh_workbench.models import PackEntry, PackInfo, PrInfo
from nh_workbench.workbench import Workbench


def make(sandbox, monkeypatch, answer: asyncio.Event, entries=()):
    """A Workbench whose GitHub answers when told to: branch "done" was merged. Plus what it reported."""
    sandbox.git(sandbox.work, "checkout", "-q", "-b", "done")
    tip = sandbox.commit(sandbox.work, "done")
    steps: list[tuple[str, int, int]] = []
    notes: list[str] = []

    async def fetch_prs(states, on_step=None):
        on_step(0, 1)
        await answer.wait()
        on_step(1, 1)
        return github.PrData(prs={("repo", "done"): PrInfo(1, "MERGED", False, None, None, tip, "", "")})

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
