"""DreamAssemblerXXL's data, read from a small repo laid out like it."""

import json
import os
import shutil
from pathlib import Path

import pytest

from nh_workbench import config, daxxl, git, pack, render

ORG = "https://github.com/GTNewHorizons/"
RELEASES = ["2.8.4", "2.9.3", "2.9.0-RC-2", "2.9.9", "daily", "experimental"]  # 2.9.9: no manifest yet


class Source:
    """The DreamAssemblerXXL repo the tool clones."""

    def __init__(self, sandbox, path: Path) -> None:
        self.sandbox, self.path = sandbox, path
        sandbox.git(path.parent, "init", "-b", "master", str(path))
        for key in ("uploadpack.allowFilter", "uploadpack.allowAnySHA1InWant"):  # as GitHub does
            sandbox.git(path, "config", key, "true")
        self.write("catalog/format.json", {"schema_version": 2})
        for kind, name in (("config", "GT-New-Horizons-Modpack"), ("translations", "GTNH-Translations")):
            self.write(f"catalog/{kind}.json", {"name": name, "repo_url": ORG + name, "versions": [1]})
        self.mod("gt5-unofficial", "GT5-Unofficial", repo_url=ORG + "GT5-Unofficial")
        self.mod("secret", "Secret", private=True, repo_url=ORG + "Secret")
        self.mod("thaumcraft", "Thaumcraft", external_url="https://www.curseforge.com/x")
        versions = [
            {
                "version_tag": tag,
                "filename": f"tc-{tag}.jar",
                "sha256": "ab" * 32,
                "origin": {"download_url": f"https://x.invalid/{tag}"},
            }
            for tag in ("4.2.3.4", "4.2.3.5")
        ]
        self.write("catalog/versions/thaumcraft.jsonl", "\n".join(map(json.dumps, versions)) + "\n")
        self.write("catalog/versions/gt5-unofficial.jsonl", "not fetched")
        self.write("README.md", "not fetched")
        self.write("gtnh-modpack.json", {"releases": RELEASES})
        self.write("automated-builds-metadata/daily.json", {"latest": 927, "latest_successful": 926})
        old = {"config": "2.8.4", "github_mods": {"GT5-Unofficial": {"version": "5.08"}}, "external_mods": {}}
        self.write("releases/manifests/2.8.4.json", old)
        self.write("automated-builds-metadata/experimental.json", {"latest": 144, "latest_successful": 144})
        self.manifest("2.9.3", {"gt5-unofficial": "5.09"})
        self.manifest("2.9.0-RC-2", {"gt5-unofficial": "5.08.9"})
        self.manifest("experimental", {"gt5-unofficial": "6-pre", "only-experimental": "1"})
        self.daily("5.10")

    def write(self, name: str, content: dict | str) -> None:
        file = self.path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")

    def mod(self, mod_id: str, name: str, private: bool = False, **urls: str) -> None:
        section = "external_mods" if "external_url" in urls else "github_mods"
        self.write(f"catalog/mods/{mod_id}.json", {"name": name, "license": "MIT", "legacy_section": section, **urls})
        self.write(f"catalog/state/{mod_id}.json", {"private": private})

    def manifest(self, name: str, mods: dict[str, str], schema: int = 2) -> None:
        listed = {mod_id: {"side": "BOTH", "version_tag": tag} for mod_id, tag in mods.items()}
        content = {
            "schema_version": schema,
            "config": f"cfg-{name}",
            "last_updated": "2026-12-31T01:30:14",
            "mods": listed,
        }
        self.write(f"releases/manifests/{name}.json", content)

    def daily(self, gt5: str) -> None:
        self.manifest("daily", {"gt5-unofficial": gt5, "secret": "1.0", "thaumcraft": "4.2.3.5"})
        self.commit()

    def commit(self) -> None:
        self.sandbox.git(self.path, "add", "-A")
        self.sandbox.git(self.path, "commit", "-m", "data")


@pytest.fixture
def source(sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Source:
    src = Source(sandbox, tmp_path / "DreamAssemblerXXL")
    monkeypatch.setattr(daxxl, "URL", src.path.as_uri())
    return src


@pytest.fixture
def cfg(tmp_path: Path) -> config.Config:
    return config.Config(root=tmp_path, sources={"thaumcraft": {"closed": True}})


def gt5(info) -> str:
    return next(e.version for e in info.entries if e.name == "GT5-Unofficial")


async def test_pack_data_from_the_catalog(source, cfg):
    old_cache = config.cache_dir() / "assets-v3.json"
    old_cache.parent.mkdir(parents=True)
    old_cache.write_text("{}")
    info = await pack.load(cfg)
    entries = {e.name: e for e in info.entries}
    assert set(entries) == {"GT5-Unofficial", "Secret", "Thaumcraft", "GT-New-Horizons-Modpack", "GTNH-Translations"}
    big = entries["GT5-Unofficial"]
    assert (big.kind, big.version, big.release_version, big.license) == ("github", "5.10", "5.09", "MIT")
    assert big.repo == "GTNewHorizons/GT5-Unofficial" and not big.private and entries["Secret"].private
    closed = entries["Thaumcraft"]
    assert (closed.kind, closed.status) == ("external", "closed")
    assert (closed.jar_name, closed.jar_url) == ("tc-4.2.3.5.jar", "https://x.invalid/4.2.3.5")
    assert closed.jar_sha256 == "ab" * 32
    assert (info.release, info.daily_config, info.daily_build, info.daily_attempt) == ("2.9.3", "cfg-daily", 926, 927)
    assert entries["GT-New-Horizons-Modpack"].version == "cfg-daily" and info.fetched and not info.warning

    copy = daxxl.folder()
    assert [p.name for p in (copy / "catalog" / "versions").iterdir()] == ["thaumcraft.jsonl"]
    assert not (copy / "README.md").exists() and not old_cache.exists()


async def test_compares_the_daily_with_another_build(source, cfg, tmp_path):
    source.mod("only-experimental", "OnlyExperimental", repo_url=ORG + "OnlyExperimental")
    source.commit()

    async def versions(compare: str) -> tuple[dict[str, str], object]:
        cfg.compare = compare
        info = await pack.load(cfg)
        return {e.name: e.compared for e in info.entries if e.kind != "translations"}, info

    found, info = await versions("release")
    assert found["GT5-Unofficial"] == "5.09" and info.compared is None and info.compared_name == "2.9.3"
    assert [b.name for b in info.builds] == ["experimental", "2.9.3", "2.9.0-RC-2", "2.8.4"]

    found, info = await versions("experimental")
    assert (found["GT5-Unofficial"], found["OnlyExperimental"], found["Secret"]) == ("6-pre", "1", "")
    assert found["GT-New-Horizons-Modpack"] == "cfg-experimental"
    assert (info.compared.number, info.release) == (144, "2.9.3") and gt5(info) == "5.10"
    assert render.pack_labels(info)["Compared"].startswith("Experimental (#144, ")
    only = next(e for e in info.entries if e.name == "OnlyExperimental")
    assert only.changed and not only.version and not only.release_version
    for build in ("daily", "release"):  # cloning goes by the daily and the release, whatever is compared
        assert "OnlyExperimental" not in {j.dest.name for j in pack.missing_jobs(info.entries, tmp_path, build=build)}

    assert (await versions("2.8.4"))[0]["GT5-Unofficial"] == "5.08"
    assert (await versions("2.9.0-rc-2"))[0]["GT5-Unofficial"] == "5.08.9"
    found, info = await versions("none")
    assert set(found.values()) == {""} and info.compared_hidden and info.compared_name == ""
    found, info = await versions("2.9.0-RC-9")
    assert found["GT5-Unofficial"] == "5.09" and info.warning.startswith("No build 2.9.0-RC-9")


async def test_checked_once_an_hour_unless_forced(source, cfg):
    assert gt5(await pack.load(cfg)) == "5.10"
    source.daily("5.11")
    assert gt5(await pack.load(cfg)) == "5.10"
    assert gt5(await pack.load(cfg, force=True)) == "5.11"
    source.daily("5.12")
    stamp = daxxl.folder() / ".git" / daxxl._STAMP
    os.utime(stamp, (stamp.stat().st_mtime - 4000,) * 2)
    assert gt5(await pack.load(cfg)) == "5.12"


async def test_keeps_the_last_data_when_github_fails(source, cfg):
    await pack.load(cfg)
    source.path.rename(source.path.with_name("gone"))
    info = await pack.load(cfg, force=True)
    assert gt5(info) == "5.10" and info.warning.startswith("Could not refresh the pack data: ")
    assert not list(config.cache_dir().glob("*.new"))
    assert (await pack.load(cfg)).warning == ""  # not asked again within the hour

    shutil.rmtree(daxxl.folder() / "catalog")
    git.remove_tree(daxxl.folder())
    with pytest.raises(pack.PackError, match="Could not download the pack data"):
        await pack.load(cfg)


@pytest.mark.parametrize("change", ["catalog", "manifest", "layout"])
async def test_keeps_the_last_data_when_the_format_changes(source, cfg, change):
    await pack.load(cfg)
    if change == "catalog":
        source.write("catalog/format.json", {"schema_version": 3})
    elif change == "manifest":
        source.manifest("daily", {"gt5-unofficial": "6"}, schema=3)
    else:
        shutil.rmtree(source.path / "catalog")
    source.commit()
    info = await pack.load(cfg, force=True)
    assert gt5(info) == "5.10" and "NH Workbench needs an update" in info.warning
    git.remove_tree(daxxl.folder())
    with pytest.raises(pack.PackError, match="NH Workbench needs an update"):
        await pack.load(cfg)


async def test_a_damaged_copy_is_made_again(source, cfg, sandbox):
    """Even inside another repo (a home folder kept in git), which must be left alone."""
    outer = config.cache_dir()
    outer.mkdir(parents=True)
    sandbox.git(outer, "init", "-b", "main")
    before = sandbox.commit(outer, "mine")
    await pack.load(cfg)
    (daxxl.folder() / ".git" / "HEAD").unlink()
    source.daily("5.11")
    assert gt5(await pack.load(cfg, force=True)) == "5.11"
    assert sandbox.sha(outer) == before and (outer / "mine.txt").is_file()


async def test_manifests_up_to_2_8_4_list_names(source):
    data = await daxxl.load()
    assert data.releases == [n for n in RELEASES if n != "2.9.9"]
    assert data.manifest("2.8.4")["github_mods"] == {"GT5-Unofficial": {"version": "5.08"}}
    assert data.manifest("daily")["external_mods"] == {"Thaumcraft": {"version": "4.2.3.5", "side": "BOTH"}}


async def test_a_build_with_an_unknown_format_is_left_out(source, cfg):
    source.manifest("experimental", {"gt5-unofficial": "7"}, schema=9)
    source.manifest("2.9.3", {"gt5-unofficial": "5.09"}, schema=9)
    source.commit()
    info = await pack.load(cfg, force=True)
    assert gt5(info) == "5.10" and "Could not read the versions of 2.9.3" in info.warning
    names = [b.name for b in info.builds]
    assert "2.9.0-RC-2" in names and not {"experimental", "2.9.3"} & set(names)


async def test_a_refresh_cut_off_leaves_no_lock(tmp_path, monkeypatch):
    import asyncio

    (tmp_path / ".git" / "info").mkdir(parents=True)
    locks = [tmp_path / ".git" / "index.lock", tmp_path / ".git" / "info" / "sparse-checkout.lock"]

    async def run(*_, **__):
        for lock in locks:
            lock.touch()
        await asyncio.sleep(60)

    monkeypatch.setattr(daxxl, "run", run)
    task = asyncio.create_task(daxxl._git(tmp_path, "checkout"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not any(lock.exists() for lock in locks)
