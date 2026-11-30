# digiteam

`/team` for Claude Code with cmux: a supervisor plus long-lived seats, each a Claude Code background
session that owns a repo or area, its setup and its knowledge. Seats message each other through Claude
Code's own `SendMessage`; cmux shows the team as one sidebar group. The protocol and toolkit come from
capsule-team, through pion's host-switched core (`core/`).

The Claude Code plugin is named **`digiteam`** (a third-party plugin name can't start with `claude-`), so its
agents are `digiteam:<role>`. The GitHub repository is `ddu4/digiteam`; the `team` CLI keeps its name.

Status: milestones M0–M4 are complete; the plugin is at version 0.2.0. Read [docs/design.md](docs/design.md);
research and live spike results are in [docs/research/](docs/research/). A tutorial is in
[docs/tutorial.html](docs/tutorial.html), a self-contained page to open in a browser.

## Install

Needs Claude Code >= 2.1.332, Python 3.11+ (`bin/team` finds one: `TEAM_PYTHON`, `python3.1x` on PATH, Homebrew's)
and git; cmux 0.65.2+ for `team view` and `team watch` (optional).

```sh
claude plugin marketplace add ddu4/digiteam
claude plugin install digiteam@digiteam
```

Or, in a session: `/plugin marketplace add ddu4/digiteam`, then `/plugin install digiteam@digiteam`. A new
session has `/team`; `/team create` sets up a team. Inside a team, `.team/bin/team doctor` checks the install:
Claude Code's own view (`claude plugin list`), the plugin's files, and where the team's shim finds the plugin.
`python3 tests/install_probe.py [--ref <branch>]` repeats the whole install check in an isolated Claude config, at zero
tokens.

- **Update:** `claude plugin marketplace update digiteam`, then `claude plugin update digiteam@digiteam`. Claude Code
  installs a new copy only when `version` in `.claude-plugin/plugin.json` changes, so every release bumps it (and can
  be tagged with `claude plugin tag`). Running members keep their copy until relaunched (`team status`:
  `plugin_stale`).
- **Development:** point one team at a checkout with `.team/bin/team.py paths --set claude_team_plugin=/path/to/clone`:
  that team's shim and seats run the clone (seats launch with `--plugin-dir`), and nothing else on the machine changes.
  `claude plugin marketplace add /path/to/clone` works too (a directory marketplace, read live from the clone), but the
  clone's marketplace is also named `digiteam`, so it **replaces** the GitHub one: every session and every team on the
  machine then runs the clone. `claude plugin marketplace add ddu4/digiteam` switches back.

Layout:
- `.claude-plugin/`: the plugin manifest and its marketplace, `digiteam` (from GitHub, or a clone's path).
- `bin/team`: the CLI. A team's `.team/bin/team` is a shim to it.
- `commands/team.md`: `/team`.
- `hooks/hooks.json`: the hooks. A send to a stopped member wakes it first; mail is logged; members get their
  roster at session start; inside a team, a Bash search of the whole disk or home folder is refused.
- `agents/`: the role agents. Their bodies stay empty, because a non-empty body would replace Claude Code's default
  system prompt.
- `roles/`: the role rules, which go into each member's card.
- `lib/claude_team/`: the runtime.
- `core/`: the vendored capsule-team core.
- `tests/`.

Tests (Python 3.11+, standard library). The live tests drive Claude Code >= 2.1.332 at zero tokens on an isolated
daemon. They skip without it, or with `CLAUDE_TEAM_NO_LIVE_TESTS=1`:

```sh
python3 -W error::ResourceWarning -m unittest discover -s tests
```

The cmux view's exit check, with the human in a cmux terminal (about 10 minutes, one cmux restart, zero tokens):
`python3 tests/m2_exit_check.py`, then `--after-restart`. The suite replays its checks against a fake cmux
(`tests/test_m2_exit.py`).

## License

MIT: see [LICENSE](LICENSE). `core/` is vendored from the same author's capsule-team (through pion; `core/UPSTREAM`)
and is under the same MIT licence.
