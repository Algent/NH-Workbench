import json
from pathlib import Path

import pytest

from nh_workbench import git, github, setup_check, views
from nh_workbench.config import Config
from nh_workbench.models import Branch, PrInfo, RepoState
from nh_workbench.proc import Result


async def test_checks_say_what_to_do(tmp_path, monkeypatch):
    refused = Result(128, "", "git@github.com: Permission denied (publickey).\nand the repository exists.")
    answers = {"git": refused, "gh": Result(127, "", "not found")}

    async def run(*args, **_):
        return Result(0, "git version 2.50.1\n", "") if args[1] == "--version" else answers[args[0]]

    for module in (git, github, setup_check):
        monkeypatch.setattr(module, "run", run)
    cfg = Config(root=tmp_path)
    ok, gh, ssh = await setup_check.run_checks(cfg)
    assert ok.ok and ok.text == "2.50.1"
    assert not gh.ok and "gh auth login" in gh.fix and "not installed" in gh.text
    assert not ssh.ok and "no key" in ssh.text and "HTTPS" in ssh.fix
    text = views.setup_report([ok, gh, ssh]).plain
    assert text.count("✗") == 2 and text.count("✓") == 1

    answers["git"] = Result(128, "", "ssh: Could not resolve hostname github.com: Name or service not known")
    _, _, ssh = await setup_check.run_checks(cfg)
    assert not ssh.ok and "reached" in ssh.text and "HTTPS" not in ssh.fix

    answers["gh"] = Result(0, json.dumps({"data": {"viewer": {"login": "someone"}}}), "")
    cfg.clone_protocol = "https"
    _, gh, ssh = await setup_check.run_checks(cfg)
    assert gh.ok and "someone" in gh.text and ssh.ok


@pytest.mark.parametrize(
    "answer",
    [
        Result(4, "", "To get started with GitHub CLI, please run:  gh auth login\nAlternatively, populate GH_TOKEN"),
        Result(1, '{"message": "Bad credentials", "status": "401"}', "gh: Bad credentials (HTTP 401)"),
    ],
)
async def test_logged_out_is_recognised_and_asked_once(answer, monkeypatch):
    asked = []

    async def run(*args, **_):
        asked.append(args)
        return answer

    monkeypatch.setattr(github, "run", run)
    monkeypatch.setattr(github, "_CHUNK", 1)
    monkeypatch.setattr(github, "_AT_ONCE", 2)
    states = [repo(f"r{i}", origin=f"https://github.com/o/r{i}") for i in range(20)]
    data = await github.fetch_prs(states)
    assert data.error == github.NO_LOGIN and len(asked) <= 2


def repo(name="Mod", head="feature", tracks="origin/feature", **remotes) -> RepoState:
    st = RepoState(path=Path(name), name=name, head=head, tracked="master")
    st.remotes = {n: git.parse_remote(n, url) for n, url in remotes.items()}
    st.branches = [Branch("master", "a", upstream="origin/master"), Branch(head, "b", upstream=tracks)]
    return st


ORG, FORK, UP = (f"https://github.com/{o}/Mod.git" for o in ("GTNewHorizons", "me", "upstream"))


def test_new_prs_go_where_the_pack_is_built_from():
    def url(st: RepoState) -> str | None:
        found = views.new_pr(st, "GTNewHorizons")
        return found and found[1].removeprefix("https://github.com/")

    same = "GTNewHorizons/Mod/compare/master...feature?expand=1"
    across = "GTNewHorizons/Mod/compare/master...me:Mod:feature?expand=1"
    assert url(repo(origin=ORG)) == same
    assert url(repo(origin=ORG, upstream=UP)) == same  # never the repo it was forked from
    assert url(repo(origin=FORK, gtnh=ORG)) == across
    st = repo(origin=ORG, me=FORK)
    st.current.upstream = "me/feature"
    assert url(st) == across

    outside = repo(origin=FORK, up=UP)  # a pack mod whose source is not in the org
    assert url(outside) == "me/Mod/compare/master...feature?expand=1"
    outside.pack_repo = "upstream/Mod"
    assert url(outside) == "upstream/Mod/compare/master...me:Mod:feature?expand=1"

    renamed = repo(origin="https://github.com/GTNewHorizons/Old.git")
    renamed.canonical = "GTNewHorizons/New"
    assert url(renamed) == "GTNewHorizons/New/compare/master...feature?expand=1"
    odd = repo(origin=ORG, head="fix/#12", tracks="origin/fix/#12")
    assert url(odd) == "GTNewHorizons/Mod/compare/master...fix/%2312?expand=1"


def test_no_new_pr_for_main_unpushed_or_known_branches():
    def label(st: RepoState) -> str:
        return views.web_page(st, "GTNewHorizons")[0]

    assert label(repo(origin=ORG)) == "Open a new PR into GTNewHorizons/Mod master"
    assert label(repo(origin=ORG, head="master")) == "Open on GitHub"
    for change in (
        {"upstream": None},
        {"upstream": "origin/master"},
        {"upstream": "origin/release/2.8.x"},
        {"gone": True},
    ):
        st = repo(origin=ORG)
        st.release_branches = ["release/2.8.x"]
        for name, value in change.items():
            setattr(st.current, name, value)
        assert label(st) == "Open on GitHub", change
    st = repo(origin=ORG)
    st.current.pr = PrInfo(5, "MERGED", False, None, None, "", "https://example.invalid/5", "")
    assert views.web_page(st, "GTNewHorizons") == ("Open PR #5", "https://example.invalid/5")
    assert [i for _, i, _, _ in views.repo_actions(st, org="GTNewHorizons") if i in ("web", "repo_page")] == [
        "web",
        "repo_page",
    ]
    assert "repo_page" not in [i for _, i, _, _ in views.repo_actions(repo(head="master", origin=ORG))]
    assert views.web_page(repo(), "GTNewHorizons") == ("Open on GitHub", None)
