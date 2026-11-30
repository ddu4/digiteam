# Generic vs team-specific
> Generic = copied as-is by `/team create`. Parametrized = generic code reading `team.toml`.
> Specific = written for this team. Created {{date}} by the `team` plugin (toolkit {{toolkit_version}}).

| file | class | notes |
|---|---|---|
| `bin/kn.py` | parametrized | seat prefixes from `team.toml` (`prefix`). Changing a prefix changes new ids only. |
| `bin/capsule2kn.py` | parametrized | routing from `[routing]` and seat `entities` / `repos` |
| `bin/metrics.py` | parametrized | team name and headline rows from `team.toml` `[metrics]` |
| `bin/hostdata.py` | parametrized | the team's host (`team.toml [team] host`) and, for Pi, where its session files are; imported by `team.py` and the plugin's scripts |
| `bin/team.py` | parametrized | bookkeeping; line cap from `[protocol]`; kickoffs from `kickoff/` + `team.toml` + `team.local.json` |
| `bin/opsterm.sh` | parametrized | tmux prefix `[team].ops_prefix`; gate extras from `[ops]` |
| `bin/test-opsterm-gate.sh` | generic | run after every gate edit; team-specific cases go in `bin/gate-cases.local` |
| `bin/present.py` | parametrized | presenter readiness check; narration readiness from `[tts]` |
| `bin/token-helper.example.sh` | generic | pattern for a helper that never prints a secret; copy to `<name>-token.sh` and list it in `[ops].secret_helpers` |
{{#claude}}| `bin/team` | generic | the Claude Code host's shim: runs the team plugin's CLI (`status`, `staff`, `up`, `down`, …) for this root |
{{/claude}}| `knowledge-schema.md` | generic | |
| `protocol.md` | generic skeleton | roles rendered from the seats at creation; edit with the human's approval |
| `protocol-ref.md` | mostly generic | add team-specific sections at the end |
| `kickoff/*.md` | generic | placeholders filled by `team.py kickoff` |
| `incidents/TEMPLATE.md`{{#ops}}, `requests/TEMPLATE.md`, `maintenance/TEMPLATE.md`{{/ops}} | generic | |
| `team.toml` | specific | parameters only, no ids |
| `team.local.json` | specific, untracked | session ids, {{#copilot}}project ids{{/copilot}}{{#pi}}Pi paths (`paths.pi_*`, from `/team create`), the project-trust answer (`pi_trust`, `/team trust`){{/pi}}{{#claude}}members' names, job ids and cmux workspaces (`members.<m>`), a dev checkout of the team plugin (`paths.claude_team_plugin`){{/claude}}, linked threads, harvest and auth state |
| `board.md`, `risks.md`, `cards/`, `seats/`, `review/*`, `out/`, `outcomes.jsonl`, `scorecard.md`{{#ops}}, `maintenance.md`{{/ops}} | specific | |

Toolkit updates: compare `bin/` with the plugin's `toolkit/bin/` before copying; local edits to a
generic file should go back to the plugin, not stay here.
