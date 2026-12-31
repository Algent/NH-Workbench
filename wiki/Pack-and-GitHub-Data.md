# Pack and GitHub data

## Pack data

Read from [DreamAssemblerXXL](https://github.com/GTNewHorizons/DreamAssemblerXXL)'s `master`: the daily
manifest, the latest stable release, the catalog of mods, and the number of the last successful daily build.
The files needed are kept as a small git clone in the cache folder (about 1.5 MB), checked for changes at most
once an hour (`pack --refresh` or Settings forces it). No GitHub token is needed.

When GitHub cannot be reached, or DreamAssemblerXXL changes its files in a way this version cannot read, a
warning says so and the last good data stays in use.

### The two version columns

The first is always the daily. The second shows the latest release, or the build picked with `b` (also in
Settings, in the desktop UI by right-clicking the headers, and with `--compare` on the command line):

- the latest release
- the experimental: built by hand, so often older than the daily, which the pack line then says
- the previous daily: what the last one changed
- any other version with a manifest, betas and RCs included
- nothing: the column is hidden

Cloning, the closed-source jars and the [source mirror](Source-Mirror) keep going by the daily and the latest
release. On the Pack tab, `d` lists only the mods whose two versions differ.

Both columns (`status --pack` on the command line) count commits as of your last fetch:

- `1.9.0 +3` in Daily: main has 3 commits the daily's version lacks (merged, not in a daily yet).
- `1.8.18 +2` in the second one: the `release/<major>.<minor>.x` branch has 2 commits since that version's tag.
- `Δ17` in the second one: main has 17 commits since that tag; the higher, the harder a backport.

Besides the mods, the list has the two other repos every build pulls in: GT-New-Horizons-Modpack (kind
`config`: configs, quests, scripts, txloader files), at the version each manifest pins, and GTNH-Translations
(kind `translations`), shown as `latest` because builds take the newest translation of every language.

Closed-source mods: `nh-workbench jars` (or the Tools tab) downloads their jars into `_GTNH_Closed_Source`
under the root, where DreamAssemblerXXL expects them. Jars already there are left alone, and a download that
does not match the checksum in DreamAssemblerXXL's catalog is refused.

Pack mods outside the org: see [Configuration](Configuration#pack-mods-outside-the-org).

## GitHub data

PR information comes from GitHub through the [`gh` CLI](https://cli.github.com/), installed and logged in
(`gh auth login`); without it, everything but the PR information and Cleanup still works. **Check the setup**, on the
Tools tab, tells whether git, `gh` and SSH work and how to fix them.

The repo tabs and My PRs reload on every rescan, Reviews too (team requests only on demand, they are slow to
search).

## Opening a PR

On a pushed branch without a PR, `w` opens GitHub's page to make one, into the repo and branch the pack builds the
mod from. GitHub's own offer after a push goes to the repo that one was forked from, often with a huge diff. The
repo's menu still has its GitHub page.

## All PRs

All PRs searches GitHub only when the tab is opened and its last search is over 30 minutes old; it takes
about 20 seconds, and otherwise shows the copy saved in the cache folder. Auto-refresh leaves it alone.
Its filters (`v`) and `nh-workbench prs --org` work on that saved copy, so changing them searches nothing.
