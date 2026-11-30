---
description: "Run your team of long-lived Claude Code background sessions (digiteam): status, staff, up, down, compact, reseat, doctor. create, share, join and link come from the team core."
argument-hint: 'status | staff <member> --assignment A-<nnn> | up [member…] [--revive] | down [member…] [--rm] | compact <member> [--focus T] | reseat <seat> | doctor | create [name] | share | join | link <seat>'
allowed-tools: [Bash, Read, AskUserQuestion]
---

# /team

**Request**: `$ARGUMENTS`

The team CLI is `"${CLAUDE_PLUGIN_ROOT}/bin/team"` (below: `TEAM`). Run it from the team's context root, the
folder whose `.team/` holds `team.toml` and `team.local.json`; inside a team, `.team/bin/team` is the same CLI.
It prints one line per member; a refusal says why and what to run instead. Exit codes: 0 ok, 1 failed, 2 usage,
3 refused, 4 environment (not a team root, no Claude Code ≥ 2.1.332, no Python 3.11+), 5 timeout.

With no subcommand, or an unknown one, explain the subcommands below in one line each and stop.

## status
Run `TEAM status` and show its output. For a script, `TEAM status --json` (schema `claude-team/status` v1).

## doctor
Run `TEAM doctor`. For every `warn` or `fail` line, say what it means and the fix it names. A daemon holding
terminal-control names is fixed by `TEAM down`, `claude daemon stop --any`, then `TEAM up`, run by the human.

## staff <member> --assignment A-<nnn>
Staffing starts a background session that spends tokens: run it only when the human asked to staff this member.
Run `TEAM staff <member> --assignment A-<nnn>` and report the job id, or the refusal line verbatim.

## up [member…] [--revive]
Run `TEAM up [member…]`: it respawns stopped or failed members by job id. Add `--revive` only when the human
asked for it for that member: it resumes a removed member's conversation (after `down --rm`).

## down [member…] [--rm]
First confirm with AskUserQuestion: a member that is down refuses team mail ("NOT delivered") until `up`, and
`--rm` also removes its job (the transcript stays). Then run `TEAM down …` and report each line.

## compact <member> [--focus T]
Run `TEAM compact <member> [--focus "<what the summary must keep>"]` and report its line. It compacts an idle member's
conversation in place (same job, session and name): one call over its whole transcript, cheap only while the member
is warm, so run it right after the member's turn. It refuses a busy, stopped, down or reseating member, and one whose
last turn ended more than 5 minutes ago (cold), and says why; add `--cold` only when the human asked for it.

## reseat <seat>
Run `TEAM reseat <seat>` and show the plan it prints (it changes nothing). A reseat replaces the seat's session with a
fresh one that resumes from its knowledge, so run it only after the seat has written its knowledge and reported, and
only when the human approved it: then `TEAM reseat <seat> --yes --assignment A-<nnn>` (the assignment the resumed
seat reports to). A failed reseat leaves the seat down; the same command finishes it.

## view, watch
These come with the cmux module (`team view` in a cmux terminal). If this build lacks them, say so and stop.

## create [name], share, join, link <seat>
These come from the team core. Read `${CLAUDE_PLUGIN_ROOT}/core/commands/team.md` and follow the section for
the subcommand, with two changes for this host:
- where it sets `TEAM=`, use `TEAM="${CLAUDE_PLUGIN_ROOT}/core/scripts/team_cli.py"`;
- at "Start the supervisor": instead of `create_session`, run
  `"<folder>/.team/bin/team" staff supervisor --assignment A-001` from the folder, and skip `create record`
  (`staff` records the supervisor's session).
