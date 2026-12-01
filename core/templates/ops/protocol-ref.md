# Team protocol (reference): {{team}}
Core rules are in `protocol.md`. Read only the section you need.

## Types
| Type | Seat may mutate? | Work file | Expected reply |
|---|---|---|---|
| consult | no | none | answer at the requested depth |
| task | own scope; code only in a worktree, draft PR | out/A-<id>-<slug>.md | handoff with PR link or output file |
| request | after per-command human approval | requests/Q-<n>.md | handoff when delivered; needs_input for approvals |
| maintenance | after per-command human approval | maintenance/M-<n>.md | handoff when done, with the new expiry |
| incident | no (mitigation proposed, the human approves) | incidents/I-<n>.md | triage summary, evidence, proposed mitigation |
| review | no | review/log.md (+ out/A-<id>-review-thread.md) | verdict + <= 10 findings with file:line |
| fyi | no | none | none |
- No depth tag means `quick`. `verified` answers and design answers start with `Searched: / Existing:`.
- A request or maintenance carries `[target: <ISO time>]`: when the requester needs it, or the expiry.

## Intake (supervisor)
- Sources: the human (Slack / ticket links), ticket scans the human approved (state the ticket status:
  Open / Resolved / Done / Closed), alerts the human forwards.
- For each item: `team.py open request|incident|maintenance --seat <owner> --title "..."`, a board row
  (`team.py assign`), and an envelope to the owning seat (`team.toml` service lines). Unclear owner:
  `consult` the likeliest seat, quick.
- **Facts in briefs**: check toolkit facts against the team's own `.team/bin/` and the seat's card (what the
  seat may run where) before putting them in an envelope; take sizes from a fresh `team.py context`.
- **Direct intake**: the human may hand a request straight to a seat. The seat runs `team.py open ...`
  itself and sends the supervisor an `fyi` with the link; the supervisor adds the board row.

## Requests (service seats)
1. Read your runbook items (`kn.py query --seat <seat> --kind runbook`) and the work file.
2. Collect what is missing from the requester through the human; never message people yourself unless
   the human asks and approves the text.
3. Prepare the exact commands or PR. For each mutation send `needs_input` with an `Approval needed:` block.
4. Run only what was approved, through `bin/opsterm.sh run ... --approved "<who, when>"`.
5. Delivery (message, one-time link, ticket comment) only with text the human approved. Close the work
   file with the delivery time, links, and what the requester must do next.

## Access routing (any seat → access)
- A seat that needs privileged access (PIM, JIT, a role) or a secret operation sends the access seat a
  `request` with env, scope, duration, reason and target time; not the human directly.
- Access prepares it, the human submits or approves; access reports the grant time and expiry back.
- Approvals for others: access checks requester, scope and justification against its knowledge, then
  asks the human to approve each one.

## Maintenance (access + owning seat)
- `maintenance.md` is the calendar: one row per secret / cert / key (env, vault, NAME, expiry, due,
  owner seat, consumers, runbook id). Never values. Due = expiry minus 14 days unless the runbook says
  otherwise. `kn.py due --within 30` lists dated knowledge items across seats.
- Refreshes are read-only (list names and expiry attributes only) and open `M-<n>` for anything due.
  Each mutation needs per-command approval.
- Done = new expiry verified read-only and consumers confirmed healthy by the owning seat.

## Incidents (supervisor + owning seat)
1. **Open**: `team.py open incident ...`, board row, `incident` envelope to the owning seat (several
   seats in parallel if the boundary is unclear).
2. **Repro first**: no cause write-up or broadcast until there is a concrete report (who, when,
   screenshot / request id). Hypotheses go into the incident's ledger with evidence for and against.
3. **Triage**: current deploy and commit, recent changes (deploys, config, quota, access, secrets),
   dependency health, logs and queries. Narrow to one component with evidence in the incident file.
   Note what is not logged.
4. **Mitigate**: the seat proposes; the human approves each command; the seat runs it via opsterm with
   `--approved`, verifies, logs.
5. **Fix**: a `task` (worktree, draft PR, reproducing test), then the reviewer. Retro after each incident.

## Safety (all seats)
- Read-only by default. An approval covers one command, one env, one resource; it never carries over.
  Prod and secret work: state blast radius and rollback.
- Secret values never leave the tool that produced them. Use file inputs under /tmp, delete them after
  use, never print values. opsterm refuses secret reads (`secret show`, `keys list`, `--value`, ...).
- Secret helpers (`bin/*-token.sh`, listed in `team.toml` `[ops].secret_helpers`) keep values in a
  0700 store outside every repo and session folder and print only paths or `token-ok`. Their mutating
  verbs need `--approved`; sourcing one is for the human only. Token stores are read by no seat.
{{#copilot}}- Interactive mode only; never autopilot.
{{/copilot}}
## Ops terminal (`bin/opsterm.sh`, any seat)
- Shared tmux sessions `{{ops_prefix}}<context>`, `{{ops_prefix}}azure` for az CLI; one window per work
  file (`I-001`, `Q-004`, `M-002`) plus `main`. Never touch other tmux sessions.
- **Auth**: {{#copilot}}open the terminal canvas{{/copilot}}{{#pi}}ask the human (`{{ask}}`) to attach {{terminal}}{{/pi}}{{#claude}}ask the human (`{{ask}}`) to attach a terminal{{/claude}} (`tmux attach -t {{ops_prefix}}<context>`) **before** the first
  `opsterm auth <context> <namespace> <app>` (30 s, stops at the first prompt); Azure: `opsterm azauth`.
  Exit 10 = the human is needed: `needs_input`; logins can prompt more than once, so probe after each. Okta / Microsoft
  login in the **system browser**{{#copilot}}, never the canvas browser{{/copilot}}. The human types passwords, 2FA, `az login`.
- **Run**: `opsterm run <context> <window> "<cmd>" [--approved "<who, when>"]`, logged in the matching
  work file. Mutations without `--approved` exit 2; secret reads are refused even with approval.
  `opsterm classify "<cmd>"` shows what the gate thinks. After a gate edit run `bin/test-opsterm-gate.sh`.
- **Human-only helpers** (`[ops] human_only_helpers`, e.g. one that exports a short-lived API token):
  `opsterm human <helper> <context> [window]` prints the line the human types; then use the variable only
  inside request headers, never echo it.

## Ops readiness drill (ops seat, with the human; read-only)
Run once after onboarding and again after a long gap, so auth and tooling problems surface before an
incident. The supervisor books it with the human (`team.py assign --type task --seat <ops> --summary
"Readiness drill"`). Everything is read-only; no `--approved` is needed or allowed.
1. **Status**: for each active deployable, pods and version per environment with the deployment status
   tool in your knowledge (your deploy dashboard or CLI; else `kubectl get deploy -o wide` per context).
2. **Auth**: per environment (e.g. staging, prod), `opsterm start <context>`, {{#copilot}}open the terminal canvas on{{/copilot}}{{#pi}}ask the human to attach {{terminal}} with{{/pi}}{{#claude}}ask the human to attach a terminal with{{/claude}}
   `tmux attach -t {{ops_prefix}}<context>`, then `opsterm auth <context> <namespace> <app>`. Exit 10: ask the human to log in
   (SSO in the system browser, 2FA typed by the human), then probe again. `opsterm status` shows what is recorded.
3. **Logs**: `opsterm logs` for one pod per app (`-- --since=15m`, `--grep` errors). Note where each app logs
   (stdout or a file on the pod) and which query surface holds the history (dashboards, log tables).
4. **Exec**: `opsterm pod` into one pod per app; look only (`ls`, the version/build file, `ps`); `opsterm exitpod`.
5. **Version trace**: for one deployable, deployed version → git tag/commit → PR, and which pipeline
   deployed it when. List each deployable's pipelines: environment order, soak, rollback path (read only).
6. **Record**: `cards/<ops>.md` "Readiness" table (capability × deployable: date, ok/fail, the command
   that worked). Every surprise becomes a `gotcha` with a citation. Report gaps to the supervisor.

## Code changes (service seats)
- Worktree: `python3 .team/bin/team.py worktree <A-id> [--repo R] [--branch <slug>]` (fetches, creates
  `<worktree_root>/<seat>/<repo>-<A-id>` on `team/<A-id>` from `origin/<default>`, prints the path). PR work
  only there; never change the main checkout's branch or check out a PR branch in the session's checkout.
- **Public repo**: pass `--branch <slug>` (the branch is `team/<slug>`); A-ids, `.team/` and home paths stay out of
  the branch, commits and PR text.
- **Shared files**: propose `team.toml`, `protocol*.md` and `contracts/` edits to the supervisor; never write them.
  Reports list every edit outside your own `owns`.
- Draft PRs only. Before handoff: merge `origin/<default>` (never force-push), run the repo's cheapest
  health check and {{#copilot}}the code-review agent on{{/copilot}}{{#pi}}a review of{{/pi}}{{#claude}}a code-review subagent on{{/claude}} your own diff. Remove the worktree after merge.
- **Stacked PRs**: after the base PR merges, run `gh pr edit <n> --base <default>`, merge `origin/<default>`
  and confirm MERGEABLE before reporting; the supervisor lists a stacked PR for the human only after that.
- **Queued assignments**: when several assignments are queued for you, start the next one right after each
  handoff, without waiting for a go.
- **Search scope**: never search `/`, `~` or `$HOME` recursively (`find`, `bfs`, `grep -r`, `rg`, `fd`). Use the
  paths in your card, your repo paths and `.team/`.{{#claude}} A daemon started from cmux makes macOS ask for privacy
  access (Photos, Music, App Data) "for cmux".{{/claude}}

## Knowledge (all seats)
- `seats/<seat>/knowledge.jsonl` via `bin/kn.py`; read the rendered knowledge.md. Schema:
  `knowledge-schema.md`. Ops kinds: resource, secret_ref (names and expiry only), contact, runbook,
  alert, dashboard, dependency, deployable, environment.
- Harvested items (`harvest` tag) are `observed` until checked. Supersede, do not append corrections.
- Update through kn.py after every assignment (runbook steps, gotchas, resources, contacts);
  `team.py close` refuses a done assignment whose seat knowledge did not change, unless the supervisor
  passes `--knowledge "unchanged: <why>"`. Old threads stay consult-only archives; ask the supervisor
  before waking one.

## Review (reviewer)
```
[assignment: <id>] [reviewer → supervisor] verdict: pass|changes-needed|blocker
Findings (<= 10): <repo>/<file>:<line> — <issue> — <owning seat>
Knowledge: updated (<ids>) | unchanged: <why>
```
- **Regular scan**: `gh search prs --review-requested=@me --state=open` over the seats' `review_repos`.
- **Before each review**: `seats/<reviewer>/knowledge.md`, `review/patterns.md`, the owning seat's card
  and knowledge.md, `risks.md`. **After**: a line in `review/log.md`; learnings through
  `kn.py add --seat <reviewer>` + `render`, or `review/patterns.md`.
- **Team draft PRs, direct review loop**: the supervisor sends one `review` (owning seat{{#copilot}}'s session id{{/copilot}},
  PR, plan, acceptance){{#pi}} and opens the pair with `team_grant`{{/pi}}. Reviewer → seat directly {{#pi}}(`{{send}}`) {{/pi}}{{#claude}}(`{{send}}` to its name) {{/claude}}with findings (`round: <n>`); the seat fixes on the same
  branch and replies with the sha; both log in `out/A-<id>-review-thread.md`; max 2 rounds; leftovers go to
  the supervisor. At the end the reviewer posts one summary COMMENT review without asking the human.
- **Outside PRs**: drafts to the human; post (e.g. `gh pr review --comment`) only after approval.
- **Design answers** (quick): things proposed as new that already exist; conflicts with `risks.md`.
- Never edit code, approve, or merge. Overridden findings go to `risks.md` with a re-check trigger.

{{#presenter}}## Presenting (presenter)
Requests come as a `task` that names the source write-up and the audience. Output goes to
`.team/out/present/A-<id>/` with a `sources.md`; the presenter adds no claims the source does not support.
- **Readiness**: `bin/present.py check`. HTML pages, slides and diagrams need no tools. Video needs ffmpeg
  (with libx264, aac, loudnorm) and Manim in `seats/<presenter>/venv` (to install it: cairo, pkg-config,
  uv; pango only if ManimPango builds from source; Python 3.12 is known to work). Narration goes through
  `bin/tts.py` and needs `[tts]` in `team.toml`. Installs outside the venv are asked of the human.
- **Video pipeline**: render Manim silent; one `tts.py say` clip per shot (split a clip where a visual
  must land mid-sentence); pad each clip to its shot length and concat; two-pass `loudnorm` to -16 LUFS;
  encode audio once (AAC, 48 kHz); build an SRT and also embed it (`mov_text`); 1920x1080, 30 fps,
  H.264 `yuv420p`, `-movflags +faststart`. Do not pass `-shortest` when muxing captions (it cuts the
  video at the last subtitle). Keep the bottom ~12% of the frame clear for captions.
- **Checks before handoff**: `ffprobe` streams; `ebur128` reads about -16 LUFS; video and audio lengths
  within 0.1 s; one frame per shot, each extracted to a new file name; transcript compared with
  `sources.md`; one full watch, and the human (or supervisor) does the listening pass.
- The venv and `*.mp4` under `out/present/` are git-ignored. Publish (share link) only when the
  assignment says so.

{{/presenter}}## Retros and protocol changes (supervisor)
- After each incident, request batch or experiment: `team.py retro`. The human approves changes.

## Context and cost (supervisor)
{{#copilot}}- Each call resends the session's conversation. While the prompt cache is warm (about 5 minutes after the
  last call) that is cheap; the first call after it expires rewrites the whole context (25x a cache read).
  Those cold calls are most of a team's cost, so: send a seat related work in one batch while it is warm,
  and let the human talk to a busy seat directly instead of relaying through you.
- `team.py context` shows each session's size, idle time, warm/cold and its next cold-call cost.
{{/copilot}}{{#pi}}- Each call resends the member's conversation; the cost is the provider's, in USD (`metrics.py` reads it
  from the session files). This host gives no prompt-cache estimate: still send a seat related work in one
  batch, and let the human talk to a busy seat directly (`/team attach <seat>`) instead of relaying through you.
- `team.py context` shows each member's context size (size only, cache n/a) and idle time.
{{/pi}}{{#claude}}- Each call resends the member's conversation. While its cache is warm (about 5 minutes after the last
  call) that is cheap; the first call after it expires rewrites the whole context. Those cold calls are most of
  a team's cost (counted in tokens), so: send a seat related work in one batch while it is warm, and let the
  human talk to a busy seat directly (in its cmux workspace) instead of relaying through you.
- A long session is compacted while warm (right after a turn), or reseated: `.team/bin/team reseat <seat>`
  replaces its session from its knowledge; you propose it, the human approves.
- `team.py context` shows each member's context size, idle time and cache state.
{{/claude}}
## Outcomes (supervisor)
- `team.py outcome --json '<obj>'`, verified outcomes only.
- Types: `request_fulfilled` (timings requested_at, fulfilled_at, target_at), `access_granted`
  (requested_at, granted_at), `maintenance_done` (due_at, done_at; new expiry verified),
  `incident_triaged`, `incident_mitigated`, `bug_found`, `bug_resolved`, `pr_reviewed`, `expiry_missed`,
  `escaped_defect`, `reopened`.
- Scorecard: `python3 .team/bin/metrics.py run --local`{{#pi}} (cost in USD, from the members' session files){{/pi}}{{#claude}} (cost in tokens, from the members' session files){{/claude}}.

## Automations (human approval required)
Candidates, proposed on the board and enabled only after approval: reviewer weekly PR scan; access
weekly expiry scan; supervisor weekly scorecard and ticket intake scan.
