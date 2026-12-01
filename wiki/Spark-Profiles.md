# spark profiles

Turns a [spark](https://spark.lucko.me) link, the one players paste when reporting lag, into an overview, browsable
call trees and tables, and a short report that people and LLMs can both read. It needs no checkouts.

The spark tool is its own package, [SparkNH Reader](https://github.com/GTNewHorizons/SparkNH-Reader), which also
runs on its own. Its [guide](https://github.com/GTNewHorizons/SparkNH-Reader/blob/master/docs/Spark-Profiles.md)
explains the window's tabs, how to read a report and its findings, heap summaries and health reports. This page
covers how NH Workbench offers it.

## In the apps

**Tools** tab, Enter on **spark**, then paste a link or a code, or pick a saved profile.

- **Desktop UI:** the spark window opens on its own. It follows this app's theme, text size and keys.
- **Terminal UI:** the report, with the keys below.

![The spark window's overview of a profile whose slow ticks are mostly world generation](images/spark-overview.png)

Saved profiles are kept in the spark tool's own cache folder, so the standalone app lists them too. Those saved
before the tool was its own package are moved there at the first start.

## Terminal UI keys

The defaults: change them in Settings > Keys, in either UI.

| Key | Action |
|---|---|
| `Enter` | On a method: what it calls. On one of the worst minutes: only that minute |
| `t` / `c` | What the method on the cursor line calls / who calls it (asks for a method when the line has none) |
| `w` / `h` | Pick a minute / a thread |
| `s` | Straight back to the summary |
| `y` / `e` | Copy the report (for an LLM) / save it as a file |
| `o` / `r` | Open another profile / download this one again |
| `m` | On a heap summary: compare it with another one |
| `Esc` | Step back (on the summary: close). In the desktop window, `Esc` never closes. |
| `q` | Close |

## Command line

```
nh-workbench tools spark summary https://spark.lucko.me/XXXXXXXXXX
nh-workbench tools spark tree XXXXXXXXXX makeCrater                 # what a method calls, all call sites merged
nh-workbench tools spark callers XXXXXXXXXX ASMEventHandler.invoke  # who calls it
nh-workbench tools spark compare EARLIER LATER                      # two heap summaries: what grew
```

These are the spark tool's own commands (`sparknh-reader summary ...` when installed on its own), with the same
options: `--help` after any of them lists them.

## Skill for Claude Code, Codex and OpenCode

A `spark-profile` skill lets coding agents read a spark link pasted in any project with these commands, instead of
opening the web viewer. Install it from the command line, or with F2 where the spark screen asks for a link:

```
nh-workbench tools install-skill    # for the agents found in your home folder; --for claude|codex|opencode|all
```

Installed from a checkout of this app, it runs that checkout. The details (where it goes, the `/spark` command)
are in the spark tool's guide.
