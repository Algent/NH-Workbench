import asyncio
import sys
import time

import pytest

from nh_workbench import proc


async def test_cancelled_run_kills_and_reaps_the_process(tmp_path, monkeypatch):
    started = []
    real = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        started.append(await real(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    task = asyncio.create_task(proc.run(sys.executable, "-c", "import time; time.sleep(60)"))
    for _ in range(200):
        if started:
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.2)  # let it reach communicate()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert started and started[0].returncode is not None  # killed and waited for, not left running


def _alive(pid: int) -> bool:
    import os
    import subprocess

    if sys.platform == "win32":
        found = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return str(pid) in found.stdout
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


async def test_cancelled_run_kills_what_the_process_started(tmp_path):
    """Like Git for Windows' git.exe, a launcher whose child holds the pipes: both go, and the task ends."""
    pid_file = tmp_path / "child.pid"
    launcher = (
        "import subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pid_file)!r}, 'w').write(str(child.pid)); "
        "time.sleep(60)"
    )
    task = asyncio.create_task(proc.run(sys.executable, "-c", launcher))
    for _ in range(250):
        if pid_file.exists() and pid_file.read_text():
            break
        await asyncio.sleep(0.02)
    child = int(pid_file.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    for _ in range(100):
        if not _alive(child):
            break
        await asyncio.sleep(0.05)
    assert not _alive(child)


def test_terminal_command_per_platform(tmp_path, monkeypatch):
    found: set[str] = set()
    monkeypatch.setattr(proc.shutil, "which", lambda name: name if name in found else None)
    monkeypatch.setattr(proc.sys, "platform", "win32")
    assert proc.terminal_command(tmp_path) == ["powershell.exe"]
    found.add("wt")
    assert proc.terminal_command(tmp_path) == ["wt", "-w", "new", "-d", str(tmp_path)]

    monkeypatch.setattr(proc.sys, "platform", "darwin")
    assert proc.terminal_command(tmp_path) == ["open", "-a", "Terminal", str(tmp_path)]

    monkeypatch.setattr(proc.sys, "platform", "linux")
    monkeypatch.delenv("TERMINAL", raising=False)
    with pytest.raises(OSError, match="TERMINAL"):
        proc.terminal_command(tmp_path)
    found.update({"konsole", "xterm"})
    assert proc.terminal_command(tmp_path) == ["konsole"]
    monkeypatch.setenv("TERMINAL", "kitty --single-instance")
    assert proc.terminal_command(tmp_path) == ["kitty", "--single-instance"]


@pytest.mark.parametrize(
    ("err", "message"),
    [
        (
            "error: Your local changes would be overwritten:\n\ta.txt\nPlease commit them.\nAborting\n",
            "error: Your local",
        ),
        (
            "git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.\n\n"
            "Please make sure you have the correct access rights\nand the repository exists.\n",
            "git@github.com: Permission denied",
        ),
        ("gh: something\nlast line\n", "last line"),
    ],
)
def test_message_is_the_reason(err, message):
    assert proc.Result(1, "", err).message.startswith(message)


def test_open_path_says_why_it_failed(tmp_path, monkeypatch):
    def missing(*_):
        raise FileNotFoundError(2, "No such file")

    monkeypatch.setattr(proc.os, "startfile", missing, raising=False)
    monkeypatch.setattr(proc, "launch", missing)
    assert "No such file" in proc.open_path(tmp_path / "gone")


@pytest.mark.skipif(sys.platform != "win32", reason="cmd only")
def test_scripts_start_with_spaces_in_both_paths(tmp_path):
    script, folder = tmp_path / "my tools" / "idea.cmd", tmp_path / "my repos" / "A & B"
    script.parent.mkdir()
    folder.mkdir(parents=True)
    script.write_text('@echo off\r\n>"%~dp0opened.txt" echo "%~1"\r\n', encoding="ascii")
    proc.launch(str(script), str(folder))
    opened = script.parent / "opened.txt"
    for _ in range(100):
        if opened.exists() and opened.read_text().strip():
            break
        time.sleep(0.05)
    assert opened.read_text().strip() == f'"{folder}"'


def _launcher(pid_file) -> str:
    return (
        "import subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pid_file)!r}, 'w').write(str(child.pid)); "
        "time.sleep(60)"
    )


async def test_more_cancels_do_not_stop_the_kill(tmp_path):
    """A window that closes cancels what runs twice: the second one used to leave git running."""
    pid_file = tmp_path / "child.pid"
    task = asyncio.create_task(proc.run(sys.executable, "-c", _launcher(pid_file)))
    for _ in range(250):
        if pid_file.exists() and pid_file.read_text():
            break
        await asyncio.sleep(0.02)
    for _ in range(4):
        task.cancel()
        await asyncio.sleep(0.01)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert not _alive(int(pid_file.read_text()))


@pytest.mark.parametrize("writes", [True, False])
async def test_a_cancel_while_the_process_starts(tmp_path, monkeypatch, writes):
    real, done = asyncio.create_subprocess_exec, tmp_path / "done"
    started = []

    async def slow(*args, **kwargs):
        started.append(await real(*args, **kwargs))
        await asyncio.sleep(0.3)  # a busy machine: the process runs before its pipes are connected
        return started[0]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", slow)
    code = f"import sys, time; text = sys.stdin.read(); time.sleep(0.5); open({str(done)!r}, 'w').write(text)"
    task = asyncio.create_task(proc.run(sys.executable, "-c", code, stdin="all of it", writes=writes))
    while not started:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert started[0].returncode is not None and done.exists() == writes and not proc.writing
    assert not writes or done.read_text() == "all of it"
