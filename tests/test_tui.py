import time
from datetime import UTC, datetime, timedelta

import pytest
from textual.widgets import DataTable, Input, Tabs

from nh_workbench import github, pack, proc, views
from nh_workbench.models import PackEntry, PackInfo, PrInfo, ReviewItem
from nh_workbench.tui import RepoApp

org_searches: list[str] = []


@pytest.fixture
def offline(monkeypatch):
    async def no_prs(states, **_):
        return github.PrData()

    loads = []

    async def fake_pack(cfg, force=False):
        loads.append(force)
        closed = PackEntry("Thaumcraft", "external", "4.2", closed=True)
        entries = [closed, PackEntry("Missing", "github", "1", repo="o/m")]
        return PackInfo(entries=entries, release="2.9.0", daily_build=836)

    async def fake_reviews(team=False):
        def item(number: int, direct: bool) -> ReviewItem:
            url = f"https://example.invalid/pull/{number}"
            pr = PrInfo(number, "OPEN", False, None, None, "", url, f"PR {number}", 500 if direct else 10, 1)
            return ReviewItem("o/m", pr, "ann", None, direct)

        return [item(1, True)] + ([item(2, False)] if team else []), None

    async def fake_mine():
        url = "https://example.invalid/pull/7"
        pr = PrInfo(7, "OPEN", False, "REVIEW_REQUIRED", "FAILURE", "", url, "My change")
        return [ReviewItem("o/m", pr, "me", None, True)], None

    async def fake_org(org):
        org_searches.append(org)

        def item(number: int, draft: bool = False, repo: str = "o/m", reviews: int = 0, days: int = 1) -> ReviewItem:
            url = f"https://example.invalid/pull/{number}"
            pr = PrInfo(number, "OPEN", draft, None, None, "", url, f"PR {number}", reviews=reviews)
            return ReviewItem(repo, pr, "bob", datetime.now(UTC) - timedelta(days=days), True)

        items = [item(1), item(7), item(20, draft=True), item(21, repo="o/other", reviews=2, days=90)]
        return github.OrgPrs(items, {"https://example.invalid/pull/21"}, time.time())

    org_searches.clear()
    monkeypatch.setattr(github, "fetch_org", fake_org)
    monkeypatch.setattr(github, "cached_org", lambda org: None)
    monkeypatch.setattr(github, "fetch_mine", fake_mine)
    monkeypatch.setattr(github, "fetch_reviews", fake_reviews)
    monkeypatch.setattr(github, "fetch_prs", no_prs)
    monkeypatch.setattr(pack, "load", fake_pack)
    return loads


def detail_text(app) -> str:
    content = app.query_one("#detail").content
    return "\n".join(getattr(part, "plain", str(part)) for part in getattr(content, "renderables", [content]))


async def open_tool(app, pilot, key: str) -> None:
    """Start a tool from the Tools tab, as Enter on its row does."""
    app.query_one(Tabs).active = "view-tools"
    await settle(app, pilot)
    table = app.query_one("#tools", DataTable)
    table.move_cursor(row=table.get_row_index(key))
    await pilot.press("enter")
    await pilot.pause()


async def settle(app, pilot):
    await pilot.pause()  # let messages like a tab change land before waiting on the work they start
    await app.workers.wait_for_complete()
    await pilot.pause()


async def test_repo_menu_acts_on_one_repo(sandbox, offline):
    from nh_workbench.tui import RepoMenu

    other = sandbox.root / "second"
    sandbox.git(sandbox.root, "clone", str(sandbox.origin), str(other))
    sandbox.git(sandbox.work, "checkout", "-b", "algent/feature")
    before = sandbox.sha(other)
    tip = sandbox.push_upstream("second")

    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)

        await pilot.press("enter")  # cursor starts on "repo"
        await pilot.pause()
        assert isinstance(app.screen, RepoMenu)
        await pilot.press("escape")
        await settle(app, pilot)
        assert not isinstance(app.screen, RepoMenu) and sandbox.sha(sandbox.work, "master") == before

        await pilot.press("enter", "m")
        await settle(app, pilot)
        st = app.states[str(sandbox.work)]
        assert (st.head, st.note.text) == ("master", "on master, +1")
        assert sandbox.sha(sandbox.work) == tip and sandbox.sha(other) == before

        await pilot.press("enter", "m")  # already on master: the option is disabled
        await pilot.pause()
        assert isinstance(app.screen, RepoMenu)
        await pilot.press("q")  # closes the menu, does not quit the app
        await pilot.pause()
        assert app.is_running and not isinstance(app.screen, RepoMenu)

        await pilot.press("enter")
        await pilot.pause()
        await pilot.click("#close")
        await pilot.pause()
        assert not isinstance(app.screen, RepoMenu)

        await pilot.click("#repos", offset=(4, 2))  # second row: the first click only highlights
        await pilot.pause()
        assert not isinstance(app.screen, RepoMenu)
        await pilot.click("#repos", offset=(4, 2))
        await pilot.pause()
        assert isinstance(app.screen, RepoMenu) and app.screen._st.name == "second"
        await pilot.press("down", "enter")  # second option: pull
        await settle(app, pilot)
        assert sandbox.sha(other) == tip


async def test_reviews_tab_opens_pr_in_browser(sandbox, offline, monkeypatch):

    opened = []
    monkeypatch.setattr("webbrowser.open", opened.append)

    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        tabs = app.query_one(Tabs)
        assert str(tabs.query_one("#view-reviews").label) == "Reviews 1"  # only the direct request is counted
        tabs.active = "view-reviews"
        await settle(app, pilot)
        table = app.query_one("#reviews", DataTable)
        assert table.row_count == 1 and table.display and not app.query_one("#repos").display  # team ones not loaded

        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("t")  # now also the requests that come through a team
        await settle(app, pilot)
        assert table.row_count == 2 and str(tabs.query_one("#view-reviews").label) == "Reviews 1"
        await pilot.press("down", "w")
        await pilot.pause()
        assert opened == ["https://example.invalid/pull/1", "https://example.invalid/pull/2"]

        await pilot.press("t")
        await settle(app, pilot)
        assert table.row_count == 1

        tabs.active = "view-all"
        await settle(app, pilot)
        assert app.query_one("#repos").display and not table.display


async def test_sorting_by_key_and_header(sandbox, offline):
    other = sandbox.root / "second"
    sandbox.git(sandbox.root, "clone", str(sandbox.origin), str(other))
    sandbox.git(other, "checkout", "-b", "algent/feature")

    def first_row(app) -> str:
        table = app.query_one("#repos", DataTable)
        return str(table.get_row_at(0)[0])

    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        assert app.sort == "name" and first_row(app) == "repo"
        await pilot.press("s", "s", "s")
        await pilot.pause()
        assert app.sort == "branch" and first_row(app) == "second"  # the one off main comes first
        assert "sorted by off main first" in app.sub_title
        await pilot.press("s")
        await pilot.pause()
        assert app.sort == "name" and first_row(app) == "repo"
        await pilot.click("#repos", offset=(30, 0))  # the Branch header
        await pilot.pause()
        assert app.sort == "branch"


async def test_group_and_hide_are_saved_to_config(sandbox, offline, monkeypatch, tmp_path):
    from textual.widgets import Input

    from nh_workbench import config
    from nh_workbench.tui import ConfirmScreen, PromptScreen

    cfg_file = tmp_path / "user" / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    sandbox.git(sandbox.root, "clone", str(sandbox.origin), str(sandbox.root / "second"))

    app = RepoApp(sandbox.cfg, root_override=sandbox.root)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("enter", "u")
        await pilot.pause()
        assert isinstance(app.screen, PromptScreen)
        app.screen.query_one(Input).value = "reference"
        await pilot.press("enter")
        await settle(app, pilot)
        assert app.states[str(sandbox.work)].group == "reference" and app.needle == ""
        assert 'group = "reference"' in cfg_file.read_text(encoding="utf-8")

        await pilot.press("enter", "h")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("enter")  # the focused button is No: Enter alone never confirms
        await settle(app, pilot)
        assert not isinstance(app.screen, ConfirmScreen) and not config.load(sandbox.root, cfg_file).repo("repo").ignore

        await pilot.press("enter", "h")
        await pilot.pause()
        await pilot.click("#yes")
        await settle(app, pilot)
        assert [st.name for st in app.states.values()] == ["second"]
        assert config.load(sandbox.root, cfg_file).repo("repo").ignore

        await pilot.press("x", "u")  # Settings, then "show a hidden repo again"
        await pilot.pause()
        await pilot.press("1")
        await settle(app, pilot)
        assert sorted(st.name for st in app.states.values()) == ["repo", "second"]
        assert app.cfg.hidden == [] and app.states[str(sandbox.work)].group == "reference"


async def test_extras_menu_forces_pack_refresh(sandbox, offline):
    from nh_workbench.tui import ExtrasMenu

    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        assert offline == [False]
        await pilot.press("x")
        await pilot.pause()
        assert isinstance(app.screen, ExtrasMenu)
        await pilot.press("r")
        await settle(app, pilot)
        assert offline == [False, True] and not isinstance(app.screen, ExtrasMenu)
        assert app.pack_info.release == "2.9.0"
        table = app.query_one("#pack", DataTable)
        assert [str(c.label) for c in table.columns.values()][2:4] == ["Daily (#836)", "Release (2.9.0)"]
        app.query_one(Tabs).active = "view-pack"
        await settle(app, pilot)
        assert table.row_count == 2


async def test_lists_repos_and_pulls(sandbox, offline):
    sandbox.git(sandbox.root, "clone", str(sandbox.origin), str(sandbox.root / "second"))
    sandbox.git(sandbox.work, "checkout", "-b", "algent/feature")
    tip = sandbox.push_upstream("second")

    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        table = app.query_one("#repos", DataTable)
        assert table.row_count == 2

        await pilot.press("p")
        await settle(app, pilot)
        assert {st.note.kind for st in app.states.values()} == {"updated"}
        assert sandbox.sha(sandbox.work, "master") == tip

        await pilot.press("tab")
        await settle(app, pilot)
        assert app.view == "off" and table.row_count == 1

        app.query_one(Tabs).active = "view-pack"
        await settle(app, pilot)
        assert app.query_one("#pack", DataTable).row_count == 2

        await pilot.press("slash", "t", "h", "a")
        await settle(app, pilot)
        assert app.query_one("#pack", DataTable).row_count == 1
        await pilot.press("escape")
        await settle(app, pilot)
        assert app.needle == "" and app.query_one("#pack", DataTable).row_count == 2


async def test_new_worktree_appears_on_rescan_under_its_repo(sandbox, offline):
    sandbox.git(sandbox.root, "clone", str(sandbox.origin), str(sandbox.root / "second"))
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        table = app.query_one("#repos", DataTable)
        assert table.row_count == 2

        sandbox.git(sandbox.work, "worktree", "add", "-b", "algent/zz", str(sandbox.root / "zz-tree"))
        await pilot.press("r")
        await settle(app, pilot)
        names = [str(table.get_row_at(i)[0]) for i in range(table.row_count)]
        assert names == ["repo", "↳ zz-tree (repo)", "second"]  # under its repo, not at the end


async def test_footer_follows_the_view(sandbox, offline):
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)

        def shown() -> set[str]:
            return {binding.binding.description for binding in app.screen.active_bindings.values() if binding.enabled}

        assert {"Fetch all", "Sort", "Web"} <= shown() and not {"Clone", "Team reviews"} & shown()
        app.query_one(Tabs).active = "view-pack"
        await settle(app, pilot)
        assert "Clone" in shown() and not {"Fetch all", "Sort", "Team reviews"} & shown()
        app.query_one(Tabs).active = "view-reviews"
        await settle(app, pilot)
        assert "Team reviews" in shown() and not {"Fetch all", "Clone"} & shown()


async def test_my_prs_tab(sandbox, offline, monkeypatch):
    from rich.console import Console

    opened = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        tabs = app.query_one(Tabs)
        assert str(tabs.query_one("#view-mine").label) == "My PRs 1"
        tabs.active = "view-mine"
        await settle(app, pilot)
        table = app.query_one("#mine", DataTable)
        assert table.row_count == 1 and table.display
        row = [str(cell) for cell in table.get_row_at(0)]
        assert row[0] == "m" and "#7 open" in row[1] and "CI fail" in row[1] and row[4] == "—"
        console = Console(width=200)
        with console.capture() as captured:
            console.print(app.query_one("#detail").content)
        assert "branch not checked out here" in captured.get()
        await pilot.press("enter")
        await pilot.pause()
        assert opened == ["https://example.invalid/pull/7"]


async def test_main_branch_and_auto_refresh_settings(sandbox, offline, monkeypatch, tmp_path):
    from textual.widgets import Input

    from nh_workbench import config
    from nh_workbench.tui import PromptScreen

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    sandbox.git(sandbox.work, "branch", "1.7.10/develop")

    app = RepoApp(sandbox.cfg, root_override=sandbox.root)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("enter", "b")
        await pilot.pause()
        assert isinstance(app.screen, PromptScreen)
        app.screen.query_one(Input).value = "1.7.10/develop"
        await pilot.press("enter")
        await settle(app, pilot)
        st = app.states[str(sandbox.work)]
        assert st.tracked == "1.7.10/develop" and st.off_main

        await pilot.press("enter", "b")  # empty goes back to the automatic choice
        await pilot.pause()
        app.screen.query_one(Input).value = ""
        await pilot.press("enter")
        await settle(app, pilot)
        assert app.states[str(sandbox.work)].tracked == "master"

        await pilot.press("enter", "k")
        await pilot.pause()
        app.screen.query_one(Input).value = "1.7.10/develop, nope, 1.7.10/develop"
        await pilot.press("enter")
        await settle(app, pilot)
        assert app.states[str(sandbox.work)].branch("1.7.10/develop").keep
        assert app.cfg.repo("repo").keep_branches == ("1.7.10/develop", "nope")

        await pilot.press("x", "k")
        await pilot.pause()
        await pilot.press("2")  # sorted: ("repo", "1.7.10/develop"), ("repo", "nope")
        await settle(app, pilot)
        assert app.cfg.repo("repo").keep_branches == ("1.7.10/develop",)
        await pilot.press("x", "k")
        await pilot.pause()
        await pilot.press("1")
        await settle(app, pilot)
        assert app.cfg.kept == [] and "keep_branches" not in cfg_file.read_text(encoding="utf-8")
        assert not app.states[str(sandbox.work)].branch("1.7.10/develop").keep

        await pilot.press("x", "a")
        await pilot.pause()
        app.screen.query_one(Input).value = "soon"
        await pilot.press("enter")
        await settle(app, pilot)
        assert app.cfg.refresh_minutes == 15  # rejected, default kept
        await pilot.press("x", "a")
        await pilot.pause()
        app.screen.query_one(Input).value = "30"
        await pilot.press("enter")
        await settle(app, pilot)
        assert app.cfg.refresh_minutes == 30 and "refresh_minutes = 30" in cfg_file.read_text(encoding="utf-8")


async def test_auto_refresh_waits_for_interval_and_quiet_moment(sandbox, offline):
    from nh_workbench.tui import ConfirmScreen

    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        assert offline == [False] and app.cfg.refresh_minutes == 15

        app.auto_refresh()  # interval not reached
        await settle(app, pilot)
        assert offline == [False]

        app.last_loaded -= 16 * 60
        app.push_screen(ConfirmScreen("Busy?", ""))
        await pilot.pause()
        app.auto_refresh()  # a dialog is open: wait
        await settle(app, pilot)
        assert offline == [False]
        await pilot.press("n")
        await pilot.pause()

        app.auto_refresh()
        await settle(app, pilot)
        assert offline == [False, False]

        app.cfg.refresh_minutes = 0
        app.last_loaded -= 999 * 60
        app.auto_refresh()  # turned off
        await settle(app, pilot)
        assert offline == [False, False]


async def test_pr_size_sort_and_filter(sandbox, offline):
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        app.query_one(Tabs).active = "view-reviews"
        await settle(app, pilot)
        await pilot.press("t")
        await settle(app, pilot)
        table = app.query_one("#reviews", DataTable)

        def numbers() -> list[str]:
            return [str(table.get_row_at(i)[2]).split()[0] for i in range(table.row_count)]

        assert numbers() == ["#1", "#2"] and str(table.get_row_at(0)[3]) == "+500 -1"
        await pilot.press("s")  # smallest first
        await settle(app, pilot)
        assert numbers() == ["#2", "#1"] and "smallest first" in app.sub_title
        await pilot.press("s")
        await settle(app, pilot)
        assert numbers() == ["#1", "#2"]

        await pilot.press("slash")
        await pilot.press(*"<100")
        await settle(app, pilot)
        assert numbers() == ["#2"]


async def test_all_prs_tab_loads_only_when_opened(sandbox, offline):
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        tabs = app.query_one(Tabs)
        assert org_searches == [] and str(tabs.query_one("#view-org").label) == "All PRs"

        tabs.active = "view-org"
        await settle(app, pilot)
        assert org_searches == [sandbox.cfg.org]
        table = app.query_one("#org", DataTable)
        rows = {str(table.get_row_at(i)[2]).split()[0]: str(table.get_row_at(i)[0]) for i in range(table.row_count)}
        assert rows == {"#1": "requested", "#7": "author", "#21": "reviewed"}  # the draft is hidden
        assert str(tabs.query_one("#view-org").label) == "All PRs 3" and "no drafts" in app.sub_title

        await pilot.press("t")
        await settle(app, pilot)
        assert table.row_count == 4

        scans = len(offline)
        await pilot.press("r")  # searches the org again instead of rescanning the repos
        await settle(app, pilot)
        assert org_searches == [sandbox.cfg.org] * 2 and len(offline) == scans

        tabs.active = "view-all"
        await settle(app, pilot)
        tabs.active = "view-org"  # still fresh: no new search
        await settle(app, pilot)
        assert len(org_searches) == 2


async def test_pack_and_prs_load_during_the_scan(sandbox, offline, monkeypatch):
    import asyncio

    from nh_workbench import ops

    gate = asyncio.Event()
    scan = ops.scan_repo

    async def held(cfg, path):
        await gate.wait()
        return await scan(cfg, path)

    monkeypatch.setattr(ops, "scan_repo", held)
    relinked = []
    app = RepoApp(sandbox.cfg)
    relink = app.wb._relink

    async def spy(paths=None):
        relinked.append(paths)
        await relink(paths)

    app.wb._relink = spy
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause(0.3)
        assert app.wb.busy == "Scanning"
        assert len(app.entries) == 2 and app.mine and app.reviews  # before the scan is done
        assert relinked == [] and app.wb.unlinked
        gate.set()
        await settle(app, pilot)
        assert relinked[0] is None and not app.wb.unlinked  # every repo linked once the scan ended
        assert str(app.query_one("#view-pack").label) == "Pack 2"


async def test_batch_progress_strip_and_marks(sandbox, offline):
    import asyncio

    from textual.widgets import ProgressBar

    from nh_workbench import ops

    other = sandbox.root / "second"
    sandbox.git(sandbox.root, "clone", str(sandbox.origin), str(other))
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        strip, table = app.query_one("#progress"), app.query_one("#repos")
        assert not strip.display
        first, second = str(sandbox.work), str(other)
        gate = asyncio.Event()

        async def slow(path):
            if str(path) == second:
                await gate.wait()
            return await ops.scan_repo(app.cfg, path)

        app.cfg.concurrency = 1  # one at a time: the second waits for its turn
        job = asyncio.create_task(app.wb.batch("Fetching", slow, [other, sandbox.work]))
        await pilot.pause(0.3)
        assert strip.display and app.query_one(ProgressBar).total == 2
        assert table.get_cell(second, "Result").plain.endswith("fetching")
        assert table.get_cell(first, "Result").plain == "· waiting"

        gate.set()
        await job
        await pilot.pause(0.3)
        assert not strip.display and not app.marks
        assert "fetching" not in table.get_cell(second, "Result").plain
        assert table.get_cell(first, "Result").plain != "· waiting"


async def test_repo_menu_opens_a_terminal(sandbox, offline, monkeypatch):
    opened = []
    monkeypatch.setattr(proc, "open_terminal", opened.append)
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("enter", "t")
        await pilot.pause()
        assert opened == [sandbox.work]
        await pilot.press("T")  # the same without the menu
        await pilot.pause()
        assert opened == [sandbox.work, sandbox.work]

        def broken(path):
            raise OSError("no terminal found: set $TERMINAL")

        monkeypatch.setattr(proc, "open_terminal", broken)
        await pilot.press("enter", "t")
        await pilot.pause()
        assert any("set $TERMINAL" in str(n.message) for n in app._notifications)


async def test_open_ide_asks_for_launcher_when_none_found(sandbox, offline, monkeypatch, tmp_path):
    from textual.widgets import Input

    from nh_workbench import config, proc
    from nh_workbench.tui import PromptScreen

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    monkeypatch.setattr(config, "find_ide", lambda cfg, scripts=None: cfg.ide_command)
    launched = []
    monkeypatch.setattr(proc, "launch", lambda *args: launched.append(args))
    ide = tmp_path / "idea.sh"
    ide.write_text("")

    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("o")
        await pilot.pause()
        assert isinstance(app.screen, PromptScreen)
        app.screen.query_one(Input).value = str(tmp_path / "missing")
        await pilot.press("enter")
        await settle(app, pilot)
        assert launched == [] and not cfg_file.exists()  # a path that does not exist is refused

        await pilot.press("o")
        await pilot.pause()
        app.screen.query_one(Input).value = str(ide)
        await pilot.press("enter")
        await settle(app, pilot)
        assert launched == [(str(ide), str(sandbox.work))] and app.cfg.ide_command == str(ide)
        assert config.load(sandbox.root, cfg_file).ide_command == str(ide)

        await pilot.press("o")  # known now: no question
        await settle(app, pilot)
        assert len(launched) == 2 and not isinstance(app.screen, PromptScreen)


async def test_ide_can_be_turned_off(sandbox, offline, monkeypatch, tmp_path):
    from textual.widgets import Input

    from nh_workbench import config, proc
    from nh_workbench.tui import PromptScreen, RepoMenu

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    monkeypatch.setattr(config, "_toolbox_scripts", lambda: tmp_path / "none")
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    launched = []
    monkeypatch.setattr(proc, "launch", lambda *args: launched.append(args))

    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)

        def footer() -> set[str]:
            return {b.binding.description for b in app.screen.active_bindings.values() if b.enabled}

        assert "IDE" in footer()
        await pilot.press("o")
        await pilot.pause()
        assert isinstance(app.screen, PromptScreen)
        app.screen.query_one(Input).value = "off"
        await pilot.press("enter")
        await settle(app, pilot)
        assert app.cfg.ide_off and "IDE" not in footer() and launched == []
        loaded = config.load(sandbox.root, cfg_file)
        assert loaded.ide_off and loaded.ide_command is None and config.find_ide(loaded) is None

        await pilot.press("o")  # does nothing now, asks nothing
        await pilot.pause()
        assert not isinstance(app.screen, PromptScreen)
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RepoMenu)
        await pilot.press("o")  # greyed out in the menu
        await pilot.pause()
        assert isinstance(app.screen, RepoMenu)
        await pilot.press("q")
        await pilot.pause()

        await pilot.press("x", "i")  # back on: empty means find it automatically
        await pilot.pause()
        assert app.screen.query_one(Input).value == "off"
        app.screen.query_one(Input).value = ""
        await pilot.press("enter")
        await settle(app, pilot)
        assert not app.cfg.ide_off and "IDE" in footer()
        assert "ide_command" not in cfg_file.read_text(encoding="utf-8")


async def test_missing_root_is_asked_for(sandbox, offline, monkeypatch, tmp_path):
    from textual.widgets import Input

    from nh_workbench import config
    from nh_workbench.tui import PromptScreen

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    monkeypatch.setattr(config, "suggest_root", lambda home=None: None)
    cfg = config.Config(root=tmp_path / "nowhere")

    app = RepoApp(cfg, root_override=cfg.root)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, PromptScreen) and app.states == {}
        app.screen.query_one(Input).value = str(tmp_path / "still-nowhere")
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, PromptScreen)  # asked again
        app.screen.query_one(Input).value = str(sandbox.root)
        await pilot.press("enter")
        await settle(app, pilot)
        assert app.cfg.root == sandbox.root and str(sandbox.work) in app.states
        assert config.load(path=cfg_file).root == sandbox.root


async def test_check_out_pr_from_reviews(sandbox, offline, monkeypatch):
    from test_git import make_fork

    from nh_workbench.models import PrHead

    fork, tip = make_fork(sandbox)
    sandbox.git(sandbox.work, "remote", "add", "gh", "https://github.com/o/m.git")  # matches the fake PR's repo

    async def fake_head(base, number, protocol="https"):
        return PrHead(number, base, "feature", "someone/m", str(fork)), None

    monkeypatch.setattr(github, "pr_head", fake_head)
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        app.query_one(Tabs).active = "view-reviews"
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        st = app.states[str(sandbox.work)]
        assert st.head == "PR-1" and st.head_sha == tip and st.current.upstream == "someone/feature"
        assert st.current.pr and st.current.pr.number == 1


async def test_cleanup_switches_parked_repos_to_main_first(sandbox, offline, monkeypatch, tmp_path):
    from nh_workbench import config
    from nh_workbench.tui import ConfirmScreen

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    for name in ("algent/one", "algent/two"):
        sandbox.git(sandbox.work, "checkout", "-q", "-b", name, "master")
        sandbox.commit(sandbox.work, name.replace("/", "-"))
    tips = {name: sandbox.sha(sandbox.work, name) for name in ("algent/one", "algent/two")}

    async def merged(states, **_):
        data = github.PrData()
        for number, (name, tip) in enumerate(tips.items(), 1):
            data.prs[(str(sandbox.work), name)] = PrInfo(number, "MERGED", False, None, None, tip, "", "")
        return data

    monkeypatch.setattr(github, "fetch_prs", merged)
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)

        async def confirm_dialog() -> None:
            await pilot.press("d")
            for _ in range(100):  # the dialog's worker waits on the dialog, so settle() would hang
                await pilot.pause(0.05)
                if isinstance(app.screen, ConfirmScreen):
                    return
            raise AssertionError("no cleanup dialog")

        await confirm_dialog()  # unticked: the checked-out branch stays, and that choice is remembered
        await pilot.press("s", "y")
        await settle(app, pilot)
        st = app.states[str(sandbox.work)]
        assert st.head == "algent/two" and [b.name for b in st.branches] == ["algent/two", "master"]
        assert config.load(sandbox.root, cfg_file).cleanup_to_main is False

        await confirm_dialog()  # ticked again: switch to main, then delete
        await pilot.press("s", "y")
        await settle(app, pilot)
        st = app.states[str(sandbox.work)]
        assert st.head == "master" and [b.name for b in st.branches] == ["master"]
        assert config.load(sandbox.root, cfg_file).cleanup_to_main is True


async def test_all_prs_filters_use_the_loaded_list(sandbox, offline, monkeypatch, tmp_path):
    from nh_workbench import config
    from nh_workbench.tui import MenuScreen

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    config.save_setting(("root",), str(sandbox.root), cfg_file)  # settings reload the config from disk
    sandbox.git(sandbox.work, "remote", "add", "gh", "https://github.com/o/m.git")
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        app.query_one(Tabs).active = "view-org"
        await settle(app, pilot)
        table = app.query_one("#org", DataTable)
        scans = len(offline)

        def shown() -> set[str]:
            return {str(table.get_row_at(i)[2]).split()[0] for i in range(table.row_count)}

        async def toggle(*keys: str) -> None:
            await pilot.press("v")
            await pilot.pause()
            for key in keys:
                assert isinstance(app.screen, MenuScreen)
                await pilot.press(key)
                await pilot.pause()
            await pilot.press("q")
            await settle(app, pilot)

        assert shown() == {"#1", "#7", "#21"}
        await toggle("u")
        assert shown() == {"#1", "#7"} and "only no reviews yet" in app.sub_title
        assert config.load(sandbox.root, cfg_file).pr_filters == ("unreviewed",)
        await toggle("u", "s")
        assert shown() == {"#21"}
        await toggle("n", "l")
        assert shown() == {"#1", "#7"}
        await toggle("l", "p")
        assert shown() == {"#1", "#7"}  # o/m is a pack mod, o/other is not
        await toggle("n")
        assert shown() == {"#1", "#7", "#21"} and "pr_filters" not in cfg_file.read_text(encoding="utf-8")
        assert org_searches == [sandbox.cfg.org] and len(offline) == scans  # nothing searched or rescanned again


async def test_auto_refresh_can_fetch(sandbox, offline, monkeypatch, tmp_path):
    from nh_workbench import config, ops

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    config.save_setting(("root",), str(sandbox.root), cfg_file)  # settings reload the config from disk
    fetched = []
    real_fetch = ops.fetch_repo

    async def counting_fetch(cfg, path):
        fetched.append(path)
        return await real_fetch(cfg, path)

    monkeypatch.setattr(ops, "fetch_repo", counting_fetch)
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        app.last_loaded = float("-inf")  # monotonic time starts at boot: CI machines are young
        app.auto_refresh()
        await settle(app, pilot)
        assert fetched == []  # off by default: only a rescan

        scans = len(offline)
        await pilot.press("x", "f")
        await settle(app, pilot)
        assert app.cfg.refresh_fetch and len(offline) == scans  # saving the option does not rescan
        assert config.load(sandbox.root, cfg_file).refresh_fetch
        app.last_loaded = float("-inf")  # monotonic time starts at boot: CI machines are young
        app.auto_refresh()
        await settle(app, pilot)
        assert fetched == [sandbox.work]


async def test_extras_clone_protocol_and_clone_missing(sandbox, offline, monkeypatch, tmp_path):
    from nh_workbench import config, git
    from nh_workbench.tui import ConfirmScreen, MenuScreen

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    config.save_setting(("root",), str(sandbox.root), cfg_file)
    urls = []

    async def fake_clone(url, dest, branch=None):
        urls.append(url)
        return await real_clone(str(sandbox.origin), dest)

    real_clone = git.clone
    monkeypatch.setattr(git, "clone", fake_clone)

    async def fake_org_repos(org):
        return [
            github.OrgRepo("o/new"),
            github.OrgRepo("o/old", archived=True),
            github.OrgRepo("o/fork"),
        ], None

    monkeypatch.setattr(github, "org_repos", fake_org_repos)
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        assert app.cfg.clone_protocol == "ssh"
        await pilot.press("x", "s")
        await settle(app, pilot)
        assert config.load(sandbox.root, cfg_file).clone_protocol == "https"

        await open_tool(app, pilot, "clone")
        assert isinstance(app.screen, MenuScreen)
        await pilot.press("d")  # the fake daily has one missing mod, o/m
        await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("y")
        await settle(app, pilot)
        assert urls == ["https://github.com/o/m.git"] and str(sandbox.root / "m") in app.states

        await open_tool(app, pilot, "clone")
        await pilot.press("o")  # not archived, forks included (most GTNH mods are forks)
        for _ in range(50):  # the list comes from a (fake) GitHub call first
            await pilot.pause()
            if isinstance(app.screen, ConfirmScreen):
                break
        assert isinstance(app.screen, ConfirmScreen) and "Clone 2 " in app.screen._title
        await pilot.press("y")
        await settle(app, pilot)
        assert sorted(urls[1:]) == ["https://github.com/o/fork.git", "https://github.com/o/new.git"]
        assert (sandbox.root / "new" / ".git").exists() and str(sandbox.root / "fork") in app.states


async def test_tools_deletes_built_jars(sandbox, offline):
    from nh_workbench.tui import ConfirmScreen

    sandbox.git(sandbox.work, "remote", "add", "gh", "https://github.com/GTNewHorizons/repo.git")
    libs = sandbox.work / "build" / "libs"
    libs.mkdir(parents=True)
    (libs / "mod.jar").write_text("jar", encoding="utf-8")
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        await open_tool(app, pilot, "clean")
        assert isinstance(app.screen, ConfirmScreen) and "Delete 1 built jars" in app.screen._title
        await pilot.press("n")  # keeps them
        await pilot.pause()
        assert (libs / "mod.jar").exists()
        assert "Now: 1 built jars" in detail_text(app)
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        await settle(app, pilot)
        assert not (libs / "mod.jar").exists() and libs.is_dir()


async def test_tools_tab_spark(sandbox, offline, monkeypatch, tmp_path):
    from spark_samples import profile_bytes
    from sparknh_reader import spark
    from textual.widgets import Input, TextArea

    from nh_workbench import tui_spark
    from nh_workbench.tui import MenuScreen
    from nh_workbench.tui_spark import SparkScreen

    cache = tmp_path / "cache"
    (cache / "spark").mkdir(parents=True)
    (cache / "spark" / "Saved12345.sparkprofile").write_bytes(profile_bytes())
    monkeypatch.setattr(spark, "cache_dir", lambda: cache)
    monkeypatch.setattr(tui_spark, "cache_dir", lambda: cache)
    copied = []

    app = RepoApp(sandbox.cfg)
    monkeypatch.setattr(app, "copy_to_clipboard", copied.append)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(app, pilot)
        app.query_one(Tabs).active = "view-tools"
        await settle(app, pilot)
        assert app.query_one("#tools", DataTable).row_count == len(views.TOOLS) and "spark link" in detail_text(app)
        await pilot.press("enter")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SparkScreen)
        assert screen.query_one("#spark-recent").option_count == 2  # the saved profile and install

        def enabled(key: str) -> bool:
            found = screen.active_bindings.get(key)
            return bool(found and found.enabled)

        assert enabled("f2") and not enabled("t")

        async def until_loaded() -> None:
            for _ in range(100):
                await pilot.pause()
                if screen.text:
                    return

        screen.query_one(Input).value = "Saved12345"
        await pilot.press("enter")
        await until_loaded()
        report = screen.query_one(TextArea)
        assert screen.text.startswith("# spark profile Saved12345") and report.has_focus

        def cursor_to(needle: str) -> None:
            row = next(i for i, line in enumerate(screen.text.splitlines()) if needle in line)
            report.move_cursor((row, 0))

        cursor_to("a.Mod.helper")
        helper_row = report.cursor_location[0]
        await pilot.press("enter")  # what helper calls
        await pilot.pause()
        assert screen.method == "a.Mod.helper" and not screen.up and "What is called by" in screen.text
        await pilot.press("c")  # who calls the method on the cursor line (the first line: none), so it asks
        await pilot.pause()
        app.screen.query_one(Input).value = "helper"
        await pilot.press("enter")
        await settle(app, pilot)
        assert screen.up and "Who calls 'helper'" in screen.text

        await pilot.press("escape")  # back to what helper calls
        await pilot.pause()
        assert screen.method == "a.Mod.helper" and not screen.up
        await pilot.press("escape")  # back to the summary, on the line we left from
        await pilot.pause()
        assert screen.method is None and report.cursor_location[0] == helper_row and screen.history == []

        await pilot.press("enter")  # helper's calls, then its callers
        await pilot.pause()
        cursor_to("] Mod.helper")  # the tree line, after its [mod] tag
        await pilot.press("c")
        await settle(app, pilot)
        assert screen.up and len(screen.history) == 2
        await pilot.press("s")  # straight to the summary, forgetting the way there
        await pilot.pause()
        assert screen.method is None and screen.history == []
        cursor_to("2    1m00s")  # a row of the worst minutes
        await pilot.press("enter")
        await pilot.pause()
        assert screen.windows == [2] and "Only window(s) 2" in screen.text
        await pilot.press("w")
        await pilot.pause()
        assert isinstance(app.screen, MenuScreen)
        await pilot.press("a")  # whole recording again
        await settle(app, pilot)
        assert screen.windows is None
        await pilot.press("escape")  # undoes the minute choice
        await pilot.pause()
        assert screen.windows == [2]

        await pilot.press("y", "e")
        await pilot.pause()
        assert copied == [screen.text] and (cache / "spark" / "Saved12345-summary.md").is_file()
        from sparknh_reader import skill_install as skill

        monkeypatch.setattr(skill, "_home", lambda: tmp_path)
        assert not enabled("f2") and enabled("t")  # F2 only where profiles are picked
        await pilot.press("o", "f2")
        await pilot.pause()
        assert isinstance(app.screen, MenuScreen)
        await pilot.press("2")  # Codex
        await settle(app, pilot)
        assert skill.installed("codex") and not (tmp_path / ".claude").exists()
        await pilot.press("escape")  # back to the profile from "open other"
        await pilot.pause()
        assert not screen._picking()

        await pilot.press("q")  # leaves at once, whatever the history
        await pilot.pause()
        assert not isinstance(app.screen, SparkScreen) and app.is_running


def test_method_and_window_on_report_lines():
    from sparknh_reader.spark import method_on_line, window_on_line

    assert method_on_line(" 41.8%  galaxyspace.core.Craters.makeCrater") == "galaxyspace.core.Craters.makeCrater"
    line = " 41.7%     3.4s            Craters.createCraters > Craters.makeCrater  (own 41.7%)"
    assert method_on_line(line) == "Craters.makeCrater"
    assert method_on_line(" 18.2%    1m04s    World.tick > ... 8 frames ... > MinecraftServer$2.run") == (
        "MinecraftServer$2.run"
    )
    assert method_on_line(" 58.3%  galaxyspace") == "galaxyspace"
    assert method_on_line(" 41.7%     3.4s  < [ServerUtilities] FileUtils.writeAtomic") == "FileUtils.writeAtomic"
    tagged = " 65.4%     5.3s    Server.load > [GalaxySpace] Craters.provideChunk  (own 5.1%)"
    assert method_on_line(tagged) == "Craters.provideChunk"
    assert method_on_line(" 17.3%  native code") is None and method_on_line("## Thread Server thread") is None
    assert window_on_line("29920107 2h19m      769  14.7      16.3 23518") == 29920107
    assert window_on_line(" 41.8%  a.B.c") is None


async def test_spark_screen_keys_come_from_settings(sandbox, offline, monkeypatch, tmp_path):
    from spark_samples import profile_bytes
    from sparknh_reader import spark
    from textual.widgets import Input

    from nh_workbench import tui_spark
    from nh_workbench.tui_spark import SparkScreen

    cache = tmp_path / "cache"
    (cache / "spark").mkdir(parents=True)
    (cache / "spark" / "Saved12345.sparkprofile").write_bytes(profile_bytes())
    monkeypatch.setattr(spark, "cache_dir", lambda: cache)
    monkeypatch.setattr(tui_spark, "cache_dir", lambda: cache)
    sandbox.cfg.keys["spark_copy"] = "k"
    copied = []
    app = RepoApp(sandbox.cfg)
    monkeypatch.setattr(app, "copy_to_clipboard", copied.append)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(app, pilot)
        screen = SparkScreen()
        await app.push_screen(screen)
        await pilot.pause()
        screen.query_one(Input).value = "Saved12345"
        await pilot.press("enter")
        for _ in range(100):
            await pilot.pause()
            if screen.text:
                break
        assert "k: copy for an LLM" in str(screen.query_one("#spark-hint").render())
        await pilot.press("y")
        await pilot.pause()
        assert copied == []
        await pilot.press("k")
        await pilot.pause()
        assert copied == [screen.text]


async def test_spark_screen_heap_summary(sandbox, offline, monkeypatch, tmp_path):
    from spark_samples import HEAP_A, HEAP_B, heap_bytes
    from sparknh_reader import spark
    from textual.widgets import Input

    from nh_workbench import tui_spark
    from nh_workbench.tui import PromptScreen
    from nh_workbench.tui_spark import SparkScreen

    cache = tmp_path / "cache"
    (cache / "spark").mkdir(parents=True)
    (cache / "spark" / "Before1234.sparkheap").write_bytes(heap_bytes(HEAP_A))
    (cache / "spark" / "After12345.sparkheap").write_bytes(heap_bytes(HEAP_B))
    monkeypatch.setattr(spark, "cache_dir", lambda: cache)
    monkeypatch.setattr(tui_spark, "cache_dir", lambda: cache)

    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(app, pilot)
        app.query_one(Tabs).active = "view-tools"
        await settle(app, pilot)
        await pilot.press("enter")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SparkScreen)
        assert "heap summary" in str(screen.query_one("#spark-recent").get_option_at_index(0).prompt)

        screen.query_one(Input).value = "Before1234"
        await pilot.press("enter")
        for _ in range(100):
            await pilot.pause()
            if screen.text:
                break
        assert screen.text.startswith("# spark heap summary Before1234")

        def enabled(key: str) -> bool:
            found = screen.active_bindings.get(key)
            return bool(found and found.enabled)

        assert enabled("m") and not enabled("t") and not enabled("w")
        await pilot.press("m")
        await pilot.pause()
        assert isinstance(app.screen, PromptScreen)
        app.screen.query_one(Input).value = "After12345"
        await pilot.press("enter")
        await settle(app, pilot)
        assert screen.text.startswith("# spark heap growth Before1234 -> After12345")
        await pilot.press("escape")  # back to the summary
        await pilot.pause()
        assert screen.text.startswith("# spark heap summary") and screen.other is None


async def test_theme_is_kept(sandbox, offline, monkeypatch, tmp_path):
    from nh_workbench import config

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    config.save_setting(("theme",), "nord", cfg_file)
    app = RepoApp(config.load(sandbox.root, cfg_file))
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        assert app.theme == "nord"
        app.theme = "gruvbox"
        await settle(app, pilot)
        assert config.load(sandbox.root, cfg_file).theme == "gruvbox"

    cfg = config.load(sandbox.root, cfg_file)
    cfg.theme = "no-such-theme"  # removed from Textual, or a typo: the default stays
    app = RepoApp(cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        assert app.theme == "textual-dark"


async def test_tool_updates_itself(sandbox, offline, monkeypatch):
    from nh_workbench import views
    from nh_workbench.tui import MenuScreen

    monkeypatch.setattr(views, "tool_checkout", lambda: sandbox.work)  # stands in for the tool's checkout
    tip = sandbox.push_upstream("new feature")
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        assert app._tool_behind() == 1
        assert app._tool_entry() == ("Update NH Workbench (1 new commit)", None)
        await pilot.press("x")
        await pilot.pause()
        assert isinstance(app.screen, MenuScreen)
        await pilot.press("n")
        await settle(app, pilot)
        assert sandbox.sha(sandbox.work) == tip and app.tool_updated
        assert app._tool_entry()[1] == "updated: restart the tool to use it"
        assert any("Restart the tool" in n.message for n in app._notifications)

    monkeypatch.setattr(views, "tool_checkout", lambda: None)
    assert RepoApp(sandbox.cfg)._tool_entry()[1].startswith("installed as a package")


async def test_spark_tool_updates_from_settings(sandbox, offline, monkeypatch):
    from nh_workbench import spark_update, views
    from nh_workbench.tui import MenuScreen

    (sandbox.work / "uv.lock").write_text('[[package]]\nname = "sparknh-reader"\nversion = "1.0"\n', encoding="utf-8")
    monkeypatch.setattr(views, "tool_checkout", lambda: sandbox.work)
    monkeypatch.setattr(spark_update, "installed", lambda: "1.0")
    monkeypatch.setattr(spark_update, "_fetch", lambda: {"releases": {"1.0": [{}], "1.1": [{}]}})
    updates = []

    async def fake_update(path, st):
        updates.append(path)
        st.locked = "1.1"
        return st, "Spark tool updated to 1.1 (was 1.0). Restart the tool to use it."

    monkeypatch.setattr(spark_update, "update", fake_update)
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        assert app._reader_entry() == ("Update the spark tool (1.0 → 1.1)", None)
        assert any("spark tool 1.1 is out" in n.message for n in app._notifications)
        await pilot.press("x")
        await pilot.pause()
        assert isinstance(app.screen, MenuScreen)
        await pilot.press("t")
        await settle(app, pilot)
        assert updates == [sandbox.work]
        assert app._reader_entry()[1] == "updated to 1.1: restart the tool to use it"


def test_action_shown_per_tab():
    from nh_workbench.views import action_shown

    assert action_shown("fetch", "all") and not action_shown("fetch", "pack") and not action_shown("fetch", "mine")
    assert action_shown("clone", "pack") and not action_shown("clone", "all")
    assert action_shown("reload_org", "org") and not action_shown("rescan", "org")
    assert action_shown("reload_prs", "mine") and action_shown("reload_prs", "reviews")
    assert not action_shown("rescan", "mine") and not action_shown("reload_prs", "all")
    assert not action_shown("open_ide", "all", ide_off=True)
    assert not action_shown("open_ide", "reviews", repo_selected=False) and action_shown("open_ide", "reviews")
    assert action_shown("open_terminal", "all", ide_off=True) and not action_shown("open_files", "tools")
    assert not action_shown("open_terminal", "mine", repo_selected=False) and action_shown("open_files", "pack")
    assert not action_shown("open_web", "tools") and not action_shown("filter", "tools")


async def test_r_on_my_prs_refreshes_from_github(sandbox, offline, monkeypatch):
    calls = []
    real = github.fetch_mine

    async def counted():
        calls.append(1)
        return await real()

    monkeypatch.setattr(github, "fetch_mine", counted)
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        scanned = app.last_loaded
        app.query_one(Tabs).active = "view-mine"
        await settle(app, pilot)
        before = len(calls)
        await pilot.press("r")
        await settle(app, pilot)
        assert len(calls) == before + 1 and app.last_loaded == scanned  # the PRs again, not the repos


async def test_keys_screen_rebinds_and_saves(sandbox, offline, monkeypatch, tmp_path):
    from textual.widgets import OptionList

    from nh_workbench import config
    from nh_workbench.tui import KeysScreen

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    app = RepoApp(sandbox.cfg, root_override=sandbox.root)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("x", "b")
        await pilot.pause()
        assert isinstance(app.screen, KeysScreen)
        menu = app.screen.query_one(OptionList)

        async def rebind(action_id: str, key: str) -> None:
            menu.highlighted = menu.get_option_index(action_id)
            await pilot.press("enter", key)
            await pilot.pause()

        await rebind("fetch", "g")
        assert app.cfg.keys == {"fetch": "g"}
        await rebind("pull", "g")  # taken: refused, nothing saved
        assert app.cfg.keys == {"fetch": "g"}
        assert "already Fetch all" in str(app.screen.query_one("#keys-status").content)
        await pilot.press("escape")  # leaves the waiting for a key
        await rebind("quit", "Q")
        await pilot.press("q")
        await pilot.pause()
        assert not isinstance(app.screen, KeysScreen)
        bound = {key: b.binding.id for key, b in app.screen.active_bindings.items() if b.binding.id}
        assert bound["g"] == "fetch" and bound["Q"] == "quit" and "f" not in bound and "q" not in bound

        await pilot.press("x", "b")
        await pilot.pause()
        menu = app.screen.query_one(OptionList)
        await rebind("fetch", "backspace")  # back to the default, out of the config file
        assert app.cfg.keys == {"quit": "Q"}


async def test_tools_mirror_asks_for_its_folder_then_syncs(sandbox, offline, monkeypatch, tmp_path):
    import json

    from textual.widgets import Input

    from nh_workbench import config, mirror
    from nh_workbench.tui import MenuScreen, PromptScreen

    cfg_file = tmp_path / "user" / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    runs = []

    async def fake_run(cfg, root, opts, on_step=None, stop=None):
        runs.append((root, opts))
        on_step("Syncing repos", 1, 1)
        root.mkdir(parents=True, exist_ok=True)
        index = {"synced": "2026-01-01T00:00:00+00:00", "repos": [{}]}
        (root / mirror.INDEX_JSON).write_text(json.dumps(index), encoding="utf-8")
        return mirror.Outcome(mirror.Report(), [("green", "cloned Mod")], f"1 cloned in {root}")

    monkeypatch.setattr(mirror, "run_sync", fake_run)
    app = RepoApp(sandbox.cfg, root_override=sandbox.root)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        assert "No folder yet" in (await _mirror_status(app, pilot))
        await open_tool(app, pilot, "mirror")
        assert isinstance(app.screen, PromptScreen)
        app.screen.query_one(Input).value = str(sandbox.root)  # the checkouts: refused, asked again
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, PromptScreen)
        folder = tmp_path / "mirror"
        app.screen.query_one(Input).value = str(folder)
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, MenuScreen)
        await pilot.press("p")
        await settle(app, pilot)
        assert runs == [(folder, mirror.Options(prune=True))]
        assert config.load(sandbox.root, cfg_file).mirror_root == folder
        assert any("Mirror: 1 cloned" in str(n.message) for n in app._notifications)
        assert "1 repos" in await _mirror_status(app, pilot)


async def _mirror_status(app, pilot) -> str:
    app.query_one(Tabs).active = "view-tools"
    await settle(app, pilot)
    table = app.query_one("#tools", DataTable)
    table.move_cursor(row=table.get_row_index("mirror"))
    await pilot.pause()
    return detail_text(app)


async def test_second_version_column_follows_the_build_picked(sandbox, offline, monkeypatch, tmp_path):
    from pack_samples import compared_pack

    from nh_workbench import config

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    config.save_setting(("root",), str(sandbox.root), cfg_file)
    monkeypatch.setattr(pack, "load", compared_pack)
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await settle(app, pilot)
        repos, mods = app.query_one("#repos", DataTable), app.query_one("#pack", DataTable)

        def headers(table) -> list[str]:
            return [str(c.label) for c in table.columns.values()]

        assert headers(repos)[5:7] == ["Daily", "Release"]
        app.query_one(Tabs).active = "view-pack"
        await settle(app, pilot)
        assert headers(mods)[2:4] == ["Daily (#836)", "Release (2.9.0)"]
        await pilot.press("down")
        assert app._selected_entry().name == "Moved" and mods.row_count == 2

        await pilot.press("b", "e")
        await settle(app, pilot)
        assert headers(mods)[3] == "Experimental (#144, 11d)" and headers(repos)[6] == "Experimental"
        assert app.cfg.compare == "experimental" and app._selected_entry().name == "Moved"  # the line stays selected
        await pilot.press("d")
        assert mods.row_count == 1 and mods.get_row("Same")[3].plain == "2-pre"

        await pilot.press("x", "v", "n")  # from Settings: hide it
        await settle(app, pilot)
        assert headers(mods) == ["Mod", "Kind", "Daily (#836)", "Local", "Source"] and mods.row_count == 2
        app.query_one(Tabs).active = "view-all"
        await settle(app, pilot)
        assert headers(repos)[5:7] == ["Daily", "Result"]
        await pilot.press("r")  # the rows still fit the columns
        await settle(app, pilot)
        assert repos.row_count == 1 and len(repos.get_row(str(sandbox.work))) == len(repos.columns)

        await pilot.press("b", "r")
        await settle(app, pilot)
        assert headers(repos)[6] == "Release" and "compare" not in cfg_file.read_text(encoding="utf-8")


async def test_spark_tool_from_a_checkout_is_set_in_settings(sandbox, offline, monkeypatch, tmp_path):
    from nh_workbench import config

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: cfg_file)
    config.save_setting(("root",), str(sandbox.root), cfg_file)
    reader = tmp_path / "SparkNH-Reader"
    (reader / "src" / "sparknh_reader").mkdir(parents=True)
    (reader / "src" / "sparknh_reader" / "__init__.py").touch()
    monkeypatch.setattr(config, "reader_checkout", lambda: tmp_path / "gone")
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        assert any("No spark reader checkout at" in n.message for n in app._notifications)

        async def answer(text: str) -> None:
            await pilot.press("x", "p")
            await pilot.pause()
            app.screen.query_one(Input).value = text
            await pilot.press("enter")
            await settle(app, pilot)

        await answer(str(tmp_path))
        assert any("Not a SparkNH-Reader checkout" in n.message for n in app._notifications)
        assert app.cfg.spark_reader is None
        await answer(str(reader))
        assert app.cfg.spark_reader == reader and any("Restart the tool" in n.message for n in app._notifications)
        await answer("")
        assert app.cfg.spark_reader is None and "spark_reader" not in cfg_file.read_text(encoding="utf-8")


async def test_cleanup_and_to_main_say_what_they_wait_for(sandbox, offline):
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        app.wb.busy = "Fetching"
        await pilot.press("d", "m")
        await settle(app, pilot)
        app.wb.busy = ""
        told = [n.message for n in app._notifications]
        assert told.count("Fetching is still running") == 2


async def test_stop_key(sandbox, offline):
    import asyncio

    from nh_workbench import ops

    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)
        assert not app.check_action("stop", ())
        go = asyncio.Event()

        async def slow(path):
            await go.wait()
            return await ops.scan_repo(sandbox.cfg, path)

        job = asyncio.create_task(app.wb.batch("Fetching", slow))
        await pilot.pause(0.3)
        assert app.check_action("stop", ())
        await pilot.press("k")
        await pilot.pause(0.3)
        assert "stopping" in str(app.query_one("#progress-info").content) and not job.done()
        go.set()
        assert not await job
        await settle(app, pilot)
        assert "Fetching stopped: 1 of 1 repos done" in [n.message for n in app._notifications]
        assert not app.check_action("stop", ())


async def test_setup_check_from_the_tools_tab(sandbox, offline, monkeypatch, tmp_path):
    from nh_workbench import config, setup_check
    from nh_workbench.setup_check import Check
    from nh_workbench.tui import MenuScreen

    monkeypatch.setattr(config, "config_path", lambda: tmp_path / "config.toml")

    async def checks(cfg):
        return [Check("SSH to GitHub", cfg.clone_protocol == "https", "x", "Clone over HTTPS")]

    monkeypatch.setattr(setup_check, "run_checks", checks)
    app = RepoApp(sandbox.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(app, pilot)

        async def dialog(ok: bool) -> None:
            for _ in range(100):
                await pilot.pause(0.05)
                if isinstance(app.screen, MenuScreen) and ("✓" in app.screen._info.plain) == ok:
                    return
            raise AssertionError("no setup dialog")

        app._open_tool("setup")
        await dialog(ok=False)
        await pilot.press("s")  # over HTTPS instead, then checked again
        await dialog(ok=True)
        await pilot.press("escape")
        await pilot.pause()
        assert app.cfg.clone_protocol == "https"
