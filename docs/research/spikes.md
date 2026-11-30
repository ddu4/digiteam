# Spike results (2026-11-27, Claude Code 2.1.332, claude.ai login, Haiku, /tmp/ct-spike)

Constraint from the human: official account or Bedrock; **no Claude cloud features** (no Remote Control,
cloud sessions, channels, `cmux agent`/`vm` cloud machines). So only provider-neutral local primitives.

| # | Test | Result |
|---|---|---|
| S1 | `claude --bg --name ct-a --session-id <uuid>` | bg job starts and is named, but **`--session-id` is ignored**: job id = first 8 hex of a fresh session id. Record ids from `claude agents --json` after launch. |
| S2 | `-p` session → `SendMessage` to idle bg `ct-b` | **PASS.** `ListAgents` lists bg peers; idle seat woke, saw "Message from @ct-driver", answered in its own turn. The reply does not flow back: seats must report with an explicit `SendMessage`. |
| S3 | external script → raw JSON line on the seat's `messagingSocketPath` (`~/.claude/sessions/<pid>.json`) | **PASS (undocumented).** Delivered as a peer message (`origin.kind: "peer"`, `from: "unknown"`, `verifiedPeerPid`); named senders carry `name`/`fromMode`. Transcript tags peers vs human → metrics can count human interventions. |
| S4 | `claude --resume ct-b "prompt"` into a running bg job | **Refused** ("running in the background… attach, or stop first"). **Not reproduced 2026-11-28 (RT2 below):** in a TTY it sends the prompt and attaches; without a TTY it exits 1 with no output. The run's conditions weren't recorded. |
| S5a | `SendMessage` to a **stopped** seat | Not listed by `ListAgents`; unreachable. |
| S5b | `claude --bg --resume <stopped session id>` | Keeps the conversation but **new session id and loses the name**. Don't use for revival. **Corrected 2026-11-28 (RT1 below):** that happens only when flags are passed; without flags it continues the same job, keeping its ids and name. |
| S5c | `claude attach <jobid>` (pty) on a stopped job | **PASS.** Same job id, session id and name; killing the attach client leaves the job running. |
| S5d | `claude respawn <jobid>` on a stopped job | **PASS, headless.** Same id/name. → durable delivery = `respawn` if stopped, then deliver. |
| — | 1 h idle reaper knob | none found (no env/setting). Acceptable: reaped seats free memory; `respawn` revives. |
| — | process tree | bg jobs are children of `claude daemon run --origin transient` (started on demand by the first `claude --bg`/`claude agents`), which is reparented to **launchd**. Daemon exits when no client/job remains. `claude daemon stop --any [--keep-workers]`. So seats are not descendants of the launching shell. (Daemon started outside cmux → seats can't reach the cmux socket: verified "Access denied".) |
| — | cmux `claude` wrapper | passes `attach`/`agents`/… through untouched; a plain `claude --bg` in cmux would get cmux hooks + `--session-id` injected → launch seats with the real binary path. |
| C1 | daemon started from a cmux shell | still detaches (parent = launchd), but **seats take their env from the daemon, not the launching shell**: ct-b launched with every `CMUX_*` unset still had `CMUX_SOCKET_CAPABILITY`, `CMUX_WORKSPACE_ID`, `CMUX_SURFACE_ID`; a later seat launched from a clean (non-cmux) shell got them too. Workers look pre-spawned by the daemon (INFERRED from pids). |
| C2 | cmux admission | `cmux ping` → **PONG from a launchd-parented seat** holding `CMUX_SOCKET_CAPABILITY` → admission is by token, not only ancestry. A tainted daemon = every seat can drive every cmux tab. |
| C3 | group + seat workspaces | `workspace-group create --idempotency-key` → `workspace_group:N` with a generated anchor workspace; `new-workspace --group … --command "claude attach <job>"` works. |
| C4 | status mirror | `claude agents --json` → `cmux set-status` per seat workspace works and tracks busy/idle within ~3 s (ct-a working/busy during a socket-delivered PING). Must run inside cmux. |
| C5 | close a seat workspace | `close-workspace` refuses while a process runs: `confirmation_required … retry with --force`. Job survival after close INFERRED from S5c (killing the attach client leaves the job). |

**Design rules from C1–C5:** every `claude` call the plugin makes (`--bg`, `agents`, `attach`, `respawn`) runs with
terminal-control env stripped, so whichever starts the daemon starts it clean; `team doctor` checks the daemon's
env names (`ps -E` on `claude daemon status` pid) and refuses to staff seats on a tainted daemon. LLM sessions
never hold cmux credentials; only a deterministic plugin watcher (in the team's anchor workspace) talks to cmux.
The daemon's env also fixes the provider for all seats (Bedrock vs first-party), unless overridden per seat
via `--settings '{"env":{…}}'` (untested).


## Peer guard (cross-session messaging limits)

- Documented (`claude-code.md` §4): per-sender rate limiting and dedup, at most 50 accepted messages queued per
  receiver, and a runaway-loop brake ("this session keeps answering other sessions") that a human prompt resets.
- Observed: the M1 and M3 live checks (a supervisor and two seats trading envelopes and reports) never hit a limit.
- Risk: the limits are server-tunable, so a chatty team could meet the loop brake. Reports stay explicit and few.

## M0: design §11 spikes (2026-11-28, Claude Code 2.1.332, claude.ai login, Haiku 5.5, /tmp/ct-m0)

Run by the runtime seat with the human's approval of the claude.ai login and Haiku. Spike 4 was tested
against a local fake endpoint; Bedrock was not tested.

**Setup.**
- **Binary and environment:**
  - Every `claude` call used the real binary (`~/.local/share/claude/versions/2.1.332`) under `env -i`, with an
    allow-list: `HOME USER LOGNAME SHELL LANG TMPDIR PATH __CF_USER_TEXT_ENCODING`.
  - The daemon was started on demand by the first `claude --bg` (`origin: transient`).
  - Its env names: `AI_AGENT COREPACK_ENABLE_AUTO_PIN HOME INVOCATION_ID LANG LAUNCHCTL_ENV_REEXEC LOGNAME NoDefaultCurrentDirectoryInExePath PATH SHELL TMPDIR USER XPC_FLAGS __CF_USER_TEXT_ENCODING`
    (`ps -E`). There are no tokens and no `CMUX_*`. Claude adds the names that weren't in the allow-list itself.
- **Probe plugin `ctspike`:**
  - agent `probe`, with codeword PLUM in the agent body; a second copy has PEAR;
  - a `SessionStart` hook that logs `session_id`, `source`, `CLAUDE_PLUGIN_ROOT`, `CLAUDE_PROJECT_DIR` and a probe env value;
  - a `PreToolUse(SendMessage)` hook driven by a control file: allow, sleep N, respawn a job and wait until it is listed, or deny.
- **Fake Messages API:** stdlib Python with SSE streaming on `127.0.0.1:18765`. It logs path, model, auth kind
  (never values) and markers.
- **Evidence:** marker tokens grepped in the targets' transcripts (`~/.claude/projects/-private-tmp-ct-m0-root/<sid>.jsonl`),
  `claude agents --json --all` rows, and `~/.claude/jobs/<id>/state.json` (keys).
- All spike jobs were stopped and removed afterwards. The daemon exited on its own once no job remained. No
  other session was touched.

| # | Question (design §11) | Result | Evidence |
|---|---|---|---|
| 1 | Names with `:` resolve in `SendMessage`; two teams with the same seat name stay apart | **PASS** | `ctm0a:alpha`, `ctm0b:alpha` and `ctm0a:alphabet` come back from `agents --json` with exactly those names. A `-p` driver's `SendMessage` to `ctm0a:alpha` put token CT-S1 only in that transcript (counts at the time: 3/0/0); a send to `ctm0b:alpha` put CT-S1B only in its transcript (0/3/0; RT1 and RT2 later sent more to two of these sessions). No prefix match. The receiver logs `origin: {kind: "peer", name, msg_id, verifiedPeerPid, fromMode, verifiedLocal}` |
| 2 | `--agent`, `--append-system-prompt`, `--settings`, `--model` (and `--plugin-dir`, L5) survive the ~1 h reap and `respawn` | **PASS** (stop → respawn, and the real idle reap → respawn) | The daemon stores the flags per job: `state.json` `respawnFlags` = `--name, --plugin-dir, --agent, --append-system-prompt, --settings, --model`. After `claude stop` + `claude respawn`: same job id, session id and name; `SessionStart` with `source: "resume"` from the plugin root (so `--plugin-dir` held), with the `--settings` env value; the reply came from `claude-haiku-5-5`: "Agent codeword: PLUM. Second codeword: KIWI." (`--agent` + `--append-system-prompt`). After the real idle reap (`~/.claude/daemon.log`: `bg retire c790f345: settled, idle 60m`) and `claude respawn`: the same results (hook `source: resume` from the plugin root, the settings env, Haiku: "Agent codeword PLUM; second codeword KIWI.") |
| 3 | A `PreToolUse` hook on `SendMessage` can block ~10 s while `respawn` runs, and the send then succeeds | **PASS** | Target stopped (absent from `ListAgents`). The hook ran `claude respawn` and polled `agents --json --all` until the row had `pid` + `status` (0.9 s), then allowed the send: "delivered to that session's inbox", and the token was in the transcript. A hook that sleeps 12 s also let the send through (driver wall time 19 s). A hook `deny` reaches the sending model verbatim ("NOT delivered: …"), and nothing is delivered |
| 4 | `--settings '{"env":{…}}'` on a bg job overrides the daemon's provider env | **PASS** (base URL + auth token; Bedrock not tested) | On the claude.ai-OAuth daemon, a job with `--settings env {ANTHROPIC_BASE_URL: fake, ANTHROPIC_AUTH_TOKEN: …}` sent every model call to the fake endpoint (`auth: bearer`), while the other jobs on the same daemon used the real API. After stop → respawn it still answered "FAKE-OK" (the override is kept in `respawnFlags`) **Not for secrets:** the `--settings` value, env included, is stored in clear in `~/.claude/jobs/<id>/state.json` `respawnFlags`. It is not on the job's argv: jobs are pre-spawned spare workers (`claude bg-spare --bg-spare <claim.sock>`) that receive their flags over the claim socket (checked 2026-11-28). A per-seat provider secret must come from a credential helper or the provider's own credential store, never from `--settings env` |
| 5 | An attached `claude attach` client keeps a job from the idle reap | **PASS** | Two idle Haiku jobs, both idle from 09:47. **Control** (unattached): `bg retire b13503d4: settled, idle 61m` at 10:47:30. **Attached** (`claude attach` held open in a pty, never typing): still live at 10:58, 71 min idle, with no retire line. After the client was killed at 10:58:56, the next sweep retired it: `bg retire 27b22385: settled, idle 73m` at 10:59:30. Retire lines fall on :30 marks (10:47:30, 10:49:30, 10:59:30), consistent with a periodic sweep |
| 6 | `CLAUDE_CONFIG_DIR` + `ANTHROPIC_BASE_URL` give an isolated daemon for zero-token tests | **PASS** | A separate config dir gets its own daemon (sock dir `/tmp/cc-daemon-501/b26d1d50` vs `…/08983446`), roster and `agents` list. A `--bg` job there with `ANTHROPIC_BASE_URL` + `ANTHROPIC_AUTH_TOKEN` + `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` ran entirely against the fake endpoint, plugin and agent included, while the real daemon stayed `not running`. `claude plugin install` from a local marketplace wrote only to the isolated config. The isolated daemon exited on its own after its jobs were removed. Caveat: the bg job also makes non-streaming "state summary" calls that expect a JSON object ("Previous response was not valid JSON. Respond with ONLY the JSON object"); a zero-token harness must answer them |

**Re-tests.**
- **RT1 (S5b, `claude --bg --resume <session id>`):**
  - **(a) Stopped job, flags passed** (`--model`): it starts a **copy** under a new id with a generated name, and says so: "background session d0436186 keeps its own saved options, so the flags you passed started a copy as 15bd780b. Without flags, the same command continues d0436186 itself."
  - **(a′) Stopped job, no flags:** "woke session d0436186 with its saved options (--name, --settings, --model)": same job id, session id and name, and the prompt is delivered.
  - **(b) Removed job** (`stop` + `rm`) with flags: the same job id and session id come back, but the name is lost (a generated "ready confirmation").
  - **(b′) The same with `--name <old name>` and the original flags:** same job id, session id **and** name.
  - So S5b was caused by the flags. `claude respawn` is still the revival verb for a stopped job, and a **removed** job can be revived from its launch record.
- **RT2 (S4, `claude --resume <bg name> "prompt"` into a running bg job):**
  - **In a TTY:** "Sending your prompt to the background session (0ee07b38)… Sent your prompt…; opening it… Attaching…". The token was in the job's transcript, and the job kept running after the client was killed.
  - **Without a TTY:** exit 1 after 2 s, no output, nothing delivered.
  - S4's refusal message ("running in the background… attach, or stop first") appeared in neither mode, so it is not reproduced. S4 didn't record its conditions (TTY or not, the job's state).
  - So it isn't refused on 2.1.332, but it needs a TTY and attaches, so it is no transport for the plugin.

**L5 (the plugin lookup, design §7.1): an installed plugin plus `--plugin-dir` with the same name.** Run in the isolated config, at zero tokens.
- **Installed only:** the agent body comes from the installed copy (PLUM), and its hook runs.
- **Installed + `--plugin-dir`:** the **`--plugin-dir` copy shadows the installed one**: its agent body (PEAR), and only its `SessionStart` hook fired (no doubled hooks).
- **Surprise:** for a plugin installed from a local-directory marketplace, `CLAUDE_PLUGIN_ROOT` in hooks was the
  marketplace **source dir** (`…/mkt/ctspike`), not the `installPath` cache copy that `installed_plugins.json` lists
  (`…/plugins/cache/ctm0mkt/ctspike/0.0.1`).

**Other findings.**
- **E1. The daemon hands its starter's whole env to every seat**, not just terminal-control names (C1 generalised). This
  session's shell (an agent app) held a code-host token, third-party API keys, the app's own session token and app git settings. Had
  a plain `claude --bg` started the daemon, every seat of every team would have inherited them. Claude strips only its
  own session names from the spawn env (observed in the seats' env).
- **E2.** A finished, idle, live job reads `state: "done", status: "idle"`. After `claude stop` it reads `done` or `stopped`
  with no `pid`/`status`. This matches the state mapping that `team status` uses (design §7.3).
- **E3.** `SendMessage` input keys (from the hook): `to, message, content, recipient, recipient_kind, summary, type`.
- **E4.** With `--agent`, the agent body **replaces** the system prompt (main call system prompt: 314 chars, containing
  the agent body). Claude's own instructions arrive in a `<system-reminder>` in the first user message.

**What changes (routed by the supervisor).**
- **Design §7.4 (E1):** start every plugin `claude` call from an **allow-listed** env (`env -i` plus the
  user's provider and locale names), not only `env -u` of terminal-control names. Otherwise the shell that happens to
  start the daemon decides every seat's secrets.
- **Spike 1 → design §5:** `<team>:<member>` works. "Pending spike 1" can be lifted. Names stay opaque to consumers.
- **RT1(b′) → design §7.1 `up`:** a removed (absent) member can be revived under the same ids with
  `claude --bg --resume <session_id> --name <name> <launch-record flags>`, instead of being refused with "team reseat".
- **L5 → design §7.1 (the shim's plugin lookup):** `--plugin-dir` shadowing the installed copy confirms "dev wins". But for a local-directory
  marketplace, hooks run from the marketplace source while the shim's `installPath` is the cache copy, so the two can differ.
- **Spike 6 → a later zero-token harness:** the fake endpoint must also answer the JSON state-summary call. The
  harness env is `CLAUDE_CONFIG_DIR`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`.
- **Spike 5 → design §7.6 (a note):** an open seat workspace (`claude attach`) keeps its seat from the idle reap, so seats shown in cmux read `idle`, not `stopped`. Closing the workspace lets the daemon retire a seat that has been idle for ≥ ~1 h at its next sweep (here 34 s later).
- **Spikes 2–4:** they confirm design §6 (flags persist per job), §7.2 (wake in the hook, and the denial reaches the
  sender) and per-seat provider env. No text change is needed.
