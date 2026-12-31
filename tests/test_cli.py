import time

from typer.testing import CliRunner

from nh_workbench import github, pack
from nh_workbench.cli import app
from nh_workbench.models import PrInfo, ReviewItem


def org_items() -> list[ReviewItem]:
    def item(number: int, size: int, draft: bool = False, reviews: int = 0) -> ReviewItem:
        pr = PrInfo(number, "OPEN", draft, None, None, "", f"https://x/{number}", f"title {number}", size, 0, reviews)
        return ReviewItem("o/m", pr, "bob", None, True)

    return [item(1, 500), item(2, 10, reviews=1), item(3, 50), item(4, 5, draft=True)]


def test_prs_org_uses_the_saved_search_then_sorts_and_filters(sandbox, monkeypatch):
    searched = []

    async def fake_org(org):
        searched.append(org)
        return github.OrgPrs(org_items(), set(), time.time())

    monkeypatch.setattr(github, "cached_org", lambda org: github.OrgPrs(org_items(), set(), time.time()))
    monkeypatch.setattr(github, "fetch_org", fake_org)
    runner = CliRunner()
    args = ["--root", str(sandbox.root), "prs", "--org"]

    res = runner.invoke(app, [*args, "--sort", "small", "--max-size", "100"])
    assert res.exit_code == 0, res.output
    assert res.output.index("#2") < res.output.index("#3") and "#1" not in res.output and "#4" not in res.output
    assert searched == []

    res = runner.invoke(app, [*args, "--unreviewed", "--drafts", "--limit", "2"])
    assert "#1" in res.output and "#3" in res.output and "#2" not in res.output and "2 of 3 PRs" in res.output

    runner.invoke(app, [*args, "--refresh"])
    assert searched == ["GTNewHorizons"]


def test_prs_rejects_bad_options(sandbox):
    runner = CliRunner()
    assert runner.invoke(app, ["--root", str(sandbox.root), "prs", "--mine", "--org"]).exit_code == 2
    assert runner.invoke(app, ["--root", str(sandbox.root), "prs", "--sort", "size"]).exit_code == 2


def test_pack_compares_with_the_build_asked_for(sandbox, monkeypatch):
    from pack_samples import compared_pack

    async def no_prs(states, **_):
        return github.PrData()

    monkeypatch.setattr(github, "fetch_prs", no_prs)
    monkeypatch.setattr(pack, "load", compared_pack)

    def run(*args: str):
        return CliRunner(env={"COLUMNS": "250"}).invoke(app, ["--root", str(sandbox.root), *args])

    out = run("pack", "--compare", "experimental", "--changed").output
    assert "Experimental (#144, 11d)" in out and "2-pre" in out and "Moved" not in out
    out = run("pack", "--compare", "none").output
    assert "Moved" in out and "Release (2.9.0)" not in out
    assert run("pack", "--compare", "none", "--changed").exit_code == 2
    assert "Experimental (#144, 11d)" in run("status", "--compare", "experimental").output


def test_prs_of_the_pack_without_pack_data(sandbox, monkeypatch):
    async def no_pack(cfg, force=False):
        raise pack.PackError("Could not download the pack data")

    async def mine():
        return [], None

    monkeypatch.setattr(github, "fetch_mine", mine)
    monkeypatch.setattr(pack, "load", no_pack)
    res = CliRunner().invoke(app, ["--root", str(sandbox.root), "prs", "--mine", "--pack"])
    assert res.exit_code == 1 and "Could not download" in res.output


def test_cleanup_logs_how_to_undo(sandbox, monkeypatch):
    from nh_workbench import config
    from nh_workbench.models import PrInfo

    sandbox.git(sandbox.work, "branch", "done")
    tip = sandbox.sha(sandbox.work, "done")

    async def merged(states, **_):
        return github.PrData(prs={(str(sandbox.work), "done"): PrInfo(1, "MERGED", False, None, None, tip, "", "")})

    monkeypatch.setattr(github, "fetch_prs", merged)
    res = CliRunner().invoke(app, ["--root", str(sandbox.root), "branches", "--cleanup"], input="y\n")
    assert res.exit_code == 0 and "Deleted 1 branches" in res.output, res.output
    assert f"branch done {tip}" in (config.cache_dir() / "deleted-branches.log").read_text("utf-8")
