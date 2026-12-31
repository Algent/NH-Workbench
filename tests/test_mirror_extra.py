import json
import zipfile
from pathlib import Path

import pytest

from nh_workbench import mirror_extra, pack
from nh_workbench.models import PackEntry
from nh_workbench.proc import Result


def closed(name: str, jar: str, url: str = "https://cdn/x.jar", version: str = "1") -> PackEntry:
    return PackEntry(name=name, kind="external", version=version, jar_name=jar, jar_url=url, closed=True)


ENTRIES = [
    closed("Thaumcraft", "Thaumcraft-1.7.10-4.2.3.5.jar"),
    closed("Witchery", "witchery-0.24.1.jar", "https://cdn/witchery.jar"),
    closed("Gone", "gone.jar", version=""),  # not in the daily
    closed("Lost", "lost.jar", url=""),
]


def test_closed_files_take_deobf_builds_from_the_maven():
    files, missing = mirror_extra.closed_files(ENTRIES)
    base = mirror_extra.OLD_MAVEN + "thaumcraft/Thaumcraft/1.7.10-4.2.3.5/Thaumcraft-1.7.10-4.2.3.5"
    assert files == {
        "Thaumcraft-1.7.10-4.2.3.5-dev.jar": f"{base}-dev.jar",
        "Thaumcraft-1.7.10-4.2.3.5-sources.jar": f"{base}-sources.jar",
        "witchery-0.24.1.jar": "https://cdn/witchery.jar",
    }
    assert missing == ["Lost"]


async def test_sync_closed_downloads_unpacks_and_drops_old_jars(tmp_path, monkeypatch):
    def fake_download(url: str, dest: Path, sha256: str = "") -> str:
        if dest.exists():
            return "present"
        with zipfile.ZipFile(dest, "w") as z:
            z.writestr("thaumcraft/api/Aspect.java", "class Aspect {}")
        return "downloaded"

    monkeypatch.setattr(pack, "download_file", fake_download)
    folder = tmp_path / mirror_extra.CLOSED
    (folder / "src" / "witchery-0.24.1").mkdir(parents=True)  # made by hand: left alone
    (folder / "witchery-0.23.jar").write_bytes(b"old")

    report = await mirror_extra.sync_closed(ENTRIES, tmp_path)
    assert len(report.downloaded) == 3 and report.removed == ["witchery-0.23.jar"]
    assert report.extracted == ["Thaumcraft-1.7.10-4.2.3.5"] and report.failed == [
        "Lost: no download known for this version"
    ]
    assert (folder / "src" / "Thaumcraft-1.7.10-4.2.3.5" / "thaumcraft" / "api" / "Aspect.java").is_file()
    assert (folder / "src" / "witchery-0.24.1").is_dir()

    again = await mirror_extra.sync_closed(ENTRIES, tmp_path)
    assert again.present == 3 and again.downloaded == again.extracted == again.removed == []


@pytest.fixture
def example(tmp_path, monkeypatch):
    """A fake template mod whose gradle run writes the sources; counts the runs."""
    runs = []

    async def fake_example(cache: Path) -> tuple[str, str]:
        return "abc", example.buildscript

    async def fake_run(*args: str, cwd: Path | None = None, **kw) -> Result:
        runs.append(args)
        src = tmp_path / "cache" / "ExampleMod1.7.10" / "build" / "rfg" / "minecraft-src" / "java" / "net"
        src.mkdir(parents=True, exist_ok=True)
        (src / "Block.java").write_text(example.buildscript, encoding="utf-8")
        return Result(0, "", "")

    monkeypatch.setattr(mirror_extra, "_example", fake_example)
    monkeypatch.setattr(mirror_extra, "run", fake_run)
    monkeypatch.setattr(mirror_extra.shutil, "which", lambda name: "java")
    example.buildscript = "2.0.33"
    example.runs = runs
    return example


async def test_minecraft_src_is_made_once_per_buildscript(tmp_path, example):
    root, cache = tmp_path / "mirror", tmp_path / "cache"
    text = await mirror_extra.minecraft_src(root, cache)
    assert "2.0.33" in text and len(example.runs) == 1
    assert mirror_extra.stamp(root)["buildscript"] == "2.0.33"
    assert await mirror_extra.minecraft_src(root, cache) == "" and len(example.runs) == 1

    example.buildscript = "2.0.34"
    assert "(was 2.0.33)" in await mirror_extra.minecraft_src(root, cache)
    assert (root / mirror_extra.MINECRAFT / "java" / "net" / "Block.java").read_text(encoding="utf-8") == "2.0.34"


async def test_minecraft_src_keeps_a_copy_made_by_hand(tmp_path, example):
    root = tmp_path / "mirror"
    (root / mirror_extra.MINECRAFT / "java").mkdir(parents=True)
    assert (await mirror_extra.minecraft_src(root, tmp_path / "cache")).startswith("kept")
    assert example.runs == []
    await mirror_extra.minecraft_src(root, tmp_path / "cache", refresh=True)
    assert len(example.runs) == 1 and json.loads((root / mirror_extra.MINECRAFT / mirror_extra.STAMP).read_text())


async def test_minecraft_src_failure_keeps_the_old_copy(tmp_path, example, monkeypatch):
    root = tmp_path / "mirror"
    await mirror_extra.minecraft_src(root, tmp_path / "cache")

    async def failing(*args, **kw) -> Result:
        return Result(1, "", "BUILD FAILED")

    monkeypatch.setattr(mirror_extra, "run", failing)
    with pytest.raises(mirror_extra.ExtraError, match="BUILD FAILED"):
        await mirror_extra.minecraft_src(root, tmp_path / "cache", refresh=True)
    assert mirror_extra.stamp(root)["buildscript"] == "2.0.33"
