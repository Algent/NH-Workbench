"""The spark tool's update from Settings: PyPI's latest release, uv.lock, and the self-update around it."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import sparknh_reader
from packaging.specifiers import SpecifierSet

from nh_workbench import config, proc, spark_update, views
from nh_workbench.spark_update import ReaderState

REAL_ALLOWED = spark_update._allowed  # before conftest replaces it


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


def test_only_releases_this_tool_works_with_are_offered():
    data = releases("0.1.0", "0.1.7", "0.2.0", "0.3.0rc1")
    assert spark_update.latest_release(data, pre=True, allowed=SpecifierSet(">=0.1.6,<0.2")) == "0.1.7"
    assert "0.1.7" in REAL_ALLOWED() and "0.1.5" not in REAL_ALLOWED()  # refresh_outdated() came with 0.1.6


def reader_copy(folder: Path) -> Path:
    shutil.copytree(Path(sparknh_reader.__file__).parent, folder / "src" / "sparknh_reader")
    return folder


def test_the_reader_runs_from_the_checkout_set(tmp_path: Path):
    checkout = reader_copy(tmp_path / "SparkNH-Reader")
    code = "import nh_workbench.spark_update as s; print(s.sparknh_reader.app_name(), s.running_checkout())"

    def run(value: str) -> str:
        env = {**os.environ, config.SPARK_READER_ENV: value}
        return subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout

    assert run(str(checkout)).strip() == f"nh-workbench {checkout.resolve()}"
    assert run("") == run(str(tmp_path / "gone")) == "nh-workbench None\n"  # the installed package


def test_the_checkout_comes_from_the_config_or_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: path)
    monkeypatch.delenv(config.SPARK_READER_ENV, raising=False)
    assert config.reader_checkout() is None
    config.save_setting(("spark_reader",), "C:/dev/SparkNH-Reader", path)
    assert config.reader_checkout() == config.load(path=path).spark_reader == Path("C:/dev/SparkNH-Reader")
    monkeypatch.setenv(config.SPARK_READER_ENV, "")
    assert config.reader_checkout() is None
    monkeypatch.delenv(config.SPARK_READER_ENV)
    path.write_text("spark_reader = ", encoding="utf-8")  # load() says so
    assert config.reader_checkout() is None


async def test_a_checkout_is_described_not_checked_against_pypi(sandbox, monkeypatch: pytest.MonkeyPatch):
    sandbox.git(sandbox.work, "tag", "0.1.7")
    monkeypatch.setattr(spark_update, "running_checkout", lambda: sandbox.work)
    monkeypatch.setattr(spark_update, "_fetch", lambda: releases("9.9"))
    st = await spark_update.check(sandbox.work)
    assert (st.installed, st.latest, st.behind, st.newer) == ("0.1.7", "", False, False)
    st.locked = "0.1.8"  # the lock is of the package, which is not what runs
    assert not st.pending and views.reader_entry(st)[1] == f"runs from {sandbox.work} at 0.1.7"
    (sandbox.work / "new.txt").touch()
    (sandbox.work / "first.txt").write_text("edited", encoding="utf-8")
    assert (await spark_update.check(None)).installed == "0.1.7-dirty"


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


async def test_only_the_spark_tools_own_lock_change_is_put_back(sandbox):
    def write(spark: str, other: str) -> None:
        packages = "".join(
            f'[[package]]\nname = "{n}"\nversion = "{v}"\n\n' for n, v in (("sparknh-reader", spark), ("rich", other))
        )
        (sandbox.work / "uv.lock").write_text(f"version = 1\n\n{packages}", encoding="utf-8")

    write("0.1.6", "14.0")
    sandbox.git(sandbox.work, "add", "uv.lock")
    sandbox.git(sandbox.work, "commit", "-q", "-m", "lock")
    write("0.1.7", "14.0")
    assert await spark_update.only_lock_changed(sandbox.work)
    lock_file = sandbox.work / "uv.lock"
    text = lock_file.read_text("utf-8").replace("version = 1\n", "version = 1\nrevision = 3\n", 1)
    lock_file.write_text(f'{text}[[package]]\nname = "new-dependency"\nversion = "1.0"\n', encoding="utf-8")
    assert await spark_update.only_lock_changed(sandbox.work)
    write("0.1.7", "15.0")  # an edit of the user's own
    assert not await spark_update.only_lock_changed(sandbox.work)
