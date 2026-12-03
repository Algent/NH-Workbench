"""The spark tool's update from Settings: PyPI's latest release, uv.lock, and the self-update around it."""

from pathlib import Path

import pytest

from nh_workbench import proc, spark_update, views
from nh_workbench.spark_update import ReaderState


def lock(version: str) -> str:
    return f'version = 1\n\n[[package]]\nname = "sparknh-reader"\nversion = "{version}"\n'


def releases(*versions: str, yanked: tuple[str, ...] = (), empty: tuple[str, ...] = ()) -> dict:
    files = {v: [{"yanked": v in yanked}] for v in versions}
    return {"releases": {**files, **{v: [] for v in empty}, "not-a-version": [{}]}}


def test_latest_release():
    data = releases("0.1.0rc3", "0.1.0rc4", "0.1.0", "0.2.0rc1", "0.1.1", yanked=("0.1.1",), empty=("0.3.0",))
    assert spark_update.latest_release(data, pre=True) == "0.2.0rc1"
    assert spark_update.latest_release(data, pre=False) == "0.1.0"
    assert spark_update.latest_release({}, pre=True) == ""


def test_locked(tmp_path: Path):
    assert spark_update.locked(tmp_path) == "" and spark_update.locked(None) == ""
    (tmp_path / "uv.lock").write_text(lock("0.1.0rc4"), encoding="utf-8")
    assert spark_update.locked(tmp_path) == "0.1.0rc4"


async def test_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "uv.lock").write_text(lock("0.1.0rc4"), encoding="utf-8")
    monkeypatch.setattr(spark_update, "installed", lambda: "0.1.0rc4")
    st = await spark_update.check(tmp_path)
    assert st.error == "no PyPI in tests" and not st.behind

    monkeypatch.setattr(spark_update, "_fetch", lambda: releases("0.1.0rc4", "0.1.0rc5"))
    st = await spark_update.check(tmp_path)
    assert (st.latest, st.locked, st.behind, st.pending) == ("0.1.0rc5", "0.1.0rc4", True, False)


def test_reader_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert views.reader_entry(ReaderState("1.0"))[1].startswith("installed as a package")
    monkeypatch.setattr(views, "tool_checkout", lambda: tmp_path)
    assert views.reader_entry(None)[1] == "checking for updates"
    assert views.reader_entry(ReaderState("1.0", "1.0", error="offline"))[1] == "could not check: offline"
    assert views.reader_entry(ReaderState("1.0", "1.0", "1.0"))[1] == "up to date, sparknh-reader 1.0"
    assert views.reader_entry(ReaderState("1.0", "1.0", "1.1")) == ("Update the spark tool (1.0 → 1.1)", None)
    assert views.reader_entry(ReaderState("1.0", "1.1", "1.1"))[1] == "updated to 1.1: restart the tool to use it"


@pytest.fixture
def fake_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """uv lock --upgrade-package: writes the lock of version 2.0 in the folder it runs in."""
    calls = []

    async def run(*args: str, cwd: Path | None = None, **kwargs) -> proc.Result:
        calls.append(args[1:])
        assert cwd is not None
        (cwd / "uv.lock").write_text(lock("2.0"), encoding="utf-8")
        return proc.Result(0, "", "")

    monkeypatch.setattr(spark_update.shutil, "which", lambda name: "uv")
    monkeypatch.setattr(spark_update.proc, "run", run)
    return calls


async def test_update(tmp_path: Path, fake_uv):
    (tmp_path / "uv.lock").write_text(lock("1.0"), encoding="utf-8")
    st, message = await spark_update.update(tmp_path, ReaderState("1.0", "1.0", "2.0"))
    assert fake_uv == [("lock", "--upgrade-package", "sparknh-reader")]
    assert st.locked == "2.0" and st.pending and not st.behind
    assert message == "Spark tool updated to 2.0 (was 1.0). Restart the tool to use it."

    st, message = await spark_update.update(tmp_path, st)  # nothing newer
    assert message.startswith("Not updated: uv keeps sparknh-reader 2.0")


async def test_self_update_keeps_the_spark_update(sandbox, fake_uv, monkeypatch: pytest.MonkeyPatch):
    """A spark tool update leaves uv.lock changed: the tool's own pull puts it back first, then locks again."""
    from nh_workbench import ops

    (sandbox.seed / "uv.lock").write_text(lock("1.0"), encoding="utf-8")
    sandbox.git(sandbox.seed, "add", "uv.lock")
    sandbox.git(sandbox.seed, "commit", "-m", "lock")
    sandbox.git(sandbox.seed, "push", "origin", "master")
    sandbox.git(sandbox.work, "pull", "-q")
    tip = sandbox.push_upstream("new feature")
    (sandbox.work / "uv.lock").write_text(lock("1.5"), encoding="utf-8")  # the spark update from Settings

    monkeypatch.setattr(views, "tool_checkout", lambda: sandbox.work)
    st = await ops.fetch_repo(sandbox.cfg, sandbox.work)
    st, message, updated = await views.update_tool(sandbox.cfg, st)
    assert updated and sandbox.sha(sandbox.work) == tip, message
    assert spark_update.locked(sandbox.work) == "2.0" and len(fake_uv) == 1
