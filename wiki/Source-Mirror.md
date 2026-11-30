# Source mirror

A read-only copy of every public source repo the daily build ships, each on the branch the pack builds it from
(mostly `master` or `main`, a few on their own branch such as `1.7.10`). It is for reading and searching the
whole pack, by you or a coding agent, never for working in: that stays in your usual checkouts folder.

## The folder

The mirror lives in a folder of its own, given with `--path PATH` or `mirror_root` in the
[config](Configuration). There is no default, and the tool refuses your checkouts folder.

```
nh-workbench mirror sync --path C:/Users/you/Dev/NH_Repos_RO
```

The first sync clones everything over HTTPS (full clones with their history, a few GB). Later ones only fetch.
Each sync:

- clones the repos the daily added
- fetches every other one (branches and tags), then puts it on the pack's branch exactly as GitHub has it. Local
  edits, commits, untracked files and other local branches are thrown away, and the output lists every repo
  where something was
- checks the branch again every time: the one the manifest names, else the repository's current default
- follows a mod whose source moved to a repo of the same name, such as a fork the org took over: the folder's
  `origin` is pointed at the new repo, and the line says where it came from
- lists the repos the daily no longer ships; `--prune` moves them to `_removed`
- rewrites the files at the root (below)

It asks nothing, so it can run on a schedule. On Windows, once a day at 7:00:

```
schtasks /Create /SC DAILY /ST 07:00 /TN "NH mirror sync" /TR "C:\path\to\NH-Workbench\nh-workbench.cmd mirror sync"
```

## Keeping it read-only

Every repo gets a push URL that does not work and a `pre-commit` hook that refuses commits. Nothing stops someone
from editing files, but the next sync puts them back.

A folder that holds repos but was never synced as a mirror (no `repos.json`) is refused, since a sync would reset
them. Pass `--adopt` once to take over an existing copy.

## Files at the root

| File | What is in it |
|---|---|
| `CLAUDE.md`, `AGENTS.md` | How agents should use the folder: read only, search with `rg`, find a mod in the index, compare with the shipped tag |
| `INDEX.md` | Each folder with its repo, branch and the version of each mod the daily ships |
| `repos.json` | The same as data, with the commit and the outcome of the last sync |
| `.ignore` | Keeps `_removed` out of `rg` searches from the root |

In `CLAUDE.md` and `AGENTS.md` only the part between the `nh-workbench mirror` markers is rewritten. Notes of
your own above or below it are kept.

## Claude Code

```
nh-workbench mirror setup-claude
```

adds the folder to `permissions.additionalDirectories` in your Claude Code user settings, so every session can
read it without asking. It also adds a short pointer to your user `CLAUDE.md`, between markers: Claude Code does
not read the `CLAUDE.md` of an extra directory on its own. `--no-memory` leaves your `CLAUDE.md` alone. Running
it again changes nothing.
