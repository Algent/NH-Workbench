# Development

## Tests and checks

```
uv run --extra desktop pytest   # without the extra, the desktop UI's tests are skipped
uv run ruff check
uv run ruff format --check
```

GitHub Actions runs all three on Linux, Windows and macOS for every push and pull request.

## How the code is laid out

Everything is in `src/nh_workbench`. The UIs sit on top of modules that know nothing about Textual or Qt.

| Module | What it does |
|---|---|
| `proc.py` | Runs git, gh and every other process (the only module that does) |
| `git.py`, `github.py`, `pack.py` | One repo's state, GitHub's PR data, the pack's versions and jars |
| `ops.py` | Work across many repos at once: scan, fetch, pull, cleanup, checkout, clone |
| `models.py`, `config.py` | The data classes, and the config file with its folders |
| `render.py` | The Rich text of every cell and table, shared by the command line and both UIs |
| `views.py` | What both UIs show: the tabs, columns, sorts, which actions each tab has, the detail pane |
| `workbench.py` | What both UIs keep: repo states, PR and pack data, and the batches that update them |
| `setup_check.py` | Whether git, gh and SSH work, and how to fix them |
| `keys.py` | The rebindable keys, shared by both UIs |
| `__init__.py` | Configures the spark tool, the [sparknh-reader](https://github.com/GTNewHorizons/SparkNH-Reader) package: its name and its cache folder |
| `cli.py` | The command line (Typer) |
| `tui.py`, `tui_spark.py`, `tui.tcss` | The terminal UI (Textual), also served in a browser by `nh-workbench web` |
| `gui*.py` | The desktop UI (Qt): main window, Settings, and `SparkHost`, what the spark window needs of it |

## The wiki

The wiki is generated from the `wiki` folder of the repository. Edit the pages there: every push to master that
changes them publishes them (`.github/workflows/sync-wiki.yml`), and pages edited on GitHub are overwritten by
the next sync. Pictures go in `wiki/images`.

The screenshots of both UIs and of the spark window are taken from your own checkouts, offscreen, with your home
folder shown as `C:\Users\Player`:

```
uv run python scripts/wiki_screenshots.py             # all of them
uv run python scripts/wiki_screenshots.py desktop     # or only some: desktop, terminal, spark
```

## The spark tool

The spark tool is its own package, [sparknh-reader](https://github.com/GTNewHorizons/SparkNH-Reader): the decoder,
the reports and their commands, the spark window, the theme colours and the agent skill. This app depends on it
from PyPI (`uv.lock` pins the release) and adds its own parts:

- `nh-workbench tools spark` mounts its report commands, and the Tools tab opens its window through `SparkHost`.
- `tui_spark.py`, the terminal UI's spark screen, is this app's, on top of the reader.
- Its spark files (saved profiles, MCP names) are in the reader's cache folder, shared with its standalone app.
  Older ones in this app's cache move there once (`config.move_spark_cache`).

To work on both at once, point this app at a checkout of the reader: Settings, Spark tool, in either UI
(`spark_reader` in the config file). Every launcher then runs the reader from its `src` folder, as it is there, and
`uv.lock` stays on the release for everyone else. The tests always run the locked release; to run them, or one
command, on a checkout:

```
NH_WORKBENCH_SPARK_READER=../SparkNH-Reader uv run pytest
```

Packages a checkout newly needs are not installed: `uv run --with ...` until they are in a release.

The app accepts the releases `pyproject.toml` allows (`<0.2`) and offers no other: raise the bound along with the
changes a new series needs.

To move to a newer release: `uv lock --upgrade-package sparknh-reader`, which is what Settings runs. The tool's own
update puts a `uv.lock` changed only by that back before pulling, and locks the latest release again after. The spark mod table, its
generator and the reader's own tests are in its repo.
