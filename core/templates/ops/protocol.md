# Team protocol (core): {{team}}
Read this on every assignment. Details per type and flow: `protocol-ref.md` (read the section you need).

## Roles
{{roles}}

## Envelope (supervisor → seat; seat ↔ seat only in the pairs of rule 7)
```
[type: consult|task|request|maintenance|incident|review|fyi] [assignment: A-<nnn>] [depth: quick|verified]
[env: dev|stg|prod|corp|n/a] [target: <ISO time> (request/maintenance)] [<from> → <seat>]
Context: <excerpts from other seats' knowledge.md / cards / the work file, with file:line>
Ask: <one paragraph> · Acceptance: <bullets, or "answer only">
Reply: <= {{report_max_lines}} lines + links, purpose=<handoff|needs_input|error>
```
Send it with {{#copilot}}no `assignment_id` (the A-id is only in the header; the app rejects ids it doesn't track){{/copilot}}{{#pi}}`{{send}}(to: <seat>, kind: "envelope")`; the A-id is only in the header{{/pi}}{{#claude}}`{{send}}` to the seat's name from `{{status}}`; the A-id is only in the header{{/claude}}.

## Report (seat → supervisor)
```
[assignment: A-<id>] [<seat> → supervisor] status: done|blocked|needs_input|error
Result: <= 5 lines
Approval needed: <exact command(s), env, blast radius, rollback>   (only when asking to mutate)
Links: requests/Q-<n>.md | incidents/I-<n>.md | maintenance/M-<n>.md | out/A-<id>-<slug>.md | PR
Knowledge: updated|unchanged
```
Send with `{{send}}`, matching `purpose`{{#copilot}}, and the app-returned `assignment_id` when supplied (never the board A-id){{/copilot}}{{#pi}} (`to: "supervisor", kind: "report"`); the A-id is only in the header{{/pi}}{{#claude}} in the header's `status:` (`handoff` = `done`; there is no `purpose` parameter), to the supervisor's name; the A-id is only in the header{{/claude}}.

## Types (details: ref "Types")
consult = answer only · task = own scope, draft PR or no code · request = service request with a time
target · maintenance = scheduled work with a due date · incident = triage, read-only · review = verdict
+ <= 10 findings · fyi = no reply. Depth: `quick` (default) or `verified` (every claim cited).

## Rules
1. **Approval gates by artifact owner** (ref "Safety"): read-only by default. Every prod or cloud mutation needs
   the human's explicit approval for that command, that time (`Approval needed:` block; log `approved: <who, when>`
   in the work file). Posts on outside PRs need the human; team draft PRs follow rule 8. Never approve or merge a PR.
2. **No secret values anywhere in the team**: names, URNs, vault names and expiry dates only.
3. **Search first** (`Searched: / Existing:`); **read before asking** (the other seat's card + knowledge).
4. **Outcomes, not tasks**: only verified outcomes are logged (ref "Outcomes").
5. Work files: requests/Q-<n>.md, incidents/I-<n>.md, maintenance/M-<n>.md; outputs to
   `out/A-<id>-<slug>.md`; knowledge only through `bin/kn.py`. Access needs go to the access seat.
6. {{#copilot}}Interactive mode only. Recurring work (session automations){{/copilot}}{{#pi}}Recurring work (scheduled or looping runs){{/pi}}{{#claude}}Recurring work (scheduled or looping runs){{/claude}} only with the human's approval.
7. Seat-to-seat only in named pairs, 2 rounds each: seat ↔ seat for a contract question; owning seat ↔
   reviewer for a team draft PR. Everything else goes through the supervisor. Blocked: `needs_input`.
8. Design answers go to the reviewer (quick) before the human. Team draft PRs: direct review loop (ref "Review").
9. {{#copilot}}**Key seats by session id** (`team.local.json`), never by name{{/copilot}}{{#pi}}**Address members by name** (`{{send}}(to: …)`; ids live in `team.local.json`); seat ↔ seat needs the supervisor's `team_grant`{{/pi}}{{#claude}}**Address members by name** (from `{{status}}`; never build one); a send denied "NOT delivered" was lost: report it, don't retry{{/claude}}. PR work only in `team.py worktree A-<id>`; `gh pr create --draft` there, never {{#copilot}}`create_pull_request`, never {{/copilot}}a PR branch in the session's own checkout{{#copilot}} (the app renames the session to the PR title){{/copilot}}.
10. Incidents: no cause write-up or broadcast before a concrete repro; keep a hypothesis ledger.
11. Never search `/`, `~` or `$HOME` recursively; stay in your card's paths and `.team/` (ref "Code changes").
