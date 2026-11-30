# Source mirror

A read-only copy of every public source repo the daily build ships (on GitHub or GitLab), each on the branch the
pack builds it from (mostly `master` or `main`, a few on their own branch such as `1.7.10`), plus the Minecraft
and Forge sources and the jars of the closed-source mods. It is for reading and searching the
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
- downloads the closed-source jars, and makes the Minecraft sources while the repos sync (below)
- rewrites the files at the root (below)

It asks nothing, so it can run on a schedule. On Windows, once a day at 7:00:

```
schtasks /Create /SC DAILY /ST 07:00 /TN "NH mirror sync" /TR "C:\path\to\NH-Workbench\nh-workbench.cmd mirror sync"
```

## Minecraft and Forge sources

`_minecraft-src` holds Minecraft 1.7.10 with Forge, decompiled with MCP names, as the GTNH buildscript makes it in
every mod's `build/rfg/minecraft-src`. Those copies differ a little from mod to mod: a mod's access transformers
make some fields public, and the buildscript version changes the output. So the sync makes it from
[ExampleMod1.7.10](https://github.com/GTNewHorizons/ExampleMod1.7.10), the template mod, which has no access
transformers and is always on the newest buildscript: a shallow clone in the cache folder, then its Gradle task
`decompressDecompiledSources`. That needs a JDK on `PATH`, and takes a few minutes the first time.

`_minecraft-src/.made-from.json` records the buildscript version it was made with. A sync makes it again only when
the template moves to a newer one. A `_minecraft-src` made some other way is kept; `--refresh-minecraft` remakes
it anyway, `--no-minecraft` skips the step. When it fails, the old copy stays.

## Closed-source jars

`_GTNH_Closed_Source` holds the jars of the mods the daily ships without public source, from the same place
DreamAssemblerXXL gets them. Thaumcraft and IC2 come instead from the old GregTech maven the buildscript also
uses, as deobfuscated dev jars (MCP names), with Thaumcraft's published sources unpacked into `src/`. The others
are release jars, so their Minecraft references use SRG names. Jars of versions the daily no longer ships are
deleted; the rest of `src/` is left alone. `--no-closed` skips the step.

## In the apps

**Source mirror** on the Tools tab of both UIs runs the same sync. The first time, it asks for the folder and
saves it as `mirror_root` in the config. It refuses your checkouts folder, and asks before taking over a folder
of repos that was never synced as a mirror.

- Desktop UI: a window of its own, with the folder, what to include (closed-source jars, Minecraft sources, making
  them again, moving dropped repos to `_removed`), a progress bar for each step and what changed once done. It
  only hides when closed: the sync keeps running, and opening it again shows it. **Let Claude Code read it** does
  what `mirror setup-claude` does.
- Terminal UI: a menu (sync, sync and prune, sync and make the Minecraft sources again, let Claude Code read it,
  change the folder). The progress shows in the strip above the footer, failures and the summary as messages.

## Keeping it read-only

Every repo gets a push URL that does not work and a `pre-commit` hook that refuses commits. Nothing stops someone
from editing files, but the next sync puts them back.

A folder that holds repos but was never synced as a mirror (no `repos.json`) is refused, since a sync would reset
them. Pass `--adopt` once to take over an existing copy.

## Files at the root

| File | What is in it |
|---|---|
| `CLAUDE.md`, `AGENTS.md` | How agents should use the folder: read only, search with `rg`, find a mod in the index, compare with the shipped tag, where the Minecraft sources and closed-source jars are |
| `INDEX.md` | Each folder with its repo, branch and the version of each mod in the daily and in the latest release |
| `repos.json` | The same as data, with the commit and the outcome of the last sync |
| `.ignore` | Keeps `_removed` and non-English `.lang` files out of `rg` searches |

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
