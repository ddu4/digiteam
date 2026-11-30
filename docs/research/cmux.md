# cmux research: hosting a persistent Claude Code "team" (supervisor + seats)

Date: 2026-11-27. Read-only investigation. Labels: **VERIFIED** = checked against local CLI help/binaries/files,
upstream source/docs, or a local probe; **INFERRED** = deduced from docs/source but not exercised here.

## 0. Environment facts (VERIFIED)

| Item | Value | Evidence |
|---|---|---|
| App | `/Applications/cmux.app`, bundle id `com.cmuxterm.app` | `Info.plist` |
| Installed version | **0.64.22 (102), commit ddd4a01bc**, released 2026-08-03 | `cmux version`; CHANGELOG.md |
| Latest stable upstream | **0.65.2 (2026-10-14)**; main has many unreleased changes | https://raw.githubusercontent.com/manaflow-ai/cmux/main/CHANGELOG.md |
| CLI | `/Applications/cmux.app/Contents/Resources/bin/cmux` (not on PATH in a non-cmux shell) | `ls`; `which cmux` empty |
| Other bundled bins | `cmux-claude-wrapper` (bash, 1059 lines), `cmux-codex-wrapper`, `cmux-diff-sidecar`, `ghostty`, `open`, ... | `ls Contents/Resources/bin` |
| Repo | github.com/manaflow-ai/cmux, ~29k stars, very active (pushed 2026-11-28) | `gh api repos/manaflow-ai/cmux` |
| Platform | **macOS only** (native Swift/AppKit on libghostty) | README FAQ "What platforms does it support?" |
| Socket on this Mac | `~/.local/state/cmux/cmux-501.sock` (0600, dir 0700); `last-socket-path` file points to it; a stale `cmux.sock` also exists | `ls -la ~/.local/state/cmux/` |
| Access from outside cmux | `cmux ping` from this (non-cmux) process → `ERROR: Access denied - only processes started inside cmux can connect` | local probe |

Note: the public web docs (https://cmux.com/docs/api) still say the release socket is `/tmp/cmux.sock`; the 0.64.22
CLI help says the default is `~/.local/state/cmux/cmux.sock` with auto-discovery of tagged sockets. Trust the CLI /
`CMUX_SOCKET_PATH`, not the web table.

Important: much of upstream `docs/cli-contract.md` describes **newer** builds than 0.64.22. I checked each relevant
feature against the installed binaries (`--help` and `strings`), see the "In 0.64.22?" column below.

---

## 1. Object model and terminology

### 1.1 Hierarchy (VERIFIED: https://cmux.com/docs/concepts, `skills/cmux/SKILL.md`, `cmux tree --help`)

```
Window (macOS window; each has its own sidebar + right-sidebar Dock)
 └─ [Workspace Group]  (optional, collapsible sidebar section; owned by an "anchor" workspace)
     └─ Workspace       (a sidebar entry; the UI calls it a "tab"; env CMUX_WORKSPACE_ID)
         └─ Pane        (a split region; Bonsplit tree)
             └─ Surface (a horizontal tab inside a pane; env CMUX_SURFACE_ID; terminal|browser|markdown|simulator|agent-session)
                 └─ Panel (content; mostly internal, "panel" = surface in compat commands)
```

- Handles: UUIDs, short refs (`window:1`, `workspace:2`, `pane:3`, `surface:4`, `workspace_group:N`, `tab:N`), or
  indexes. Output defaults to refs; `--id-format uuids|both`. Refs are per-window/positional → **persist UUIDs**.
- Terminology trap: the user's "within a group, it has tabs" maps to **group → workspaces** ("tabs" in the vertical
  sidebar). Horizontal tabs inside a pane are **surfaces**. Both levels exist.
- Workspace groups (VERIFIED, `cmux workspace-group --help` in 0.64.22; https://raw.githubusercontent.com/manaflow-ai/cmux/main/docs/workspace-groups.md):
  - every group is owned by an **anchor workspace**; the group header *is* the anchor's sidebar row (clicking the
    header focuses the anchor); closing the anchor promotes the next member (group survives);
  - groups have name, SF-symbol icon, custom color, pin, collapse; unread badges roll up on the header;
  - groups are **per window**; persisted in `~/Library/Application Support/cmux/session-com.cmuxterm.app.json`
    (`Workspace.groupId`).
- Session snapshot shape (VERIFIED, keys only, from the local session file): `windows[].tabManager.workspaces[]`
  with `workspaceId`, `stableId`, `customTitle`, `customDescription`, `customColor`, `isPinned`, `layout` (tree),
  `panels[]` (`id`, `stableSurfaceId`, `terminal.workingDirectory`, `title`, `ttyName`), **`statusEntries`,
  `logEntries`** (sidebar metadata is persisted with the workspace).

### 1.2 What each level gives you (relevant to team/seat)

| Feature | Scope | Evidence |
|---|---|---|
| Sidebar status pills (`set-status key value --icon --color --priority`), progress bar, log | **per workspace** | `cmux set-status/set-progress/log --help` |
| Title, description (multi-line), color (16 names or hex), pin | per workspace | `cmux workspace-action --help` |
| Todo checklist + status lane (todo/working/needs-attention/review/done) | per workspace (agents must not edit unless user asks) | `cmux todo --help`; contract "Workspace todos" |
| Notification ring / unread | ring on the **surface/pane**, badge on the **workspace** row and rolled up to group header | README; docs/notifications.md |
| Group header name/icon/color/pin/collapse | per group | `workspace-group --help` |
| Workspace env (`--env`, persisted plaintext, re-applied on restore; cannot override `CMUX_*`) | per workspace | `new-workspace --help`; contract "Workspace environment variables" |
| Agent session tracking / resume / hibernation | **per surface** | docs/agent-hooks.md |
| `CMUX_PORT` range (portBase 9100, 10 ports) | per workspace | schema `automation.portBase/portRange` |

**Mapping implication:** cmux's rich per-entity UI (pills, progress, log, description, color, badge) lives at the
**workspace** level. So "seat = workspace" gets per-seat status for free; "seat = split/surface" forces per-seat
status to be multiplexed into one workspace's pills.

---

## 2. CLI and socket API

### 2.1 Command inventory (VERIFIED from `cmux --help` + per-command `--help` on 0.64.22 unless marked)

Global: `--socket <path>`, `--password <pw>`, `--json`, `--id-format refs|uuids|both`, `--window <h>`.
`cmux rpc <method> [json]` calls any raw v2 socket method. `cmux capabilities` lists methods + access mode.

| Need | Command(s) | In 0.64.22? |
|---|---|---|
| Create workspace | `new-workspace [--name] [--description] [--cwd] [--command <text>] [--env K=V]... [--env-file] [--layout <json>] [--window] [--focus true|false] [--group <id|ref>] [--group-placement afterCurrent|top|end] [--group-reference <ws>]`; also `workspace create` | yes |
| Declarative split layout in one call | `--layout '{"direction":"horizontal","split":0.5,"children":[{"pane":{"surfaces":[{"type":"terminal","command":"..."}]}}, ...]}'` (layout surfaces carry their own `command`; `--command` ignored with `--layout`) | yes |
| Saved layouts | `layout save <name> [--workspace] [--overwrite]`, `layout list/get/open <name> [--cwd] [--focus]/delete` | yes (`cmux layout --help`) |
| Groups | `workspace-group list/create [--name] [--cwd] [--from ws,ws]/ungroup/delete [--close-workspaces]/rename/collapse/expand/pin/unpin/add --group --workspace/remove/set-anchor/new-workspace <g> [--placement]/set-color [--hex]/set-icon [--symbol]/move/focus` | yes; **`--idempotency-key/--external-id` and `--remove-generated-anchor` are main-only** (absent from 0.64.22 strings) |
| Splits / panes | `new-split <left|right|up|down> [--surface] [--focus]`, `new-pane [--type terminal|browser|simulator] [--direction] [--placement workspace|dock]`, `resize-pane`, `swap-pane`, `break-pane`, `join-pane`, `focus-pane`, `list-panes` | yes |
| Surfaces (tabs in a pane) | `new-surface [--type terminal|browser|simulator|agent-session] [--pane] [--placement workspace|dock] [--working-directory] [--focus]`, `close-surface`, `move-surface` (to pane/workspace/window), `split-off`, `reorder-surface`, `drag-surface-to-split`, `move-tab-to-new-workspace`, `list-pane-surfaces`, `list-panels` | yes |
| Naming | `rename-workspace <title>`, `workspace-action --action rename|set-description|set-color|pin`, `rename-tab` / `tab-action --action rename|pin|mark-unread` | yes |
| Select / focus | `select-workspace`, `focus-pane`, `focus-panel`, `focus-window`, `workspace-group focus`, `jump-to-unread` | yes |
| Close | `close-workspace`, `close-surface`, `close-window`, `workspace-group delete --close-workspaces` | yes |
| List / inspect | `list-windows`, `list-workspaces [--window]` (**per window**), `list-panes`, `list-pane-surfaces`, `tree [--all] [--json]`, `identify [--json]`, `current-workspace`, `top [--processes] [--format tsv]`, `surface-health`, `sidebar-state`, `memory` | yes |
| Send input | `send [--surface] <text>` (`\n`/`\r` = Enter, `\t` = Tab), `send-key [--surface] <key>` (enter, tab, escape, ctrl+c, ...), `send-panel`, `send-key-panel`, `paste-buffer`, `respawn-pane --command` | yes; **draft guard** (refuses to type over a Claude/Codex prompt draft or open dialog unless `--force`), `paste`, `send --paste` are **newer** (no `surface.input_state` in 0.64.22 strings) |
| Read screen | `read-screen [--surface] [--scrollback] [--lines n]`, `capture-pane` (tmux compat), `pipe-pane --command` | yes; `surface.wait_text_change` (block until output changes) is **main-only** |
| Notifications | `notify --title [--subtitle] [--body] [--workspace|--surface]` (returns id), `list-notifications`, `dismiss-notification`, `mark-notification-read`, `open-notification`, `clear-notifications`, `trigger-flash` | yes; `--desktop false` (panel/badge only, no banner) is **newer** |
| Socket-free notifications | OSC 9 / 99 / 777 escape sequences written to the terminal | yes (README; used by pion) |
| Sidebar metadata | `set-status`/`clear-status`/`list-status`, `set-progress`/`clear-progress`, `log [--level info|progress|success|warning|error] [--source]`/`clear-log`/`list-log`, `sidebar-state` | yes |
| Colors/icons | workspace: `workspace-action set-color <Name|#hex>`; group: `workspace-group set-color --hex`, `set-icon --symbol <SF Symbol>`; pills: `--icon`, `--color` | yes |
| Events stream | `events [--category workspace|surface|pane|notification|sidebar|agent|feed] [--name] [--after seq] [--cursor-file] [--reconnect]` (NDJSON, reconnectable; `workspace.closed`, `surface.closed`, `agent.hook.*` ...; mirrored to `~/.cmuxterm/events.jsonl`) | yes (help present) |
| tmux compat | `capture-pane`, `wait-for [-S] <name>`, `set-buffer`, `paste-buffer`, `respawn-pane`, `display-message`, `find-window`, ... ; `__tmux-compat` dispatcher used by the claude-teams shim | yes |
| Resume binding | `surface resume set [--kind] [--checkpoint] --shell <cmd> | -- argv...`, `show/get/clear` | yes |
| Inter-agent messaging | `cmux agent message <workspace|surface|title> [--from] <text>`, `agent inbox`, `agent messages on|off` (delivered through the recipient's hooks, never as keystrokes) | **NO** (added in 0.65.0; absent from 0.64.22) |
| Hibernate/wake one agent | `agent hibernate|wake <surface>` | **NO** (0.65.0) |
| Per-window right Dock | `new-surface/new-pane --placement dock`, `.cmux/dock.json` | yes |
| Custom sidebars (beta) | SwiftUI-style files in `~/.config/cmux/sidebars/`, `cmux sidebar validate|reload|select|open` | yes |

### 2.2 Socket protocol (VERIFIED: https://cmux.com/docs/api; contract "Control-socket admission and deadlines")
- Unix socket, one newline-terminated JSON request per call: `{"id":"1","method":"workspace.create","params":{...}}`
  → `{"id":"1","ok":true,"result":{...}}`. Legacy v1 text verbs (`set_status ... --tab=<uuid>`) still exist for
  sidebar commands. Methods include `workspace.list/create/select/close`, `surface.split/list/focus/send_text/send_key`,
  `pane.create/surfaces`, `notification.create/list/clear`, `workspace.group.*`, `system.ping/identify/capabilities`.
- `workspace.create` accepts `initial_command` (**replaces the shell with a one-shot process**) — present in 0.64.22
  binaries (VERIFIED by `strings`); the newer `initial_input` (types text into a live shell) is **not** in 0.64.22.
  0.64.22's `--command` help says "Send text+Enter to the new workspace after creation" (INFERRED: post-create
  typing, so rc files/history/race apply; pion's cmux work avoided it for launches for that reason).
- Deadlines: main-actor hop timeout 10 s → `timeout` error (`retryable` true/false); pool saturation → `overloaded`
  with `retry_after_ms` (contract; newer builds).
- **Rate limit** (VERIFIED in PR #12832 / #12061 text): per-connection token bucket on the *read plane*, burst **9**,
  refill **~10/s**; a fresh connection gets its own bucket; mutations are not replayed by the CLI. Each CLI
  invocation is its own connection (INFERRED), so a polling loop via a persistent socket connection will be throttled;
  `system.ping` stays usable. Older builds (≤0.64.24) returned `rate_limited` for Claude-teams fan-out.

### 2.3 Access / auth (VERIFIED unless noted)
- `automation.socketControlMode` (schema enum): `off`, **`cmuxOnly` (default)**, `password`, `allowAll` (+ legacy
  aliases `automation`, `openAccess`, `fullOpenAccess`, `notifications`, `full`). Env overrides:
  `CMUX_SOCKET_MODE=cmuxOnly|allowAll|off`, `CMUX_SOCKET_ENABLE=0/1`. `allowAll` is env-only and unsafe on shared Macs.
  This Mac: key commented out in `~/.config/cmux/cmux.json` → default `cmuxOnly`.
- `cmuxOnly` = **process-ancestry check**: the peer PID must descend from cmux's process tree
  (`SocketClientAuthorization.isCmuxOnlyClientAllowed`, upstream source). A program launched in a cmux terminal stays
  trusted even if it daemonizes/changes process group (docs/configuration.md "Automation socket trust boundary").
- **Processes not started inside cmux cannot control it** in `cmuxOnly` (local probe: Access denied). A pion spike
  also found a **tmux pane is refused even when tmux was started inside cmux and the pane holds the server's
  `CMUX_*` names** (tmux server is reparented away from cmux).
- Capability token: upstream source admits a same-UID peer presenting `CMUX_SOCKET_CAPABILITY` (an HMAC bearer token,
  no session registry, valid across app restarts) "for terminals whose process trees are later reparented by a
  multiplexer". The 0.64.22 shell integration uses it for its own hook writes (`_cmux_capability_v1 <token> <payload>`
  in `Resources/shell-integration/cmux-zsh-integration.zsh`) and deliberately does **not** sync it into tmux's global
  env. pion's reviewer did not see it in a 0.64.22 tmux env. **INFERRED:** on newer builds, any same-UID process that
  inherits/reads the token (e.g. via `ps -E`) can drive the whole app.
- Password mode: `--password` > `CMUX_SOCKET_PASSWORD` > password saved in Settings (CLI help). cmux injects
  `CMUX_SOCKET_PASSWORD` into its terminals (found in pion's cmux review: every cmux terminal's env holds it). INFERRED: a non-descendant with the password can connect.
- Env auto-set in cmux terminals: `CMUX_WORKSPACE_ID`, `CMUX_SURFACE_ID`, `CMUX_SOCKET_PATH`, `CMUX_TAB_ID`
  (optional), `CMUX_BUNDLED_CLI_PATH`, `CMUX_PORT*`, `TERM_PROGRAM=ghostty`, `TERM=xterm-ghostty`; these are
  **protected** (workspace env cannot override them). Commands default `--workspace/--surface` to these.
- Managed-device profile key can force `cmuxOnly`/`off`; `cmux socket-status` reports it (0.65+, not in 0.64.22).

---

## 3. Claude Code integration in cmux

### 3.1 The `claude` wrapper / hooks (VERIFIED: `Resources/bin/cmux-claude-wrapper`; docs/agent-hooks.md)
- Inside a cmux terminal (`CMUX_SURFACE_ID` set) a per-surface shim puts `cmux-claude-wrapper` first on PATH as
  `claude` (setting `automation.claudeCodeIntegration`, default true; `automation.claudeBinaryPath` /
  `CMUX_CUSTOM_CLAUDE_PATH` for the real binary; `CMUX_CLAUDE_HOOKS_DISABLED=1` to opt out per launch).
- For interactive session entrypoints it execs the real claude with:
  - **`--session-id <uuidgen>`** unless the caller already passed `--session-id/--resume/--continue` (so a plugin
    that passes its own `--session-id` keeps deterministic ids);
  - **one merged `--settings` JSON** (user `--settings` values are deep-merged; hook arrays concatenated) with hooks:
    `SessionStart`, `Stop` (+ async feed + async auto-name), `SubagentStop`, `SessionEnd`, `Notification`,
    `UserPromptSubmit`, `PreToolUse` (CronCreate guard + async pre-tool-use), `PostToolUse(PushNotification)`,
    **`PermissionRequest` → `cmux hooks feed` synchronously, 125 s timeout** (permission prompts surface in cmux's
    Feed sidebar), and `"preferredNotifChannel":"notifications_disabled"` (hooks become the only notification source).
  - It unsets inherited `CLAUDECODE`, `CLAUDE_CODE_*` session-identity vars (so a Claude launched from inside another
    Claude's Bash is a fresh top-level session) and, in passthrough mode, **all `CMUX_*`** for non-cmux launches.
  - Non-session subcommands (`claude mcp`, `doctor`, `--version`, ...) pass through untouched.
  - For `--resume <id>` it repoints `CLAUDE_CONFIG_DIR` to whichever config root holds the transcript.
- What the hooks give: per-surface lifecycle (`running`/`idle`/`needsInput`) shown in the sidebar, blue ring +
  badge on "needs input", completion notifications, session id ↔ workspace/surface mapping written to
  `~/.cmuxterm/claude-hook-sessions.json` (empty on this Mac today), auto-naming (opt-in), Feed approvals.
- Remote/tmux: Claude not started from a cmux shell needs `cmux claude-hook install` into `~/.claude/settings.json`
  (docs/agent-hooks.md "Remote hosts"); "Inside tmux, these hooks report to the cmux workspace attached to the tmux
  session" (newer builds; INFERRED for 0.64.22 given the ancestry refusal above).

### 3.2 `cmux claude-teams` (VERIFIED: https://cmux.com/docs/agent-integrations/claude-code-teams; CLI strings)
- Launches Claude Code with `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`, `--teammate-mode auto`, synthetic
  `TMUX`/`TMUX_PANE`, and a **private per-surface tmux shim** on PATH that translates tmux calls into cmux socket
  calls: `split-window`→split, `new-session/new-window`→new workspace, `send-keys`→send, `capture-pane`→read,
  `select-pane/window`→focus, `kill-pane/window`→close, `list-panes/windows`→list. Layout is "main-vertical":
  leader on one side, teammates stacked in a column (state in `~/.cmuxterm/tmux-compat-store.json`).
- It also appends a system prompt nudging Claude to spawn **named** teammates (one Task call per teammate) so each
  opens its own split.
- Teammate panes keep the login PATH, resume after relaunch, and are named from `--agent-name` (CHANGELOG 0.64.23).
- Scope: this is Claude Code's **own, ephemeral** agent-teams feature (teammates live for the leader's session).
  It is a good *reference implementation* for "agents as cmux splits", but not a persistent named-seat system.
  `new-session -A` / `new-window -t` are unsupported in the shim (strings).
- Siblings: `codex-teams`, `omc` (oh-my-claude-code), `omo`, `omx`.

### 3.3 Session restore / persistence (VERIFIED: README "Session restore"; https://cmux.com/docs/session-restore)
- On quit cmux saves `~/Library/Application Support/cmux/session-<bundle>.json` (+ `-previous.json`); on relaunch it
  restores windows, workspaces, groups, pane layout, cwd, best-effort scrollback, browser history, Dock.
- It does **not** keep processes alive: quitting cmux SIGHUPs terminal children (seen in pion: a member running in a
  cmux terminal ends when cmux quits).
- **Agent auto-resume**: for agents with a captured session id, cmux runs the native resume command
  (`claude --resume <id>`) in the restored surface when `terminal.autoResumeAgentSessions` is true (default true).
  The stored launch command is sanitized: keeps model/sandbox/config/cwd flags, **drops prompts, credentials, old
  session selectors and non-interactive commands**. A custom launcher (e.g. our plugin's `teamclaude`-style wrapper)
  must be declared in `cmux.json` `agents.launchers` (`detect.argvExecutables`, `resumeArgvPrefix`) or restore
  replays bare `claude --resume <id>`.
- Custom resume bindings (`surface resume set --shell ...`) set from CLI are stored **for manual restore only**
  unless the user approves the command prefix in Settings > Terminal > Resume Commands (signed, bound to cwd+env).
- Newer builds add `cmux session restore` (journal recovery after an unclean exit), `cmux local-tmux` (keep live
  processes across cmux quit/update; **absent in 0.64.22**), `restore-session --export/--from`.
- **Agent Hibernation** (VERIFIED docs/agent-hooks.md): routine mode is opt-in (off by default,
  `maxLiveTerminals` 12), but a **memory-pressure path is always on**: idle, off-screen, restorable agent surfaces can
  be SIGTERM'd and replaced by a placeholder, resumed when the tab is visited. Long-lived idle seats are candidates.
- `automation.agentAutoResume` (newer): types `continue` into a cmux-launched agent whose turn ended on a retryable
  upstream error.

---

## 4. Layout persistence / declarative config (VERIFIED)
- `~/.config/cmux/cmux.json` (JSONC, schema https://raw.githubusercontent.com/manaflow-ai/cmux/main/web/data/cmux.schema.json),
  plus project-level `./.cmux/cmux.json` (searched upward; wins) and legacy `./cmux.json`. `cmux reload-config`.
- **`commands[]` with a `workspace` object** = declarative workspace template: `name`, `cwd`, `color`, `env`,
  `setup` (bootstrap sent to the first terminal), `layout` (binary split tree of `pane.surfaces[]` with `type`,
  `name`, `command`, `cwd`, `env`, `focus`, `url`), and `restart: new|confirm|recreate|ignore` when a workspace with
  that name exists. Invoked from the Command Palette (or an `actions` entry of type `workspaceCommand`).
  https://cmux.com/docs/custom-commands
- Same layout JSON is accepted by `cmux new-workspace --layout '<json>'` and saved/opened via `cmux layout save/open`.
- `workspaceGroups.byCwd` (color, icon, contextMenu actions, placement) keyed by the anchor's cwd (doc says this part
  "lands in a follow-up"; schema has it).
- `actions` registry (type `agent`, `command`, `workspaceCommand`, ...) — documented as nightly.
- `.cmux/dock.json` seeds the right-sidebar Dock (good place for a team dashboard TUI).
- Project-local commands/actions require a one-time trust prompt.

---

## 5. Prior local integration: pion (`~/<checkouts>/pion`, a private repo)

### 5.1 What it built (VERIFIED: `extensions/team/cmux-view.ts`, `docs/design.md` §6 and §7.5, its review notes)
- Design choice ("hybrid", the human's choice 2026-11-23): **members keep running in tmux**; cmux only *views*
  them. `/team view` (run in a plain pi in a cmux tab — the only process cmux admits) opens **one cmux workspace per
  running member** (supervisor first, then team.toml order), named `<member> · <team>`, described
  `team <team>: <member> (<role>)`, colored Teal, supervisor focused last. Each workspace's shell runs
  `exec env -u <CMUX_* and other channels> tmux new-session -A -s team-<t>-view-<m> -t team-<t> \; set-option ...
  destroy-unattached on \; select-window -t ...:<m>` (a grouped tmux session per tab).
- CLI calls used: `ping`, `--json --id-format uuids list-workspaces` (fallback `--id-format both` text),
  `new-workspace --name --description --cwd --command --focus false`, `workspace-action set-color Teal`,
  `select-workspace`, `close-workspace`. Tabs identified **only by exact name in a fresh listing**; recorded UUIDs in
  `.team/run/cmux-view.json` are a preference only (a member could plant a handle there, found in review); fail closed when
  the list is unreadable.
- **Socket-free notifications**: members emit **OSC 777** (`ESC ] 777 ; notify ; title ; body BEL`) wrapped in tmux
  passthrough (`ESC P tmux; ... ESC \`) with `allow-passthrough on` set on member panes while the view is on; the
  notification lands on the cmux tab showing that member. Text cleaned (no control/bidi chars), one line, `;` stripped
  from title, body cut to 120 code points. Events: waiting (`ask_human`/dialog), held mail, stall, hung, down.
- No sidebar pills (`set-status` needs the socket).

### 5.2 Pitfalls/lessons recorded
1. **cmux 0.64.22 admits only cmux descendants** (`cmuxOnly`); a tmux pane is not one, even with all `CMUX_*` names
   present (a spike). So the supervisor in tmux could not call cmux; an exception that let the supervisor keep
   `CMUX_*` enabled nothing and was reverted.
2. **Never let members inherit cmux control channels** (pion's terminal-control risk): `CMUX_SOCKET_CAPABILITY` (bearer token, valid
   across restarts) or `CMUX_SOCKET_PASSWORD` lets any holder drive *every* cmux tab of the human — `send`/`send-key`
   into ssh/sudo shells, `read-screen`, browser panes with logged-in sessions. pion strips `CMUX_*` (and iTerm2, kitty,
   WezTerm, Alacritty, Neovim, VS Code, zellij channels) in three places: the member command (`env -u ...`), the tmux
   client env (so a server it starts holds none), and the member process at load.
3. **Never write channels into tmux session env**: `new-session -e` stores vars where any member reads them with
   `tmux show-environment -t` (found in review).
4. **tmux `update-environment` leaks**: an attaching client's listed vars are copied into the session env, so the
   view tabs also run `env -u ...` before `tmux`.
5. **Descendants are admitted whatever their env**: stripping env does *not* fence a process that runs inside a
   cmux terminal (design §6 "A member inside cmux is admitted as a cmux descendant whatever its env"). Native cmux
   hosting therefore gives every seat's Bash tool reach over the whole cmux app ("no new privilege but much wider
   reach"); the only mitigation is a human decision (or password mode, which is injected into the same children).
6. **Terminal-output direction risk** (found in review): a member can write escape sequences (OSC 52 clipboard, titles, OSC 8
   links, query replies) to any terminal showing its pane, and can `switch-client` the human's tab; passthrough is
   not a boundary.
7. `--command` types into an interactive shell (rc files, history, races) — pion's scoping proposed `initial_command`
   (one-shot process + wrapper `read` to keep a dead seat readable) for native launches; never put secrets in
   `--command`/`initial_command`/workspace env (argv, plaintext session manifest).
8. Don't set surface resume bindings or workspace env for members (cmux would re-run commands at restore behind the
   supervisor's trust decision); don't register members as cmux agents if you don't want `agentAutoResume` typing
   into them.
9. cmux output formats (`list-workspaces`, `new-workspace`) are not formally documented; parse tolerantly, use
   `--json --id-format uuids`, verify by name.
10. Native-vs-hybrid trade-off (pion's design check): native = quitting/updating/crashing cmux stops the whole team, and cmux
    cannot be isolated for tests (one app per user); hybrid = survives cmux quit, keeps tested tmux launch path.

---

## 6. Limitations / risks

| Risk | Detail | Label |
|---|---|---|
| macOS only | Native AppKit app | VERIFIED |
| API churn | 0.64.22 → 0.65.x added/renamed a lot (agent messages, draft guard, `workspace` noun with deprecation hints for legacy verbs, ArgumentParser CLI migration, socket admission changes). Gate features on `cmux capabilities` / `--help`, not on docs. Output text formats are not a stable contract (JSON is preferred) | VERIFIED (CHANGELOG, contract) |
| Installed build is old | 0.64.22 lacks `agent message`, `wait_text_change`, `input_state`/draft guard, `--desktop false`, group idempotency keys, `local-tmux`, `socket-status`. Upgrading to ≥0.65.2 is recommended before building on these | VERIFIED (strings/help) |
| Control requires cmux ancestry | Supervisor must run inside a cmux terminal (or use password/allowAll). Daemons/launchd/tmux-hosted processes are refused on 0.64.22 | VERIFIED |
| Whole-app blast radius | Any seat running inside cmux can drive every surface (send keys, read screens, close workspaces). No per-workspace ACL. | VERIFIED (source/docs) + pion's terminal-control risk |
| Process lifetime | Quit/update/crash of cmux kills all seats; restore re-launches only hook-tracked agents via `claude --resume` (sanitized args) | VERIFIED (docs) |
| Hibernation | Memory-pressure hibernation can SIGTERM idle off-screen agent seats (resumed when visited); routine hibernation if enabled above 12 live agents | VERIFIED (docs) |
| Auto-typing | `agentAutoResume` types `continue` after retryable errors (newer); `send` over a seat's prompt (no draft guard on 0.64.22) can corrupt a human's draft | VERIFIED (schema/changelog) |
| Rate limits | per-connection read-plane bucket burst 9, ~10/s refill; 10 s main-actor deadline; `overloaded` backpressure | VERIFIED (PRs) |
| Permission routing | Wrapper's sync `PermissionRequest` → Feed (125 s) changes where approvals appear for seats launched via cmux's `claude` shim | VERIFIED (wrapper) |
| Many agents | Designed for "a lot of Claude Code sessions in parallel" (README); `top`/`memory` attribute RSS per surface; aggregate memory warning at 50% physical RAM triggers safety hibernation | VERIFIED (docs) |
| Refs not stable | `workspace:N` refs are positional/per window → store UUIDs; `list-workspaces` is per window; groups are per window | VERIFIED (help) |
| Telemetry | `app.sendAnonymousTelemetry` default true; PostHog bundled | VERIFIED (cmux.json template, bundle) |

---

## 7. Recommended cmux mapping for supervisor + seats

Common to both options:
- Run the **supervisor Claude Code inside a cmux terminal** (only cmux descendants can control cmux on default
  `cmuxOnly`). Let the supervisor's Bash/plugin call `$CMUX_BUNDLED_CLI_PATH` (or `cmux`) with `--json --id-format uuids`.
- Launch seats with **our own `--session-id <uuid>`** (the cmux wrapper honors it) so seat ↔ Claude session ↔ cmux
  surface mapping is deterministic; record workspace/surface **UUIDs**, re-verify by name/`tree --json` before acting.
- Seat status → `set-status seat <state> --icon --color`, `set-progress`, `log`, `workspace-action set-description`;
  "needs human" → `notify --surface <seat-surface>` (or OSC 777 socket-free); delivery to seats → **`cmux agent
  message`** on ≥0.65 (hook-delivered, never types over drafts), else `send` + `send-key enter` with a check that
  the seat is idle.
- Decide the terminal-control posture up front: native seats can drive the whole app. If unacceptable, keep seats in tmux
  (pion hybrid) and use cmux only as a view + OSC 777 notifications.
- Declare our launcher in `agents.launchers` (or launch plain `claude` with flags cmux's sanitizer keeps) so cmux's
  auto-resume after restart brings seats back correctly; or set `autoResumeAgentSessions:false` and let the
  supervisor own restarts.

### Option A — team = Workspace Group, supervisor = anchor workspace, each seat = its own workspace (recommended)
```
Sidebar
 ▾ [group "team-shop" (icon, color, pinned)]   ← header == supervisor workspace (anchor)
     api      (workspace: 1 pane, 1 claude surface; pills/progress/description per seat)
     web      (workspace)
     reviewer (workspace)
```
- Create: `workspace-group create --name team-shop --cwd <root>` (anchor = supervisor) or `--from <supervisor-ws>`;
  seats via `new-workspace --group <g> --group-placement end --name api --description "role" --cwd <root> --command
  'claude --session-id <uuid> ...'` (or `rpc workspace.create` with `initial_command`); `workspace-group set-color/
  set-icon/pin`.
- Pros: every cmux per-workspace affordance is per seat (pills, progress, log, description, color, unread badge,
  todo/status lane); notifications/badges roll up to the group header; one seat full-screen at a time with ⌘1-9 /
  sidebar navigation; collapsible/pinnable team; `cmux agent message <seat title>` resolves cleanly (one agent per
  workspace); agent tracking/resume/hibernation is per surface = per seat; seats can still add their own splits
  (browser/diff/markdown) without disturbing others; multiple teams = multiple groups.
- Cons: no "wall" view of all seats at once (mitigate with a dashboard surface in the supervisor workspace, a Dock
  TUI, or a custom sidebar); groups are per window and idempotency keys exist only on newer builds (on 0.64.22
  reconcile by name + recorded UUID); closing the anchor promotes the next member (must re-anchor the supervisor via
  `set-anchor`); sidebar can get long with many teams.

### Option B — team = one workspace, supervisor = main pane, seats = splits (or surfaces/tabs in a pane)
```
Workspace "team-shop"
 ┌ supervisor ┬ api      ┐   (main-vertical, like `cmux claude-teams`)
 │            ├ web      │
 │            └ reviewer ┘   or: seats as horizontal tabs (surfaces) in one pane
```
- Create in one call: `new-workspace --name team-shop --layout '<split tree with one terminal surface per seat,
  each with its own command>'`, or a `cmux.json` `commands[].workspace` template with `restart: ignore|recreate`;
  save/restore with `cmux layout save/open`.
- Pros: whole team visible at once (great for ≤4 seats); one sidebar row per team (clean with many teams); mirrors
  cmux's own `claude-teams` UX; declarative template; per-surface rings still show which seat needs input.
- Cons: sidebar pills/progress/log/description are per workspace → per-seat state must be multiplexed into keys
  (`seat-api: waiting`) and the badge only says "something in this team needs you"; splits get cramped beyond ~4
  seats, while surface-tabs hide all but one seat per pane; `cmux agent message <workspace>` resolves to a single
  agent surface → must target surface UUIDs; closing the workspace kills the whole team at once.

### Trade-off summary
| | A: group → seat workspaces | B: workspace → seat splits/tabs |
|---|---|---|
| Per-seat sidebar status/badge/description | native | multiplexed into one row |
| See all seats simultaneously | no (needs dashboard) | yes (splits) |
| Scales to many seats/teams | good (collapse groups) | poor beyond ~4 seats per team |
| Declarative creation | several CLI calls (group + N workspaces) | one `--layout` / cmux.json template |
| Messaging target | workspace title == seat | must use surface ids |
| Blast radius of a close | per seat | whole team |
| Version needs | groups OK on 0.64.22; idempotency needs ≥main | fully OK on 0.64.22 |

Recommendation: **Option A** for persistent named seats (supervisor = group anchor, seats = workspaces), optionally
with a supervisor-workspace dashboard pane or Dock TUI for the at-a-glance wall; offer Option B's single-workspace
split layout as a "compact view" (cmux can `move-surface` between workspaces, so a seat surface can be shown in a wall
workspace temporarily). Upgrade cmux to ≥0.65.2 first for `agent message`, draft guard and `--desktop false`.

## Key sources
- Local: `cmux --help` and per-command `--help` (0.64.22); `Resources/bin/cmux-claude-wrapper`;
  `Resources/shell-integration/cmux-zsh-integration.zsh`; `~/.config/cmux/cmux.json` (template);
  `~/Library/Application Support/cmux/session-com.cmuxterm.app.json` (keys only); `cmux sessions --all --json`.
- Upstream: https://cmux.com/docs/concepts, /docs/api, /docs/session-restore, /docs/custom-commands,
  /docs/agent-integrations/claude-code-teams; raw GitHub `docs/cli-contract.md`, `docs/workspace-groups.md`,
  `docs/agent-hooks.md`, `docs/agent-messages.md`, `docs/events.md`, `docs/notifications.md`, `docs/configuration.md`,
  `docs/feed.md`, `docs/dock.md`, `skills/cmux/SKILL.md`, `web/data/cmux.schema.json`, `CHANGELOG.md`, README;
  source `Packages/macOS/CmuxControlSocket/Sources/CmuxControlSocket/Transport/SocketClientAuthorization.swift`,
  `SocketClientCapabilityAuthority.swift`, `SocketClientCapabilityEnvelope.swift`; PRs #12832, #12061.
- pion (private): its cmux view, its launcher, design §6/§7.5, and its cmux scoping, design-check and review notes.
