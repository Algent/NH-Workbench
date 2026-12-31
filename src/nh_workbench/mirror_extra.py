"""What the mirror holds besides the source repos: Minecraft and Forge sources, and the jars of closed-source mods."""

import asyncio
import json
import re
import shutil
import sys
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from . import git, pack
from .models import PackEntry
from .proc import run

MINECRAFT = "_minecraft-src"
CLOSED = "_GTNH_Closed_Source"
STAMP = ".made-from.json"
# The template mod: no access transformers and always on the newest buildscript, so its sources are the plain ones.
EXAMPLE_REPO = "GTNewHorizons/ExampleMod1.7.10"
EXAMPLE_URL = f"https://github.com/{EXAMPLE_REPO}.git"
_BUILDSCRIPT = re.compile(r'gtnhsettingsconvention"\)\s*version\s*\(\s*"([^"]+)"')

OLD_MAVEN = "https://gregtech.overminddl1.com/"
# Release jar the pack ships -> its deobfuscated builds on the old GregTech maven, where the buildscript gets them.
# When the pack moves to another version, its release jar is used again until this is updated.
DEOBF = {
    "Thaumcraft-1.7.10-4.2.3.5.jar": (
        "thaumcraft/Thaumcraft/1.7.10-4.2.3.5/Thaumcraft-1.7.10-4.2.3.5",
        ("dev", "sources"),
    ),
    "industrialcraft-2-2.2.828-experimental.jar": (
        "net/industrial-craft/industrialcraft-2/2.2.828-experimental/industrialcraft-2-2.2.828-experimental",
        ("dev", "api"),
    ),
}


class ExtraError(Exception):
    pass


# Minecraft and Forge sources.


def stamp(root: Path) -> dict | None:
    try:
        data = json.loads((root / MINECRAFT / STAMP).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _gradlew(project: Path, *args: str) -> list[str]:
    # A full path: cmd skips the current folder when NoDefaultCurrentDirectoryInExePath is set.
    if sys.platform == "win32":
        return ["cmd", "/c", str(project.resolve() / "gradlew.bat"), *args]
    return ["sh", str(project.resolve() / "gradlew"), *args]


async def _example(cache: Path) -> tuple[str, str]:
    """Clone or update the template mod in the cache; returns its commit and buildscript version."""
    path = cache / "ExampleMod1.7.10"
    if (path / ".git").exists():
        res = await git.git(path, "fetch", "--depth", "1", "origin", "HEAD", timeout=300)
        if res.ok:
            res = await git.git(path, "reset", "--hard", "FETCH_HEAD")
        if res.ok:
            await git.git(path, "clean", "-ffd")  # build output is ignored and stays: gradle reuses it
    else:
        cache.mkdir(parents=True, exist_ok=True)
        res = await run("git", "clone", "--depth", "1", EXAMPLE_URL, str(path), timeout=600)
    if not res.ok:
        raise ExtraError(f"{EXAMPLE_REPO}: {res.message}")
    sha = (await git.git(path, "rev-parse", "HEAD")).out.strip()
    try:
        found = _BUILDSCRIPT.search((path / "settings.gradle.kts").read_text(encoding="utf-8"))
    except OSError:
        found = None
    return sha, found.group(1) if found else ""


def _install(src: Path, root: Path, data: dict) -> None:
    dest, tmp = root / MINECRAFT, root / (MINECRAFT + ".new")
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.copytree(src, tmp)
    (tmp / STAMP).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)


async def minecraft_src(root: Path, cache: Path, refresh: bool = False) -> str:
    """Make root/_minecraft-src from the template mod, when missing or made with an older buildscript. Returns
    what happened, empty when it was current; raises ExtraError, leaving the old copy in place."""
    old = stamp(root)
    if (root / MINECRAFT).is_dir() and old is None and not refresh:
        return "kept: not made by sync (--refresh-minecraft remakes it)"
    sha, buildscript = await _example(cache)
    if old and buildscript and old.get("buildscript") == buildscript and not refresh:
        return ""
    if not shutil.which("java"):
        raise ExtraError("needs a JDK: java was not found on PATH")
    example = cache / "ExampleMod1.7.10"
    res = await run(*_gradlew(example, "--no-daemon", "-q", "decompressDecompiledSources"), cwd=example, timeout=3600)
    src = example / "build" / "rfg" / "minecraft-src"
    if not res.ok or not (src / "java").is_dir():
        raise ExtraError(f"gradle: {res.message}")
    data = {
        "from": EXAMPLE_REPO,
        "commit": sha,
        "buildscript": buildscript,
        "made": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    try:
        await asyncio.to_thread(_install, src, root, data)
    except OSError as e:
        raise ExtraError(f"copy: {e}") from e
    return f"made from {EXAMPLE_REPO}, buildscript {buildscript or '?'}" + (
        f" (was {old['buildscript']})" if old and old.get("buildscript") else ""
    )


# Closed-source jars.


@dataclass
class ClosedReport:
    downloaded: list[str] = field(default_factory=list)
    present: int = 0
    extracted: list[str] = field(default_factory=list)  # sources jars unpacked into src/
    removed: list[str] = field(default_factory=list)  # jars of versions the pack no longer ships
    failed: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        parts = [f"{len(self.downloaded)} downloaded", f"{self.present} already there"]
        if self.removed:
            parts.append(f"{len(self.removed)} old removed")
        return ", ".join(parts + ([f"{len(self.failed)} failed"] if self.failed else []))


def closed_files(entries: Iterable[PackEntry]) -> tuple[dict[str, str], list[str]]:
    """The jars to keep, file name -> url, and the closed mods with no known download."""
    files: dict[str, str] = {}
    missing = []
    for e in entries:
        if not e.closed or not e.version:
            continue
        name = Path(e.jar_name).name
        if name in DEOBF:
            base, classifiers = DEOBF[name]
            for c in classifiers:
                files[f"{base.rpartition('/')[2]}-{c}.jar"] = f"{OLD_MAVEN}{base}-{c}.jar"
        elif e.jar_url and name:
            files[name] = e.jar_url
        else:
            missing.append(e.name)
    return files, missing


def _extract(jar: Path, dest: Path) -> None:
    tmp = dest.with_name(dest.name + ".part")
    shutil.rmtree(tmp, ignore_errors=True)
    top = tmp.resolve()
    with zipfile.ZipFile(jar) as z:
        for member in z.infolist():
            target = (tmp / member.filename).resolve()
            if not target.is_relative_to(top):
                raise OSError(f"unsafe path in {jar.name}: {member.filename}")
        z.extractall(tmp)
    tmp.rename(dest)


async def sync_closed(entries: Iterable[PackEntry], root: Path) -> ClosedReport:
    """Download the jars of the closed-source mods the daily ships into root/_GTNH_Closed_Source, unpack published
    sources jars into its src/ and delete jars of versions it no longer ships. src/ is otherwise left alone."""
    folder = root / CLOSED
    folder.mkdir(parents=True, exist_ok=True)
    entries = list(entries)
    files, missing = closed_files(entries)
    report = ClosedReport(failed=[f"{name}: no download known for this version" for name in missing])
    names = sorted(files)
    sums = {Path(e.jar_name).name: e.jar_sha256 for e in entries}
    results = await asyncio.gather(
        *(asyncio.to_thread(pack.download_file, files[n], folder / n, sums.get(n, "")) for n in names)
    )
    for name, result in zip(names, results, strict=True):
        if result == "present":
            report.present += 1
        elif result == "downloaded":
            report.downloaded.append(name)
        else:
            report.failed.append(f"{name}: {result}")
    for jar in sorted(folder.glob("*.jar")):
        if jar.name not in files:
            try:
                jar.unlink()
                report.removed.append(jar.name)
            except OSError as e:
                report.failed.append(f"{jar.name}: could not remove: {e}")
    for name in names:
        jar = folder / name
        dest = folder / "src" / name.removesuffix("-sources.jar")
        if name.endswith("-sources.jar") and jar.is_file() and not dest.exists():
            try:
                dest.parent.mkdir(exist_ok=True)
                await asyncio.to_thread(_extract, jar, dest)
                report.extracted.append(dest.name)
            except (OSError, zipfile.BadZipFile) as e:
                report.failed.append(f"{name}: could not unpack: {e}")
    return report
