# digiteam: `/team` on Claude Code + cmux — design

Status: implemented as plugin 0.2.0 (M0–M4 done, §10; §13 names the code behind each decision, and what is policy or still pending). Draft 4 (2026-11-28): the M0 spike results and the human's E1, RT1, plugin-name, role-card, gateway-mode and compaction decisions (decisions 8–13), after draft 3 (2026-11-27): core vendored from pion (§8), seat suggestion as a core feature (§8.1), the
build team (§14), approved seat-interface changes in §5–§10 and §12 (decision 7). Inputs:
[`research/claude-code.md`](research/claude-code.md) (Claude Code 2.1.252 → docs at 2.1.332),
[`research/cmux.md`](research/cmux.md) (cmux 0.64.22 → 0.65.2),
[`research/claude-desktop.md`](research/claude-desktop.md), [`research/spikes.md`](research/spikes.md) (live tests
on Claude Code **2.1.332** and cmux **0.65.2**, the versions this design targets). Prior art, both upstream projects by the same author:
capsule-team 0.4.0 (the protocol and toolkit) and pion (the same team on Pi, including its host switch in the
vendored core and its cmux lessons).

## 1. Goal and scope

A Claude Code plugin that runs a **team**: a supervisor plus long-lived **seats**, each owning a repo or area,
its setup and its knowledge, coordinated through `<root>/.team/` (board, knowledge store, protocol) and
Claude Code's own cross-session messaging, shown in cmux as one sidebar group.

Constraints from the human:
- Model access through the official Claude account or AWS Bedrock.
- **No Claude cloud features**: no Remote Control, cloud sessions, channels, claude.ai artifacts, or cmux cloud
  machines. Only provider-neutral, same-machine primitives.
- macOS, cmux as the terminal.

In v1: seat lifecycle, messaging with wake-on-send, the cmux view, `/team create` through core, the capsule-team
protocol and toolkit unchanged in substance. Since shipped as well: share/join (core, M4) and a zero-token test
harness (an isolated daemon against a local fake Messages API, `tests/fakeapi.py`). Later: a Claude Desktop
dashboard, the Slack human channel, peer routing grants.

Non-goals: changing the team protocol; agent teams as a base; a custom chat client per seat.

## 2. What the research and spikes settled

| Question | Answer | Source |
|---|---|---|
| Can Claude Code sessions message each other? | Yes, natively and stably: `SendMessage` + `ListAgents`, addressed by session name. Idle target → a new turn; busy → read between tool calls. Sender-attributed; a peer can't approve prompts or change settings. | research §1, §4; S2 |
| Do bg sessions take part? | Yes. `claude --bg` jobs bind an inbox socket, show in `ListAgents`, wake on a message. | S2 |
| Can a stopped seat receive? | No. A stopped job leaves `ListAgents`; nothing queues for it. | S5a |
| How is a stopped seat revived without losing identity? | `claude respawn <job>` (headless) or `claude attach <job>`: same job id, session id and name. `--bg --resume <sid>` keeps them too only without flags (with flags it starts a copy; RT1); a removed job comes back that way with `--name` and its flags (§7.5). | S5b–d |
| Is there a persistent background host? | Yes (research preview): a daemon owns bg jobs, survives terminal and cmux exits, detaches to launchd. Idle unattached jobs stop after ~1 h (no setting), revivable as above. | S1, C1; research §3.3 |
| Can we choose a seat's session id? | Not with `--bg` (ignored). Record ids from `claude agents --json`. | S1 |
| Agent teams for seats? | No: experimental, tied to the lead's lifetime, no resume, no nesting. Fine *inside* a seat for fan-out. | research §1 |
| Loop brake / limits? | Documented: per-sender rate limit and dedup, at most 50 queued per receiver, and a loop brake that a human prompt resets; all server-tunable. Not hit in the live checks. | spikes "Peer guard" |
| Where does a seat's environment come from? | **From the daemon**, not the launching shell. A daemon first started from a cmux tab hands every seat `CMUX_SOCKET_CAPABILITY`, which cmux accepts from any process: every seat could drive every cmux tab. | C1, C2 |
| Can cmux show seats? | Yes: group + workspace per seat running `claude attach <job>`; a watcher mirrors `claude agents --json` into status pills within ~3 s. Closing a busy workspace needs `--force`. | C3–C5 |
| Can Claude Desktop show live CLI seats? | No. `/desktop` moves a session out of the CLI; Remote Control is a cloud feature (excluded). A local MCP dashboard is the only fit. | research desktop §1–4 |

## 3. Persistent seats vs Claude Code's ephemeral workers

Claude Code's multi-agent features are ephemeral by design: subagents and agent teams die with their parent; bg
jobs are reaped when idle. None gives a **standing owner of an area**: an address the human and peers return to
for weeks, with knowledge and setup that compound. That is what seats add, so the idea is worth building, as a
thin layer:

- **Persist identity, knowledge and address; treat the session as a renewable cache.** A seat is
  `{name, role, kickoff card, kn.py knowledge, board history, cmux workspace, current job + session id}`. A long
  transcript is not an asset in itself: after the prompt-cache TTL a large seat is a full-price cold call, and
  compaction erodes detail. `team compact <seat>` shrinks a warm seat's transcript in place; `team reseat <seat>`
  starts a fresh session from the seat's knowledge when the transcript is big and cold, or stale (§7.5).
- **Ephemeral work stays native.** A seat fans out with subagents or agent teams inside its own session.
- **Not every worker is a seat.** Seats are for areas with durable ownership; one-off investigations are
  subagents.

## 4. Architecture

```mermaid
flowchart LR
  H((human)) -- cmux tab: claude attach --> SUP
  H -- cmux tab: claude attach --> S1
  H -- cmux tab: claude attach --> S2
  subgraph D["claude daemon (launchd child, env stripped)"]
    SUP["team:supervisor (bg job)"]
    S1["team:api (bg job)"]
    S2["team:reviewer (bg job)"]
  end
  SUP <-- SendMessage --> S1
  SUP <-- SendMessage --> S2
  S1 <-. "SendMessage (review pair)" .-> S2
  HK["PreToolUse(SendMessage) hook: wake stopped seat"] --> D
  SUP & S1 & S2 -- ".team/bin/team.py, kn.py" --> TEAM[(".team/: board, knowledge, outcomes, run/")]
  W["team watch (in cmux, no LLM)"] -- "team status --json" --> D
  W -- "set-status, notify, reconcile tabs" --> CMUX[[cmux group: anchor = supervisor, one workspace per seat]]
```

Rules that carry the design:
1. **Every member is a Claude Code bg job** under the daemon, the supervisor included. Members outlive the
   terminal, cmux, and each other. The human reaches a member by attaching (cmux tab, or `claude attach`).
2. **Transport is native `SendMessage`.** The plugin adds only what Claude Code lacks: waking a stopped seat
   before a send (§7.2), a mail log, and the board.
3. **LLM sessions never hold terminal-control credentials.** Every `claude` call the plugin makes runs with them
   stripped, so whichever call starts the daemon starts it clean; the plugin refuses to staff on a tainted
   daemon (§7.4). `team view` and `team watch` (run by the human in a cmux terminal, no model, never `claude` with
   cmux credentials) are the only plugin processes that talk to cmux; tab wrappers drop `CMUX_*` and never call
   cmux.
4. **Core is capsule-team's**, host-switched to `claude` (§8). Orchestration stays prompt text in the kickoffs
   and protocol; the plugin supplies the host verbs.

## 5. Names, files and state

- **Member name** (the Claude session name, the `SendMessage` address): core derives it when it first staffs a
  member, today `<team>:<seat>` and `<team>:supervisor` (spike 1: colon names resolve exactly in `SendMessage`, and
  the same seat name in two teams stays apart). Everything else reads it (`team.local.json` `members.<m>.name`, or
  `team status`) and never builds it. Unique per machine, because `ListAgents` spans every session of the user: so
  a **team name must be unique per machine**, and `doctor` flags `duplicate_name` and `ids_mismatch`.
- `team.toml` gets `[team] host = "claude"` and an optional `[claude]` table:
  `permission_mode` (default: the user's; required, and not `auto`, for a team behind a gateway, §6), `model` per
  seat (via the existing `[models]`), `provider_check` (`firstParty|bedrock|any`, default `any`), `env_pass` (names
  the human adds to every plugin `claude` call's env, §7.4), and `autocompact` (the seats' auto-compact window,
  `--autocompact <N>`, default Claude's own, §7.5).
- `team.local.json` (personal) is written only by core's `.team/bin/team.py`, under its lock: the runtime records
  ids through `team.py staff`, `team view` records cmux UUIDs through `team.py member`. Per member it holds `name`,
  `session_id`, `job_id`, `launched_at`, `generation` (bumped by reseat), `previous_sessions` (earlier generations,
  so usage is summed per seat) and the cmux workspace UUID; per team, the cmux group UUID. `supervisor` and
  `seats.<seat>` stay bare session ids that mirror it. Recorded ids are hints: nothing acts on a job or a workspace
  until a fresh listing shows the same name (for a job, also the same session id; for a workspace, its custom title
  plus a recorded UUID or membership in the team's group, §7.6).
- `.team/run/` (personal, never committed): `mail.jsonl` (every team send: at, from, to, msg_id, first line),
  `status.json` (written by `team watch`; the dashboard's source), `launch/<member>.json` (the exact argv used),
  `launch/<member>.card.md` (its card: the role rules plus core's card, the text the launch appends, §6),
  `down/<member>.json` (written by `team down`, §7.2), `reseat/<member>.json` (while a reseat runs) and
  `compact/<member>.json` (while `team compact` runs; it counts only while that run holds the member lock, §7.5).

## 6. Seat launch

```
<allow-listed env, §7.4> claude --bg --name "<member name>" \
    --agent digiteam:<role> \
    --append-system-prompt "<role rules + card>" \
    --settings '{"crossSessionInbound":"accept","worktree":{"bgIsolation":"none"},
                 "disableClaudeAiConnectors":true,"idleCompaction":false,
                 "permissions":{"allow":["SendMessage","Bash(<root>/.team/bin/team:*)"],"deny":["mcp__claude_ai_*"]},
                 "env":{<provider names>}}' \
    [--model M] [--permission-mode P] [--autocompact N] [--plugin-dir D] \
    "<onboarding or resume prompt>"
```

- `cwd` = the context root (the live checkout). `bgIsolation: none` keeps a seat out of an auto-worktree; task
  work still goes to per-task worktrees through `team.py worktree`, as the protocol requires.
- **Identity in the system prompt, not a message.** The role and the card are appended to Claude Code's default
  system prompt, so they survive compaction. The kickoff's onboarding steps go in as the first prompt.
  - The plugin's role agents (`supervisor`, `seat`, `reviewer`, `ops`, `access`, `presenter`) are **frontmatter
    only** (name, description, color). With `--agent`, a non-empty agent body *replaces* Claude Code's whole
    default system prompt (2.1.332, a zero-token probe: 177 characters instead of about 28k); an empty one keeps it.
    The plugin is named `digiteam` (a third-party plugin name can't start with `claude-`), so its agents are
    `digiteam:<role>`.
  - The static **role rules** live in the plugin's `roles/` (`common.md` for every member, `<agent>.md` where one
    exists): team mail is `SendMessage` to a member's name, "NOT delivered" means lost, never drive `claude`
    yourself, no team state in environment variables. They lead the rendered **seat card** (team, seat, root,
    owned repos, supervisor's name, team home footer) in `.team/run/launch/<member>.card.md`.
  - That text goes in through the documented **`--append-system-prompt`**. Spike 2: it survives the idle reap and
    `respawn`, like the other flags (`--plugin-dir` included); the daemon stores them per job in `respawnFlags`.
    The system prompt is recorded on the first request (`--system-prompt-snapshot`, on by default), and the flag
    text is fixed per job, so a changed card or role rule takes effect only after `reseat`. The runtime's live
    tests assert the flag, the order (role rules, then the card) and the kept default prompt.
- **A gateway rides in the launch's `--settings`, its key in `apiKeyHelper`.** A gateway set only in the launching
  env isn't kept when the daemon respawns the job ("No LLM gateway: session stopped"), while `--settings` is stored
  per job (spike 4), in clear in the job's `state.json`. So `--settings env` takes only the built-in **non-secret**
  selectors of §7.4 (provider, region, model, `ANTHROPIC_BASE_URL`); the launcher refuses anything else. A gateway or
  API key goes through Claude's `apiKeyHelper` setting, which holds a helper path, never the key (checked at zero
  tokens: it survives a respawn, and `state.json` holds only the path). Bedrock credentials (`AWS_PROFILE`,
  `awsAuthRefresh`) are unverified.
- **A team behind a gateway must set `[claude] permission_mode`.** Background sessions default to `auto` mode,
  whose safety check runs on Anthropic's servers: behind a gateway (`ANTHROPIC_BASE_URL` or `apiKeyHelper`) it
  denies every checked action, `SendMessage` included ("Auto mode is unavailable", 2.1.332). So with a gateway and
  the mode unset (the user's `permissions.defaultMode` counts) or `auto`, `staff`, `up` and `up --revive` refuse
  (exit 4) and `doctor` fails, naming the fix. The launch pre-allows the team's own tools (`SendMessage`,
  `Bash(<root>/.team/bin/team:*)`), so `dontAsk` works: the live tests run that way behind a fake gateway. The
  other non-auto modes skip the server check as well (unverified behind a gateway); `bypassPermissions` with `--bg`
  needs the user's one-time `skipDangerousModePermissionPrompt`.
- `crossSessionInbound: accept` so a seat in any permission mode takes team mail without a hold dialog.
- **No claude.ai connectors (decision 4).** `disableClaudeAiConnectors` plus a deny of `mcp__claude_ai_*` (checked
  at zero tokens: the tools are never offered). `doctor` reports it and names members launched before (reseat fixes).
- **No idle compaction.** `idleCompaction: false`, as a guard: Claude Code's idle compaction (a 200k+ conversation
  idle about 54 min is compacted before its one-hour cache expires) runs only in interactive terminal, VS Code and
  desktop sessions, not in `--bg` (2.1.334; seen in seats' transcripts too). If that ever changes, a seat's
  conversation must not be compacted behind the team's back (§7.5). The team's extra settings can't undo it (managed
  policy settings still outrank `--settings`). It applies to new launches and reseats, since a job's flags are fixed,
  so `doctor` notes members launched before it (no action needed: they pick it up at their next reseat or
  `--revive`).
- **A trusted root.** Claude Code runs a session only under an accepted trust prompt, at the root or above it but no
  higher than its git repo root. Otherwise `staff`/`up` exit 4 and `doctor` fails, with one line naming the fix.
- Launch is idempotent, never twice for one name. Claude Code doesn't prevent it: on 2.1.332 a second
  `claude --bg --name N` keeps the name `N` too, and the address splits. So the lookup by exact name in
  `claude agents --json --all` before every launch is the only guard: `team staff` finds the member's job by
  exact name and recorded session id (§5); a live one is left running, a stopped one is respawned. A job with
  the name that `team staff` didn't launch is refused until it is adopted (`--adopt <job>`).

## 7. The plugin

### 7.1 Commands and CLI

`/team` (`commands/team.md`, an agent script like capsule-team's) for `create`, `up`, `down`, `status`, `staff`,
`compact`, `reseat`, `doctor`. Each step calls the CLI. `/team create` writes `<root>/.team/bin/team`, a shim that
runs the installed plugin's `bin/team` with `--root <root>` (a development checkout instead: `team.py paths --set
claude_team_plugin=<dir>`, and seats then launch with `--plugin-dir`). The shim sets no environment variable, since
the daemon would hand it to every seat. It finds a Python 3.11+ (`TEAM_PYTHON` first, then its own interpreter, then
core's candidates); none → exit 4.

| `.team/bin/team …` | Does |
|---|---|
| `staff <member> --assignment A-<nnn>` | daemon check, then launch one member, a seat or the supervisor (`/team create` staffs it with its onboarding row); core renders its card and first prompt; records its ids through `team.py staff`; clears its down record |
| `up [member…] [--revive]` | daemon check (§7.4), then respawn each stopped or failed member by job id; an unstaffed or removed one is refused; clears the member's down record. `up <member> --revive` revives a removed member (§7.5) |
| `down [member…]` | write a down record, then `claude stop` (conversation kept); `--rm` also `claude rm` |
| `wake <member>` | §7.2: respawn if stopped and allowed; wait until its inbox socket is registered (≤30 s) |
| `status [--json]` | members × `claude agents --json --all` (state, busy/idle, waiting for input) + down records + board rows from `team.py status --json` |
| `compact <member> [--focus T] [--timeout S] [--cold]` | §7.5: an idle, warm member only (`--cold` overrides), under its lock: `claude stop`, then `claude --bg --resume <session_id> "/compact [team prompt: compact] [focus]"` with no other flags; waits for the `compact_boundary` (exit 5 after `--timeout`, default 600 s); the supervisor runs it without asking |
| `reseat <seat> [--yes --assignment A-<nnn>]` | §7.5: without `--yes`, the plan; with it, the reseat |
| `view` / `watch` | §7.6; must run in a cmux terminal |
| `doctor` | versions, daemon env, provider, permission mode, trust, claude.ai connectors, privacy (§7.4), `cleanupPeriodDays`, the install (Claude's `plugin list`, the plugin's files, the shim's resolver), names, orphans |

Python 3.11+ stdlib, like core. The `bin/` on the plugin's Bash PATH points at the same code.

### 7.2 Messaging hooks

- **`PreToolUse` on `SendMessage`.** If `to` is a member of this root's team, run `team wake <member>` and allow
  the send only when it succeeds:
  - stopped (the idle reap) → respawn it and wait until its inbox is registered (≤30 s);
  - failed (a crash) → respawn it too, but not within 5 minutes of a failed attempt;
  - taken down with `team down` → deny: it stays down until `team up` (or `team staff`);
  - removed (staffed, but its job is gone) → deny: the supervisor runs `team reseat`;
  - compacting (`team compact` is running, M4) → like a starting member: wait (≤30 s), never respawn.

  Every denial says "NOT delivered": nothing queues for a stopped member (S5a), so the sender reports the loss.
  Non-team targets pass untouched. Protocol text tells members to send to a team name even when `ListAgents`
  doesn't list it (a model may otherwise refuse, S5a). Hooks find the team root from `CLAUDE_PROJECT_DIR`, then
  the session's cwd, walking up to a `.team/` that holds `team.local.json`; never from a team environment
  variable.
- **`PostToolUse` on `SendMessage`.** Append to `.team/run/mail.jsonl` with the returned `msg_id`.
- **`SessionStart`** (members only, matched by session name): add the roster and open assignments as context;
  check the process env for terminal-control names and warn the human if any are present.
- **`PreToolUse` on `Bash`** (inside a team root only): deny a recursive search (`find`, `bfs`, `fd`, `rg`,
  `grep -r`, `du`, `ls -R`) whose folder resolves to `/`, the home folder or a folder above it, or one of macOS's
  privacy-protected home folders (`Desktop`, `Documents`, `Downloads`, `Pictures`, `Music`, `Movies`, `Library` and
  its `Containers`, `Group Containers`, `Mobile Documents`; case-insensitive), and
  name the allowed paths: the context root, its `.team/`, the worktree root and the card's repo paths (protocol
  rule 12; why in §7.4). A search with no folder is checked against the cwd, after any `cd` (scoped to its
  subshell); a glob counts as the folder it lists (`du -sh ~/*` is the home folder); wrappers (`sudo`, `timeout`,
  `xargs`, `env`, …) and `sh -c` scripts are looked through; heredoc bodies and comments are skipped; `find -maxdepth
  0|1` and `tree -L 1` pass; `cd -`, `pushd`/`popd`, `~user`, `eval` and a heredoc fed to a shell are followed. A
  folder inside the repo or a worktree passes. What can't be known passes too: `$(…)`, backticks, other variables,
  and paths `xargs` reads on stdin. It costs about 70 ms per Bash call and fails open (an internal error or its 20 s
  timeout lets the command run): a guardrail against mistakes, not a security boundary.
- Later, in the same `PreToolUse` hook: protocol rule 7 (seat ↔ seat only in an open review/contract pair).

The receiving side needs nothing: delivery, wake and sender attribution are native. Inbound peer messages are
tagged `origin.kind = "peer"` in the transcript, so metrics can tell human input from team mail.

### 7.3 Completion and status

The report message stays the completion signal (protocol unchanged). `SendMessage(notify_when_idle)` is
available but advisory. `team status` reads `claude agents --json --all` (`state:
working|blocked|done|failed|stopped`, `status: busy|waiting|idle`, `waitingFor`; without `--all`, stopped seats
are missing). The watcher reads `team status --json` (§7.6).

### 7.4 Environment guard

- **The daemon hands its starter's whole env to every seat of every team** (spikes C1, E1), tokens included. So no
  plugin `claude` call (including the `team status` the watcher runs) passes its own env through. Each one starts
  from an **allow-list**:
  - system and locale names, and `CLAUDE_CONFIG_DIR` (another config dir is another daemon and roster);
  - the non-secret names that select Claude's provider and models (`CLAUDE_CODE_USE_BEDROCK`, `AWS_PROFILE`,
    `AWS_REGION`, `ANTHROPIC_*MODEL`, …);
  - the names the human lists in team.toml `[claude] env_pass` (recommended: `SSH_AUTH_SOCK`, plus any provider
    names the built-in list lacks).
- **Never passed**, even when listed: the terminal-control names (pion R-008's list: `CMUX_*`, iTerm2's cookie and
  key, kitty/WezTerm/Alacritty sockets, `NVIM*`, `VSCODE_IPC_HOOK_CLI`, zellij's), `CLAUDE_TEAM_*` and
  `TEAM_PY_REEXEC`. `GH_TOKEN` isn't passed either: `gh` uses its keyring (`gh auth login`).
- **Daemon check**, before `staff`/`up`/`wake`/`reseat` (each can start or respawn a job): read the daemon's pid
  from `claude daemon status` and list its env **names** with `ps -E`.
  - A terminal-control name → refuse, and tell the human to run `team down`, `claude daemon stop --any`, then
    `team up` (a daemon started inside cmux by a human `claude agents` is the usual cause).
  - Secret-shaped names (`*TOKEN*`, `*KEY*`, `*SECRET*`, `*PASSWORD*`, `*PASSWD*`, `*CREDENTIAL*`) and names
    outside the allow-list and `env_pass` → warn.
  - `doctor` lists the dropped and passed **names**, never values.
- The same check reports the provider the daemon (so every seat) will use (`CLAUDE_CODE_USE_BEDROCK`, …) and
  compares it with `[claude] provider_check`.
- **macOS privacy blames cmux.** macOS privacy (TCC) charges a process to the app it was started from, through
  any detach: a claude daemon first started from a cmux terminal (even with the env stripped) makes every seat count
  as "a program running within cmux". A seat that walks the disk or the home folder then makes macOS ask for
  Photos, Music and App Data access "for cmux" (seen once, from `find / -name …`; the human denied it). So seats
  never search `/`, `~` or `$HOME` recursively (the role rules, and the `Bash` hook of §7.2), and `doctor`'s
  `privacy` check warns when it runs in a cmux terminal with no daemon running, since the next team command there
  starts one. Deny such prompts: no seat needs them.

### 7.5 Compaction and reseat

**Compaction first.** A seat keeps one conversation as long as compaction can keep it useful:
- **Native auto-compaction** runs inside bg seats and keeps the job id, session id, name, launch flags and card
  (checked at zero tokens on 2.1.332). `[claude] autocompact` sets the window with `--autocompact <N>` at launch.
  A job's flags are fixed, so a change applies to new launches and `--revive`, never to a respawn or a compaction.
- **`team compact <member> [--focus T]`** compacts on demand (`lifecycle.compact`). It acts on an idle member only, under the member
  lock, after re-checking: idle, no down record, no reseat in progress, not in a failed-start backoff, no duplicate
  name, and its transcript found; then the daemon, mode and trust checks (§6, §7.4). It writes
  `.team/run/compact/<member>.json`, waits 1.5 s (a send that already passed its hook reaches the live job, which
  turns busy, so the compaction refuses), re-lists, runs `claude stop`, re-lists again, then
  `claude --bg --resume <session_id> "/compact [team prompt: compact] [focus]"` with **no other flags** (with flags,
  Claude starts a copy: spikes RT1 (a); a copy is removed and reported). It is a manual compaction with no model
  turn after it; the result is the new `compact_boundary` (`preTokens`, `postTokens`) once the job is idle again,
  with the same ids and flags, and SessionStart brings the roster back (checked at zero tokens on 2.1.332). While
  the record exists, `wake` waits (≤30 s) and never respawns: until the job is resumed and live, then the send
  queues as for any busy member; `team status --json` shows a `compacting` problem; `up`, `down` and `staff` wait
  for the lock and `reseat` refuses. A cold member is refused (§7.5 "When"): a stopped one, or an idle one whose last
  assistant entry in its transcript is older than its prompt cache's warm window ("When"); `--cold` compacts it anyway. So is the
  member running the command. A `/compact` sent as team mail is only text.
- **When.** A compaction is one call over the whole transcript with the seat's own model (there is no setting for a
  cheaper one). It is a cache read only while the prompt cache is warm. Seats on a Claude subscription get the
  one-hour cache (Claude Code's default within the plan's included usage); an API key, usage credits or a cloud
  provider get five minutes. The latest cache write in the transcript says which (`usage.cache_creation`
  `ephemeral_1h_input_tokens` or `ephemeral_5m_input_tokens`; a cache read keeps the tier). The lifetime runs from
  a request's start, so the warm window keeps a margin: 55 min for the one-hour cache, 4 min for five minutes, and
  300 s when the transcript records no cache write (`lifecycle.cache_state`; core's `team.py context` uses the same
  rule). So:
  - compact right after a turn, while the seat is warm (native auto-compaction fires mid-work, so warm, too);
  - reseat instead when a large seat is cold, after a change to its card, role rules, model or plugin (all fixed in
    the job's flags), or after 3 compactions since the last reseat (summaries of summaries lose detail).
- **Who.** The supervisor runs `team compact` without asking, from `team.py context` (transcript size, idle time,
  cache state). A reseat still needs the human.
- **Usage.** Claude records no usage for the compaction call, only `compactMetadata` (`preTokens`, `postTokens`)
  on the `compact_boundary` entry. Core's claude reader estimates it from that (a cache read only if the previous
  turn ended within the cache TTL) and doesn't count the plugin's `/compact` as human input. Earlier entries stay,
  so nothing is counted twice.

**Reseat.** `team reseat <seat>` prints the plan and changes nothing. The seat first writes its knowledge (`kn.py`,
card) and reports; the supervisor proposes the reseat from `team.py context` (transcript size, idle time,
compactions since the last reseat); the human approves; then `team reseat <seat> --yes --assignment A-<nnn>`:
1. core renders the card and the resume prompt (`kickoff --resume --split --json`, first line `[team prompt: resume
   A-<nnn>]`) before anything is destroyed;
2. a down record covers the window, so a send is refused "NOT delivered: <seat> is being reseated" (resend after
   it); a seat the human took down comes back up at the end;
3. `claude stop` + `claude rm` the old job (skipped when it's gone; its transcript stays for harvest);
4. launch a new job with the same name and agent, core's card and the resume prompt;
5. `team.py staff --reseat` bumps `generation` and moves the old session to `previous_sessions`;
6. the down record is removed.

`up`, `staff` and `--revive` refuse while a reseat is in progress. If one fails part-way, the seat stays down and the
same command finishes it, without a second launch when the new job already runs; `team status --json` shows a
`reseating` problem meanwhile. The supervisor isn't reseated.

**Revive (`team up <member> --revive`).** A removed member (staffed, but its job is gone, e.g. after
`team down --rm`) isn't reseated by default. `--revive` resumes the same conversation under the same job id,
session id and name: `claude --bg --resume <session_id> --name <name> <launch flags>` (spikes RT1). The flags are
rebuilt from the same trusted sources as a launch (team.toml, core's model, the card, the role agent), never read
from the launch record, which any member session could edit.
- Guards:
  - no row in a fresh `--all` listing with the recorded job id or with the name (exact, or ` (N)`);
  - no reseat in progress;
  - after the call, a fresh listing shows the recorded ids;
  - Claude Code ≥ 2.1.332.
- Never from `wake` or a plain `up`, and never during a reseat. The down rule (§7.2) is unchanged.

### 7.6 cmux view

`team view`, run by the human in a cmux terminal (or from the project's `.cmux/cmux.json` command "Team:
<name>", whose entry the cmux module generates: `team view command [--write]`). It needs cmux **0.65.2** or later
(the listing's `custom_title` and the groups' `member_workspace_ids`).
- **Layout.** One workspace group per team, created with an idempotency key derived from the team name and root.
  Its anchor `supervisor · <team>` holds two panes: the supervisor's tab wrapper and `team watch`. Each staffed
  seat gets a tab `<seat> · <team>`. A tab runs `.team/bin/team view --attach <member>`, the **tab wrapper**:
  it drops `CMUX_*` from its own env, checks a fresh status, and runs the real `claude attach <job>` by job id
  with the allow-listed env (§7.4), only on a live process. A member without one (asleep, starting; failed only
  on Enter) is woken through `team wake` first (its daemon check, lock and backoff); `claude attach` on a stopped
  job would revive it itself. The wrapper never attaches a member that is down, removed, compacting, or whose job
  doesn't match its record; it waits and shows why.
- **Tab identity.** A tab is the team's only through its custom title (`--name`), never its live title, which a
  terminal can set (OSC 2), and only with a second signal: its UUID recorded through `team.py member --set` or
  `.team/run/cmux/view.json`, or membership in the team's group (found by its key, never by name). A same-titled
  tab without one is left alone and reported; the team's tab opens beside it. An unreadable listing opens and
  closes nothing.
- **`team watch`** runs `team status --json` every 2 s (stretched when it is slow; it takes about 0.3 s for 4
  members on Claude Code 2.1.332) with the allow-listed env, never `claude` itself (it holds cmux credentials, and a daemon it started
  would hand them to every seat). On a change it sets each tab's `seat` pill (working, needs input, idle, starting,
  asleep, down, failed, not running, unknown, and compacting from the `compacting` problem, §7.5) and a `seat_note` pill
  with any other problem codes verbatim. It notifies with a banner when a member starts needing input, quietly
  (`--desktop false`) when a working member goes idle. It opens a tab for a new staffing, and writes
  `.team/run/status.json`. After 3 failed rounds every pill shows `unknown`.
- **Reconcile.** cmux closes a tab whose process ends. After a cmux restart it restores the tabs (same UUIDs, the
  group too) as fresh shells and doesn't re-run their commands. `team view` restarts dead tabs **in place** with
  `respawn-pane`, the anchor's supervisor and watch panes included, and falls back to close and reopen. The Team
  entry (`restart: "recreate"`) replaces the anchor instead; the new anchor's watch then restarts dead seat tabs in
  place on its first round and puts the anchor back at the head of the group. `team view close` closes the team's
  tabs; the members keep running.
- An attached workspace (`claude attach`) keeps its seat from the idle reap (spike 5), so the seats shown in `team
  view` stay `idle` and `wake` is rarely needed. Closing a workspace lets the daemon retire a seat that has been
  idle for ≥ ~1 h at its next sweep.

### 7.7 Human interaction

- Direct intake: the human types in any seat's tab; the seat sends the supervisor an `fyi` (protocol rule).
- A seat asking the human (`AskUserQuestion`, a permission prompt) shows as `waiting` → pill + notification;
  the human answers in that tab.
- Slack when away (later): the supervisor uses an optional Slack bridge, as the capsule-team supervisors do.

## 8. Core: capsule-team with a `claude` host

`core/` is pion's `core/` vendored unmodified (`core/UPSTREAM`: ddu4/pion @ 3a2a6d0, itself capsule-team
0.4.0 @ 9bc1e14 plus pion's host switch: `team.toml [team] host`, `scaffold.HOST_WORDS`,
`toolkit/bin/hostdata.py`). digiteam adds `host = "claude"` as one more host-keyed delta, written so it can
go upstream to capsule-team in one PR, as pion planned for `pi`:

| Host verb | claude |
|---|---|
| `{{send}}` | `SendMessage` to the member's name from `.team/bin/team status` (even when not listed; the team hook wakes it) |
| `{{ask}}` | `AskUserQuestion` |
| `{{staff}}` | `.team/bin/team staff <seat> --assignment A-<nnn>`, one seat per call (core renders the card and first prompt, the CLI launches and records the ids through `team.py staff`) |
| `{{status}}` | `.team/bin/team status` |
| `{{terminal}}` | the seat's cmux workspace (`team view`) |

Readers in `hostdata.py` for Claude Code:
- `list_threads`: `~/.claude/projects/*/*.jsonl` (+ `/rename` titles, `~/.claude/sessions/*.json` names).
- `read_transcript`: user/assistant text from a session JSONL; peer messages marked.
- `usage` / `context_size`: assistant `message.usage` tokens (input, cache read/write, output) per model, plus an
  estimate per `compact_boundary` (§7.5); context size restarts after the last one. Cost shown in tokens (Bedrock
  and subscription have no common currency).
- `human_interventions` (M3): `AskUserQuestion` tool uses plus user messages whose `origin.kind` is `human`, minus
  the plugin's own launch, resume and `/compact` prompts (§7.5).

Copilot-only rules drop as on Pi (`assignment_id`, the PR-rename rule, projects, modes, canvases). The `/team
create` wizard is capsule-team's existing five-question path, through `AskUserQuestion`.

### 8.1 Seat suggestion (a core feature, for every host)

Today `create propose` only handles *repo mode*: one seat per sub repo of a folder. A single repo with
several areas (pion, digiteam) gets no proposal, and the human has to divide the context alone. The
division matters most: a seat that must hold too much starts every assignment cold and compacts early, and
seats split across tightly coupled code spend their time messaging each other. So `/team create` proposes
seats for any folder, with the numbers behind each one. It lives in core, so Copilot, Pi and Claude teams
all get it: pion takes it by re-vendoring core, and it goes upstream to capsule-team.

**1. Context map** (`team_cli.py create map --folder F [--ref PATH…] [--budget N] [--json]`; deterministic,
read-only):
- *areas*: top-level directories, split one level further when a directory's code exceeds the seat budget and
  it has two or more subdirectories, each with file count, approximate tokens (bytes / 4, text files only:
  no binaries or lockfiles), code and test tokens apart, languages, and test directories;
- *docs*: design and research documents with their headings, their size, and which areas they name by path;
- *coupling*: for every pair of areas over the last 300 commits, the commits that changed both divided by the
  commits that changed either;
- *activity*: your commits and the sessions whose cwd is in each area, over 90 days (repo mode already
  measures this per sub repo);
- *external knowledge*: other checkouts the docs reference (for example a sibling checkout of a dependency) and the systems the
  research and reference docs are about (Claude Code, cmux), with the size of the material about each;
- *plan*: the milestones table of a design document, when one exists, and the areas each milestone names.

**2. Proposal rules** (core pre-clusters from the map; the agent in `/team create` writes the proposal):
- **Budget.** A seat's starting context (the code it owns and must know, plus the docs it must read; tests
  apart) aims to stay under the seat budget (default 60k tokens, about 30% of a 200k window, `--budget N`),
  leaving room to work. The budget is advisory: a seat whose areas change together stays one seat and is
  flagged over it.
- **Cohesion.** Areas that change together (coupling ≥ 0.3, each with at least 3 commits of history) stay in
  one seat. An area under 10k tokens of code, or a part of a split directory with fewer than 3 commits, joins
  the seat it shares the most commits with (else its directory's seat). A split follows a boundary that can be
  written down as a contract: a file format, a CLI, a JSON schema.
- **Distinct knowledge.** An external system gets its own read-only seat when the material about it exceeds
  about 10k tokens, two or more milestones depend on it, and it has a checkout to read (pion's `pi`).
  Otherwise its material goes to the seat that uses it most (Claude Code, closed source, goes to runtime).
- **Timing.** A seat is `active` when a milestone among the plan's first two names it, or with at least 3 of
  your commits in 90 days; `lazy` when only a later milestone names it (or some activity and no milestone);
  `dormant` with no milestone and no activity. An external system no seat's code or docs name is flagged
  reference-only, and gets no seat.
- **Profile seats.** A dev team gets a reviewer. An ops seat comes only with running services, and a
  presenter only when the human asks.
- **Output.** Each seat comes with `owns`, its starting knowledge, a `why` line citing the map's numbers, and
  the contracts between seats. The human edits the proposal in the canvas or wizard before applying.

**3. Where.** `scripts/seatmap.py` (the map and the clustering; `create propose` uses it for a folder that isn't
in repo mode), `commands/team.md` (the proposal step, between preflight and the draft), and the team-builder
canvas and wizard (they show `why`; the canvas's "Use these seats" fills the members). §14 and pion's §14 are
the worked examples; their maps are the test fixture (`core/tests/fixtures/seatmap/`, still named `claude-team.json`; pion matches exactly; digiteam lacks only `cmux`,
whose code is two modules inside `lib/claude_team`).

## 9. Repository layout

```
digiteam/
  .claude-plugin/plugin.json  marketplace.json    (plugin `digiteam`, marketplace `digiteam`: README "Install")
  commands/team.md
  agents/{supervisor,seat,reviewer,ops,access,presenter}.md   (frontmatter only, §6)
  roles/common.md  roles/supervisor.md            (role rules; they lead every member's card, §6)
  hooks/hooks.json                                (PreToolUse/PostToolUse SendMessage, SessionStart)
  bin/team                                        (the CLI; .team/bin/team is a shim to it)
  lib/claude_team/  cli.py launcher.py envguard.py lifecycle.py hooks.py status.py runstate.py core.py config.py
                    root.py errors.py cmux.py watch.py   (the package keeps its name)
  core/                                           (vendored capsule-team + host switch; UPSTREAM pin)
  tests/  docs/design.md  docs/research/
```

## 10. Milestones

| # | Deliverable | Exit check | Status |
|---|---|---|---|
| M0 | Remaining spikes (§11) | each answered in `research/spikes.md` | done: all six PASS |
| M1 | Seat runtime: `staff/up/down/wake/status/doctor`, env guard, wake-on-send and mail-log hooks, role agents | supervisor + 2 Haiku seats from a scratch root: envelope → report round trip; a stopped seat woken by a send; a tainted daemon refused | done |
| M2 | cmux view: `view/watch`, pills, notifications, reconcile | the human's run in cmux: group appears, pills track state, a needs-input notification, cmux restart → `view` reconciles, no seat holds `CMUX_*` | done |
| M3 | Core `claude` host: vocabulary, kickoffs, readers, `/team create` end to end | scratch folder → create → staff 2 seats → assignment round trip → review loop (2 rounds) | done |
| M3s | Seat suggestion (§8.1): `create map`, area proposals, canvas and wizard show `why` | on this repo and on pion, the proposal matches §14 and pion §14 within one seat; repo mode unchanged (core tests) | done |
| M4 | `reseat`, `compact`, metrics, share/join, packaging | install from the marketplace on a clean `~/.claude` | done (0.2.0; `tests/install_probe.py` repeats it) |
| Later | Desktop MCP dashboard over `status.json`; Slack; rule-7 grants in the hook | — | open |

## 11. Spikes before M1

All six passed on Claude Code 2.1.332; results in [`research/spikes.md`](research/spikes.md).

1. Session names with `:` resolve in `SendMessage`; two teams with the same seat name don't collide.
2. `--agent`, `--append-system-prompt`, `--settings`, `--model` survive the ~1 h reap and `respawn`.
3. A `PreToolUse` hook on `SendMessage` can block ~10 s while `respawn` runs, and the send then succeeds.
4. `--settings '{"env":{…}}'` on a bg job overrides the daemon's provider env (per-seat Bedrock vs first-party).
5. An attached `claude attach` client keeps a job from the idle reap.
6. `CLAUDE_CONFIG_DIR` + `ANTHROPIC_BASE_URL` (a local fake Messages API) give an isolated daemon for zero-token
   tests.

## 12. Risks

| Risk | Mitigation |
|---|---|
| Background sessions are a research preview; behaviour shifts between releases | minimum Claude Code 2.1.332, the version the spikes tested (a minimum, not a pin): older fails `doctor` and every verb exits 4; one adapter module (`launcher.py`) over `claude agents/attach/respawn` |
| A seat gets cmux control through a daemon started inside cmux | env guard on every plugin call + daemon check before staffing (§7.4); tab wrappers drop `CMUX_*`, and only `team view`/`team watch` call cmux (§7.6) |
| cmux CLI changes between releases (0.65 turned verbs into aliases, added custom titles and group keys) | one adapter (`cmux.py`), cmux 0.65.2 or later; JSON output only, parsed tolerantly; a listing without custom titles is unreadable, so nothing is acted on (§7.6) |
| Messages to a stopped seat | wake-on-send hook; a seat taken down with `team down` is not woken, and the send is denied "NOT delivered"; the mail log shows what was sent |
| Two jobs claim one name | Claude Code doesn't prevent it (a second `--bg --name N` keeps `N`), so the address splits: launch finds the job by exact name and recorded session id in `claude agents --json --all`, leaves a live one running and respawns a stopped one (§6); `doctor` flags `duplicate_name` |
| The daemon hands its starter's env, secrets included, to every seat | every plugin `claude` call starts from an allow-list plus `[claude] env_pass`; the daemon check warns on secret-shaped and unexpected names (§7.4) |
| Server-tuned peer limits tighten | board-centric work, batched envelopes; `doctor` shows refusals from the mail log |
| Transcripts deleted after `cleanupPeriodDays` (30) | knowledge lives in `kn.py`; `doctor` warns; reseat doesn't depend on old transcripts |
| A human typing in a seat while team mail arrives | native queueing at turn boundaries; protocol: direct intake → `fyi` |
| Undocumented socket injection tempting as a shortcut | not used; transport is `SendMessage` only |
| `team compact` relies on an undocumented path: a slash command (`/compact`) delivered as the prompt of `claude --bg --resume` (checked at zero tokens on 2.1.332) | M4's live test asserts the `compact_boundary`, with the ids and flags kept; `doctor`'s minimum-version check; when it fails, native auto-compaction and `reseat` still work (§7.5) |

## 13. Decisions

"Implemented in" names the code in plugin 0.2.0. Parts that are policy (followed by the members, not enforced in code) or still pending upstream are marked.

| # | Decision | Status | Implemented in |
|---|---|---|---|
| 1 | Members are Claude Code bg jobs; cmux is a view (`claude attach`), not the host | decided; implemented (M1) | `lib/claude_team/lifecycle.py` `staff`, `_launch_new`; `launcher.py` `LaunchSpec.argv` (`claude --bg`), `Claude.attach_argv` |
| 2 | Transport is native `SendMessage` + a wake-on-send hook; no plugin mailbox | decided; implemented (M1) | `hooks/hooks.json`; `lib/claude_team/hooks.py` `pre_send` → `lifecycle.py` `wake` |
| 3 | Core: copy pion's core, add `host = "claude"`; upstream later (human) | decided 2026-11-27; vendored (the upstream PR is not yet made) | `core/UPSTREAM`; `core/toolkit/bin/hostdata.py` `HOSTS` |
| 4 | No Claude cloud features (human) | decided 2026-11-27 | `lib/claude_team/lifecycle.py` `launch_settings` (`disableClaudeAiConnectors`, deny `mcp__claude_ai_*`) |
| 5 | Repository: public as `ddu4/digiteam`; the development history is in the private `ddu4/digiteam-private` (human) | decided 2026-11-29 | `.claude-plugin/plugin.json` `repository`; `README.md` "Install" |
| 6 | Seat suggestion is a core feature shared with pion and capsule-team (§8.1) (human) | decided 2026-11-27; in core, upstream pending | `core/scripts/seatmap.py`; `core/scripts/team_cli.py` `create map` |
| 7 | Seat interfaces (human): only `team.py` writes `team.local.json`, recorded ids are hints (§5); `.team/bin/team` is a shim to the plugin (§7.1); wake on send except after `team down`, denials say "NOT delivered" (§7.2); `team watch` reads `team status --json` (§7.6); `{{staff}}` takes `--assignment` (§8); minimum Claude Code 2.1.332 (§12) | decided 2026-11-27 | `lib/claude_team/core.py` `record_staff`; the shim `core/toolkit/claude/team` (written to `.team/bin/team`) execs `bin/team`; `lifecycle.py` `wake`; `cmux.py` `fetch_status`; `cli.py` `staff --assignment`; `launcher.py` `MIN_VERSION` |
| 8 | Env allow-list (human, E1): every plugin `claude` call starts from an allow-list plus `[claude] env_pass`; the daemon check refuses on terminal-control names and warns on secret-shaped ones (§7.4) | decided 2026-11-28 | `lib/claude_team/envguard.py` `claude_env`; `lifecycle.py` `daemon_check` |
| 9 | Revive (human, RT1): a removed member comes back only through an explicit, guarded `team up <m> --revive` (§7.5) | decided 2026-11-28 | `lib/claude_team/lifecycle.py` `_revive` |
| 10 | Plugin name `digiteam` (human): `claude-team` is a reserved plugin name; the `team` CLI keeps its name (the repo was renamed, decision 5) (§6, §9) | decided 2026-11-28 | `.claude-plugin/plugin.json` `name`; `lib/claude_team/config.py` `plugin_name` |
| 11 | Role rules travel in the card (human, D1): role agents are frontmatter only; `roles/` plus the card go in through `--append-system-prompt` (§6, §9) | decided 2026-11-28 | `agents/*.md`; `lib/claude_team/lifecycle.py` `role_rules` |
| 12 | A team behind a gateway sets `[claude] permission_mode` (human, D2): otherwise `staff`/`up`/`--revive` refuse and `doctor` fails; the launch pre-allows the team's own tools (§6) | decided 2026-11-28 | `lib/claude_team/lifecycle.py` `gateway_mode_problem`, `launch_settings` |
| 13 | Compaction before reseat (human): `[claude] autocompact`, and `team compact` (M4) on idle, warm seats; reseat a cold large seat, after a card/role/model/plugin change, or after 3 compactions. The supervisor runs `team compact` without asking; a reseat still needs the human (§7.5) | decided 2026-11-28; the reseat triggers and who compacts are policy, not enforced in code | `lib/claude_team/config.py` `parse_autocompact`; `lifecycle.py` `compact` (warm only unless `--cold`), `reseat` (`--yes`) |

## 14. Team for the build

Formed with capsule-team 0.4.0 in the Copilot app, in a local checkout of this repo; the supervisor ran in that
live checkout. Since 2026-11-29 (after 0.2.0) the team runs on digiteam itself (`host = "claude"`, every member a background session). The
split applies §8.1 by hand, so it doubles as that feature's first fixture (sizes are bytes / 4; the table is the
split as formed):

| Seat | Owns | Starting knowledge | Staffing | Why |
|---|---|---|---|---|
| supervisor | board, routing, approvals | this design (4k) | — | |
| `runtime` | the plugin skeleton (`.claude-plugin/`, `commands/`, `agents/`, `hooks/`, `bin/`), `lib/claude_team/` except the cmux modules, §11 spikes, M1, `reseat` | `research/claude-code.md` (12k), `research/spikes.md` (1k); pion's `launcher.ts`/`lifecycle.ts` as reference | active | Claude Code is closed source: its facts are one 12k doc plus binary probes. The seat runtime is the critical path. |
| `core` | `core/` (vendored), `host = "claude"`, Claude readers, kickoffs, Python tests, M3, M3s | pion `research/team-core.md` (14k), pion design §9 (~6k); core itself is 98k of code and 21k of templates, read selectively | active | The largest context, loosely coupled to runtime: the interface is `team.local.json` member fields (§5) and the CLI verbs in the host vocabulary (§8). |
| `cmux` | `lib/claude_team/{cmux,watch}.py`, `team view/watch`, `.cmux/` command, M2 | `research/cmux.md` (8k); pion `cmux-view.ts` (328 lines) and R-008 (pion design §6) | lazy | A separate tool and security model. Its checks need the human in a cmux tab. Staffed when M1 has `team status --json`, its only input. |
| `reviewer` | PR reviews, design answers | this design, the protocol | active | |
| `presenter` | design explainers, diagrams, the demo video of a team running in cmux | this design | active (human) | Onboarding sets up its toolchain (ffmpeg, Manim, optional TTS) and asks before installs. |

Sessions: the supervisor and every seat session run in the live checkout of this repo (branch workspace of the
app project); each feature is built in a task worktree in a sibling `<checkout>-worktrees/` folder
(`team.py worktree A-<id>`, draft PRs), never in the live checkout.

Not seats: Claude Desktop (no cloud features; the later MCP dashboard goes to `cmux`, which owns `status.json`),
ops (no running services). Contracts between seats: `team.local.json` member fields (core writes,
runtime reads), the `team status --json` schema (runtime writes, cmux reads), and the host vocabulary
(core's templates name runtime's CLI verbs).
