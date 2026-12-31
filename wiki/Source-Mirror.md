# Source mirror

A read-only copy of the whole pack, for reading and searching, by you or a coding agent. It holds:

- every public source repo the daily build ships (from GitHub or GitLab), each on the branch the pack builds it
  from: mostly `master` or `main`, a few on their own branch such as `1.7.10`
- the Minecraft 1.7.10 and Forge sources
- the jars of the closed-source mods

Never work in it: each sync puts every repo back the way its origin has it. Your work stays in your usual
checkouts folder.

## Getting started

The mirror needs a folder of its own. There is no default, and the tool refuses your checkouts folder.

- In either UI: **Source mirror** on the Tools tab. The first time, it asks for the folder and saves it as
  `mirror_root` in the [config](Configuration).
- On the command line: give the folder once with `--path`, or set `mirror_root` in the config.

```
nh-workbench mirror sync --path C:/Users/you/GTNH-Mirror
```

The first sync clones everything over HTTPS: full clones with their history, a few GB. Later syncs only fetch
what changed, so they are much faster.

## In the apps

- **Desktop UI**: a window of its own. It shows the folder and when it was last synced, and lets you choose what
  to include: the closed-source jars, the Minecraft sources (or make them again), and moving the repos the daily
  dropped to `_removed`. During a sync, each step has its own progress bar. Once done, it lists what changed.
  Closing the window only hides it: the sync keeps running, and opening it again shows where it is.
- **Terminal UI**: a menu with sync, sync and move the dropped repos, sync and make the Minecraft sources again,
  let AI agents read it, and change the folder. The progress shows in the strip above the footer; failures and
  the summary come as messages.

Both refuse your checkouts folder, and ask before taking over a folder of repos that was never synced as a mirror.

## What a sync does

- Clones the repos the daily added.
- Fetches every other repo (branches and tags), then puts it on the pack's branch exactly as its origin has it.
  Local edits, commits, untracked files and other local branches are thrown away. The output names each repo
  where that happened.
- Repairs copies whose git files are damaged, as a crash or a power cut soon after a sync can leave them (`bad
  signature 0x00000000`, `unterminated line in .git/packed-refs`): with a new index, else by cloning again.
- Checks the branch every time: the one the manifest names, else the repo's current default branch.
- Follows a mod whose source moved to another repo of the same name, such as a fork the org took over. The
  folder's `origin` is pointed at the new repo, and the output says where it came from.
- Lists the repos the daily no longer ships. `--prune` moves them to `_removed`.
- Downloads the closed-source jars, and makes the Minecraft sources while the repos sync (both below).
- Rewrites the files at the root (below).

It never asks anything, so it can run on a schedule. On Windows, once a day at 7:00:

```
schtasks /Create /SC DAILY /ST 07:00 /TN "NH mirror sync" /TR "C:\path\to\NH-Workbench\nh-workbench.cmd mirror sync"
```

## Minecraft and Forge sources

`_minecraft-src` holds Minecraft 1.7.10 with Forge, decompiled with MCP names. It is what the GTNH buildscript
puts in every mod's `build/rfg/minecraft-src`.

Those copies are not all the same: a mod's access transformers make some fields public, and each buildscript
version decompiles a little differently. So the sync makes its own from
[ExampleMod1.7.10](https://github.com/GTNewHorizons/ExampleMod1.7.10), the template mod. It has no access
transformers and is always on the newest buildscript. The sync keeps a shallow clone of it in the cache folder and
runs its Gradle task `decompressDecompiledSources`. That needs a JDK on `PATH`, and takes a few minutes the first
time.

- `_minecraft-src/.made-from.json` records the buildscript version. The sources are made again only when the
  template moves to a newer one.
- A `_minecraft-src` made some other way is kept. `--refresh-minecraft` makes it again anyway.
- `--no-minecraft` skips the step.
- When it fails, the old copy stays.

## Closed-source jars

`_GTNH_Closed_Source` holds the jars of the mods the daily ships without public source, downloaded from where
DreamAssemblerXXL gets them.

- Thaumcraft and IC2 are the exception: their deobfuscated dev jars (MCP names) come from the old GregTech maven,
  which the buildscript also uses. Thaumcraft's published sources are unpacked into `src/`.
- The others are release jars, so their Minecraft references use SRG names (`func_…`, `field_…`).
- Jars of versions the daily no longer ships are deleted. Anything else in `src/` is left alone.
- `--no-closed` skips the step.

## Keeping it read-only

Every repo gets a push URL that does not work and a `pre-commit` hook that refuses commits. Nothing stops someone
from editing files, but the next sync puts them back.

A folder that holds repos but was never synced as a mirror (it has no `repos.json` written by a sync) is refused, since a sync would
reset them. Pass `--adopt` once to take over an existing copy.

## Files at the root

| File | What is in it |
|---|---|
| `CLAUDE.md`, `AGENTS.md` | How agents should use the folder: read only, search with `rg`, find a mod in the index, compare with the shipped tag, where the Minecraft sources and the jars are |
| `INDEX.md` | Each folder with its repo, branch, and the version of each mod in the daily and in the latest release |
| `repos.json` | The same as data, with the commit and the outcome of the last sync |
| `.ignore` | Keeps `_removed` and non-English `.lang` files out of `rg` searches |

In `CLAUDE.md` and `AGENTS.md`, only the part between the `nh-workbench mirror` markers is rewritten. Your own
notes above or below it are kept.

## AI agents

```
nh-workbench mirror setup-agents [--for claude|codex|opencode|all]
```

This is also **Let AI agents read it** in the apps. Without `--for`, it sets up the agents found in your home
folder. Each one gets a short section, between markers, in its global instructions: where the mirror is and how
to use it. Agents do not read the instructions file of a folder outside the project on their own.
`--no-memory` leaves those files alone.

| Agent | Instructions | Settings |
|---|---|---|
| Claude Code | `~/.claude/CLAUDE.md` | the folder added to `permissions.additionalDirectories` in `settings.json`, so it reads it without asking |
| Codex | `~/.codex/AGENTS.md` (`AGENTS.override.md` when you have one, `CODEX_HOME` respected) | none: its only setting for reading other folders is in its beta permission profiles, which do not mix with `sandbox_mode` |
| OpenCode | `~/.config/opencode/AGENTS.md` | in `opencode.json`: reading the folder allowed (`external_directory`), editing it refused |

Notes on OpenCode:

- Without an `AGENTS.md` of its own, OpenCode reads `~/.claude/CLAUDE.md`. The section then goes there: creating
  an `AGENTS.md` would stop OpenCode from reading your Claude Code instructions.
- Its two config formats are both handled: the `permission` object of OpenCode 1 and the `permissions` list of
  OpenCode 2. The format already in your file wins, else the one of the installed version.
- An `opencode.jsonc` is left alone, since its comments would be lost: the tool says what to add by hand.

Running it again changes nothing.
