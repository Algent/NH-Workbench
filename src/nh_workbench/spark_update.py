"""The spark tool (sparknh-reader) at its latest PyPI release: a checkout of this tool locks a version of it in
uv.lock, and the launchers (or uv run) install what the lock names at the next start. Run from a checkout of its own
(spark_reader in the config), it is left alone: pulling is how that one updates."""

import asyncio
import http.client
import json
import shutil
import tomllib
import urllib.request
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

import sparknh_reader
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

from . import APP_NAME, config, proc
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
    installed: str  # the version running now (of a checkout: what git describe says)
    locked: str = ""  # the version uv.lock names, in a checkout
    latest: str = ""  # the newest release on PyPI
    error: str = ""  # why PyPI could not be asked
    checkout: Path | None = None  # the checkout of the reader it runs from

    @property
    def newer(self) -> bool:
        """A release newer than the one running (a restart may already bring it: see pending)."""
        latest, installed = _version(self.latest), _version(self.installed)
        return bool(latest and installed and latest > installed)

    @property
    def pending(self) -> bool:
        """The lock names a newer version than the one running: a restart installs it."""
        locked, installed = _version(self.locked), _version(self.installed)
        return bool(not self.checkout and locked and installed and locked > installed)

    @property
    def behind(self) -> bool:
        """The lock (or, outside a checkout, what runs) is older than the latest release."""
        latest, current = _version(self.latest), _version(self.locked or self.installed)
        return bool(latest and current and latest > current)


def running_checkout() -> Path | None:
    """The checkout the reader runs from (spark_reader, or uv's --with-editable), None for an installed package."""
    folder = Path(sparknh_reader.__file__).resolve().parents[2]
    return folder if config.is_reader_checkout(folder) else None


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


def _allowed() -> SpecifierSet:
    """The versions this tool works with, by its own requirement: uv locks no other."""
    try:
        found = [Requirement(r) for r in metadata.requires(APP_NAME) or ()]
    except metadata.PackageNotFoundError:
        found = []
    return next((r.specifier for r in found if r.name == SPARK and not r.extras), SpecifierSet())


def latest_release(data: dict, pre: bool, allowed: SpecifierSet | None = None) -> str:
    """The newest release in PyPI's JSON, leaving out yanked ones, those not allowed, and pre-releases unless pre."""
    best: Version | None = None
    for text, files in data.get("releases", {}).items():
        v = _version(text)
        if v is None or not files or all(f.get("yanked") for f in files) or (v.is_prerelease and not pre):
            continue
        if allowed is not None and not allowed.contains(v, prereleases=True):
            continue
        best = v if best is None else max(best, v)
    return str(best) if best else ""


def _fetch() -> dict:
    req = urllib.request.Request(PYPI, headers={"User-Agent": APP_NAME, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


async def check(checkout: Path | None) -> ReaderState:
    own = running_checkout()
    if own:
        described = await git(own, "describe", "--tags", "--always", "--dirty")
        return ReaderState(described.out.strip() if described.ok else "", checkout=own)
    st = ReaderState(installed(), locked(checkout))
    try:
        data = await asyncio.to_thread(_fetch)
    except (OSError, ValueError, http.client.HTTPException) as e:
        st.error = str(getattr(e, "reason", e))
        return st
    current = _version(st.locked or st.installed)
    # uv takes pre-releases while the requirement names one (>=0.1.0rc4), so the check does while one is in use.
    st.latest = latest_release(data, pre=current is None or current.is_prerelease, allowed=_allowed())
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
    """The checkout's one change is uv.lock, with no version changed but the spark tool's: what an update of it
    leaves. It can also bring or drop packages the spark tool needs, and a newer uv writes the file its own way."""
    res, committed = await asyncio.gather(
        git(checkout, "status", "--porcelain"), git(checkout, "show", f"HEAD:./{LOCK}")
    )
    if not (res.ok and committed.ok) or [line[3:] for line in res.out.splitlines()] != [LOCK]:
        return False

    def others(text: str) -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for p in tomllib.loads(text).get("package", []):
            if p.get("name") != SPARK:
                found.setdefault(p.get("name"), set()).add(p.get("version"))
        return found

    try:
        before, now = others(committed.out), others((checkout / LOCK).read_text(encoding="utf-8"))
        return all(now.get(name, versions) == versions for name, versions in before.items())
    except (OSError, ValueError):
        return False


async def restore_lock(checkout: Path) -> bool:
    return (await git(checkout, "checkout", "--", LOCK)).ok
