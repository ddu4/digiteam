"""claude-team runtime: seats as Claude Code background sessions (docs/design.md §6–§7).

Interfaces: the `team` CLI (design §7.1), `team status --json` (design §7.3), and the files core writes in a
team's `.team/` (team.local.json, the shim; design §5). Python 3.11+, standard library only.
"""
