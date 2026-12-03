"""The spark tool (sparknh-reader) at its latest PyPI release: a checkout of this tool locks a version of it in
uv.lock, and the launchers (or uv run) install what the lock names at the next start."""

import asyncio
import json
import shutil
import tomllib
import urllib.request
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

from packaging.version import InvalidVersion, Version

from . import APP_NAME, proc
from .config import SPARK
from .git import git

PYPI = f"https://pypi.org/pypi/{SPARK}/json"
LOCK = "uv.lock"


def _version(text: str) -> Version | None:
    try:
        return Version(text) if text else None
    except InvalidVersion:
        return None


@dataclass
class ReaderState:
    installed: str  # the version running now
    locked: str = ""  # the version uv.lock names, in a checkout
    latest: str = ""  # the newest release on PyPI
    error: str = ""  # why PyPI could not be asked

    @property
    def newer(self) -> bool:
        """A release newer than the one running (a restart may already bring it: see pending)."""
        latest, installed = _version(self.latest), _version(self.installed)
        return bool(latest and installed and latest > installed)

    @property
    def pending(self) -> bool:
        """The lock names a newer version than the one running: a restart installs it."""
        locked, installed = _version(self.locked), _version(self.installed)
        return bool(locked and installed and locked > installed)

    @property
    def behind(self) -> bool:
        """The lock (or, outside a checkout, what runs) is older than the latest release."""
        latest, current = _version(self.latest), _version(self.locked or self.installed)
        return bool(latest and current and latest > current)


def installed() -> str:
    try:
        return metadata.version(SPARK)
    except metadata.PackageNotFoundError:
        return ""


def locked(checkout: Path | None) -> str:
    """The version of the spark tool uv.lock names."""
    if checkout is None:
        return ""
    try:
        data = tomllib.loads((checkout / LOCK).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return ""
    return next((p.get("version", "") for p in data.get("package", []) if p.get("name") == SPARK), "")


def latest_release(data: dict, pre: bool) -> str:
    """The newest release in PyPI's JSON, leaving out yanked ones, and pre-releases unless pre."""
    best: Version | None = None
    for text, files in data.get("releases", {}).items():
        v = _version(text)
        if v is None or not files or all(f.get("yanked") for f in files) or (v.is_prerelease and not pre):
            continue
        best = v if best is None else max(best, v)
    return str(best) if best else ""


def _fetch() -> dict:
    req = urllib.request.Request(PYPI, headers={"User-Agent": APP_NAME, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


async def check(checkout: Path | None) -> ReaderState:
    st = ReaderState(installed(), locked(checkout))
    try:
        data = await asyncio.to_thread(_fetch)
    except (OSError, ValueError) as e:
        st.error = str(getattr(e, "reason", e))
        return st
    current = _version(st.locked or st.installed)
    # uv takes pre-releases while the requirement names one (>=0.1.0rc4), so the check does while one is in use.
    st.latest = latest_release(data, pre=current is None or current.is_prerelease)
    return st


async def update(checkout: Path, st: ReaderState) -> tuple[ReaderState, str]:
    """Lock the latest release in the checkout. Returns the new state and what to tell."""
    uv = shutil.which("uv")
    if uv is None:
        return st, "Not updated: uv not found"
    before = locked(checkout)
    res = await proc.run(uv, "lock", "--upgrade-package", SPARK, cwd=checkout, timeout=300)
    st.locked = locked(checkout)
    if not res.ok:
        return st, f"Not updated: {res.message}"
    if st.locked == before:
        return st, f"Not updated: uv keeps {SPARK} {before or '?'} (pyproject.toml may hold it back)"
    return st, f"Spark tool updated to {st.locked} (was {before}). Restart the tool to use it."


async def only_lock_changed(checkout: Path) -> bool:
    """The checkout's one change is uv.lock: what a spark tool update leaves."""
    res = await git(checkout, "status", "--porcelain")
    return res.ok and [line[3:] for line in res.out.splitlines()] == [LOCK]


async def restore_lock(checkout: Path) -> bool:
    return (await git(checkout, "checkout", "--", LOCK)).ok
