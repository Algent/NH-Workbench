# NH Workbench

Keeps a folder full of GTNH mod checkouts under control:

- which repos are off their main branch, behind, or dirty, at a glance
- fetch everything, and fast-forward main where it is safe, even while you are on a feature branch
- local branches with their PR, and cleanup of the merged ones
- your PRs, your review requests, and every open PR of the org, sortable by size
- where each repo stands in the pack: daily and release versions, what still needs a backport
- clone missing pack mods, download the closed-source jars
- keep a read-only copy of every repo of the daily build, for searching the whole pack (and for agents)
- read spark profiles as text, for people and coding agents
- in the terminal, in a desktop window, or in a browser tab, with the same tabs and keys

Works on Windows, Linux and macOS. Installing it: see the
[README](https://github.com/Algent/NH-Workbench#getting-started).

## Pages

- [Terminal UI](Terminal-UI): tabs, keys, the repo menu and Settings
- [Desktop UI](Desktop-UI): the same in a window, its keys, Settings and themes
- [Command line](Command-Line): every command and its options
- [spark profiles](Spark-Profiles): lag and memory reports as text, and the skill for coding agents
- [Source mirror](Source-Mirror): a read-only copy of the daily's repos, kept up to date, for searching
- [What the tool will and won't do](Safety): pull, branch cleanup, PR checkout, worktrees, forks
- [Pack and GitHub data](Pack-and-GitHub-Data): where the versions and PR information come from
- [Configuration](Configuration): config file, settings, groups, IntelliJ
- [Development](Development): tests, how the code is laid out, the wiki and its screenshots

This wiki is generated from the `wiki` folder of the repository: change the pages there, not here.
