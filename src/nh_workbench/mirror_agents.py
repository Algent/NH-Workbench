"""Let coding agents read the source mirror from every project: a pointer in their global instructions, and the
folder allowed in their settings where they need it.

- Claude Code: permissions.additionalDirectories in settings.json, and a section in ~/.claude/CLAUDE.md.
- Codex: a section in its global AGENTS.md. Its only documented grants to read other folders are beta permission
  profiles, which cannot be mixed with sandbox_mode: its config is left alone.
- OpenCode: external_directory allowed and edit denied for the folder in opencode.json, in the format that file
  uses (V1 "permission" object, V2 "permissions" list), and a section in its global AGENTS.md. Without that file it
  reads ~/.claude/CLAUDE.md instead: the section then goes there rather than creating one, which would hide it.
"""

import json
import os
import re
from pathlib import Path

from sparknh_reader import skill_install as skill

from .proc import run

START = "<!-- nh-workbench mirror pointer: start -->"
END = "<!-- nh-workbench mirror pointer: end -->"


class AgentError(Exception):
    pass


def with_block(old: str, start: str, end: str, text: str, at_end: bool) -> str:
    """old with text between the markers, in place of what was there; added at the start or end the first time.
    Whatever the user wrote around the markers stays."""
    block = f"{start}\n{text.rstrip()}\n{end}"
    if start in old and end in old:
        head, _, rest = old.partition(start)
        return head + block + rest.partition(end)[2]
    if at_end:
        return old.rstrip("\n") + ("\n\n" if old.strip() else "") + block + "\n"
    return block + "\n" + ("\n" + old if old else "")


def _pointer(root: Path, guide: str) -> str:
    return (
        "## GTNH source mirror\n\n"
        f"A read-only copy of every repo the GTNH daily build ships is in `{root}`, each on the branch the pack\n"
        "uses. For anything GTNH or Minecraft 1.7.10 modding, search it with `rg` to see how mods really do\n"
        f"things. Read `{root / guide}` before the first use; never change anything in it."
    )


def _put_pointer(path: Path, text: str) -> bool:
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    new = with_block(old, START, END, text, at_end=True)
    if new == old:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new, encoding="utf-8", newline="\n")
    return True


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except ValueError as e:
        raise AgentError(f'Could not read "{path}": {e}') from e
    if not isinstance(data, dict):
        raise AgentError(f'"{path}" does not hold a JSON object')
    return data


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


# Claude Code


def _claude(root: Path, memory: bool) -> list[str]:
    home = skill.agent_home("claude")
    changed = []
    settings = home / "settings.json"
    data = _read_json(settings)
    data["permissions"] = data.get("permissions") or {}
    dirs = data["permissions"]["additionalDirectories"] = data["permissions"].get("additionalDirectories") or []
    if not any(Path(d).expanduser().resolve() == root for d in dirs if isinstance(d, str)):
        dirs.append(root.as_posix())
        _write_json(settings, data)
        changed.append(f'added the folder to permissions.additionalDirectories in "{settings}"')
    if memory and _put_pointer(home / "CLAUDE.md", _pointer(root, "CLAUDE.md")):
        changed.append(f'pointed "{home / "CLAUDE.md"}" at the mirror')
    return changed


# Codex


def _codex(root: Path, memory: bool) -> list[str]:
    if not memory:
        return []
    home = skill.agent_home("codex")
    override = home / "AGENTS.override.md"  # read instead of AGENTS.md when it has something in it
    path = override if override.is_file() and override.read_text(encoding="utf-8").strip() else home / "AGENTS.md"
    return [f'pointed "{path}" at the mirror'] if _put_pointer(path, _pointer(root, "AGENTS.md")) else []


# OpenCode


async def opencode_major() -> int | None:
    res = await run("opencode", "--version", timeout=30)
    found = re.search(r"(\d+)\.\d+", res.out) if res.ok else None
    return int(found.group(1)) if found else None


def _opencode_rules(data: dict, glob_root: str, v2: bool) -> bool:
    """Allow external_directory and read, deny edit for the folder. True when something was added."""
    if v2:
        rules = data.setdefault("permissions", [])
        if not isinstance(rules, list):
            raise AgentError('"permissions" is not a list')
        resource = f"{glob_root}/*"
        wanted = [
            {"action": "external_directory", "resource": resource, "effect": "allow"},
            {"action": "read", "resource": resource, "effect": "allow"},
            {"action": "edit", "resource": resource, "effect": "deny"},
        ]
        missing = [rule for rule in wanted if rule not in rules]
        rules.extend(missing)  # appended: the last matching rule wins
        return bool(missing)
    perms = data.setdefault("permission", {})
    if not isinstance(perms, dict):
        raise AgentError('"permission" is not an object')
    added = False
    for action, effect in (("external_directory", "allow"), ("edit", "deny")):
        rules = perms.get(action)
        if isinstance(rules, str):  # one effect for every path: keep it as the catch-all, before ours
            rules = perms[action] = {"*": rules}
        rules = perms.setdefault(action, {})
        if not isinstance(rules, dict):
            raise AgentError(f'"permission.{action}" is neither an object nor a single effect')
        if rules.get(f"{glob_root}/**") != effect:
            rules.pop(f"{glob_root}/**", None)  # moved last, where it wins
            rules[f"{glob_root}/**"] = effect
            added = True
    return added


async def _opencode(root: Path, memory: bool) -> list[str]:
    home = skill.agent_home("opencode")
    changed = []
    if (home / "opencode.jsonc").is_file():
        raise AgentError(
            f'"{home / "opencode.jsonc"}" has comments the tool would lose: allow external_directory and deny edit'
            f' for "{root.as_posix()}" in it yourself (https://opencode.ai/docs/permissions)'
        )
    config = home / "opencode.json"
    data = _read_json(config)
    if isinstance(data.get("permissions"), list):
        v2 = True
    elif isinstance(data.get("permission"), dict | str):
        v2 = False
    else:
        major = await opencode_major()
        v2 = major is None or major >= 2  # not installed: the format of the current docs
    data.setdefault("$schema", "https://opencode.ai/config.json")
    if _opencode_rules(data, root.as_posix(), v2):
        _write_json(config, data)
        changed.append(f'allowed reading the folder and refused edits in it in "{config}"')
    if memory:
        path = home / "AGENTS.md"
        fallback = not path.is_file() and not (
            os.environ.get("OPENCODE_DISABLE_CLAUDE_CODE") or os.environ.get("OPENCODE_DISABLE_CLAUDE_CODE_PROMPT")
        )
        if fallback:  # it reads Claude Code's instructions: an AGENTS.md of its own would hide them
            path = skill.agent_home("claude") / "CLAUDE.md"
        if _put_pointer(path, _pointer(root, "CLAUDE.md" if fallback else "AGENTS.md")):
            changed.append(f'pointed "{path}" at the mirror')
    return changed


async def setup(root: Path, agent: str, memory: bool = True) -> list[str]:
    """Let one agent read the mirror. Returns what changed; running it again changes nothing. Raises AgentError
    or OSError."""
    root = root.resolve()
    if agent == "claude":
        return _claude(root, memory)
    if agent == "codex":
        return _codex(root, memory)
    if agent == "opencode":
        return await _opencode(root, memory)
    raise AgentError(f"unknown agent {agent}")


async def setup_many(root: Path, agents: list[str], memory: bool = True) -> list[tuple[str, str]]:
    """setup for each agent; (colour, line) per change or failure, as the mirror's sync reports."""
    lines: list[tuple[str, str]] = []
    for agent in agents:
        name = skill.AGENTS[agent]
        try:
            changed = await setup(root, agent, memory)
        except (AgentError, OSError) as e:
            lines.append(("red", f"{name}: {e}"))
            continue
        lines += [("green", f"{name}: {line}") for line in changed] or [("dim", f"{name}: already set up")]
    return lines
