# Claude Code native multi-session / team primitives — evidence inventory

Research date: 2026-11-27. Target: **local Claude Code 2.1.252** (`~/.local/bin/claude` → `~/.local/share/claude/versions/2.1.252`, auto-updated from 2.1.251 on 2026-08-31).

**Labels**
- **[V-local]**: observed on this machine (`--help` output, `claude agents --json`, `claude daemon status`, the `~/.claude` listing, and how sessions behaved).
- **[V-doc]**: verified in current official docs at `https://code.claude.com/docs/en/<page>` (fetched today as `.md`).
- **[V-CL]**: verified in the official CHANGELOG (`https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md`; latest entry today is **2.1.332**). The version in brackets is when the change landed.
- **[INFERRED]**: my reasoning from the evidence. Not tested live.

> ⚠️ **Version skew.** The docs describe **2.1.332**. The local binary is **80 releases older**. Many doc details say "requires v2.1.2xx/3xx or later". Below, I mark features that are **newer than 2.1.252**. Several of them matter for persistent seats.
>
> ⚠️ **Local auth state [V-local]:** `claude auth status` → `{"loggedIn": false, "authMethod": "none"}`. `claude remote-control --help` → "You must be logged in to use Remote Control… only available with claude.ai subscriptions." Remote Control, cross-machine messaging, and channels (claude.ai/Console auth) need a login first.
>
> Live-session behavior was **not** tested: no interactive or `-p` session was started. A session would use tokens, and none is logged in anyway.

---

## 0. TL;DR

1. **The user is right: Claude Code has native cross-session messaging.** It is not experimental. [V-doc `cross-session-messaging`, V-CL 2.1.224, V-local]
   - In 2.1.224+, every local session (interactive, `claude -p`, or background) binds a per-session **inbox Unix socket**.
   - The model has two tools: **`ListAgents`** (also `/list-agents` and `/peers`) and **`SendMessage`**.
   - A message arriving **mid-turn** is read between tool calls. A message to an **idle** session **starts a new turn**.
   - Addressing is by session **name** (`--name` / `/rename`).
   - `notify_when_idle` (2.1.236+) gives a one-shot "tell me when X goes idle".
   - Messages are plain text, sender-attributed, and carry no user authority. Inbound policy is `crossSessionInbound: accept|hold|refuse`.
   - On 2.1.252 this works on all providers on the same machine (≥2.1.248). Cross-machine and cloud delivery need Remote Control and a claude.ai login.
2. **Claude Code has a native background-session manager.** [V-local `--help`, V-doc `agent-view`, research preview]
   - Commands: `claude --bg`, `claude agents [--json]`, `claude attach|logs|stop|respawn|rm <id>`, and hidden `claude daemon status|logs|stop|run`.
   - A **supervisor daemon** hosts named, long-lived sessions that survive terminal close and auto-update.
   - Unattached idle sessions are stopped after about 1h and come back from their transcript on attach, reply, or respawn.
   - This is the closest native match to "persistent seats".
3. **Agent teams** (`CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`) are still **experimental** in 2.1.252. They are **not** suitable for persistent seats. [V-doc]
   - There is one implicit team per session. `TeamCreate`/`TeamDelete` were **removed in 2.1.178**.
   - Teammates are tied to the lead's lifetime. `/resume` does not restore in-process teammates, and the team config is deleted at session end.
   - Teams cannot be nested, and the lead is fixed.
   - Display backends are `in-process | tmux | iterm2 | auto`. **cmux is not a native backend.** cmux ships its own `cmux claude-teams` tmux shim.
4. **Subagents** run in the background by default and can be **resumed and messaged via `SendMessage({to: agentId|name})`**. They live only inside their parent session, with transcripts under `~/.claude/projects/<proj>/<session>/subagents/`. `memory: user|project|local` gives a named agent persistent memory across sessions. [V-doc, V-local]
5. **Ways to push into a running session from outside:**
   - **Native and documented:**
     - Cross-session `SendMessage` (Claude→Claude).
     - A **script posting JSON lines to `$CLAUDE_CODE_MESSAGING_SOCKET`**. [V-doc]
     - **Plugin monitors / the `Monitor` tool**: each stdout line becomes a notification.
     - **`asyncRewake` hooks**: a background hook that exits 2 wakes an idle session.
     - **Channels**: an MCP server pushes `notifications/claude/channel`. Research preview, allowlisted, needs claude.ai or Console auth.
     - `-p --input-format stream-json` stdin and Agent SDK streaming input. Only the owning parent process can write to these.
   - **Not native:** a way for an arbitrary external program to write into *another* session's inbox. It looks technically possible via the socket path in `~/.claude/sessions/<pid>.json` [INFERRED, undocumented].
6. **Plugins** can ship skills, commands, agents, hooks, MCP servers, LSP, output styles, workflows, themes, **monitors**, **`bin/` executables on the Bash PATH**, **channels**, `userConfig`, and dependencies. Path variables are `${CLAUDE_PLUGIN_ROOT}`, `${CLAUDE_PLUGIN_DATA}` (persists across updates), and `${CLAUDE_PROJECT_DIR}`. [V-doc `plugins-reference`, V-CL]
7. **Recommendation:** build seats on **background sessions plus names plus cross-session messaging**, with a durable on-disk board and mailbox owned by the plugin. Do not build on agent teams. **Upgrade Claude Code**: 2.1.257, 2.1.285, and 2.1.290 fix or add seat-critical behavior (§6.4).

---

## 1. Agent teams / teammates

### 1.1 Status and gating in 2.1.252
- **Still experimental and disabled by default.** [V-doc `agent-teams`: "Agent teams are experimental and disabled by default."]
- **Enabled with the env var `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`.** [V-doc `agent-teams`]
- First released as a research preview in **2.1.32**. `TeammateIdle` and `TaskCompleted` hooks arrived in **2.1.33**. [V-CL]
- **`TeamCreate` / `TeamDelete` tools were REMOVED in 2.1.178** [V-CL]:
  > "every session now has one implicit team — spawn teammates directly with the Agent tool's `name` parameter… The `team_name` parameter on the Agent tool is still accepted but ignored."
- **How a team forms** [V-doc]: Claude calls the **Agent** tool with a `name` while teams are enabled, and the call is not a fork and does not pass `isolation`.
  - Claude may name subagents on its own, so teams can form unasked.
  - `-p` and SDK sessions never spawn teammates; named subagents there stay ordinary subagents.
- **Agent tool schema (2.1.252) [V-local]:**
  - `name` must match letters, digits, `_` or `-`, max 64 characters. The names `main` and `team-lead` are reserved.
  - `run_in_background` ("Agents run in the background by default").
  - `model` (alias) and `subagent_type`.

### 1.2 Spawning and display backends
- **`teammateMode` setting**, with choices `"auto" | "tmux" | "iterm2" | "in-process"` (default in-process). [V-doc]
  - `auto` uses split panes inside tmux or iTerm2 (with the `it2` CLI and the Python API enabled), and in-process otherwise.
  - `iterm2` was added in 2.1.186. [V-CL]
- **In-process teammates** run inside the lead's process.
  - You view and message them from the agent panel (↑/↓, Enter). `x` stops one and Ctrl+T toggles the task list.
- **Split-pane teammates** are separate `claude` processes started in tmux or iTerm2 panes.
- **cmux** is **not** a native backend. No doc page mentions it. [V-doc]
  - cmux supports teams on its own side through **`cmux claude-teams`**. It creates a **tmux shim**, sets `TMUX`/`TMUX_PANE`, prepends the shim to PATH, sets `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1` and teammate mode `auto`, and translates `split-window`, `send-keys`, and similar into cmux socket calls. [V-doc cmux.com/docs/agent-integrations/claude-code-teams]
  - Locally, `/Applications/cmux.app` **0.64.22** is installed, and its CLI lists `claude-teams [claude-args...]`. [V-local]
  - tmux is at `/opt/homebrew/bin/tmux`. `it2` is **not** installed. [V-local]

### 1.3 Messaging between teammates
- **Mechanism:** a file-based **mailbox** per agent at `~/.claude/teams/{team-name}/inboxes/{agent-name}.json`. [V-doc]
- "Sent" is reported only after the write succeeds (fixed in 2.1.224). [V-CL]
- **Delivery timing:**
  - Delivery is automatic: each session delivers mail **mid-turn** between steps, or **on idle**. [V-doc]
  - An idle teammate's final answer is sent to the lead in an **idle notification** (fixed in 2.1.251). [V-CL]
  - Messaging a stuck teammate wakes it to retry. [V-CL 2.1.198]
- **Addressing:** by teammate name. There is no broadcast: you send one message per recipient. [V-doc]
- **Structured protocol messages:** `shutdown_request`, plan approval request and response, and idle notices. They stay inside a team and cannot cross sessions. [V-doc]
- **Shared task list:** `~/.claude/tasks/{team-name}/` holds `N.json` files, with file locking for claiming. [V-doc]
  - The team name is `session-<first 8 chars of lead session id>`.
  - The team config `~/.claude/teams/{team}/config.json` holds a `members` array (name, agent ID, agent type; the lead is `team-lead`), session IDs, and tmux pane IDs. It is **runtime state, not user config**.
  - The team config is **deleted at session end**. The task dir is kept until `cleanupPeriodDays`.
- **Hooks:** `TeammateIdle` (exit 2 keeps the teammate working; `{"continue":false}` stops it), `TaskCreated`, and `TaskCompleted`. [V-doc]

### 1.4 Lifecycle, identity, configuration
| Question | Answer | Evidence |
|---|---|---|
| Teammates persist across lead restarts? | **No.** In-process teammates die with the lead. `/resume` and `/rewind` don't restore them. The team config is removed at session end. Split-pane teammates that outlive the lead have their asks refused (2.1.323+). | V-doc limitations; V-CL 2.1.323 |
| Resume by session id? | **No** for teammates. Within the *same running* lead session, messaging a stopped in-process teammate brings it back with its saved conversation. | V-doc |
| Named? | **Yes**. The lead assigns names; tell it what to call each one. | V-doc |
| Own model? | **Yes**. Order: spawn prompt → agent definition `model` → `CLAUDE_CODE_SUBAGENT_MODEL` → lead's model. `teammateDefaultModel` was removed in 2.1.234. | V-doc, V-CL |
| Own system prompt / agent def? | **Yes**, via a subagent definition (project, user, managed, or plugin). | V-doc |
| Own permission mode at spawn? | **No**. A teammate starts in the lead's mode. | V-doc |
| One team per session; nested teams? | One team per session, **no nesting**, lead is fixed. | V-doc |
| Works in `-p`/SDK? | **No** (no teammates). | V-doc |

Details of the agent-definition support:
- `tools` and `model` apply in both display modes.
- `disallowedTools`, `effort`, and the body apply to in-process teammates. The body is **appended** for in-process and **replaces** the system prompt for split-pane.
- `mcpServers` applies to split-pane teammates only.
- `skills` is ignored.
- Before 2.1.288, plugin-defined agents spawned by name ignored their own prompt and tools [V-CL 2.1.288 fix], so on 2.1.252 plugin agent definitions may not fully apply to teammates. [INFERRED]

Other limitations [V-doc]:
- Task status can lag.
- Shutdown is slow.
- Teammates can't run background subagents.
- Permission prompts bubble up to the lead.

---

## 2. Subagents (Agent tool, `.claude/agents/*.md`)

- **Scopes, in priority order:** managed → `--agents` JSON → `.claude/agents/` (walks up the tree) → `~/.claude/agents/` → plugin `agents/`, namespaced `plugin:sub:name`. [V-doc]
  - Files are hot-reloaded.
- **Frontmatter:** `name`, `description`, `tools`, `disallowedTools`, `model`, `permissionMode`, `maxTurns`, `skills`, `mcpServers`, `hooks`, `memory`, `background`, `effort`, `isolation: worktree`, `color`, `initialPrompt`, `experimental.cacheTtl`. [V-doc]
  - `omitClaudeMd` (2.1.271) and `autoCompactWindow` (2.1.296) are **newer than 2.1.252**.
  - **Plugin agents ignore `hooks`, `mcpServers`, `permissionMode`, and `initialPrompt`.**
- **Background by default:** "non-teammate agent spawns in interactive sessions now run in the background by default." [V-CL 2.1.232, V-doc]
  - Results arrive as a completion notification in a later turn.
  - The concurrency limit is 20. [V-doc]
- **Resumable and messageable after creation:**
  - In 2.1.77 the Agent tool lost its `resume` param. **"use `SendMessage({to: agentId})` to continue a previously spawned agent"**, and "SendMessage now auto-resumes stopped agents in the background". [V-CL 2.1.77]
  - `SendMessage` to subagents doesn't need agent teams. [V-doc]
  - A running subagent treats messages from its launcher as mid-task direction. [V-doc]
  - A resumed subagent keeps its full history.
  - A subagent that hits `maxTurns` returns partial output and can be continued. [V-CL 2.1.246]
- **Names:** with teams on, a named subagent from the main conversation **becomes a teammate**. With `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=0`, names still work as `SendMessage` addresses. [V-doc]
  - Names surviving a restart (via `agent-<id>.meta.json`) only arrived in **2.1.299**. On 2.1.252, address by agent ID after a restart. [V-doc]
- **Persistence:**
  - Transcripts are at `~/.claude/projects/<proj>/<sessionId>/subagents/agent-<agentId>.jsonl` plus `agent-<agentId>.meta.json`.
  - Locally the meta keys are `agentType, description, toolUseId, spawnDepth, model`. [V-local]
  - They persist only **within the parent session**; resume the parent to resume them. Retention is 30 days (`cleanupPeriodDays`).
  - **A subagent has no independent existence or socket.** It dies with the parent process. [V-doc, INFERRED]
- **`memory: user|project|local`** gives each named agent a persistent directory. [V-doc]
  - Locations: `~/.claude/agent-memory/<name>/`, `.claude/agent-memory/<name>/`, or `.claude/agent-memory-local/<name>/`.
  - The first 200 lines or 25 KB of `MEMORY.md` is injected, and Read/Write/Edit are auto-enabled.
  - It works when the agent is the **main session agent via `--agent`** too.
- **`--agent <name>`** runs the whole session as that agent, with its tools, model, and system prompt. A non-empty prompt **replaces** the default system prompt. [V-doc]
  - The choice persists on resume.
  - `initialPrompt` auto-submits on start, except for plugin agents.
  - The system prompt is snapshotted on the first request and reused on resume until compaction. [V-doc `cli-reference`]
- **Forks:** `subagent_type: "fork"` and `/subtask`. Fork mode is on by default since 2.1.232. [V-CL]

---

## 3. Session primitives

### 3.1 CLI flags (all from `claude --help` on 2.1.252) [V-local]
| Flag | What it does |
|---|---|
| `--session-id <uuid>` | Use a specific session ID (must be a valid UUID). |
| `-r/--resume [id\|name\|path]`, `-c/--continue`, `--fork-session`, `--from-pr` | Resume, continue, or fork a conversation. |
| `-n/--name <name>` | Display name, "shown in the prompt box, /resume picker, and terminal title". Also the **cross-session address**. `/rename` changes it. Names are resume handles: `claude --resume <name>`. [V-doc `sessions`] |
| `--agent <agent>`, `--agents <json>` | Run as an agent, or define agents inline. |
| `--append-system-prompt`, `--system-prompt` | Add to or replace the system prompt. |
| `-p/--print` | Non-interactive. Pair with `--input-format stream-json` ("realtime streaming input"), `--output-format stream-json`, `--replay-user-messages`, `--include-hook-events`, `--include-partial-messages`, `--forward-subagent-text`, `--no-session-persistence`, `--max-budget-usd`, `--json-schema`. |
| `--bg/--background` | "Start the session in the background and return immediately. Prints the id that `claude attach`, `logs`, `stop` and `rm` take; `claude agents` lists them." |
| `--remote-control [name]`, `--remote-control-session-name-prefix` | Enable Remote Control. Requires a claude.ai login; not logged in locally. |
| `--cloud`, `--teleport`, `--environment` | Cloud sessions. |
| `-w/--worktree [name]`, `--tmux` | Worktree session; `--tmux` "Uses iTerm2 native panes when available; use --tmux=classic". |
| `--plugin-dir`, `--plugin-url` | Per-session plugin loading. |
| `--settings <file-or-json>`, `--setting-sources`, `--mcp-config`, `--strict-mcp-config` | Settings and MCP config. |
| `--permission-mode`, `--effort`, `--model`, `--fallback-model` | Mode, effort, model. |
| `--bare`, `--safe-mode`, `--restricted` | Bare mode does **not** bind the messaging socket [V-doc]. |
| `--brief` | Enables the `SendUserMessage` tool. |

### 3.2 Subcommands (2.1.252) [V-local `claude <cmd> --help`]
- `agents [--json] [--all] [--cwd] [--model] [--agent] [--permission-mode] [--effort] [--settings] [--plugin-dir] [--mcp-config] [--add-dir] [--restricted]` — the agent view.
  - `--json` prints active sessions (interactive and background) for scripting. Locally it returned `[]`.
- `attach <id>`, `logs <id>`, `stop|kill <id>`, `respawn <id>|--all`, `rm <id>`.
- **Hidden `claude daemon`** (`run | status | logs | uninstall | stop [--any] [--keep-workers]`): "Service install is disabled in this version — the daemon runs on demand and exits when the last client disconnects."
  - Local `claude daemon status` → `not running`, sock dir `/tmp/cc-daemon-501/08983446`, `roster.json: absent`.
- Also `mcp` (including `mcp serve`), `plugin` (`init|validate|eval|details|tag|install|…`), `project purge`, `auth`, `auto-mode`, `import`, `ultrareview`, `gateway`, `doctor`, `update`.
- **`claude remote-control`** exists, but it is hidden from the top-level command list and needs a claude.ai login (see the error above).

### 3.3 Background sessions / agent view (research preview) [V-doc `agent-view`, V-CL]
- **Supervisor process** hosts background jobs.
  - Each job is a full interactive Claude Code process in a PTY with a short id. It keeps running with no terminal and through auto-updates and supervisor restarts, and survives sleep.
  - Unattached sessions that are finished or waiting are **stopped after ~1 hour**. The conversation stays on disk, and attaching, replying, or `claude respawn` resumes it.
  - **Pinning (Ctrl+T in agent view) keeps the process running.** `claude --help` lists no pin flag. [V-local]
- **State on disk** (not a stable interface; use `claude agents --json`):
  - `~/.claude/jobs/<id>/state.json` and `tmp/`
  - `~/.claude/daemon/roster.json`
  - `~/.claude/daemon.log`
  - Each job gets `CLAUDE_JOB_DIR`.
- **`claude agents --json` fields:** `cwd`, `kind`, `startedAt`, `id`, `state` (`working|blocked|done|failed|stopped`), `pid`, `status` (`busy|waiting|idle`), `waitingFor`, `sessionId`, `name`.
- **Ways in:**
  - `claude --bg [--name N] [--agent A] "prompt"` (the prompt is positional; `--bg` with `-p` is rejected).
  - `/bg` or `/background` (move the current session to background).
  - `/fork` (copy into a new background session; 2.1.212).
  - `/resume` inside the agent view.
- **Messages to background jobs:**
  - From a human: the agent-view peek reply or `claude attach`.
  - From Claude: cross-session `SendMessage`. Background sessions bind an inbox socket and appear in `ListAgents`.
- **Isolation:** dispatched background sessions move into `.claude/worktrees/<…>` before editing (`worktree.bgIsolation: "none"` turns this off).
- **Version caveats relevant to 2.1.252** [V-CL]:
  - `claude --resume <id> --bg` **silently started a copy under a new ID** until **2.1.257**.
  - `claude --resume <running bg session> "prompt"`, which sends a prompt into the running job, arrived in **2.1.285**. In 2.1.252 it is refused and prints the `claude attach <id>` command (2.1.251).
  - `claude attach/logs <name>` by name arrived in **2.1.290**.
  - 2.1.202 fixed `/rename` on background sessions being reverted on job restart.

### 3.4 Resuming, concurrency, naming [V-doc `sessions`]
- `claude --resume <name|id|path>` works across projects (by ID) or across the repo and its worktrees (by name).
- **Two processes resuming the same session both write one transcript, and later resumes can lose messages.** Use `--fork-session` to keep both.
- `SessionStart` hooks can set the session title via `hookSpecificOutput.sessionTitle` (2.1.152). [V-CL]
- Un-named sessions get a default display name like `my-app-3f`. This is **not** a resume handle.
- `claude -p --resume <id> "q" --output-format json` asks an existing (non-running) session a question.

### 3.5 Headless long-lived sessions [V-doc `headless`, `cli-reference`, `agent-sdk/streaming-vs-single-mode`]
- `claude -p --input-format stream-json --output-format stream-json --verbose [--replay-user-messages]` keeps one process open. The parent writes `{"type":"user","message":{...}}` lines to stdin at any time.
  - A message sent during tool calls is handled after them.
  - `--max-turns` resets per queued message.
- **`-p` sessions bind the inbox socket**, so a long-running `-p` worker can receive cross-session messages. Start it with `--settings '{"crossSessionInbound":"accept"}'` for unattended accept. [V-doc]
- In `-p`, **plugin monitors don't start**, teammates aren't spawned, `--dangerously-load-development-channels` is ignored, and async hooks are killed at teardown. [V-doc]
- Agent SDK (TS `query()` with an async-generator prompt; Python `ClaudeSDKClient`) gives streaming input, interrupts, and model or permission switching mid-session. [V-doc]

### 3.6 `/desktop`, `/remote-control`, `/btw`, others [V-doc `commands`]
- `/desktop` (alias `/app`) continues the session in the Desktop app (macOS or x64 Windows, subscription).
- `/remote-control` (`/rc`) exposes the session to claude.ai and mobile.
- `/list-agents` = `/peers`.
- `/rename`, `/color`, `/fork`, `/subtask`, `/tasks`, `/loop`, `/goal`, `/stop`, `/background`.
- `/team-onboarding` is unrelated to agent teams.

---

## 4. Injecting messages into an already-running session — full matrix

| # | Mechanism | Who can send | Target | Arrives when | Wakes an idle session? | Status in 2.1.252 |
|---|---|---|---|---|---|---|
| 1 | **Cross-session `SendMessage`** (Claude tool) | The Claude model in session A | Any **live** local session B with an inbox socket (interactive, `-p`, background), addressed by **name** (or a short ref when ambiguous) | **Between tool calls** if B is mid-turn; **new turn** if B is idle | **Yes** | [V-doc][V-CL 2.1.224+]. Same machine on any provider ≥2.1.248. Cross-machine via Remote Control (claude.ai). |
| 2 | **`notify_when_idle`** on `SendMessage` | Main conversation of A | Local session B | One notice when B next goes idle or exits; 12h expiry | Yes (starts a turn in A if A is idle) | [V-CL 2.1.236], macOS/Linux |
| 3 | **Script / hook / Bash → own `$CLAUDE_CODE_MESSAGING_SOCKET`** | Child processes of session B | B itself | Same path as #1 (inbound controls; own-child messages auto-delivered) | **Yes** [INFERRED: same peer path] | [V-doc: "when you want a script or hook to post into a session"]. Wire format from a 2.1.252 debug string [V-local] (see below). The connection closes if no complete line arrives within 30 s. |
| 4 | **External process → *another* session's socket** | Any process of the same OS user | Any live session, using `messagingSocketPath` from `~/.claude/sessions/<pid>.json` | Same as #1 | Probably | **[INFERRED, undocumented]**. The socket path is user-restricted and auth is optional on macOS. Treated as a peer message that asserts no permission class, so it is delivered unless the receiver bypasses permissions (then held). Not a stable interface. Needs a spike. |
| 5 | **Agent-team mailbox** | Lead or teammates (`SendMessage` within the team) | A teammate in the same team | InboxPoller: mid-turn or on idle | Yes | Experimental; team-scoped only |
| 6 | **Plugin monitor / `Monitor` tool** | A long-running shell command started by the session | That session | Each stdout line becomes a notification "so Claude can react… without being asked" | Yes in practice [INFERRED from "react while you're away"-style docs and background task notifications] | [V-CL 2.1.98 Monitor, 2.1.105 plugin monitors]. **Not in `-p`.** Not restored on `--resume`. Stops when the process stops (e.g. idle background job reaped). On Bedrock/Vertex or with telemetry off, monitors need ≥2.1.310. |
| 7 | **`asyncRewake` command hook** | A hook process started by a hook event | That session | When the hook exits with **2**, stderr (or stdout) is injected as a system reminder | **Yes**: "wakes Claude immediately even when the session is idle" | [V-doc hooks]. One-shot per hook run; re-arm on the next event. |
| 8 | **`async: true` hook** | Hook process | That session | `additionalContext` or `systemMessage` on the **next turn** | **No** (waits for the next user interaction) | [V-doc] |
| 9 | **Stop / SubagentStop / TeammateIdle hooks** (`decision: block`, exit 2) | Sync hook | That session | At end of turn: forces Claude to continue with your reason | N/A (fires at turn end) | [V-doc] |
| 10 | **UserPromptSubmit / SessionStart hooks** | Sync hook | That session | Add `additionalContext` at prompt submit or session start | No | [V-doc] |
| 11 | **Channels** (MCP `notifications/claude/channel`) | Any external system via your local MCP server | Sessions started with `--channels plugin:x@m` / `server:x` | Queued; delivered in order; batched if busy, as `<channel source=… meta…>` | Yes (that is their purpose) | [V-doc]. **Research preview.** Needs claude.ai or Console auth; not Bedrock/Vertex/Foundry. Only allowlisted plugins; **custom channels need `--dangerously-load-development-channels`**, which shows an interactive confirmation and is **ignored in `-p`/SDK**. Org gate `channelsEnabled`. |
| 12 | **stream-json stdin** (`-p --input-format stream-json`) / **Agent SDK streaming input** | Only the parent process that owns stdin / the SDK client | That headless session | Mid-turn messages are processed after the current tool calls, otherwise a new turn | Yes | [V-doc] |
| 13 | **Agent-view peek reply / `claude attach` / typing** | A human | Background job | Queued like typed input | Yes | [V-doc] |
| 14 | **`claude --resume <bg-session> "prompt"`** | Shell | Running background session | Next turn | Yes | **≥2.1.285 only**. Refused on 2.1.252. [V-CL/V-doc] |
| 15 | **`claude -p --resume <id> "prompt"`** on a session another process has open | Shell | (Same transcript) | Separate process; **both write one transcript**, so it is unsafe | n/a | [V-doc warning] |
| 16 | **Remote Control** | claude.ai / mobile | Local session with RC on | Like typed input | Yes | Needs a claude.ai login (none locally) |

- The socket lives in a per-user directory, with fallback `/tmp/cc-socks-<uid>`. `/status` shows it under "Peer address".

**Inbound controls and limits for #1–#4 [V-doc]:**
- `crossSessionInbound`: `accept | hold | refuse`, with a per-scope precedence.
- **When unset**, the default rule is:
  - Messages to prompting sessions are delivered, except from senders that bypass permissions, which are held.
  - Messages to **bypass-permission sessions are held** unless the sender also bypasses.
  - Held messages raise an approval dialog with a 5-minute `dialogExpiry`. Background sessions with no terminal keep the dialog open. At most 100 messages are held.
- **Size and rate limits:**
  - About 1M characters per message.
  - Burst refusal at the sender.
  - Per-sender rate limiting and dedup.
  - **At most 50 accepted messages queued** in the receiver.
- **A runaway-loop brake:** "`Not delivered: this session keeps answering other sessions`" — **a human must type a prompt to resume sending**. Long reply chains can be cut off.
- **Security semantics:** a message is "from another Claude session, not from you". It can't approve prompts or change config, and slash commands in it are not executed.
- To disable: deny `SendMessage` / `ListAgents`, or set `refuse`.

---

## 5. Hooks in 2.1.252

**Hook events:** the official hooks reference lists them [V-doc `hooks`]. This design uses `PreToolUse`, `PostToolUse` and `SessionStart`; agent teams add `TeammateIdle`, `TaskCreated` and `TaskCompleted`.

**Handler types:** `command` (exec form via `args`, or shell form), `http`, `mcp_tool`, `prompt`, `agent` (experimental). [V-doc]
- Command hooks support **`async`** and **`asyncRewake`**.
- `if` filters use permission-rule syntax.
- `once` applies to skill hooks only.

**Session-relevant details:**
- `SessionStart` matchers are `startup|resume|clear|compact`. Hooks can set `sessionTitle` and add context.
- `Notification` includes the agent-view types `agent_needs_input` and `agent_completed`. [V-doc]
- `CLAUDE_CODE_SESSION_ID` is exported to Bash, hooks, and stdio MCP servers (2.1.132/2.1.154). [V-CL]
- `CLAUDE_CODE_MESSAGING_SOCKET` and `CLAUDE_CODE_MESSAGING_TOKEN` are exported to hooks and Bash. In a session that starts with messaging on, they are set before any hook, including `SessionStart`. [V-doc]
- `CLAUDE_CODE_REMOTE`, `CLAUDE_CODE_BRIDGE_SESSION_ID`, and `CLAUDE_JOB_DIR` (background jobs) are also exported.

---

## 6. Plugin system (what a plugin can ship) [V-doc `plugins-reference`, `plugins/components`]

### 6.1 `plugin.json` fields
| Field | Notes |
|---|---|
| `name` | Required. |
| Metadata | `displayName`, `version`, `description`, `author`, `homepage`, `repository`, `license`, `keywords`, `metadata`. |
| Directory-listing fields | `icon`, `documentationUrl`, `supportUrl`, `privacyPolicyUrl`, `termsOfServiceUrl`. |
| `defaultEnabled` | |
| `engines.claude-code` | Semver range. **Read only by ≥2.1.323.** |
| `dependencies` | Other plugins. |
| `network.hosts` | Informational. **≥2.1.328.** |
| `userConfig` | Prompted at enable. `sensitive` values go to the keychain. Exposed as `${user_config.KEY}` / `CLAUDE_PLUGIN_OPTION_<KEY>`. |
| `channels` | Each entry bound to one of the plugin's MCP servers. |
| `skills`, `commands`, `agents`, `hooks`, `mcpServers`, `lspServers`, `outputStyles`, `workflows` | Component paths. |
| `experimental.{themes, monitors, evals}` | |
| `types` | For mods, which are **2.1.287+, not available on 2.1.252**. |

### 6.2 Default layout
```
.claude-plugin/plugin.json
skills/<n>/SKILL.md
commands/
agents/                 (subfolders become part of the name)
hooks/hooks.json
monitors/monitors.json
.mcp.json
.lsp.json
output-styles/
workflows/
themes/
bin/
```
- **`bin/`** executables are on the **Bash tool's PATH** (2.1.91). [V-CL]
- A root `CLAUDE.md` is **not** loaded. Put instructions in skills.
- `settings.json` "for default configuration" exists per [V-CL 2.1.49], but its supported keys aren't documented in current pages. [INFERRED: limited]

### 6.3 Variables and monitors
**Path variables:**
- `${CLAUDE_PLUGIN_ROOT}` is the version-specific install dir. Don't write state there.
- `${CLAUDE_PLUGIN_DATA}` is `~/.claude/plugins/data/<id>/`. It **persists across updates** and is deleted on the last uninstall unless `--keep-data` (2.1.78).
- `${CLAUDE_PROJECT_DIR}` is the project root.
- These are exported to hook commands, stdio MCP servers, and LSP servers. They are **not** exported to Bash-tool commands or to monitor processes (monitors get them substituted inline).
- Locally, `~/.claude/plugins/data/` already has dirs such as `superpowers-claude-plugins-official` and `capsule-capsule`. [V-local]

**Monitors** (`name`, `command`, `description`, `when: "always" | "on-skill-invoke:<skill>"`):
- A monitor is a persistent background shell command. **Each output line reaches Claude as a notification.**
- It runs with full user permissions, outside the sandbox.
- It does **not** start in `-p` and can't use `${user_config.*}`.

**Agents shipped by plugins** can't use `hooks`, `mcpServers`, `permissionMode`, or `initialPrompt`. Ship hooks and MCP at the plugin level instead.

### 6.4 Versions that matter (≤2.1.252 vs newer)
**Present in 2.1.252:**
- Monitors (2.1.105)
- `bin/` (2.1.91)
- `CLAUDE_PLUGIN_DATA` (2.1.78)
- `userConfig`
- Channels plugin wiring (2.1.81/84)
- `claude plugin init|validate|eval|tag|details`

**Newer than 2.1.252:**
- `engines` (2.1.323)
- Mods / `agent.spawn` / `turn.start` mod hooks (2.1.287–2.1.299)
- Plugin agents honored for teammates (2.1.288)
- Monitors on non-first-party providers (2.1.310)

---

## 7. Other 2.1.x features relevant to "persistent named team members"

- **Names everywhere.**
  - `--name` and `/rename` set the session name, which is the resume handle, the `SendMessage` address, and the agent-view row label. [V-doc]
  - Generated titles also resolve on resume. `SessionStart` can set the title.
  - `/color` sets a per-session color.
- **`--agent` + `memory:`** gives a seat a stable role prompt, tool set, and model, plus a persistent memory dir per agent name. [V-doc]
- **Auto memory** lives per project at `~/.claude/projects/<proj>/memory/`. It is not swept by retention. [V-doc]
  - Local projects have `memory/` dirs. [V-local]
- **`CLAUDE_CONFIG_DIR` + `CLAUDE_CODE_PROJECT_DIR_NAME`** (2.1.234) let a host isolate state per tenant or seat. Caveat: a separate config dir also isolates the supervisor, the session registry, and (likely) messaging discovery. [V-doc, INFERRED]
- **Worktrees:**
  - `-w/--worktree [name]`, `--tmux`.
  - `isolation: worktree` for subagents.
  - Background jobs auto-isolate into `.claude/worktrees/`.
  - `EnterWorktree` / `ExitWorktree` tools; `WorktreeCreate` / `WorktreeRemove` hooks.
- **Scheduling:**
  - `/loop` (fixed or self-paced via `ScheduleWakeup`).
  - `CronCreate/CronList/CronDelete` session-scoped tasks are restored on `--resume`. **Recurring tasks expire after 7 days on 2.1.252** (30 days from 2.1.330).
  - Durable scheduling = cloud routines (`RemoteTrigger`, `/schedule`) or Desktop scheduled tasks. [V-doc, V-CL]
- **Task tools:** `TaskCreate/TaskGet/TaskList/TaskUpdate/TaskStop`.
  - Session task lists live in `~/.claude/tasks/<listId>/N.json`.
  - Local schema keys: `id, subject, description, activeForm, status, blocks, blockedBy` + `.lock`. [V-local]
- **Dynamic workflows** (`Workflow` tool, `/workflows`, 2.1.154) are script-orchestrated fan-out of subagents. They don't give persistent identities. [V-CL]
- **`--brief`** enables the `SendUserMessage` tool. [V-local `--help`]
- **Projects** (claude.ai/code and Desktop, public beta) are Anthropic's own "supervisor conversation + parallel threads" product. Threads are mostly cloud sessions; local threads go via Remote Control. Not available on Team/Enterprise yet, and not a CLI/plugin primitive. [V-doc `claude-projects`]
- **Retention risk:** transcripts (including subagent transcripts) are deleted after **`cleanupPeriodDays` (default 30)**. Seats that must live for weeks need a higher value, or must keep their own durable state. [V-doc]
- **Prompt cache:** an in-process teammate's or subagent's cache TTL defaults to 5 minutes (`subagentPromptCacheTtl: 1h` to extend). Seats resumed after hours pay a full cache write each time. [V-doc, INFERRED cost note]

---

## 8. Local `~/.claude` inventory (structure only) [V-local]

| Path | Observed | Format / meaning |
|---|---|---|
| `settings.json` | keys: `enabledPlugins, extraKnownMarketplaces, theme` | No `env`, so agent teams are off and `crossSessionInbound` is unset. |
| `projects/<slug>/<sessionId>.jsonl` | 46 project dirs, ~900 jsonl | Entry `type`s: `user, assistant, attachment, queue-operation, last-prompt`. Message keys: `uuid, parentUuid, sessionId, cwd, gitBranch, version, entrypoint, permissionMode, promptId, promptSource, isSidechain, message, toolUseResult, timestamp, …`. Internal format that changes between versions. |
| `projects/<slug>/<sessionId>/subagents/agent-<id>.jsonl` + `.meta.json` | present | Meta keys: `agentType, description, toolUseId, spawnDepth, model`. |
| `projects/<slug>/memory/` | present (empty) | Auto memory. |
| `sessions/` | two `<pid>.<sha256>.key` files (108 B) | Session registry dir. Live sessions write `<pid>.json` there. `.key` files are most likely inbox auth keys [INFERRED]. |
| `session-env/` | 60 per-session dirs (empty) | Per-session env metadata. |
| `tasks/<uuid>/N.json` + `.lock` | one list (18 tasks) | Task tools. |
| `teams/`, `jobs/`, `daemon/`, `agent-memory/` | **absent** | Never used on this machine. |
| `plugins/` | `installed_plugins.json` lists github, frontend-design, superpowers, skill-creator, explanatory-output-style (claude-plugins-official), `lyra@lyra`, `capsule@capsule`; plus `data/`, `cache/`, `marketplaces/` | |
| Other | `capsule/`, `file-history/`, `paste-cache/`, `shell-snapshots/`, `history.jsonl`, `backups/`, `telemetry/`, `state/`, `skills/` | |

---

## 9. Implications for a persistent-seat team plugin

### 9.1 What native Claude Code gives us (build on these)
1. **Seats = named background sessions** (`claude --bg --name <seat> [--agent <seat-role>] "<bootstrap>"`).
   - They survive terminal close, auto-update, and supervisor restart, and are listed by `claude agents --json`, which we poll for state.
   - They are resumed from their transcript on `claude attach`, `claude respawn`, or a reply.
   - Each has `CLAUDE_JOB_DIR` scratch space.
   - The alternative for headless control is a plugin-run `claude -p --input-format stream-json --name <seat> --resume <id>` worker process per seat, which gives full stdin control (see 9.3).
2. **Seat identity** = session **name**, a role **agent definition** (`--agent`, system prompt, tools, model, effort), and **`memory: project|local`** (persistent `MEMORY.md` per role name).
   - Add a plugin-owned seat registry in `${CLAUDE_PLUGIN_DATA}` or `.claude/team/`: seat → sessionId, job id, role, status.
3. **Messaging = native cross-session `SendMessage` / `ListAgents`.**
   - The supervisor and seats address each other by name.
   - Idle seats are woken automatically, and busy seats read messages between tool calls.
   - `notify_when_idle` replaces polling for "tell me when X is done".
   - The receiving model is told the sender. Sender identity is unforgeable by content.
4. **Programmatic injection from plugin code** = post JSON lines to `$CLAUDE_CODE_MESSAGING_SOCKET`. This is documented for a session's own hooks and Bash. Pair it with:
   - **Plugin monitors**: tail a seat inbox file or board feed, one line per event.
   - **`asyncRewake` hooks**: e.g. an async Stop/SessionStart hook that blocks until the seat's inbox file changes, then exits 2 with the message. This wakes an idle seat, and the hook re-arms on the next Stop.
   - This gives a **durable mailbox on disk**, plus native wake-ups.
5. **Board** = plugin-owned files (JSON/JSONL under the repo or `${CLAUDE_PLUGIN_DATA}`), driven by `bin/` CLIs on the Bash PATH (e.g. `team post`, `team board`, `team claim`). Lifecycle hooks enforce gates: `Stop`, `TaskCompleted`, `TeammateIdle`-style quality checks, `SessionStart` to re-hydrate the seat ("you are seat X; unread mail: …").
6. **Supervisor UX:** `claude agents` (agent view) already gives a human dashboard: peek, reply, attach, pin (Ctrl+T keeps the seat's process alive), rename, and filter by agent `a:<seat-role>`. `Notification` hooks fire `agent_needs_input` / `agent_completed`.

### 9.2 Gaps / risks to design around
1. **Messages to a non-running seat are not queued by Claude Code.**
   - `SendMessage` reaches only *live* sessions with a bound socket.
   - The supervisor stops idle unattached background seats after ~1h unless pinned, and there is no CLI to pin.
   - ⇒ The plugin needs its **own durable mailbox**, plus a "wake" step (`claude respawn <id>` / `claude attach`, or on ≥2.1.285 `claude --resume <seat> "you have mail"`) before or after delivery.
2. **No supported API for an external program to message an arbitrary session.**
   - Same-OS-user socket posting via `~/.claude/sessions/<pid>.json` → `messagingSocketPath` probably works, but it is undocumented and unstable [INFERRED].
   - Prefer: Claude→Claude `SendMessage`; own-socket posts from the seat's own hooks, monitors, or bin tools; or a per-seat `-p` stream-json worker owned by the plugin.
3. **Loop and volume brakes.**
   - At most 50 queued messages per receiver, per-sender rate limits, and burst refusal.
   - "keeps answering other sessions" pauses sending **until a human types a prompt**.
   - Autonomous many-hour chatter between seats can stall; batch messages and route through the board.
4. **Permission-mode interplay.**
   - With `crossSessionInbound` unset, messages to bypass-permission seats are **held** for human approval.
   - Launch seats with `--settings '{"crossSessionInbound":"accept"}'`, or set it in seat settings.
   - Background seats need the bypass disclaimer accepted in `~/.claude/settings.json` if run in `bypassPermissions`.
5. **Agent teams are the wrong base for persistence.** They are experimental, the team lives for one lead session, in-process teammates aren't resumable, there is one team per session, and nesting is impossible. If used at all, use them for short-lived intra-seat fan-out, and note that teammates can't spawn background subagents. On 2.1.252, plugin agent definitions may not fully apply to teammates (fixed in 2.1.288).
6. **2.1.252-specific bugs or missing features** (strong reason to require a newer version):
   - `--resume <id> --bg` forks a copy under a new id (fixed **2.1.257**).
   - No prompt-into-running-bg-session via `--resume` (**2.1.285**).
   - No `attach/logs <name>` (**2.1.290**).
   - Subagent names don't survive restart (**2.1.299**).
   - The agent-teams task list is empty after `--resume` (**2.1.311**).
   - Recurring cron expires after **7 days** (30 from **2.1.330**).
   - No `engines` gate (**2.1.323**).
   - No mods.
   - **Upgrade to ≥2.1.300+ (ideally the latest, 2.1.332)** before relying on resume-in-place and name addressing.
7. **Retention.** Transcripts and subagent transcripts are deleted after 30 days by default. Seats meant to live longer need `cleanupPeriodDays` raised, and/or the plugin should treat transcripts as cache and keep canonical seat state (role, memory, notes, board) in files.
8. **Context growth.** A long-lived seat will auto-compact. Its identity must be re-injected durably (agent system prompt, which persists across compaction since it is re-recorded, `MEMORY.md`, `SessionStart` `compact` matcher context).
9. **Concurrency hazard.** Never let two processes resume the same seat session at the same time; both write one transcript. The plugin must hold a per-seat lock and use the job's `claude attach` rather than `--resume` while the job runs.
10. **Channels** are attractive for external → seat push, but in 2.1.252 they are a research preview:
    - Custom channels need `--dangerously-load-development-channels`, which shows an interactive confirmation dialog at each launch and is ignored in `-p`.
    - They need claude.ai or Console auth, and are unavailable on Bedrock/Vertex/Foundry.
    - Not suitable as the primary bus. Possibly useful for a human chat bridge to the supervisor.
11. **Auth.** This machine currently has **no login**. Remote Control (cross-machine seats, cloud sessions in `ListAgents`) and channels need claude.ai or Console auth. Same-machine messaging and background sessions work with any provider, including API key.
12. **Terminal UI:** cmux is not native. For visible per-seat panes, launch seats in tmux/cmux panes yourself (`cmux` socket API, `tmux new-window 'claude --resume <seat>'`), or rely on the agent view. `cmux claude-teams` only helps agent-teams split panes.

### 9.3 Suggested architecture sketch (INFERRED)
- **Seat = background session.**
  - Create: `claude --bg --name team-<seat> --agent <plugin>:<role> --settings '{"crossSessionInbound":"accept"}' "<bootstrap: read board, check inbox>"`.
  - Record the short id and `sessionId` from `claude agents --json`.
  - Resume: `claude respawn <id>` / `claude attach <id>`. On ≥2.1.285 also `claude --resume team-<seat> "<msg>"`.
- **Supervisor = foreground interactive session** (or the agent view) running the plugin's supervisor skill. It talks to seats with **`SendMessage` by name** and subscribes with `notify_when_idle`.
- **Durable bus = plugin files** (`board.jsonl`, `inbox/<seat>.jsonl`) written by `bin/team-*` CLIs.
  - The seat's own **monitor** tails `inbox/<seat>.jsonl`, or an **`asyncRewake`** hook wakes it, so mail sent while a seat was down is delivered when it comes back.
  - `SendMessage` serves as the low-latency "doorbell" when the seat is live.
- **Alternative for fully programmatic control:** a small plugin-shipped daemon that owns `claude -p --input-format stream-json --output-format stream-json --resume <seat-session-id> --name <seat>` per seat. It gives exact turn semantics and output capture, and seats still have inbox sockets for peer messages. Trade-offs: no plugin monitors in `-p`, no agent-view row, and we own process supervision.

### 9.4 Open questions worth a quick live spike (each costs a few tokens; needs `/login` first)
1. Does a raw `{"type":"user",…}` line posted to a *different* session's socket (path from `~/.claude/sessions/<pid>.json`) get delivered, held, or refused on macOS 2.1.252? How is the sender labeled?
2. Does a plugin `monitors` entry with `when: "always"` re-arm when a background job's process is respawned or resumed by the supervisor?
3. Does a monitor or `asyncRewake` notification wake an **idle background job** with no terminal attached? Does it count as "working" for the 1h idle reaper?
4. Can `--session-id <uuid>` be combined with `--bg --name` to give seats predetermined UUIDs?
5. With `crossSessionInbound: "accept"` passed in `--settings` to `--bg` jobs, does it persist across supervisor respawns? (Docs say configuration flags carry over.)
