"""What the tool needs from outside, git, the GitHub CLI and SSH: whether each works, and how to fix it."""

import asyncio
import sys
from dataclasses import dataclass

from . import git, github
from .config import Config
from .proc import run

INSTALL_GH = {"win32": "winget install GitHub.cli", "darwin": "brew install gh"}.get(
    sys.platform, "see https://cli.github.com"
)
_PROBE = "GTNewHorizons/DreamAssemblerXXL"  # any public repo: SSH asks for a key even to read those


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    text: str
    fix: str = ""


async def check_git() -> Check:
    res = await run("git", "--version", timeout=20)
    if res.ok:
        return Check("git", True, res.out.strip().removeprefix("git version "))
    fix = "Install it from https://git-scm.com, then restart"
    return Check("git", False, "not found: nothing works without it", fix)


async def check_gh() -> Check:
    name = "GitHub CLI (gh)"
    login, error = await github.viewer()
    if login:
        return Check(name, True, f"logged in as {login}")
    needs = "PRs, reviews and Cleanup need it"
    if error == github.NO_GH:
        fix = f"Install it ({INSTALL_GH}), run `gh auth login` in a terminal, then restart"
        return Check(name, False, f"not installed: {needs}", fix)
    if error == github.NO_LOGIN:
        return Check(name, False, f"not logged in: {needs}", "Run `gh auth login` in a terminal, then refresh")
    return Check(name, False, f"GitHub did not answer: {error}", "Check the connection")


async def check_ssh(cfg: Config) -> Check:
    name = "SSH to GitHub"
    if cfg.clone_protocol != "ssh":
        return Check(name, True, "not needed: clones use HTTPS")
    res = await git.probe(git.clone_url("github.com", _PROBE, "ssh"))
    if res.ok:
        return Check(name, True, "works")
    first = (res.err.strip().splitlines() or [res.message])[0]  # git's last line is only general advice
    if "Could not resolve hostname" in res.err:
        return Check(name, False, "GitHub cannot be reached", "Check the connection")
    why = "no key for GitHub, or its host key is not known yet" if git.ssh_refused(res) else first
    fix = "Clone over HTTPS instead (Settings), or run `ssh -T git@github.com` in a terminal to see why"
    return Check(name, False, f"does not work ({why}): cloning needs it", fix)


async def run_checks(cfg: Config) -> list[Check]:
    return list(await asyncio.gather(check_git(), check_gh(), check_ssh(cfg)))
