import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from nh_workbench import mirror, mirror_extra
from nh_workbench.cli import app
from nh_workbench.models import PackEntry, PackInfo


def entry(name: str, repo: str | None = "GTNewHorizons/Mod", version: str = "1.0", **kw) -> PackEntry:
    return PackEntry(name=name, kind="github", version=version, repo=repo, **kw)


def test_targets_one_per_repo_from_the_daily_only():
    found = mirror.targets(
        [
            entry("A", "GTNewHorizons/Shared", "1.0"),
            entry("B", "GTNewHorizons/shared", "1.0"),  # same repo, another mod
            entry("Old", "GTNewHorizons/Old", ""),  # only in the release
            entry("Closed", "x/Closed", closed=True),
            entry("Elsewhere", "x/Y", host="codeberg.org"),
            entry("Lab", "x/Lab", host="gitlab.com", release_version="0.9"),
            entry("Unknown", None),
            entry("Ext", "someone/Ext", branch="1.7.10"),
        ]
    )
    assert [(t.folder, t.branch) for t in found] == [("Ext", "1.7.10"), ("Lab", None), ("Shared", None)]
    assert found[2].mods == {"A": "1.0", "B": "1.0"}
    assert found[2].url == "https://github.com/GTNewHorizons/Shared.git"
    assert found[1].key == "gitlab.com/x/lab" and found[1].release == {"Lab": "0.9"}


@pytest.fixture
def remote(sandbox, tmp_path: Path):
    """The sandbox origin, served as https://github.com/GTNewHorizons/Mod through url.insteadOf."""
    gitconfig = Path(sandbox.env["GIT_CONFIG_GLOBAL"])
    gitconfig.write_text(
        f'[url "{sandbox.origin.as_posix()}"]\n\tinsteadOf = https://github.com/GTNewHorizons/Mod.git\n',
        encoding="utf-8",
    )
    sandbox.mirror = tmp_path / "mirror"
    return sandbox


async def test_sync_clones_then_resets_everything_to_origin(remote):
    root = remote.mirror
    report = await mirror.sync([entry("Mod")], root)
    repo = root / "Mod"
    assert [r.kind for r in report.results] == ["cloned"] and (repo / "first.txt").is_file()
    assert remote.git(repo, "config", "remote.origin.pushurl") == mirror.PUSH_URL

    tip = remote.push_upstream("second")
    # A local commit (past the hook), a local edit, an untracked file and another branch.
    (repo / "mine.txt").write_text("mine", encoding="utf-8")
    remote.git(repo, "add", "mine.txt")
    remote.git(repo, "commit", "--no-verify", "-m", "mine")
    (repo / "first.txt").write_text("edited", encoding="utf-8")
    (repo / "loose.txt").write_text("x", encoding="utf-8")
    remote.git(repo, "branch", "side")

    report = await mirror.sync([entry("Mod")], root)
    (result,) = report.results
    assert result.kind == "updated" and result.branch == "master" and result.commit == tip
    assert result.discarded == 2 and "deleted 1 local branch" in result.text
    assert remote.sha(repo) == tip and remote.git(repo, "status", "--porcelain") == ""
    assert remote.git(repo, "branch", "--format=%(refname:short)") == "master"
    assert remote.git(repo, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/master"

    again = await mirror.sync([entry("Mod")], root)
    assert again.results[0].kind == "current" and again.results[0].text == ""


async def test_commits_are_refused(remote):
    await mirror.sync([entry("Mod")], remote.mirror)
    repo = remote.mirror / "Mod"
    (repo / "x.txt").write_text("x", encoding="utf-8")
    remote.git(repo, "add", "x.txt")
    with pytest.raises(subprocess.CalledProcessError):
        remote.git(repo, "commit", "-m", "nope")


async def test_sync_follows_the_pack_branch(remote):
    remote.git(remote.seed, "switch", "-c", "1.7.10")
    tip = remote.commit(remote.seed, "legacy")
    remote.git(remote.seed, "push", "origin", "1.7.10")
    await mirror.sync([entry("Mod")], remote.mirror)  # on master first, as the default branch

    report = await mirror.sync([entry("Mod", branch="1.7.10")], remote.mirror)
    (result,) = report.results
    assert result.kind == "updated" and result.branch == "1.7.10" and "was on master" in result.text
    assert remote.sha(remote.mirror / "Mod") == tip


async def test_missing_branch_fails_cleanly(remote):
    await mirror.sync([entry("Mod")], remote.mirror)
    report = await mirror.sync([entry("Mod", branch="nope")], remote.mirror)
    assert report.failed and "not found on origin" in report.failed[0].text


async def test_repos_left_out_of_the_daily_are_listed_then_moved(remote):
    await mirror.sync([entry("Mod")], remote.mirror)
    report = await mirror.sync([], remote.mirror)
    assert report.extra == ["Mod"] and (remote.mirror / "Mod").is_dir()
    report = await mirror.sync([], remote.mirror, prune=True)
    assert report.moved == ["Mod"] and (remote.mirror / mirror.REMOVED / "Mod" / ".git").exists()


async def test_a_fork_taken_over_by_the_org_replaces_the_old_source(remote, tmp_path):
    fork = tmp_path / "fork.git"
    remote.git(tmp_path, "clone", "--bare", str(remote.origin), str(fork))
    remote.git(remote.seed, "remote", "add", "fork", str(fork))
    tip = remote.commit(remote.seed, "org work")
    remote.git(remote.seed, "push", "fork", "master")
    # The pack took the mod from someone's repo, then from the org's fork of it.
    Path(remote.env["GIT_CONFIG_GLOBAL"]).write_text(
        f'[url "{remote.origin.as_posix()}"]\n\tinsteadOf = https://github.com/someone/Mod.git\n'
        f'[url "{fork.as_posix()}"]\n\tinsteadOf = https://github.com/GTNewHorizons/Mod.git\n',
        encoding="utf-8",
    )
    await mirror.sync([entry("Mod", "someone/Mod")], remote.mirror)

    report = await mirror.sync([entry("Mod", "GTNewHorizons/Mod")], remote.mirror)
    (result,) = report.results
    assert result.kind == "updated" and "source moved from someone/mod" in result.text
    assert report.extra == [] and remote.sha(remote.mirror / "Mod") == tip
    repo = remote.mirror / "Mod"
    assert remote.git(repo, "config", "remote.origin.url") == "https://github.com/GTNewHorizons/Mod.git"


def test_check_root_protects_work(tmp_path):
    work = tmp_path / "work"
    (work / "repo" / ".git").mkdir(parents=True)
    with pytest.raises(mirror.MirrorError, match="checkouts"):
        mirror.check_root(work, work)
    with pytest.raises(mirror.MirrorError, match="--adopt"):
        mirror.check_root(work, tmp_path / "other")
    mirror.check_root(work, tmp_path / "other", adopt=True)
    for other in ("{}", "[]", '{"repos": []}'):  # someone else's repos.json
        (work / mirror.INDEX_JSON).write_text(other, encoding="utf-8")
        with pytest.raises(mirror.MirrorError, match="--adopt"):
            mirror.check_root(work, tmp_path / "other")
    index = '{"synced": "2026-01-01T00:00:00+00:00", "repos": []}'
    (work / mirror.INDEX_JSON).write_text(index, encoding="utf-8")
    mirror.check_root(work, tmp_path / "other")
    mirror.check_root(tmp_path / "new", work)


def test_write_index_keeps_notes_around_the_managed_part(tmp_path):
    target = mirror.Target("Mod", "GTNewHorizons/Mod", "u", "1.7.10", {"Mod": "1.2"}, release={"Mod": "1.1"})
    report = mirror.Report([mirror.RepoResult(target, "current", branch="1.7.10", commit="abc")])
    info = PackInfo(daily_config="2.8.0-nightly-99", daily_build=99, release="2.7.4")
    (tmp_path / "CLAUDE.md").write_text("My own notes.\n", encoding="utf-8")

    mirror.write_index(tmp_path, info, report)
    text = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert text.startswith(mirror.START) and text.endswith("My own notes.\n") and "1.7.10" in text and "rg" in text
    mirror.write_index(tmp_path, info, report)  # again: replaced in place, not added twice
    assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8").count(mirror.START) == 1

    data = json.loads((tmp_path / mirror.INDEX_JSON).read_text(encoding="utf-8"))
    assert data["repos"][0]["mods"] == {"Mod": "1.2"}
    index = (tmp_path / mirror.INDEX_MD).read_text(encoding="utf-8")
    assert "| Mod | [GTNewHorizons/Mod](https://github.com/GTNewHorizons/Mod) | 1.7.10 | Mod 1.2 | Mod 1.1 |" in index
    assert (tmp_path / "AGENTS.md").is_file()
    assert (tmp_path / ".ignore").read_text(encoding="utf-8").splitlines() == mirror.IGNORE
    assert "Closed-source" not in text and "Minecraft and Forge" not in text

    (tmp_path / ".ignore").write_text("mine/\n_removed/\n", encoding="utf-8")
    (tmp_path / mirror_extra.CLOSED).mkdir()
    mirror.write_index(tmp_path, info, report)
    assert (tmp_path / ".ignore").read_text(encoding="utf-8").splitlines() == ["mine/", *mirror.IGNORE]
    assert "## Closed-source mods" in (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")


def test_cli_needs_a_mirror_folder(sandbox, monkeypatch):
    from nh_workbench import config

    monkeypatch.setattr(config, "config_path", lambda: sandbox.root / "none.toml")
    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(sandbox.root), "mirror", "sync"])
    assert res.exit_code == 2 and "--path" in res.output
    res = runner.invoke(app, ["--root", str(sandbox.root), "mirror", "sync", "--path", str(sandbox.root)])
    assert res.exit_code == 2 and "checkouts" in res.output


async def test_run_sync_reports_its_steps_and_writes_the_index(remote, monkeypatch):
    from nh_workbench import pack
    from nh_workbench.config import Config

    async def fake_load(cfg, force=False):
        return PackInfo(entries=[entry("Mod")], daily_config="2.8.0-nightly-99")

    monkeypatch.setattr(pack, "load", fake_load)
    cfg = Config(root=remote.root)
    steps = []
    opts = mirror.Options(closed=False, minecraft=False)
    outcome = await mirror.run_sync(cfg, remote.mirror, opts, lambda *step: steps.append(step))
    assert outcome.lines == [("green", "cloned Mod")] and not outcome.failed
    assert ("Syncing repos", 1, 1) in steps and steps[-1] == ("Writing the index", 0, 0)
    assert mirror.last_sync(remote.mirror)[1] == 1 and not mirror.needs_adopt(remote.mirror)
    with pytest.raises(mirror.MirrorError, match="checkouts"):
        await mirror.run_sync(cfg, remote.root, opts)


async def test_run_sync_makes_the_minecraft_sources_meanwhile(remote, monkeypatch):
    import asyncio

    from nh_workbench import pack
    from nh_workbench.config import Config

    started, cancelled, gate = [], [], asyncio.Event()

    async def fake_minecraft(root, cache, refresh=False):
        started.append(True)
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return "made from ExampleMod"

    async def fake_load(cfg, force=False):
        await asyncio.sleep(0)
        assert started  # running while the manifest loads
        gate.set()
        return PackInfo(entries=[entry("Mod")])

    monkeypatch.setattr(mirror_extra, "minecraft_src", fake_minecraft)
    monkeypatch.setattr(pack, "load", fake_load)
    cfg = Config(root=remote.root)
    outcome = await mirror.run_sync(cfg, remote.mirror, mirror.Options(closed=False))
    assert ("cyan", f"{mirror_extra.MINECRAFT}: made from ExampleMod") in outcome.lines

    async def failing_load(cfg, force=False):
        await asyncio.sleep(0)
        raise pack.PackError("offline")

    gate.clear()
    monkeypatch.setattr(pack, "load", failing_load)
    with pytest.raises(pack.PackError):
        await mirror.run_sync(cfg, remote.mirror, mirror.Options(closed=False))
    assert cancelled == [True]


def zeroed(path: Path) -> None:
    path.chmod(0o644)
    path.write_bytes(bytes(path.stat().st_size))


async def test_damaged_copies_are_repaired(remote):
    root, repo = remote.mirror, remote.mirror / "Mod"
    await mirror.sync([entry("Mod")], root)
    (repo / "first.txt").write_bytes(b"\0\0\0")
    zeroed(repo / ".git" / "index")
    (result,) = (await mirror.sync([entry("Mod")], root)).results
    assert (result.kind, result.text, result.discarded) == ("updated", "repaired its damaged index", 0)
    assert remote.git(repo, "status", "--porcelain") == "" and b"\0" not in (repo / "first.txt").read_bytes()

    remote.git(repo, "pack-refs", "--all")
    zeroed(repo / ".git" / "packed-refs")
    (result,) = (await mirror.sync([entry("Mod")], root)).results
    assert (result.kind, result.text) == ("cloned", "again, the old copy was damaged")
    assert remote.git(repo, "config", "remote.origin.pushurl") == mirror.PUSH_URL and remote.sha(repo)
    assert [p.name for p in root.iterdir()] == ["Mod"]
    assert (await mirror.sync([entry("Mod")], root)).results[0].kind == "current"


async def test_a_damaged_copy_stays_when_it_cannot_be_cloned_again(remote, monkeypatch):
    from nh_workbench import git, proc

    root, repo = remote.mirror, remote.mirror / "Mod"
    await mirror.sync([entry("Mod")], root)
    remote.git(repo, "pack-refs", "--all")
    zeroed(repo / ".git" / "packed-refs")

    async def offline(url, dest, branch=None):
        return proc.Result(128, "", "fatal: unable to access: Could not resolve host: github.com")

    monkeypatch.setattr(git, "clone", offline)
    (result,) = (await mirror.sync([entry("Mod")], root)).results
    assert result.kind == "failed" and result.text.startswith("damaged, and cloning it again failed")
    assert (repo / "first.txt").is_file() and [p.name for p in root.iterdir()] == ["Mod"]


async def test_a_stopped_sync_leaves_the_rest_for_the_next_one(remote, monkeypatch):
    import asyncio

    from nh_workbench import git, pack
    from nh_workbench.config import Config

    entries = [entry("Mod"), entry("Slow", "GTNewHorizons/Slow"), entry("Third", "GTNewHorizons/Third")]

    async def fake_load(cfg, force=False):
        return PackInfo(entries=entries, daily_config="2.8.0-nightly-99")

    stop, clone, dropped = asyncio.Event(), git.clone, []

    async def slow_clone(url, dest, branch=None):
        if "Slow" not in url:
            return await clone(url, dest, branch)
        stop.set()  # pressed while this one runs
        try:
            await asyncio.sleep(60)
        finally:
            dropped.append(dest.name)

    monkeypatch.setattr(pack, "load", fake_load)
    monkeypatch.setattr(git, "clone", slow_clone)
    cfg = Config(root=remote.root, concurrency=1)
    opts = mirror.Options(prune=True, closed=False, minecraft=False)
    outcome = await asyncio.wait_for(mirror.run_sync(cfg, remote.mirror, opts, stop=stop), 20)
    assert dropped == ["Slow"] and outcome.summary == "stopped after 1 of 3 repos, sync again for the rest"
    assert not outcome.failed and not mirror.needs_adopt(remote.mirror)  # known as a mirror: no question next time

    before = (remote.mirror / mirror.INDEX_JSON).read_text("utf-8")
    entries.pop(0)  # Mod left the daily: a stopped sync neither moves it away nor rewrites the index
    await mirror.run_sync(cfg, remote.mirror, opts, stop=stop)
    assert (remote.mirror / "Mod").is_dir() and (remote.mirror / mirror.INDEX_JSON).read_text("utf-8") == before


async def test_the_guard_leaves_a_shared_hooks_folder_alone(remote, tmp_path):
    shared = tmp_path / "my-hooks"
    shared.mkdir()
    (shared / "pre-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8", newline="\n")
    remote.git(remote.root, "config", "--global", "core.hooksPath", shared.as_posix())
    for _ in range(2):  # cloned, then updated
        await mirror.sync([entry("Mod")], remote.mirror)
        assert (shared / "pre-commit").read_text("utf-8") == "#!/bin/sh\nexit 0\n"
    repo = remote.mirror / "Mod"
    assert (repo / ".git" / "hooks" / "pre-commit").read_text("utf-8") == mirror.HOOK
    assert remote.git(repo, "rev-parse", "--git-path", "hooks") == ".git/hooks"
