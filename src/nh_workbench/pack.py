import asyncio
import hashlib
import http.client
import re
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from . import APP_NAME, daxxl, git
from .config import Config, cache_dir
from .daxxl import COMPONENTS
from .models import Build, CloneJob, PackEntry, PackInfo, RepoState
from .proc import Result

_GITHUB_URL = re.compile(r"github\.com/([^/]+)/([^/#?]+?)(?:\.git)?(?:/tree/([^?#]+?))?/?$", re.IGNORECASE)
_STABLE = re.compile(r"^\d+(\.\d+)+$")
_VERSION = re.compile(r"^\d+(\.\d+)+(-|$)")
JAR_FOLDER = "_GTNH_Closed_Source"
PackError = daxxl.DataError


def parse_github_url(url: str | None) -> tuple[str | None, str | None]:
    """Return (owner/name, branch) for a GitHub URL, (None, None) for anything else."""
    m = _GITHUB_URL.search(url or "")
    return (f"{m[1]}/{m[2]}", m[3]) if m else (None, None)


def latest_release(names: Iterable[str]) -> str | None:
    """Highest plain version among DAXXL's release names (betas, RCs and dailies are skipped)."""
    stable = [n for n in names if _STABLE.match(n)]
    return max(stable, key=lambda n: tuple(int(part) for part in n.split(".")), default=None)


def release_branch(release: str) -> str:
    """Maintenance branch of a release in the mod repos: 2.9.0 -> release/2.9.x, "" for a rolling build."""
    return "release/" + ".".join(release.split(".")[:2]) + ".x" if _VERSION.match(release) else ""


def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _new_entry(name: str, kind: str, asset: dict, source: dict) -> PackEntry:
    if kind == "github":
        repo, _ = parse_github_url(asset.get("repo_url"))
        return PackEntry(
            name=name,
            kind=kind,
            version="",
            repo=repo or f"GTNewHorizons/{name}",
            private=bool(asset.get("private")),
            license=asset.get("license"),
            url=asset.get("repo_url"),
        )
    repo, branch = parse_github_url(asset.get("external_url"))
    if not repo:  # downloaded from elsewhere (CurseForge, a forum), but DAXXL may still know the source
        repo, branch = parse_github_url(asset.get("repo_url"))
    return PackEntry(
        name=name,
        kind=kind,
        version="",
        repo=source.get("repo", repo),
        host=source.get("host", "github.com"),
        branch=source.get("branch", branch),
        closed=bool(source.get("closed")),
        dev_status=source.get("status", ""),
        note=source.get("note", ""),
        license=asset.get("license"),
        url=asset.get("external_url"),
    )


def _component_entry(kind: str, asset: dict, daily: dict, release: dict, compared: dict) -> PackEntry:
    repo, _ = parse_github_url(asset.get("repo_url"))
    manifests = (daily, release, compared)
    if kind == "config":
        version, release_version, in_compared = (m.get("config", "") for m in manifests)
    else:  # not pinned: each build takes the newest translation of every language
        version, release_version, in_compared = ("latest" if m else "" for m in manifests)
    return PackEntry(
        name=asset["name"],
        kind=kind,
        version=version,
        release_version=release_version,
        compared=in_compared,
        repo=repo or f"GTNewHorizons/{asset['name']}",
        url=asset.get("repo_url"),
    )


def build_entries(
    daily: dict,
    release: dict,
    assets: list[dict],
    sources: dict[str, dict],
    components: dict | None = None,
    compared: dict | None = None,
) -> list[PackEntry]:
    """One entry per mod found in the daily build, the latest release or the build compared with (None: the
    release), plus the config and translations repos (components: their entries in the catalog)."""
    compared = release if compared is None else compared
    by_name = {a["name"].lower(): a for a in assets}
    entries: dict[str, PackEntry] = {}
    for manifest, field_name in ((daily, "version"), (release, "release_version"), (compared, "compared")):
        for kind in ("github", "external"):
            for name, info in manifest.get(f"{kind}_mods", {}).items():
                key = name.lower()
                if key not in entries:
                    entries[key] = _new_entry(name, kind, by_name.get(key, {}), sources.get(key, {}))
                setattr(entries[key], field_name, info.get("version", ""))
    for key, entry in entries.items():
        wanted = entry.version or entry.release_version
        versions = by_name.get(key, {}).get("versions") or []
        jar = next((v for v in versions if v.get("version_tag") == wanted and v.get("download_url")), None)
        if jar:
            entry.jar_url = jar["download_url"]
            entry.jar_name = jar.get("filename") or jar["download_url"].rpartition("/")[2]
            entry.jar_sha256 = jar.get("sha256") or ""
    for kind in COMPONENTS:
        asset = (components or {}).get(kind)
        if asset and asset.get("name") and asset["name"].lower() not in entries:
            entries[asset["name"].lower()] = _component_entry(kind, asset, daily, release, compared)
    return sorted(entries.values(), key=lambda e: e.name.lower())


@dataclass
class JarReport:
    downloaded: list[str] = field(default_factory=list)
    present: int = 0
    failed: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        parts = [f"{len(self.downloaded)} downloaded", f"{self.present} already there"]
        return ", ".join(parts + ([f"{len(self.failed)} failed"] if self.failed else []))


def _download_jar(entry: PackEntry, folder: Path) -> str:
    return download_file(entry.jar_url, folder / Path(entry.jar_name).name, entry.jar_sha256)


def download_file(url: str, dest: Path, sha256: str = "") -> str:
    """Returns "present", "downloaded" or an error text. Never overwrites an existing file, nor keeps one that does
    not match the checksum."""
    if dest.exists():
        return "present"
    tmp = dest.with_name(dest.name + ".part")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": APP_NAME})
        with urllib.request.urlopen(req, timeout=120) as resp:
            content = resp.read()
        if sha256 and hashlib.sha256(content).hexdigest() != sha256.lower():
            return "not the file DreamAssemblerXXL lists (its checksum differs)"
        tmp.write_bytes(content)
        tmp.replace(dest)
    except (OSError, ValueError, http.client.HTTPException) as e:  # the last: cut off halfway
        tmp.unlink(missing_ok=True)
        return str(e)
    return "downloaded"


async def download_closed(entries: Iterable[PackEntry], folder: Path) -> JarReport:
    """Fetch the jars of mods without public source, from where DreamAssemblerXXL gets them."""
    report = JarReport()
    folder.mkdir(parents=True, exist_ok=True)
    closed = [e for e in entries if e.closed and (e.version or e.release_version)]
    results = await asyncio.gather(
        *(asyncio.to_thread(_download_jar, e, folder) if e.jar_url else _no_jar() for e in closed)
    )
    for entry, result in zip(closed, results, strict=True):
        if result == "present":
            report.present += 1
        elif result == "downloaded":
            report.downloaded.append(entry.jar_name)
        else:
            report.failed.append(f"{entry.name}: {result}")
    return report


async def _no_jar() -> str:
    return "no download known for this version"


def link_local(entries: Iterable[PackEntry], states: Iterable[RepoState]) -> None:
    """Match pack mods to local checkouts by repository, and copy their versions onto the checkouts: worktrees and
    second clones get them too. The mod's own checkout (entry.local) is a main one when there is one."""
    entries = list(entries)
    known = {e.key for e in entries if e.key}
    by_key: dict[str, list[tuple[tuple, RepoState]]] = {}
    for st in states:
        st.daily = st.release = st.compared = st.pack_repo = ""
        renamed = f"github.com/{st.canonical}".lower() if st.canonical else None
        own = {git.remote_key(st.origin.url) if st.origin else None, renamed} & known
        # Else the other remotes, for forks kept only to push branches towards an upstream.
        found = own or {git.remote_key(r.url) for r in st.remotes.values()} & known
        for key in found:
            other_name = st.name.lower() != key.rpartition("/")[2]
            by_key.setdefault(key, []).append(((not own, st.worktree_of is not None, other_name), st))
    for entry in entries:
        matches = sorted(by_key.get(entry.key or "", []), key=lambda m: m[0])
        matches = [m for m in matches if m[0][0] == matches[0][0][0]]  # a fork only when there is no clone of its own
        entry.local = matches[0][1] if matches else None
        for _, st in matches:
            st.daily, st.release, st.compared = entry.version, entry.release_version, entry.compared
            st.pack_repo = entry.repo or ""


def _drop_old_cache(cache: Path) -> None:
    """The files earlier versions of the tool downloaded one by one."""
    for pattern in ("assets*.json*", "daily.json*", "modpack.json*", "release-*.json*"):
        for stale in cache.glob(pattern):
            stale.unlink(missing_ok=True)


def _builds(data: daxxl.Data) -> list[Build]:
    """The builds the daily can be compared with: the rolling ones, then the versions, newest first."""
    names = [n for n in ("experimental", "previous_daily") if n in data.releases]
    names += sorted((n for n in data.releases if _VERSION.match(n)), key=_version_key, reverse=True)
    builds = []
    for name in names:
        try:
            manifest = data.manifest(name)
        except daxxl.FormatError:
            continue  # nothing to compare with
        number = data.counters.get(name, {}).get("latest_successful")
        builds.append(Build(name, manifest.get("config", ""), _when(manifest.get("last_updated")), number))
    return builds


def _version_key(name: str) -> tuple:
    """2.9.0-beta-1 < 2.9.0-RC-1 < 2.9.0 < 2.9.1."""
    numbers, _, pre = name.partition("-")
    kind, _, n = pre.lower().partition("-")
    return tuple(int(part) for part in numbers.split(".")), not pre, kind, int(n) if n.isdigit() else 0


async def load(cfg: Config, force: bool = False) -> PackInfo:
    data = await daxxl.load((name for name, source in cfg.sources.items() if source.get("closed")), force)
    _drop_old_cache(cache_dir())
    daily, counters = data.manifest("daily"), data.counters.get("daily", {})
    builds, warning = _builds(data), data.warning
    name, release = latest_release(data.releases), {}
    try:
        release = data.manifest(name) if name else {}
    except daxxl.FormatError as e:
        warning = "\n".join(filter(None, (warning, f"Could not read the versions of {name}: {e}")))
    hidden = cfg.compare == "none"
    build = next((b for b in builds if b.name.lower() == cfg.compare.lower()), None)
    if build is None and not hidden and cfg.compare != "release":
        warning = "\n".join(filter(None, (warning, f"No build {cfg.compare} to compare with: showing the release")))
    compared = {} if hidden else data.manifest(build.name) if build else release
    return PackInfo(
        entries=build_entries(daily, release, list(data.mods.values()), cfg.sources, data.components, compared),
        release=name or "",
        release_updated=_when(release.get("last_updated")),
        daily_config=daily.get("config", ""),
        daily_updated=_when(daily.get("last_updated")),
        daily_build=counters.get("latest_successful"),
        daily_attempt=counters.get("latest"),
        fetched=data.fetched,
        warning=warning,
        builds=builds,
        compared=build,
        compared_hidden=hidden,
    )


def find(entries: Iterable[PackEntry], name: str) -> PackEntry | None:
    wanted = name.lower()
    return next((e for e in entries if wanted in (e.name.lower(), (e.repo or "").lower().partition("/")[2])), None)


def clone_job(entry: PackEntry, root: Path, protocol: str = "ssh") -> CloneJob | None:
    if not entry.repo:
        return None
    url = git.clone_url(entry.host, entry.repo, protocol)
    return CloneJob(entry.repo, url, root / entry.repo.partition("/")[2], entry.branch, entry.private)


def missing_jobs(entries: Iterable[PackEntry], root: Path, protocol: str = "ssh", build: str = "") -> list[CloneJob]:
    """Pack mods with a known source that are not checked out and whose folder is free. Private ones are in: they
    clone for accounts with access. build: "daily" or "release" keeps the mods of that one."""

    def wanted(e: PackEntry) -> bool:
        in_build = {"daily": e.version, "release": e.release_version}.get(build, True)
        return e.status == "missing" and bool(in_build)

    jobs = (clone_job(e, root, protocol) for e in entries if wanted(e))
    by_dest = {j.dest: j for j in jobs if j and not j.dest.exists()}  # one repo can ship several mods
    return list(by_dest.values())


async def clone(entry: PackEntry, root: Path, protocol: str = "ssh") -> Result:
    job = clone_job(entry, root, protocol)
    if not job:
        return Result(1, "", "closed source" if entry.closed else "source repository unknown")
    if job.dest.exists():
        return Result(1, "", f"{job.dest} already exists")
    res = await git.clone(job.url, job.dest, job.branch)
    return res if res.ok else Result(res.code, "", git.clone_error(res))


def pack_slugs(entries: Iterable[PackEntry]) -> set[str]:
    """Lower-case owner/name of the pack's source repos, with the current name of renamed ones checked out here."""
    slugs = {e.repo.lower() for e in entries if e.repo}
    slugs |= {e.local.slug.lower() for e in entries if e.local and e.local.slug}
    return slugs
