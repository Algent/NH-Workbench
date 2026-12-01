"""How NH Workbench uses the spark reader (the sparknh-reader package): its name, its cache folder, its commands,
the old cache moved over, and the host the spark window gets. The reader's own tests live in its repo."""

from pathlib import Path

import sparknh_reader
from typer.testing import CliRunner

from nh_workbench import APP_NAME, config, views
from nh_workbench.cli import app

REAL_TOOL_CHECKOUT = views.tool_checkout  # taken before conftest turns it off for the self-update


def test_the_reader_is_configured_for_this_tool():
    assert sparknh_reader.app_name() == APP_NAME  # the agent skill finds this checkout by it
    assert sparknh_reader.cache_dir() == config.spark_cache_dir() != config.cache_dir()  # shared with its own app
    assert config.spark_cache_dir().parts[-2:] == ("cache", "sparknh-reader")  # the reader's name (temp in tests)


def test_its_reports_are_mounted_at_tools_spark():
    res = CliRunner().invoke(app, ["tools", "spark", "--help"])
    assert res.exit_code == 0
    for command in ("summary", "tree", "callers", "compare"):
        assert command in res.output


def test_the_old_spark_cache_moves_to_the_readers_once():
    old, new = config.cache_dir(), config.spark_cache_dir()
    for folder, name, text in (
        ("spark", "a.sparkprofile", "old a"),
        ("spark", "b.sparkheap", "b"),
        ("mcp", "m.zip", "m"),
    ):
        (old / folder).mkdir(parents=True, exist_ok=True)
        (old / folder / name).write_text(text, encoding="utf-8")
    (new / "spark").mkdir(parents=True)
    (new / "spark" / "a.sparkprofile").write_text("newer a", encoding="utf-8")  # downloaded by the standalone app
    assert config.move_spark_cache() == 2
    assert (new / "spark" / "b.sparkheap").is_file() and (new / "mcp" / "m.zip").is_file()
    assert (new / "spark" / "a.sparkprofile").read_text(encoding="utf-8") == "newer a"  # kept
    assert (old / "spark" / "a.sparkprofile").is_file() and not (old / "mcp").exists()  # left behind, folder kept
    assert config.move_spark_cache() == 0


def test_this_checkout_is_found_by_this_tool_not_by_the_reader():
    root = Path(__file__).resolve().parents[1]
    assert REAL_TOOL_CHECKOUT() == root
