import os
import shutil
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

import platformdirs
import tomlkit
import tomlkit.exceptions

from . import APP_NAME, OLD_APP_NAME


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class RepoConfig:
    tracked_branch: str | None = None
    ignore: bool = False
    group: str | None = None
    keep_branches: tuple[str, ...] = ()  # never deleted by the cleanup


def _repo_config(values: dict) -> RepoConfig:
    keep = values.get("keep_branches", ())
    return RepoConfig(**{**values, "keep_branches": tuple([keep] if isinstance(keep, str) else keep)})


@dataclass
class Config:
    root: Path
    mirror_root: Path | None = None  # read-only copy of every repo of the daily build, see mirror.py
    org: str = "GTNewHorizons"
    concurrency: int = 8
    refresh_minutes: int = 15  # the UI rescans this often while it is open; 0 turns it off
    prune: bool = True
    clone_protocol: str = "ssh"  # ssh or https, for clones and remotes the tool adds
    refresh_fetch: bool = False  # auto-refresh fetches instead of only rescanning
    theme: str = ""  # the UI's theme (picked in the command palette), empty: Textual's default
    font_size: int = 0  # the desktop UI's text size in points, 0: its default
    pr_filters: tuple[str, ...] = ()  # filters on the All PRs tab, see github.PR_FILTERS
    spark_reader: Path | None = None  # checkout of the spark reader to run instead of the package
    compare: str = "release"  # what the second version column shows: release, none (hidden) or a build's name
    ide_command: str | None = None
    ide_off: bool = False  # ide_command = false: no IDE actions at all
    cleanup_to_main: bool = True  # cleanup offers branches still checked out, switching to main first
    keys: dict[str, str] = field(default_factory=dict)  # action id -> letter, see keys.ACTIONS
    shortcuts: dict[str, str] = field(default_factory=dict)  # action id -> desktop shortcut, "" for none
    repos: dict[str, RepoConfig] = field(default_factory=dict)
    # external pack mod name (lower case) -> {repo, branch, closed}
    sources: dict[str, dict] = field(default_factory=dict)

    def repo(self, name: str) -> RepoConfig:
        return self.repos.get(name.lower(), RepoConfig())

    @property
    def slug_branches(self) -> dict[str, str]:
        """Source repos whose relevant branch is not the default one."""
        return {
            f"{s.get('host', 'github.com')}/{s['repo']}".lower(): s["branch"]
            for s in self.sources.values()
            if s.get("repo") and s.get("branch")
        }

    @property
    def hidden(self) -> list[str]:
        return sorted(name for name, repo in self.repos.items() if repo.ignore)

    @property
    def kept(self) -> list[tuple[str, str]]:
        """(repo, branch) pairs protected from cleanup."""
        return sorted((name, br) for name, repo in self.repos.items() for br in repo.keep_branches)


def _config_dir(name: str) -> Path:
    return Path(platformdirs.user_config_dir(name, appauthor=False, roaming=True))


def _cache_dir(name: str) -> Path:
    return Path(platformdirs.user_cache_dir(name, appauthor=False))


def config_path() -> Path:
    return _config_dir(APP_NAME) / "config.toml"


def cache_dir() -> Path:
    return _cache_dir(APP_NAME)


SPARK = "sparknh-reader"  # the spark tool's own name: its cache folder is shared with its standalone app


def spark_cache_dir() -> Path:
    """Saved spark profiles and the MCP name files, in the spark reader's folder (the standalone app sees them)."""
    return _cache_dir(SPARK)


SPARK_READER_ENV = "NH_WORKBENCH_SPARK_READER"  # stands in for the spark_reader setting; empty: the package


def reader_checkout() -> Path | None:
    """The checkout of the spark reader to run instead of the installed package. Asked before anything imports the
    reader, so before load(), which is what complains about a config file that cannot be read."""
    folder = os.environ.get(SPARK_READER_ENV)
    if folder is None:
        try:
            folder = tomllib.loads(config_path().read_text(encoding="utf-8")).get("spark_reader")
        except (OSError, ValueError):
            return None
    return Path(str(folder)).expanduser() if folder else None


def is_reader_checkout(folder: Path) -> bool:
    return (folder / "src" / "sparknh_reader" / "__init__.py").is_file()


def move_spark_cache() -> int:
    """Move the spark files of this tool's cache (spark/, mcp/) to the reader's, once: before the reader was its own
    package they lived here. A file already there is left alone. Returns how many files moved."""
    moved = 0
    for name in ("spark", "mcp"):
        old, new = cache_dir() / name, spark_cache_dir() / name
        if not old.is_dir():
            continue
        for path in old.iterdir():
            target = new / path.name
            if path.is_file() and not target.exists():
                try:
                    new.mkdir(parents=True, exist_ok=True)
                    shutil.move(path, target)
                    moved += 1
                except OSError:
                    pass
        try:
            old.rmdir()  # only when nothing is left behind
        except OSError:
            pass
    return moved


def move_old_dirs() -> list[tuple[Path, Path]]:
    """Move the config and cache folders of the tool's old name to the new one, once: a folder is left alone when
    the new one exists already. Returns (from, to) for what moved."""
    moved = []
    for old, new, is_config in (
        (_config_dir(OLD_APP_NAME), _config_dir(APP_NAME), True),
        (_cache_dir(OLD_APP_NAME), _cache_dir(APP_NAME), False),
    ):
        if old == new or not old.is_dir() or new.exists():
            continue
        try:
            new.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(old, new)
        except OSError:
            # Likely a copy still running under the old name holding a file open. The settings are what matters:
            # copy them; the cache fills again on its own.
            if is_config and (old / "config.toml").is_file():
                try:
                    new.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(old / "config.toml", new / "config.toml")
                    moved.append((old / "config.toml", new / "config.toml"))
                except OSError:
                    pass
            continue
        moved.append((old, new))
        if old.parent.name == OLD_APP_NAME:  # Windows: the cache is a Cache folder inside one named after the tool
            try:
                old.parent.rmdir()
            except OSError:
                pass
    return moved


def _shipped_sources() -> dict[str, dict]:
    text = resources.files(__package__).joinpath("pack_sources.toml").read_text(encoding="utf-8")
    return tomllib.loads(text)


def load(root: Path | None = None, path: Path | None = None) -> Config:
    path = path or config_path()
    data: dict = {}
    if path.is_file():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:  # not TOML, or not UTF-8
            raise ConfigError(f'Could not read config "{path}": {e}') from e

    sources = {k.lower(): v for k, v in _shipped_sources().items()}
    try:
        for name, source in data.get("pack", {}).get("sources", {}).items():
            if not isinstance(source, dict):
                raise ValueError(f'pack.sources.{name} must be a table, like {{ repo = "owner/name" }}')
            sources[name.lower()] = source
        return Config(
            root=Path(root or data.get("root") or Path.home() / "IdeaProjects").expanduser(),
            mirror_root=Path(m).expanduser() if (m := data.get("mirror_root")) else None,
            org=str(data.get("org", "GTNewHorizons")),
            concurrency=max(1, int(data.get("concurrency", 8))),
            refresh_minutes=max(0, int(data.get("refresh_minutes", 15))),
            prune=bool(data.get("prune", True)),
            clone_protocol="https" if str(data.get("clone_protocol", "ssh")).lower() == "https" else "ssh",
            refresh_fetch=bool(data.get("refresh_fetch", False)),
            pr_filters=tuple(str(f) for f in data.get("pr_filters", ())),
            spark_reader=Path(str(r)).expanduser() if (r := data.get("spark_reader")) else None,
            compare=str(data.get("compare") or "release"),
            theme=str(data.get("theme", "")),
            font_size=max(0, int(data.get("font_size", 0))),
            ide_command=ide if isinstance(ide := data.get("ide_command"), str) and ide else None,
            ide_off=ide is False,
            cleanup_to_main=bool(data.get("cleanup_to_main", True)),
            keys={str(k): str(v) for k, v in data.get("keys", {}).items()},
            shortcuts={str(k): str(v) for k, v in data.get("shortcuts", {}).items()},
            repos={k.lower(): _repo_config(v) for k, v in data.get("repos", {}).items()},
            sources=sources,
        )
    except (AttributeError, TypeError, ValueError) as e:
        raise ConfigError(f'Invalid config "{path}": {e}') from e


def _set(table, keys: tuple[str, ...], value: str | bool | int | list | None, new_table: Callable) -> None:
    for wanted in keys[:-1]:
        # Repo names are matched without regard to case, so reuse the spelling already in the file.
        key = next((k for k in table if k.lower() == wanted.lower()), wanted)
        if key not in table:
            table[key] = new_table()
        table = table[key]
    if value is None:
        table.pop(keys[-1], None)
    else:
        table[keys[-1]] = value


def save_setting(keys: tuple[str, ...], value: str | bool | int | list | None, path: Path | None = None) -> Path:
    """Set (or with None, remove) one value in the config file, keeping its comments and layout."""
    path = path or config_path()
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        doc, expected = tomlkit.parse(text), tomllib.loads(text)
    except (OSError, ValueError) as e:
        raise ConfigError(f'Could not read config "{path}": {e}') from e
    try:
        _set(doc, keys, value, tomlkit.table)
        _set(expected, keys, value, dict)
        new = tomlkit.dumps(doc)
        same = tomllib.loads(new) == expected
    except (AttributeError, TypeError, ValueError, tomlkit.exceptions.TOMLKitError):
        same = False
    if not same:  # dotted keys and inline tables: tomlkit can put the value, or those after it, in another table
        raise ConfigError(f'Not saved: "{path}" is written in a way the tool cannot edit. Set {".".join(keys)} by hand')
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        target = path.resolve()  # the file itself, should path be a link to it
        tmp = target.with_name(target.name + ".new")
        tmp.write_text(new, encoding="utf-8")
        tmp.replace(target)
    except OSError as e:
        raise ConfigError(f'Could not write config "{path}": {e}') from e
    return path


def runnable(command: str) -> bool:
    """A file that exists, or a command found on PATH."""
    return Path(command).expanduser().is_file() or shutil.which(command) is not None


def _toolbox_scripts() -> Path:
    """Where JetBrains Toolbox puts its launcher scripts (it calls them "shell scripts")."""
    return Path(platformdirs.user_data_dir("JetBrains", appauthor=False, roaming=False)) / "Toolbox" / "scripts"


# Folders people commonly keep their checkouts in, relative to the home folder.
_ROOT_GUESSES = (
    "IdeaProjects Projects projects dev Dev git Git src code repos workspace Documents/GitHub source/repos"
).split()


def suggest_root(home: Path | None = None) -> Path | None:
    """A likely checkout folder: the first common one holding a git repo, else the first that exists."""
    home = home or Path.home()
    existing = [home / name for name in _ROOT_GUESSES if (home / name).is_dir()]
    for folder in existing:
        try:
            if any((child / ".git").exists() for child in folder.iterdir()):
                return folder
        except OSError:
            continue
    return existing[0] if existing else None


def find_ide(cfg: Config, scripts: Path | None = None) -> str | None:
    """IntelliJ launcher: ide_command from the config, a Toolbox script, then whatever is on PATH."""
    if cfg.ide_off:
        return None
    if cfg.ide_command:
        return cfg.ide_command
    scripts = scripts or _toolbox_scripts()
    if scripts.is_dir():
        wanted = {".cmd"} if os.name == "nt" else {"", ".sh"}
        found = sorted(p for p in scripts.glob("idea*") if p.is_file() and p.suffix.lower() in wanted)
        if found:
            return str(found[0])
    names = ("idea64", "idea")
    if os.name != "nt":
        names = ("idea", "idea.sh", "intellij-idea-ultimate", "intellij-idea-community")  # last two: snap packages
    return next((found for name in names if (found := shutil.which(name))), None)
