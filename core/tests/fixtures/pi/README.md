# Golden Pi 1.6.0 session files (for the host = "pi" readers)

Copied from the Pi host extension's golden fixtures (`test/fixtures/pi-1.6.0` in the extension's repo, at
commit d6aadc4). They are real session files written by Pi 1.6.0 (source `faac58588`) in the extension's
real-Pi lab: a scripted "faux" model, an isolated agent dir, `--offline`, zero tokens.

One change on copy: the extension's project name was replaced by `team` wherever it appeared (paths such as
`/tmp/team-fixture/root`, the per-cwd dir `--tmp-team-fixture-root--`, and the restart nudge's sender
`details.from` and its text "team restarted …").
The replacement has the same length, so every number below, including Pi's character-count estimate, still
holds. Nothing else was edited. No reader keys on the nudge's sender; if one ever must, the contract needs a
host-neutral marker, since the project name can't appear in `core/`.

| File | What it holds |
|---|---|
| `1-interventions.jsonl` | a member with 2 team messages (`custom_message`, `customType: team.message`), 1 typed user message and an `ask_human` tool call |
| `2-usage.jsonl` | nested `toolResult.usage`, an abandoned branch with a `branch_summary` that carries usage, a `/compact` (`compaction` with usage), and a `usage` entry (synthetic: Pi warms prompt caches only for providers with a cache TTL) |
| `3-torn.jsonl` | `1-interventions.jsonl` plus half of a last line with no newline: readers skip it |
| `4-adopted.jsonl` | a seat adopted with `--fork` (header `parentSession`), killed mid-turn, restarted, then the restart nudge and the reply |
| `6-trailing.jsonl` | ends with team mail after the last assistant reply: Pi's context estimate exceeds the usage-only number |
| `7-compacted.jsonl` | ends at a `/compact` with no assistant after it: context size unknown (`null`) |
| `5-roots/` | `list_threads` input: a per-cwd default dir (`agent/sessions/--<cwd>--/`), a flat custom dir (`custom/`) and a team dir (`agent/teams/<team-id>/sessions/`) |

Each `.jsonl` has a `.expect.json`. `piSessionStats`, `piContext` and `context.piWithTrailingEstimate` are
Pi's own output (RPC `get_session_stats`, `get_messages`) and are the authority. The other fields are derived
by the extension's generator with the same rules (session ids, header, name, team mail ids, human input, the
usage-only context size, the active-branch transcript); an independent reader reproduced them. See each
file's `provenance` field.

`wizard-draft.json` is not from Pi either: it is the draft the host extension's `/team create` wizard builds,
fixed by the host contract (the extension's own test builds the same JSON). `tests/test_cli.py` (`PiCreate`)
takes it from `draft-write` through `apply`, trust, the supervisor and a re-apply.

`trust-cases.json` is not from Pi: it holds `pi_trust` values for `team.py trust`/`check` (the host extension's
project-trust answer), one valid value plus one case per validation rule; `tests/test_team_py.py` runs them.

Regenerating them changes ids and timestamps but not shapes. Copy a new set here with the same one change,
and keep `tests/test_hostdata.py` passing against it.
