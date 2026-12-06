# Team protocol (core): {{team}}
Read this on every assignment. Details per type and flow: `protocol-ref.md` (read the section you need).

## Roles
{{roles}}

## Envelope (supervisor → seat; seat ↔ seat only in the pairs of rule 7)
```
[type: consult|task|contract-change|review|incident|fyi] [assignment: A-<nnn>] [depth: quick|verified] [<from> → <seat>]
Context: <excerpts from other seats' knowledge.md / cards / contracts, with file:line>
Ask: <one paragraph>
Acceptance: <bullets, or "answer only">
Reply: <= {{report_max_lines}} lines + links, purpose=<handoff|needs_input|error>
```
Send it with {{#copilot}}no `assignment_id` (the A-id is only in the header; the app rejects ids it doesn't track){{/copilot}}{{#pi}}`{{send}}(to: <seat>, kind: "envelope")`; the A-id is only in the header{{/pi}}{{#claude}}`{{send}}` to the seat's name from `{{status}}`; the A-id is only in the header{{/claude}}.

## Report (seat → supervisor)
```
[assignment: A-<id>] [<seat> → supervisor] status: done|blocked|needs_input|error
Result: <= 5 lines
Sources: <team files read> · Links: out/A-<id>-<slug>.md | PR | incidents/I-<n>.md
base: <origin/<default> sha> (task) · Knowledge: updated|unchanged · Contract impact: none | contracts/<file>
```
Send with `{{send}}`, matching `purpose`{{#copilot}}, and the app-returned `assignment_id` when supplied (never the board A-id){{/copilot}}{{#pi}} (`to: "supervisor", kind: "report"`); the A-id is only in the header{{/pi}}{{#claude}} in the header's `status:` (`handoff` = `done`; there is no `purpose` parameter), to the supervisor's name; the A-id is only in the header{{/claude}}.

## Types (details: ref "Types")
consult = answer, no code · task = own repo, worktree, draft PR · contract-change = after the supervisor
updates `contracts/` · review = verdict + <= 10 findings · incident = triage, read-only · fyi = no reply.
Depth: `quick` = knowledge files + cards (default). `verified` = file:line or PR on every claim.

## Rules
1. **Approval gates by artifact owner**: never approve or merge a PR. Prod mutations and posts on
   outside PRs need the human's approval each time; team draft PRs follow rule 8.
2. **Search first**: design questions and `verified` answers start with `Searched: / Existing:`.
3. **Read before asking**: read the other seat's card and knowledge.md before consulting it.
4. **Outcomes, not tasks**: only verified outcomes are logged (ref "Outcomes").
5. Draft PRs on `team/A-<id>` (public repo: `team/<slug>`, A-ids only in `.team/`) from a fresh default branch; merge, never force-push (ref "Branch freshness").
6. Outputs go to `out/A-<id>-<slug>.md`; knowledge only through `bin/kn.py` (ref "Knowledge").
7. Seat-to-seat only in named pairs, 2 rounds each: seat ↔ seat for a contract question; owning seat ↔
   reviewer for a team draft PR. Everything else goes through the supervisor. Blocked: `needs_input`.
8. Design answers go to the reviewer (quick) before the human. Team draft PRs: direct review loop (ref "Review").
9. {{#copilot}}**Key seats by session id** (`team.local.json`), never by name{{/copilot}}{{#pi}}**Address members by name** (`{{send}}(to: …)`; ids live in `team.local.json`); seat ↔ seat needs the supervisor's `team_grant`{{/pi}}{{#claude}}**Address members by name** (from `{{status}}`; never build one); a send denied "NOT delivered" was lost: report it, don't retry{{/claude}}. PR work only in `team.py worktree A-<id>`; `gh pr create --draft` there, never {{#copilot}}`create_pull_request`, never {{/copilot}}a PR branch in the session's own checkout{{#copilot}} (the app renames the session to the PR title){{/copilot}}.
10. Incidents: no cause write-up or broadcast before a concrete repro; keep a hypothesis ledger.
11. **Shared files**: propose `team.toml`, `protocol*.md`, `contracts/` edits to the supervisor; never write them. Reports list edits outside `owns`.
12. Never search `/`, `~` or `$HOME` recursively; stay in your card's paths and `.team/` (ref "Code changes").
