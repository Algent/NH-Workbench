import json

import pytest
from sparknh_reader import skill_install as skill

from nh_workbench import mirror_agents


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(skill, "_home", lambda: tmp_path)
    for name in (
        "CLAUDE_CONFIG_DIR",
        "OPENCODE_CONFIG_DIR",
        "CODEX_HOME",
        "OPENCODE_DISABLE_CLAUDE_CODE",
        "OPENCODE_DISABLE_CLAUDE_CODE_PROMPT",
    ):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "mirror").mkdir()
    return tmp_path


def opencode_version(monkeypatch, major):
    async def fake():
        return major

    monkeypatch.setattr(mirror_agents, "opencode_major", fake)


async def test_claude_keeps_settings_and_is_idempotent(home):
    claude = home / ".claude"
    claude.mkdir()
    (claude / "settings.json").write_text(json.dumps({"model": "x", "permissions": {"allow": ["Bash(ls)"]}}))
    (claude / "CLAUDE.md").write_text("# Mine\n", encoding="utf-8")
    root = home / "mirror"

    assert len(await mirror_agents.setup(root, "claude")) == 2
    data = json.loads((claude / "settings.json").read_text(encoding="utf-8"))
    assert data["model"] == "x" and data["permissions"]["allow"] == ["Bash(ls)"]
    assert data["permissions"]["additionalDirectories"] == [root.resolve().as_posix()]
    memory = (claude / "CLAUDE.md").read_text(encoding="utf-8")
    assert memory.startswith("# Mine\n") and str(root.resolve() / "CLAUDE.md") in memory
    assert await mirror_agents.setup(root, "claude") == []


async def test_codex_gets_a_pointer_in_the_file_it_reads(home, monkeypatch):
    root = home / "mirror"
    assert await mirror_agents.setup(root, "codex") == [f'pointed "{home / ".codex" / "AGENTS.md"}" at the mirror']
    assert str(root.resolve() / "AGENTS.md") in (home / ".codex" / "AGENTS.md").read_text(encoding="utf-8")
    assert not (home / ".codex" / "config.toml").exists()

    elsewhere = home / "codex-home"
    elsewhere.mkdir()
    (elsewhere / "AGENTS.override.md").write_text("Override.\n", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(elsewhere))
    await mirror_agents.setup(root, "codex")
    assert mirror_agents.START in (elsewhere / "AGENTS.override.md").read_text(encoding="utf-8")
    assert not (elsewhere / "AGENTS.md").exists()


async def test_opencode_new_format_and_claude_fallback(home, monkeypatch):
    opencode_version(monkeypatch, None)  # not installed: the current docs' format
    root = home / "mirror"
    changed = await mirror_agents.setup(root, "opencode")
    config = json.loads((home / ".config" / "opencode" / "opencode.json").read_text(encoding="utf-8"))
    resource = f"{root.resolve().as_posix()}/*"
    assert config["permissions"] == [
        {"action": "external_directory", "resource": resource, "effect": "allow"},
        {"action": "read", "resource": resource, "effect": "allow"},
        {"action": "edit", "resource": resource, "effect": "deny"},
    ]
    # No AGENTS.md of its own: it reads Claude Code's, so the pointer goes there instead of hiding it.
    assert not (home / ".config" / "opencode" / "AGENTS.md").exists()
    assert mirror_agents.START in (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
    assert len(changed) == 2 and await mirror_agents.setup(root, "opencode") == []


async def test_opencode_old_format_keeps_its_rules(home, monkeypatch):
    opencode_version(monkeypatch, 2)  # the file's own format wins over the version
    folder = home / ".config" / "opencode"
    folder.mkdir(parents=True)
    (folder / "AGENTS.md").write_text("Mine.\n", encoding="utf-8")
    (folder / "opencode.json").write_text(json.dumps({"permission": {"edit": "ask", "bash": "allow"}}))
    root = home / "mirror"
    await mirror_agents.setup(root, "opencode")
    config = json.loads((folder / "opencode.json").read_text(encoding="utf-8"))
    glob = f"{root.resolve().as_posix()}/**"
    assert config["permission"] == {
        "edit": {"*": "ask", glob: "deny"},
        "bash": "allow",
        "external_directory": {glob: "allow"},
    }
    assert "permissions" not in config
    assert (folder / "AGENTS.md").read_text(encoding="utf-8").startswith("Mine.\n")
    assert not (home / ".claude" / "CLAUDE.md").exists()


async def test_opencode_version_one_and_jsonc(home, monkeypatch):
    opencode_version(monkeypatch, 1)
    root = home / "mirror"
    await mirror_agents.setup(root, "opencode", memory=False)
    config = json.loads((home / ".config" / "opencode" / "opencode.json").read_text(encoding="utf-8"))
    assert "permission" in config and "permissions" not in config

    (home / ".config" / "opencode" / "opencode.jsonc").write_text("// mine\n{}", encoding="utf-8")
    lines = await mirror_agents.setup_many(root, ["opencode", "codex"])
    assert lines[0][0] == "red" and "comments" in lines[0][1]
    assert lines[1][0] == "green" and lines[1][1].startswith("Codex: pointed")


async def test_claude_settings_with_empty_permissions(home):
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir()
    for empty in ({"permissions": None}, {"permissions": {"additionalDirectories": None}}):
        settings.write_text(json.dumps(empty))
        await mirror_agents.setup(home / "mirror", "claude")
        data = json.loads(settings.read_text(encoding="utf-8"))
        assert data["permissions"]["additionalDirectories"] == [(home / "mirror").resolve().as_posix()]
