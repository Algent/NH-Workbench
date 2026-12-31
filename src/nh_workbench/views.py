"""What both UIs show, without Textual or Qt: the tabs, columns and sorts, which actions each tab has, the detail
pane and dialog texts as Rich text, and the tool's own update.

The terminal UI shows the Rich text as is; the desktop UI turns it into HTML, so both show the same thing.
"""

from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text
from sparknh_reader import skill_install as skill

from . import APP_NAME, config, git, github, mirror, ops, pack, render, setup_check, spark_update
from .config import Config
from .models import Branch, CloneJob, PackEntry, PackInfo, Remote, RepoState, ReviewItem

VIEWS: dict[str, tuple[str, Callable[[RepoState], bool] | None]] = {
    "all": ("All", lambda st: True),
    "off": ("Off main", lambda st: st.off_main),
    "behind": ("Behind", lambda st: st.is_behind),
    "dirty": ("Dirty", lambda st: st.dirty),
    "branches": ("Branches", lambda st: bool(st.extra_branches)),
    "other": ("Other", lambda st: st.group != "gtnh"),
    "mine": ("My PRs", None),
    "reviews": ("Reviews", None),
    "org": ("All PRs", None),
    "pack": ("Pack", None),
    "tools": ("Tools", None),
}
# Where a group of tabs starts (repos, then pull requests, then the rest): both UIs draw a divider before it.
TAB_GROUP_STARTS = ("mine", "pack")
SORTS: dict[str, tuple[str, Callable[[RepoState], object]]] = {
    "name": ("name", ops.by_repo),
    "recent": ("last commit", lambda st: -(st.date.timestamp() if st.date else 0)),
    "behind": ("most behind", lambda st: -(st.behind + st.main_behind)),
    "branch": ("off main first", lambda st: (not st.off_main, (st.head or "").lower())),
}
HEADER_SORT = {"Repo": "name", "Last commit": "recent", "Sync": "behind", "Branch": "branch"}
# The PR lists keep their own order: "updated" is the order they arrive in (for you first, then newest).
PR_SORTS = render.PR_SORTS
PR_HEADER_SORT = {"Updated": "updated", "Size": "small", "Repo": "repo"}
REPO_ONLY_ACTIONS = {"fetch", "pull", "to_main", "cleanup"}  # hidden on the Reviews and Pack tabs
# views with their own table; the rest share #repos
TABLES = {"pack": "#pack", "reviews": "#reviews", "mine": "#mine", "org": "#org", "tools": "#tools"}
PR_VIEWS = ("reviews", "mine", "org")  # views listing pull requests rather than repos
REPO_COLUMNS = ("Repo", "Group", "Branch", "State", "Sync", "Daily", "Compared", "Result", "Last commit")
PACK_COLUMNS = ("Mod", "Kind", "Daily", "Compared", "Local", "Source")
TOOL_COLUMNS = ("Tool", "What it does")
# (key, name, what it does, longer help for the detail pane)
TOOLS = [
    (
        "spark",
        "spark profiles",
        "Read a spark.lucko.me link (a lag report) as a short text report",
        "Paste a spark link or code: server stats, the worst minutes, where the time goes. Enter on a method"
        " shows what it calls, c who calls it, y copies the report for an LLM. Same as `nh-workbench tools spark`.",
    ),
    (
        "clone",
        "Clone missing repos",
        "Clone the mods of the daily or of the release, or the org repos, you do not have yet",
        "Lists what is missing first and asks before cloning, a few at a time; folders that already exist are"
        " skipped. Private repos clone only if your GitHub account can read them. Uses SSH or HTTPS as chosen"
        " in Settings.",
    ),
    (
        "jars",
        "Closed-source jars",
        "Download the jars of closed-source pack mods, where DreamAssemblerXXL expects them",
        "Into _GTNH_Closed_Source in the repo folder; jars already there are left alone. Same as `nh-workbench jars`.",
    ),
    (
        "mirror",
        "Source mirror",
        "A read-only copy of every repo of the daily, for searching and for AI agents",
        "A folder of its own with every repo the daily ships, on the pack's branches, plus the Minecraft and Forge"
        " sources and the closed-source jars. Each sync resets the repos to GitHub. Asks for the folder the first"
        " time. Same as `nh-workbench mirror sync`.",
    ),
    (
        "clean",
        "Clean built jars",
        "Delete the jars Gradle left in build/libs of the org's repos",
        "Only *.jar files directly in build/libs, of checkouts with a remote in the org; lists them with their"
        " size and asks first. They are deleted for good, the next build makes them again.",
    ),
    (
        "skill",
        "Install AI skill",
        "Let Claude Code, Codex or OpenCode read spark links with this tool, in any project",
        "Installs the spark-profile skill for the agent you pick. Same as `nh-workbench tools install-skill`.",
    ),
    (
        "setup",
        "Check the setup",
        "Whether git, the GitHub CLI and SSH work, and how to fix what does not",
        "PRs, reviews and Cleanup need the GitHub CLI (gh), installed and logged in. Cloning needs SSH access to"
        " GitHub, unless Settings makes it use HTTPS.",
    ),
]
NOT_ON_TOOLS = {"sort", "open_ide", "open_files", "open_terminal", "open_web", "filter", "clone"}
CHECKOUT_ACTIONS = {"open_ide", "open_files", "open_terminal"}  # need the selected line checked out here
BACKPORTS_SHOWN = 4  # release-branch commit subjects listed in the detail pane


def pr_matches(item: ReviewItem, needle: str) -> bool:
    """The PR filter: a name, title or author, or a size like <200 for PRs under 200 changed lines."""
    if needle.startswith("<") and needle[1:].strip().isdigit():
        return item.pr.size < int(needle[1:])
    return needle in f"{item.repo} {item.pr.title} {item.author}".lower()


def local_branch(item: ReviewItem, states: Iterable[RepoState]) -> tuple[RepoState, str] | None:
    """The checkout and local branch a pull request was opened from, when it is here."""
    for st in states:
        for br in st.branches:
            if br.pr and br.pr.url == item.pr.url:
                return st, br.name
    return None


def repo_for(item: ReviewItem, states: Iterable[RepoState]) -> RepoState | None:
    """The checkout a pull request belongs to: the one with its branch, or any with its repo as a remote."""
    states = list(states)
    local = local_branch(item, states)
    if local:
        return local[0]
    wanted = item.repo.lower()
    # Any remote counts: a PR to an upstream repo still belongs to the fork checked out here.
    for st in sorted(states, key=lambda s: s.worktree_of is not None):
        if any((r.slug or "").lower() == wanted for r in st.remotes.values()) or (st.slug or "").lower() == wanted:
            return st
    return None


def org_mark(item: ReviewItem, mine: Iterable[ReviewItem], reviews: Iterable[ReviewItem], reviewed: set[str]) -> str:
    """How you are involved in an org PR: author, requested (your review), reviewed, or not at all."""
    url = item.pr.url
    if any(i.pr.url == url for i in mine):
        return "author"
    if any(i.pr.url == url for i in reviews):
        return "requested"
    return "reviewed" if url in reviewed else ""


def org_shown(
    items: Iterable[ReviewItem],
    drafts: bool,
    filters: Iterable[str],
    states: Iterable[RepoState],
    entries: Iterable[PackEntry],
) -> list[ReviewItem]:
    """The org PRs the All PRs tab lists: drafts only when asked, then the "show only" filters."""
    items = [i for i in items if drafts or not i.pr.draft]
    filters = list(filters)
    if not filters:
        return items
    return github.filter_prs(items, filters, ops.local_slugs(states), pack.pack_slugs(entries))


def clone_choices(
    cfg: Config, info: PackInfo | None
) -> tuple[list[tuple[str, str, str, str | None]], dict[str, tuple[list[CloneJob], str]]]:
    """The Clone missing repos menu: its (key, id, label, reason it is unavailable), and the pack choices' jobs
    with what the confirmation calls them. The org choice asks GitHub when picked."""
    entries = info.entries if info else []
    release = f"release {info.release}" if info and info.release else "the latest release"
    picks = {
        "daily": (pack.missing_jobs(entries, cfg.root, cfg.clone_protocol, "daily"), "mods of the daily"),
        "release": (pack.missing_jobs(entries, cfg.root, cfg.clone_protocol, "release"), f"mods of {release}"),
    }

    def why(jobs: list[CloneJob]) -> str | None:
        return "pack data not loaded" if not entries else None if jobs else "none missing"

    daily_jobs, release_jobs = picks["daily"][0], picks["release"][0]
    actions = [
        ("d", "daily", f"Mods of the daily not checked out ({len(daily_jobs)})", why(daily_jobs)),
        ("r", "release", f"Mods of {release} not checked out ({len(release_jobs)})", why(release_jobs)),
        ("o", "org", f"{cfg.org} repos not checked out, archived ones left out (asks GitHub)", None),
    ]
    return actions, picks


def compare_choices(info: PackInfo | None, cfg: Config) -> list[tuple[str, str, str]]:
    """What the second version column can show: (key, value of the compare setting, label)."""
    builds = {b.name: b for b in info.builds} if info else {}

    def label(name: str, title: str) -> str:
        build = builds.get(name)
        if not build:
            return title
        return f"{title}{f' #{build.number}' if build.number else ''}  ({render.ago(build.updated)} ago)"

    release = info.release if info else ""
    choices = [
        ("r", "release", label(release, f"Latest release{f' {release}' if release else ''}")),
        ("e", "experimental", label("experimental", "Experimental")),
        ("p", "previous_daily", label("previous_daily", "Previous daily: what the last one changed")),
        ("n", "none", "Nothing: hide the column"),
    ]
    versions = [n for n in builds if n not in ("experimental", "previous_daily", release)]
    if cfg.compare in versions[9:]:  # set in the config file: listed too
        versions = [*versions[:8], cfg.compare]
    return choices + [(str(i), name, label(name, name)) for i, name in enumerate(versions[:9], 1)]


def compare_value(info: PackInfo | None, cfg: Config) -> str:
    """The choice in use: a build that is gone, or the latest release by its number, is the release."""
    if cfg.compare == "none" or info is None:
        return cfg.compare
    return info.compared.name if info.compared and info.compared.name != info.release else "release"


def compare_now(info: PackInfo | None, cfg: Config) -> str:
    value = compare_value(info, cfg)
    return "hidden" if value == "none" else render.build_title(value).lower()


def clone_list(jobs: list[CloneJob]) -> str:
    """The repos a confirmation lists, private ones marked: they clone only with access."""
    return "\n".join(f"{j.name}  (private: needs access)" if j.private else j.name for j in jobs)


def setup_report(checks: list[setup_check.Check]) -> Text:
    """What the setup check found, one line per need, with the fix under what does not work."""
    lines = []
    for c in checks:
        mark = ("✓ ", "green") if c.ok else ("✗ ", "red")
        lines.append(Text.assemble(mark, (c.name, "bold"), f"  {c.text}"))
        if c.fix:
            lines.append(Text(f"    {c.fix}", "yellow"))
    return Text("\n").join(lines)


def gh_problem_text(problem: str) -> str:
    """Shown where PRs would be, when gh cannot ask for them."""
    return f"No PRs to show: {problem}. Tools tab, Check the setup, says how to fix it."


def tool_status(key: str, cfg: Config, entries: list[PackEntry], states: Iterable[RepoState]) -> str:
    """The current state a tool of the Tools tab would act on, for the detail pane."""
    if key == "clone":
        if not entries:
            return "Pack data not loaded yet."
        daily = pack.missing_jobs(entries, cfg.root, cfg.clone_protocol, "daily")
        release = pack.missing_jobs(entries, cfg.root, cfg.clone_protocol, "release")
        return (
            f"Not checked out: {len(daily)} mods of the daily, {len(release)} of the latest release."
            " Org repos are listed from GitHub when you pick them."
        )
    if key == "jars":
        closed = sum(1 for e in entries if e.closed)
        return f"Closed-source mods in the pack: {closed}" if entries else "Pack data not loaded yet."
    if key == "mirror":
        if cfg.mirror_root is None:
            return "No folder yet: asked when you open it."
        return f"Folder: {cfg.mirror_root}, {mirror.sync_state(cfg.mirror_root)}."
    if key == "clean":
        found = ops.built_jars(states, cfg.org)
        files = [p for _, jars in found for p in jars]
        size = render.megabytes(sum(ops.file_size(p) for p in files))
        return f"Now: {len(files)} built jars, {size}, in {len(found)} repos." if files else "No built jars now."
    if key == "skill":
        found = [
            f"{label} {'installed' if skill.installed(a) else 'not installed'}" for a, label in skill.AGENTS.items()
        ]
        return ", ".join(found) + "."
    return ""


def suggest_mirror_root(cfg: Config) -> Path:
    return cfg.mirror_root or cfg.root.parent / "GTNH-Mirror"


def mirror_folder_problem(cfg: Config, folder: Path) -> str | None:
    """Why a folder cannot hold the mirror: the checkouts folder, or not a folder. Repos already in it are not a
    problem here: ask with needs_adopt."""
    try:
        mirror.check_root(folder, cfg.root, adopt=True)
    except mirror.MirrorError as e:
        return str(e)
    return None


def mirror_agent_actions() -> list[tuple[str, str, str, str | None]]:
    """The menu of agents that can be let read the mirror: the ones found here, each one, or all."""
    found = skill.detected()
    names = ", ".join(skill.AGENTS[a] for a in found)
    actions = [("f", "found", f"The ones found here: {names}", None)]
    for key, (agent, label) in zip("123", skill.AGENTS.items(), strict=True):
        actions.append((key, agent, label + ("" if agent in found else " (not found here)"), None))
    return [*actions, ("a", "all", "All three", None)]


def mirror_agents_for(choice: str) -> list[str]:
    return skill.detected() if choice == "found" else list(skill.AGENTS) if choice == "all" else [choice]


MIRROR_AGENTS_INFO = (
    "Each one gets a short section in its global instructions saying where the mirror is. Claude Code also gets the"
    " folder in its additionalDirectories, OpenCode an external_directory rule allowing reads and refusing edits."
)


ADOPT_TEXT = (
    "It holds repos but was never synced as a mirror. A sync resets every repo in it to GitHub, throwing local"
    " changes away. Take it over?"
)


def action_shown(action: str, view: str, ide_off: bool = False, repo_selected: bool = True) -> bool:
    """Whether an action belongs on a tab. The terminal UI's footer and the desktop UI's toolbar both ask this,
    so a tab or an action added later shows up the same way in both.

    repo_selected: a local checkout goes with the selected line (on PR tabs, the PR's repo is checked out here).
    """
    if view == "tools" and action in NOT_ON_TOOLS:
        return False
    if action in REPO_ONLY_ACTIONS:
        return view not in TABLES
    if action == "sort":
        return view != "pack"
    if action in ("clone", "toggle_changed"):
        return view == "pack"
    if action == "compare":
        return view not in PR_VIEWS and view != "tools"
    if action == "checkout":
        return view in PR_VIEWS
    if action == "toggle_team":
        return view == "reviews"
    if action in ("toggle_drafts", "pr_filters"):
        return view == "org"
    if action == "rescan":
        return view not in PR_VIEWS
    if action == "reload_prs":
        return view in ("mine", "reviews")
    if action == "reload_org":
        return view == "org"
    if action == "open_ide" and ide_off:
        return False
    if action in CHECKOUT_ACTIONS:
        return view not in PR_VIEWS or repo_selected
    return True


def repo_cells(st: RepoState, width: int = 48) -> list[Text]:
    return [
        render.name_text(st),
        Text(st.group, "dim"),
        render.branch_text(st),
        render.state_text(st),
        render.sync_text(st),
        render.daily_text(st),
        render.compared_text(st),
        render.note_text(st.note),
        render.last_text(st, width),
    ]


def pack_line(st: RepoState, info: PackInfo) -> Text:
    """Where a checkout stands in the pack: daily version, compared version, release branch activity."""
    text = Text.assemble(("pack  ", "dim"), "daily ", (st.daily or "—", "bold"))
    if st.daily_ahead:
        text.append(f" (+{st.daily_ahead} on {st.tracked} since)", "cyan")
    if info.compared_hidden:
        return text
    name = info.compared_name
    text.append(f"   {render.build_title(name).lower() or 'release'} ").append(st.compared or "—", "bold")
    branch = pack.release_branch(name)
    if branch in st.release_branches and st.compared:
        if st.release_ahead is None:
            text.append(f"   {branch}: tag {st.compared} not found locally", "dim")
        else:
            style = "cyan" if st.release_ahead else "dim"
            text.append(f"   {branch}: {st.release_ahead} commits since {st.compared}", style)
    if st.compared_delta:
        text.append(f"   {st.tracked}: Δ{st.compared_delta} since {st.compared}", render.delta_style(st.compared_delta))
    return text


def repo_detail(st: RepoState, info: PackInfo | None = None) -> RenderableType:
    head = Text.assemble(
        (st.name, "bold"), "  ", (st.slug or "no GitHub remote", "dim"), "  main: ", (st.tracked or "?", "green")
    )
    head.append(f"  {st.path}", "dim").append("  Enter: actions", "dim italic")
    lines: list[RenderableType] = [head]
    if st.subject or st.date:
        lines.append(Text.assemble(("last commit  ", "dim"), (render.ago(st.date), "dim"), f"  {st.subject}"))
    if st.worktree_of:
        lines.append(Text(f"working tree of {st.worktree_of}", "dim"))
    for tree in st.worktrees:
        lines.append(Text(f"other working tree: {tree.path}  on {tree.branch or 'a detached commit'}", "dim"))
    if info and st.in_pack:
        lines.append(pack_line(st, info))
        for subject in st.release_commits[:BACKPORTS_SHOWN]:
            lines.append(Text(f"        {render.clip(subject, 100)}", "dim cyan"))
        if len(st.release_commits) > BACKPORTS_SHOWN:
            lines.append(Text(f"        ... {len(st.release_commits) - BACKPORTS_SHOWN} more", "dim"))
    if not st.extra_branches:
        return Group(*lines, Text("no other local branches", "dim"))
    table = Table(box=None, pad_edge=False, show_header=False)
    for _ in range(4):
        table.add_column(no_wrap=True)
    table.add_column(no_wrap=True, overflow="ellipsis")
    for br in st.extra_branches:
        table.add_row(*render.branch_row(st, br))
    return Group(*lines, table)


def review_detail(item: ReviewItem, local: RepoState | None, k: dict[str, str]) -> RenderableType:
    head = Text.assemble((f"{item.repo} ", "bold"), render.pr_text(item.pr), f"  by {item.author}")
    where = Text(f"checked out at {local.path}", "green") if local else Text("not checked out", "dim")
    hint = f"Enter or {k['open_web']}: open in the browser   {k['toggle_team']}: show or hide team requests"
    hint = Text(f"{item.pr.url}   {hint}", "dim")
    return Group(head, Text(item.pr.title), where, hint)


def org_detail(item: ReviewItem, mark: str, local: RepoState | None, k: dict[str, str]) -> RenderableType:
    head = Text.assemble((f"{item.repo} ", "bold"), render.pr_text(item.pr), f"  by {item.author}")
    concern = {"author": "your PR", "requested": "your review is requested", "reviewed": "you reviewed it"}
    where = Text(f"checked out at {local.path}", "green") if local else Text("not checked out", "dim")
    if mark:
        where = Text.assemble((concern[mark], "bold"), "   ", where)
    hint = (
        f"Enter or {k['open_web']}: open   {k['checkout']}: check out   {k['toggle_drafts']}: drafts   "
        f"{k['pr_filters']}: show only   {k['reload_org']}: search again"
    )
    hint = Text(f"{item.pr.url}   {hint}", "dim")
    return Group(head, Text(item.pr.title), where, hint)


def mine_detail(item: ReviewItem, local: tuple[RepoState, str] | None, k: dict[str, str]) -> RenderableType:
    head = Text.assemble((f"{item.repo} ", "bold"), render.pr_text(item.pr))
    if local:
        where = Text(f"branch {local[1]} in {local[0].path}", "green")
    else:
        where = Text("branch not checked out here", "dim")
    hint = Text(f"{item.pr.url}   Enter or {k['open_web']}: open in the browser", "dim")
    return Group(head, Text(item.pr.title), where, hint)


def pack_detail(entry: PackEntry, info: PackInfo, k: dict[str, str]) -> RenderableType:
    release = f"{info.release or 'release'} {entry.release_version or '—'}"
    versions = f"  {entry.kind}  daily {entry.version or '—'}  {release}"
    if info.compared and info.compared.name != info.release:
        versions += f"  {render.build_title(info.compared.name).lower()} {entry.compared or '—'}"
    lines = [render.pack_header(info), Text.assemble((entry.name, "bold"), versions)]
    lines.append(Text(f"licence: {entry.license or 'unknown'}   {entry.url or ''}", "dim"))
    if entry.dev_status or entry.note:
        lines.append(Text(" · ".join(part for part in (entry.dev_status, entry.note) if part), "dim italic"))
    if entry.local:
        lines.append(Text(f"checked out at {entry.local.path}", "green"))
    elif entry.status == "missing":
        at = f" @ {entry.branch}" if entry.branch else ""
        lines.append(Text(f"press {k['clone']} to clone {entry.repo}{at}", "yellow"))
    return Group(*lines)


def pr_base(st: RepoState, org: str) -> Remote | None:
    """The GitHub repo this checkout's PRs go to: the one the pack builds from, else the org's, else origin.
    GitHub's own offer goes to the repo it was forked from, whose diff can be huge."""
    remotes = [r for r in (st.origin, *st.remotes.values()) if r and r.slug]
    pack_repo, org = st.pack_repo.lower(), org.lower()

    def slugs(r: Remote) -> set[str]:
        return {r.slug.lower(), ((st.canonical or "") if r == st.origin else "").lower()}

    return (
        next((r for r in remotes if pack_repo and pack_repo in slugs(r)), None)
        or next((r for r in remotes if (r.owner or "").lower() == org), None)
        or next(iter(remotes), None)
    )


def new_pr(st: RepoState, org: str) -> tuple[str, str] | None:
    """(where it goes, url) of the page that opens a PR for the checked-out branch. None when it is not a pushed
    branch of its own, or has a PR."""
    br, base = st.current, pr_base(st, org)
    pushed_to = st.remotes.get(st.remote_of(br) or "") if br else None
    if not (base and pushed_to and pushed_to.slug and st.off_main) or br.gone or br.pr:
        return None
    head = br.upstream[len(pushed_to.name) + 1 :]
    if head == st.tracked or head in st.release_branches:  # follows it: not pushed under a name of its own
        return None
    slug = (st.canonical if base == st.origin else None) or base.slug
    branch = quote(head, safe="/")
    if pushed_to != base:
        branch = f"{pushed_to.owner}:{pushed_to.repo}:{branch}"
    url = f"https://github.com/{slug}/compare/{quote(st.tracked, safe='/')}...{branch}?expand=1"
    return f"{slug} {st.tracked}", url


def repo_page(st: RepoState) -> str | None:
    return f"https://github.com/{st.slug}" if st.slug else None


def web_page(st: RepoState, org: str) -> tuple[str, str | None]:
    """What "Open in browser" does for a checkout: its branch's PR, else a new one, else the repo's page."""
    pr = st.current.pr if st.current else None
    if pr:
        return f"Open PR #{pr.number}", pr.url
    if found := new_pr(st, org):
        return f"Open a new PR into {found[0]}", found[1]
    return "Open on GitHub", repo_page(st)


def repo_actions(st: RepoState, ide_off: bool = False, org: str = "") -> list[tuple[str, str, str, str | None]]:
    """(hotkey, id, label, reason it is unavailable) for the single-repo menu."""
    main = st.tracked or "main"
    merged = sum(1 for b in st.extra_branches if b.name != st.head and not b.keep and b.pr and b.pr.state == "MERGED")
    kept = sum(1 for b in st.branches if b.keep)
    web, url = web_page(st, org)
    no_github = None if st.slug else "no GitHub remote"
    if not st.off_main:
        no_switch = f"already on {main}" if st.tracked else "no main branch known"
    else:
        elsewhere = st.checked_out_elsewhere(st.tracked)
        no_switch = "uncommitted changes" if st.dirty else None
        if elsewhere:
            no_switch = f"{main} is checked out in {elsewhere.path.name}"
    return [
        ("f", "fetch", "Fetch", None),
        ("p", "pull", f"Pull: fast-forward {main} if safe", None),
        ("m", "main", f"Switch to {main} and pull", no_switch),
        ("d", "cleanup", f"Delete merged branches ({merged})", None if merged else "none merged"),
        ("k", "keep", f"Protect branches from cleanup ({kept})", None),
        ("o", "ide", "Open in IntelliJ", "turned off in Settings" if ide_off else None),
        ("w", "web", web, no_github),
        *([] if url == repo_page(st) else [("g", "repo_page", "Open the repo on GitHub", no_github)]),
        ("e", "folder", "Open in file manager", None),
        ("t", "terminal", "Open terminal here", None),
        ("b", "main_branch", f"Set main branch (now {main})", None),
        ("u", "group", f"Set group (now {st.group})", None),
        ("h", "hide", "Hide this repo from the tool", None),
    ]


def tool_checkout() -> Path | None:
    """The checkout this tool runs from, which can update itself; None when installed as a package."""
    root = Path(__file__).resolve().parents[2]
    try:
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return None
    return root if f'name = "{APP_NAME}"' in text else None


def tool_behind(st: RepoState | None) -> int:
    """New commits for the tool's own checkout (st: that checkout, fetched)."""
    if st is None or st.error:
        return 0
    return st.main_behind if st.off_main else st.behind


def tool_entry(st: RepoState | None, updated: bool) -> tuple[str, str | None]:
    """Label of the Settings entry that updates the tool, and why it cannot be used now."""
    label = "Update NH Workbench"
    if tool_checkout() is None:
        return label, "installed as a package: uv tool upgrade or uvx --refresh"
    if updated:
        return label, "updated: restart the tool to use it"
    if st is None:
        return label, "checking for updates"
    if st.error or (st.note and st.note.kind == "failed"):
        return label, f"could not check: {st.error or st.note.text}"
    behind = tool_behind(st)
    if behind:
        return f"{label} ({behind} new commit{'s' if behind > 1 else ''})", None
    return label, f"up to date, {st.head or 'detached'} at {st.head_sha[:7]}"


READER_CHANGED = "Saved. Restart the tool to use this spark tool."


def reader_entry(st: spark_update.ReaderState | None) -> tuple[str, str | None]:
    """Label of the Settings entry that updates the spark tool, and why it cannot be used now."""
    label = "Update the spark tool"
    if st and st.checkout:
        return label, f"runs from {st.checkout}{f' at {st.installed}' if st.installed else ''}"
    if tool_checkout() is None:
        return label, "installed as a package: uv tool upgrade or uvx --refresh"
    if st is None:
        return label, "checking for updates"
    if st.pending and not st.behind:
        return label, f"updated to {st.locked}: restart the tool to use it"
    if st.error:
        return label, f"could not check: {st.error}"
    if st.behind:
        return f"{label} ({st.locked or st.installed} → {st.latest})", None
    return label, f"up to date, {config.SPARK} {st.installed}"


async def update_tool(cfg: Config, st: RepoState | None) -> tuple[RepoState | None, str, bool]:
    """Pull the tool's own checkout. Returns its new state, what to tell (a warning), and whether it updated.

    A spark tool update leaves uv.lock changed, which would stop the pull: it is put back first, and the spark tool
    locked at its latest release again after."""
    path = tool_checkout()
    if path is None or st is None or not st.tracked:
        return st, "", False
    subjects = await git.subjects_between(path, st.tracked, f"{st.tracked}@{{u}}") or []
    relock = (
        tool_behind(st) > 0
        and not st.off_main  # the pull leaves the files of another branch alone
        and await spark_update.only_lock_changed(path)
        and await spark_update.restore_lock(path)
    )
    new = await ops.pull_repo(cfg, path)
    if relock:
        await spark_update.update(path, spark_update.ReaderState(spark_update.installed()))
    note = new.note
    if not note or note.kind != "updated":
        return new, f"Not updated: {note.text if note else 'nothing to pull'}", False
    if new.off_main:
        return (
            new,
            f"{new.tracked} updated in {path}, but the checkout is on {new.head}:"
            f" switch to {new.tracked} and restart the tool to use it",
            True,
        )
    latest = f": {subjects[0]}" + (f" and {len(subjects) - 1} more" if len(subjects) > 1 else "") if subjects else ""
    return new, f"Updated{latest}. Restart the tool to use it.", True


def _unsure(error: str | None) -> str:
    """What to add to "nothing found" when GitHub did not tell which branches are merged."""
    return f". There may be some: {error}" if error else ""


def no_cleanup_note(unpushed: list, error: str | None = None) -> str:
    kept = f" ({len(unpushed)} merged ones kept: local commits not in their PR)" if unpushed else ""
    return f"No merged branches to clean up{kept}{_unsure(error)}"


def no_to_main_note(error: str | None = None) -> str:
    return f"No repo is parked on a merged branch with a clean working tree{_unsure(error)}"


def cleanup_body(safe: list[tuple[RepoState, Branch]], parked: dict[Path, RepoState]) -> Text:
    """The branches and remotes a cleanup deletes, one per line."""
    body = Text("\n").join(
        Text.assemble(
            (st.name, "bold"),
            f"  {br.name}",
            (f"  PR #{br.pr.number}" if br.pr else "", "dim"),
            (f"  checked out, switches to {st.tracked} first" if st.path in parked else "", "yellow"),
        )
        for st, br in safe
    )
    for st, remote in ops.orphaned_remotes(safe):
        body.append("\n").append_text(
            Text.assemble((st.name, "bold"), f"  remote {remote.name}", ("  no longer tracked", "dim"))
        )
    return body


def _undo_log() -> Path:
    return config.cache_dir() / "deleted-branches.log"


def log_undo(command: str) -> None:
    """Keep the command that takes back a deletion of the cleanup."""
    path = _undo_log()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M} {command}\n")


def cleanup_note(report: ops.CleanupReport) -> tuple[str, bool]:
    """What to tell after a cleanup, and whether something failed."""
    note = f"Deleted {report.branches} branches and {report.remotes} remotes, undo commands in {_undo_log()}"
    failed = len(report.failed)
    return note + (f"; {failed} failed" if failed else ""), bool(failed)


def to_main_body(candidates: Iterable[RepoState]) -> Text:
    return Text("\n").join(
        Text.assemble((st.name, "bold"), f"  {st.head} → {st.tracked}", (f"  PR #{st.current.pr.number}", "dim"))
        for st in candidates
    )
