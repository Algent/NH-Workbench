"""DreamAssemblerXXL's data: its catalog of mods and the manifests of its builds.

They are hundreds of small files, so a sparse, shallow git clone of them is kept in the cache folder: one request
brings what changed, without a GitHub token, and the catalog always goes with the manifests.
"""

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .config import cache_dir
from .git import remove_tree
from .proc import TIMED_OUT, Result, run

log = logging.getLogger(__name__)

URL = "https://github.com/GTNewHorizons/DreamAssemblerXXL.git"
BRANCH = "master"
SCHEMA = 2  # the catalog and manifest format read here
MAX_AGE = 3600
FILES = (
    "/catalog/format.json",
    "/catalog/config.json",
    "/catalog/translations.json",
    "/catalog/mods/",
    "/catalog/state/",
    "/releases/manifests/",
    "/automated-builds-metadata/",
    "/gtnh-modpack.json",
)
# Repos every build pulls in besides the mods, kept apart from them in the catalog: the configs (with the quests,
# scripts and txloader files), pinned per build by the manifest's "config", and the translations, always the latest.
COMPONENTS = ("config", "translations")
_STAMP = "nh-workbench-checked"  # in .git: touched when the copy was last found up to date
_lock = asyncio.Lock()


class DataError(Exception):
    """No pack data at all."""


class FormatError(Exception):
    """The files are not laid out as this version of the tool reads them."""


@dataclass
class Data:
    folder: Path
    mods: dict[str, dict]  # id -> catalog entry, with its "private" flag and, once asked for, its "versions"
    components: dict[str, dict]  # config and translations -> their name and repo_url
    releases: list[str]  # names of the builds with a manifest
    counters: dict[str, dict] = field(default_factory=dict)  # daily, experimental -> latest, latest_successful
    warning: str = ""  # why this is an older copy

    @property
    def fetched(self) -> datetime:
        return datetime.fromtimestamp((self.folder / ".git" / _STAMP).stat().st_mtime, UTC)

    def manifest(self, name: str) -> dict:
        """A build's manifest with mods by name, GitHub and external ones apart, as those up to 2.8.4 are written:
        later ones list catalog ids. Raises FormatError."""
        try:
            return self._manifest(name)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            raise FormatError(f"{type(e).__name__}: {e}") from e

    def _manifest(self, name: str) -> dict:
        raw = _json(self.folder / "releases" / "manifests" / f"{name}.json")
        if raw.get("schema_version", 1) == 1:
            return raw
        if raw["schema_version"] != SCHEMA:
            raise FormatError(f"manifest format {raw['schema_version']}")
        out = {**raw, "github_mods": {}, "external_mods": {}}
        for mod_id, info in out.pop("mods").items():
            mod = self.mods.get(mod_id, {})
            section = "external_mods" if is_external(mod) else "github_mods"
            out[section][mod.get("name", mod_id)] = {"version": info["version_tag"], "side": info.get("side")}
        return out


def is_external(mod: dict) -> bool:
    if section := mod.get("legacy_section"):
        return section == "external_mods"
    return bool(mod.get("external_url")) and not mod.get("repo_url")


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def read(folder: Path) -> Data:
    try:
        schema = _json(folder / "catalog" / "format.json")["schema_version"]
        if schema != SCHEMA:
            raise FormatError(f"catalog format {schema}")
        mods = {p.stem: _json(p) for p in (folder / "catalog" / "mods").glob("*.json")}
        for mod_id, mod in mods.items():
            state = folder / "catalog" / "state" / f"{mod_id}.json"
            mod["private"] = state.is_file() and bool(_json(state).get("private"))
            mod["name"]  # noqa: B018 - every entry needs one
        manifests = folder / "releases" / "manifests"
        data = Data(
            folder,
            mods,
            {k: {key: c.get(key) for key in ("name", "repo_url")} for k in COMPONENTS if (c := _component(folder, k))},
            [n for n in _json(folder / "gtnh-modpack.json")["releases"] if (manifests / f"{n}.json").is_file()],
        )
        for path in (folder / "automated-builds-metadata").glob("*.json"):
            data.counters[path.stem] = _json(path)
        if not data.manifest("daily")["github_mods"]:
            raise FormatError("no mods in the daily manifest")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise FormatError(f"{type(e).__name__}: {e}") from e
    return data


def _component(folder: Path, kind: str) -> dict | None:
    path = folder / "catalog" / f"{kind}.json"
    return _json(path) if path.is_file() else None


def _read_versions(folder: Path, mod_id: str) -> list[dict]:
    """Each version of a mod with where its jar comes from and its checksum."""
    path = folder / "catalog" / "versions" / f"{mod_id}.jsonl"
    if not path.is_file():
        return []
    versions = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            v = json.loads(line)
            wanted = {key: v.get(key) for key in ("version_tag", "filename", "sha256")}
            versions.append({**wanted, "download_url": (v.get("origin") or {}).get("download_url")})
    return versions


# --- the clone ------------------------------------------------------------------------------------


def folder() -> Path:
    return cache_dir() / "DreamAssemblerXXL"


async def _git(repo: Path, *args: str, stdin: str | None = None) -> Result:
    # The folder is named outright: git must never look for a repo further up when this one is broken.
    where = (f"--git-dir={repo / '.git'}", f"--work-tree={repo}")
    res = None
    try:
        res = await run("git", *where, *args, cwd=repo, stdin=stdin, timeout=300)
        return res
    finally:
        if res is None or res.code == TIMED_OUT:  # killed: its locks would stop every later refresh
            for lock in [*(repo / ".git").glob("*.lock"), *(repo / ".git" / "info").glob("*.lock")]:
                with contextlib.suppress(OSError):
                    lock.unlink()


async def _sparse(repo: Path, patterns: Iterable[str]) -> Result:
    return await _git(repo, "sparse-checkout", "set", "--no-cone", "--stdin", stdin="\n".join(patterns) + "\n")


async def _pull(repo: Path) -> str:
    """Fetch and check out the latest commit. Returns the error, "" when it worked."""
    for args in (
        ("fetch", "--quiet", "--depth=1", "--no-tags", "--filter=blob:none", "origin", BRANCH),
        ("checkout", "--quiet", "--force", "--detach", "FETCH_HEAD"),
    ):
        res = await _git(repo, *args)
        if not res.ok:
            return res.message
    return ""


async def _make(repo: Path) -> str:
    """Clone from scratch, replacing what is there only once it worked. Returns the error, "" when it worked."""
    new = repo.with_name(repo.name + ".new")
    remove_tree(new)
    new.mkdir(parents=True)
    settings = {
        "remote.origin.url": URL,
        "remote.origin.promisor": "true",
        "remote.origin.partialclonefilter": "blob:none",
        "core.autocrlf": "false",
    }
    res = await run("git", "init", "--quiet", str(new))
    for key, value in settings.items():
        if res.ok:
            res = await _git(new, "config", key, value)
    if res.ok:
        res = await _sparse(new, FILES)
    error = await _pull(new) if res.ok else res.message
    if not error:
        try:
            remove_tree(repo)
            new.rename(repo)
        except OSError as e:
            error = str(e)
    if error:
        remove_tree(new)
    return error


async def _head(repo: Path) -> str:
    if not (repo / ".git").is_dir():
        return ""
    res = await _git(repo, "rev-parse", "--verify", "HEAD")
    return res.out.strip() if res.ok else ""


async def _update(repo: Path, force: bool) -> str:
    """Bring the copy up to date. Returns why it is still the older one, "" when it is not."""
    before = await _head(repo)
    error = await _pull(repo) if before else ""
    if not before or (error and force):  # asked for by hand: also gets past a damaged copy
        error = await _make(repo)
    if error:
        if not before:
            raise DataError(f"Could not download the pack data from {URL}: {error}")
        return f"Could not refresh the pack data: {error}"
    (repo / ".git" / _STAMP).touch()
    try:
        await asyncio.to_thread(read, repo)
    except FormatError as e:
        why = f"DreamAssemblerXXL changed its data, NH Workbench needs an update to read it ({e})"
        if before and (await _git(repo, "checkout", "--quiet", "--force", "--detach", before)).ok:
            return f"{why}. Showing the last data it could read."
        raise DataError(why) from e
    return ""


async def load(closed: Iterable[str] = (), force: bool = False) -> Data:
    """The data, checked for changes at most once an hour unless forced. closed: names of the mods whose versions
    (where their jars come from) are needed too."""
    repo = folder()
    async with _lock:
        stamp = repo / ".git" / _STAMP
        warning = ""
        if force or not stamp.is_file() or time.time() - stamp.stat().st_mtime > MAX_AGE:
            warning = await _update(repo, force)
            if warning:
                log.warning(warning)
        try:
            data = await asyncio.to_thread(read, repo)
        except FormatError as e:
            raise DataError(f"Could not read the pack data in {repo}: {e}") from e
        data.warning = warning
        await _add_versions(data, {name.lower() for name in closed})
    return data


async def _add_versions(data: Data, names: set[str]) -> None:
    ids = sorted(i for i, mod in data.mods.items() if mod["name"].lower() in names)
    patterns = [*FILES, *(f"/catalog/versions/{i}.jsonl" for i in ids)]
    current = data.folder / ".git" / "info" / "sparse-checkout"
    if not current.is_file() or current.read_text(encoding="utf-8").split("\n")[:-1] != patterns:
        res = await _sparse(data.folder, patterns)
        if not res.ok:
            log.warning("No versions of the closed-source mods: %s", res.message)
    for mod_id in ids:
        data.mods[mod_id]["versions"] = _read_versions(data.folder, mod_id)
