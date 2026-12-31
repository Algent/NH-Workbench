# Command line

`nhwb` is a short name for `nh-workbench`; the old `gtnh-dev` still works too.

| Command | What it does |
|---|---|
| `nh-workbench status [--off-main] [--behind] [--dirty] [--group G] [--fetch] [--pack] [--compare BUILD]` | One line per repo |
| `nh-workbench fetch` | Fetch every repo, move nothing |
| `nh-workbench pull [--dry-run]` | Fetch, then fast-forward main where safe |
| `nh-workbench to-main` | Switch repos parked on a merged PR branch back to main, then fast-forward |
| `nh-workbench branches [--cleanup]` | Local branches and their PR; optionally delete merged ones |
| `nh-workbench reviews [--team]` | Open PRs waiting on your review |
| `nh-workbench prs [--mine \| --org] [--sort small\|large\|repo] [--max-size N] [--local] [--pack] [--unreviewed] [--stale]` | Review requests, your PRs or the org's, sorted and filtered like the UI (`--help` for more) |
| `nh-workbench pack [--missing] [--refresh] [--compare BUILD] [--changed]` | Pack mods and whether they are checked out; `--changed`: only those whose [two versions](Pack-and-GitHub-Data#the-two-version-columns) differ |
| `nh-workbench clone NAME...` | Clone pack mods into the root |
| `nh-workbench jars` | Download the jars of closed-source pack mods |
| `nh-workbench mirror sync [--path PATH] [--prune] [--adopt] [--no-closed] [--no-minecraft] [--refresh-minecraft]` | Bring the [source mirror](Source-Mirror) in line with the daily |
| `nh-workbench mirror setup-agents [--path PATH] [--for claude\|codex\|opencode\|all] [--no-memory]` | Let Claude Code, Codex and OpenCode read the mirror from every project |
| `nh-workbench gui` | Open the [desktop UI](Desktop-UI) (needs `uv sync --extra desktop`) |
| `nh-workbench web [--port N] [--no-browser]` | Show the UI in a browser tab (needs `uv sync --extra web`) |
| `nh-workbench tools spark ...` | Read a spark profile, see [spark profiles](Spark-Profiles) |
| `nh-workbench tools install-skill [--for claude\|codex\|opencode\|all]` | Install the spark-profile skill for coding agents |

Global options: `--root PATH`, `-v` (log every command run). `--help` after any command lists its options.

What pull and the branch cleanup touch, and what they leave alone: [What the tool will and won't do](Safety).
