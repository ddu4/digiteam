# Team protocol (reference): {{team}}
Core rules are in `protocol.md`. Read only the section you need.

## Types
| Type | Seat may change code? | Expected reply |
|---|---|---|
| consult | no | answer at the requested depth |
| task | yes, own repo only, worktree + draft PR (or no code if the Ask says so) | handoff with PR link or output file |
| contract-change | yes, after the supervisor updates `contracts/` | handoff with PR link |
| review | no | verdict (pass / changes-needed / blocker) + at most 10 findings with file:line |
| incident | no (mitigation proposed, the human approves) | triage summary, evidence, proposed mitigation |
| fyi | no | none. Either direction; seats send it for outside interface changes |
- No depth tag means `quick`. `verified` answers and design answers start with `Searched: / Existing:`.

## Intake (supervisor)
- Sources: the human (links, tickets), scheduled scans the human approved, alerts the human forwards.
- For each item: `team.py open incident ...` when it is an incident, `team.py assign ...` for the board
  row, then route to the owning seat (`team.toml` repos). Unclear owner: `consult` the likeliest seats
  in parallel, quick.
- **Facts in briefs**: check toolkit facts against the team's own `.team/bin/` and the seat's card (what the
  seat may run where) before putting them in an envelope; take sizes from a fresh `team.py context`.
- **Direct intake**: the human may hand work straight to a seat. The seat sends the supervisor an `fyi`
  with a link; the supervisor adds the board row.

## Code changes and branch freshness (seats)
- **Task start**: `python3 .team/bin/team.py worktree <A-id> [--repo R] [--branch <slug>]` fetches and creates
  `<worktree_root>/<seat>/<repo>-<A-id>` on a fresh `team/<A-id>` from `origin/<default>` and prints the path
  (same as `git -C <repo_path> worktree add ... -b team/<A-id> origin/<default>`). On a public repo pass
  `--branch <slug>` (a few words about the change): the branch is `team/<slug>`, and the A-id stays out of the
  branch, commits and PR text (A-ids, `.team/` and home paths live in `.team/` only). All PR work happens
  there; the session's own checkout never switches to a PR branch{{#copilot}} (the app would rename the session){{/copilot}}. Never change the main checkout's branch (the human uses it). Remove the worktree after merge.
- **Outside changes**: at task start, check `git log <last-base>..origin/<default>` for changes to the
  interfaces in your card; send the supervisor an `fyi` if anything changed.
- **Before each handoff**: fetch and update. Rebase if unpushed; once a PR exists, merge
  `origin/<default>` (never force-push). Re-run the cheapest health check; report `base: <sha>`.
  {{#copilot}}Run the code-review agent on{{/copilot}}{{#pi}}Review{{/pi}}{{#claude}}Run a code-review subagent on{{/claude}} your own diff; fix or note findings. Conflicts: `needs_input` with files.
- **Stacked PRs**: after the base PR merges, run `gh pr edit <n> --base <default>`, merge `origin/<default>`
  and confirm MERGEABLE before reporting; the supervisor lists a stacked PR for the human only after that.
- **Queued assignments**: when several assignments are queued for you, start the next one right after each
  handoff, without waiting for a go.
- **Search scope**: never search `/`, `~` or `$HOME` recursively (`find`, `bfs`, `grep -r`, `rg`, `fd`). Use the
  paths in your card, your repo paths and `.team/`.{{#claude}} A daemon started from cmux makes macOS ask for privacy
  access (Photos, Music, App Data) "for cmux".{{/claude}}
- **Capability inventory**: whenever you update your branch, refresh `kind: capability` items and run
  `kn.py stale --seat <seat> --repo <worktree>`.

## Knowledge (seats)
- `seats/<seat>/knowledge.jsonl` is the source of truth, edited only through `bin/kn.py`; read the
  rendered knowledge.md. Schema and workflow: `knowledge-schema.md`.
- Distilled, cited facts only. Card = short public interface; knowledge = internals; do not duplicate.
  Assignment outputs go to `.team/out/A-<id>-<slug>.md`, never into `seats/`.
- Supersede instead of appending corrections; `kn.py stale` checks `watch_paths`.
- On start or restart, read your knowledge.md first. Update it through kn.py after every assignment;
  `team.py close` refuses a done assignment whose seat knowledge did not change, unless the supervisor
  passes `--knowledge "unchanged: <why>"` (copied from the seat's report).
- Harvested items (`harvest` tag) are `observed` until checked against code or a PR.
{{#copilot}}- Capsule is optional for seats (`capsule on` helps a long-lived seat survive compaction); no rule depends on it.
{{/copilot}}
## Feature flow (supervisor)
1. Write `features/F-<nnn>.md`: goal, acceptance criteria, seats involved, contract changes.
2. Send each affected seat a `consult` (`verified`) on feasibility and cost, then update `contracts/`.
3. Send the combined design to the reviewer (`review`, quick) before showing the human.
4. One assignment per seat. The providing seat ships an additive change; the consuming seat works in
   parallel against a stub of the contract.
5. The seat closest to the user runs the end-to-end check.
6. Link the draft PRs and set the merge order on the board.
7. Send the reviewer a `review` per team draft PR (direct review loop below).
8. Retro (`team.py retro`).

## Debugging (supervisor)
1. Send a `consult` to all suspect seats in parallel, asking for evidence at their boundary (logs, a
   test, request and response).
2. The seat whose input is valid but whose output is wrong gets the `task`: a reproducing test first,
   then the fix.
3. Cross-repo bugs: a short-lived read-only investigator session diagnoses, then retires.

## Review (reviewer)
```
[assignment: <id>] [reviewer → supervisor] verdict: pass|changes-needed|blocker
Findings (<= 10): <repo>/<file>:<line> — <issue> — <owning seat>
Knowledge: updated (<ids>) | unchanged: <why>
```
- **Before each review**: `seats/<reviewer>/knowledge.md`, `review/patterns.md`, `cards/`, `contracts/`,
  `risks.md`, the owning seat's knowledge.md. **After**: a line in `review/log.md`; learnings through
  `kn.py add --seat <reviewer>` + `render`, or `review/patterns.md` (with an example PR).
- **Design answers** (quick): things proposed as new that already exist; conflicts with `contracts/`
  or `risks.md`. The reviewer may correct the brief.
- **Team draft PRs, direct review loop**:
  1. The supervisor sends one `review`: owning seat{{#copilot}} (session id){{/copilot}}, PR, plan, acceptance criteria, and the
     PR and thread state when it is a re-review.{{#pi}} It opens the pair first:
     `team_grant(a: <seat>, b: <reviewer>, assignment: A-<id>, why: "review loop")`.{{/pi}}
  2. Reviewer → owning seat directly ({{#pi}}`{{send}}`, {{/pi}}{{#claude}}`{{send}}` to its name, {{/claude}}same A-id in the header{{#copilot}}, no `assignment_id`{{/copilot}}): verdict + file:line findings,
     `[reviewer → <seat>] round: <n>`. Nothing on the PR during the loop; the supervisor is not a relay.
  3. The seat fixes on the same branch (merge, never force-push) and replies
     `[<seat> → reviewer] round: <n> fixed: <sha> | disputed: <finding + why>`.
  4. Both append each exchange to `out/A-<id>-review-thread.md` and read it before every reply.
  5. Max 2 rounds. Leftovers, scope or contract changes and blockers go to the supervisor, then the human.
  6. End: the reviewer posts **one summary COMMENT review** on the PR without asking the human, then
     reports verdict + thread file. The human marks PRs ready; nobody approves or merges.
- **Outside PRs**: draft inline comments, show the human, post (e.g. `gh pr review --comment`) only after approval.
- When the human overrides a finding, the supervisor parks it in `risks.md` with a re-check trigger.

## Incidents (supervisor + ops + owning seat)
1. **Open**: `team.py open incident --seat <owner> --title "..."`, board row, `incident` envelope to ops
   and the owning seat (several seats in parallel if the boundary is unclear).
2. **Repro first**: no cause write-up, one-pager or broadcast until there is a concrete report (who,
   when, screenshot / HAR / request id). Each hypothesis goes into the incident's ledger with evidence
   for and against; refuted ones stay, marked refuted.
3. **Triage**: deployed commit (read code at that commit), recent deploys and flag changes, dependency
   health, logs. UI bugs: check client-side capture (boot or error telemetry) before the server.
   Note what is not logged.
4. **Mitigate**: ops proposes (rollback, flag ramp-down); the human approves and carries it out.
5. **Fix**: a `task` to the owning seat with the evidence: reproducing test, draft PR, then review.
6. Retro after each incident.

## Ops terminal (`bin/opsterm.sh`, ops seat or investigator)
- Shared tmux sessions `{{ops_prefix}}<context>`, one window per incident plus `main`. Never touch other
  tmux sessions. `opsterm.sh help` lists commands; `classify "<cmd>"` shows what the gate thinks.
- **Auth**: {{#copilot}}open the terminal canvas{{/copilot}}{{#pi}}ask the human (`{{ask}}`) to attach {{terminal}}{{/pi}}{{#claude}}ask the human (`{{ask}}`) to attach a terminal{{/claude}} (`tmux attach -t {{ops_prefix}}<context>`) **before** the first
  `opsterm auth <context> <namespace> <app>` (read-only probe, 30 s, stops at the first prompt), so the human
  sees every prompt live. Exit 10 = the human is needed: `needs_input`; SSO in the system browser.
  Logins can prompt more than once (device code, then a password): probe again after each.
- **Run**: `opsterm run <context> <window> "<cmd>" [--approved "<who, when>"]`; logged in the incident
  file. Never types into a prompt (exit 10) or a busy window (exit 3; `opsterm reset`). Pagers are off;
  redirects only under /tmp; `opsterm logs ...` wraps non-interactive log reads.
- **Gate**: mutations without `--approved` are refused (exit 2), secret reads always. It matches
  commands, not prose. After any gate edit run `bin/test-opsterm-gate.sh`; team cases in `bin/gate-cases.local`.
- Secret helpers (`bin/*-token.sh`) print only a path or `token-ok`; sourcing one is for the human only.
  For a helper in `[ops] human_only_helpers` (e.g. one that exports a short-lived API token into the
  window), `opsterm human <helper> <context> [window]` prints the line the human types; afterwards use the
  variable only inside request headers, never echo it.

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
- After each incident, feature or experiment: `team.py retro` (what slowed down, what went wrong, one
  proposed change). The human approves before it is applied. Keep `protocol.md` under its line cap.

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
- `team.py outcome --json '<obj>'` (wraps `metrics.py add`), only after verification. A finished
  assignment, onboarding or knowledge work is not an outcome.
- Types: `feature_delivered` (merged, deployed, acceptance checked), `bug_found` (staging/prod, root
  cause + evidence), `bug_resolved` (fix deployed and verified), `incident_triaged`, `incident_mitigated`,
  `pr_reviewed`, `escaped_defect`, `reopened`. Attribution: a team session produced it (`seats[]`).
- Scorecard: `python3 .team/bin/metrics.py run --local` (usage from {{#copilot}}the local session store{{/copilot}}{{#pi}}the members' session files, in USD,{{/pi}}{{#claude}}the members' session files, in tokens,{{/claude}} for the
  ids in `team.local.json`; the supervisor's share is shown separately).
