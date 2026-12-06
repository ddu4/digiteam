# capsule-team

Split a context that is too big for one session into a **supervisor** plus long-lived **expert
seats**. Each seat owns a repo or service, its setup and its knowledge. `/team create` builds the team
in a folder you choose (the *context root*) and starts the supervisor. The team then runs on files in
`<context root>/.team/` and a small tested toolkit, not on any one conversation's memory.

The design comes from two teams built by hand: a dev team over a multi-repo product (one seat per repo,
a reviewer, an ops seat) and an ops team over several cloud services (service seats, an access & secrets
seat with an expiry calendar, a reviewer). This plugin turns what they had in common into templates and
tools, and moves what differed into `team.toml`.

## Install

> Vendored upstream docs: these lines install capsule-team from its own marketplace (`ddu4/capsule`), which may not be public.
> In digiteam, `core/` ships inside the plugin: install digiteam instead (its README).

```bash
copilot plugin marketplace add ddu4/capsule      # Claude Code: /plugin marketplace add ddu4/capsule
copilot plugin install capsule-team@capsule      # Claude Code: /plugin install capsule-team@capsule
```

Optional: `capsule-mem@capsule` from the same marketplace, for harvesting linked threads. Details, live
local development and a read-only check: [INSTALL.md](INSTALL.md).

## Quick start

In the Copilot app, in a session whose working directory is the folder that should hold the team:

```
/team create [name]
```

The agent:

1. **Preflight.** Checks the folder.
   - Not under git: it offers `git init` with a whitelist `.gitignore`, so only `.team/` is tracked.
   - Two or more git checkouts directly under the folder (sub repos): it switches to *repo mode*.
2. **Opens the team-builder canvas.** It is one page:
   - **Folder**: where the team lives (`<folder>/.team`). Defaults to the chat's folder, shown as one line
     with **Change**; you type a path only when the chat has no folder or it can't hold a team.
   - **Team name**.
   - **Members**: one per repo or area. **Link threads…** opens a searchable list of every local thread
     (app name, folder, last activity, capsule badge), with suggested matches for that member at the top.
     Linked threads are harvested into the member's knowledge; nothing is sent to them.
   - **Add sub repo** (repo mode only): when two or more git checkouts sit directly under the folder,
     each member can take one or more of them (sorted by your recent commits). An unnamed member takes
     its first sub repo's name; a sub repo belongs to one member.
   - **Optional**: a reviewer, an ops seat, and a presenter (off by default; see "Presenter seat").

   **Create team** saves `.team/team.draft.toml` and tells the agent. Everything else gets defaults:
   - members are repo seats named after their repo, matched to your app projects and checkouts
   - profile `dev`
   - git handling from the folder

   The draft TOML can be edited before applying (ops profile, staffing, several repos per member).
3. **Applies** the draft after you confirm. It scaffolds `.team/` and copies the toolkit to `.team/bin/`.
4. **Harvests** the linked threads through capsule, if it is installed, after you confirm the cost.
5. **Starts the supervisor** as a detached session in the live folder (`workspace_type: "branch"` for a
   repository project; a folder project already runs in place). The supervisor imports
   the harvests, asks you to confirm the seat list, then staffs the seats by session id.

Without the canvas (Claude Code, or the extension disabled), the agent asks five questions (name,
members, threads per member, reviewer/ops, presenter) and writes the same draft.

**Light team for demos:** `/team create --light` skips the thread harvest and gives seats a one-minute
onboarding (read the repo rules, write a short card), so the team is up in a few minutes.

## Teams in a monorepo group folder

Many contexts are folders inside one repo, like `product/eng/feed/feed-lite`.
Run `/team` in the group's folder; each group gets its own `.team/`,
and several teams can live in one checkout.
- The suggested team name is the folder name (`feed-lite`), not the repo name.
- Seats' task worktrees go under `<repo>/.worktrees/team/<group path>/`, outside the group folder. That
  folder is ignored by the repo, or else through `.git/info/exclude`.
- Task branch IDs (`team/A-<id>`) must be unique within the target repository, even across teams.
  The helper reuses only the expected task-worktree directory; a branch that exists elsewhere is
  refused rather than adopted from another team.
- The group's generated `.gitignore` ignores its sub-repo names at any depth, which hides
  `.team/seats/<repo>/`. `/team share` names the file and the line to add (`!/.team/seats/*/`, after the
  generated block), and `team.py share` carries only that line to the PR.
- The app's project is the whole repo, so sessions start at the repo root. Kickoffs use absolute paths,
  and the supervisor `cd`s into the group folder first.
- Committing a group's `.team/` needs that group's owners to approve (the repo's ACLs).
- Opened from a worktree of the repo, `/team` points to the same group folder in the main checkout.

## Profiles

The canvas creates `dev` teams. An `ops` team (service seats, an access & secrets seat with an expiry
calendar, request and maintenance work files) is created by setting `profile = "ops"` in the draft before
applying.

| | dev | ops |
|---|---|---|
| Seats | one per repo, reviewer, ops (incidents) | one per service, access & secrets, reviewer |
| Optional in both | presenter (HTML, slides, diagrams, narrated videos) | presenter |
| Work types | consult, task, contract-change, review, incident | consult, task, request, maintenance, incident, review |
| Work files | `incidents/`, `contracts/` | `incidents/`, `requests/`, `maintenance/` + `maintenance.md` calendar |
| Headline outcomes | features, bugs found/resolved, incidents, PRs reviewed | requests fulfilled, maintenance done, access granted, expiries missed, incidents |

## What `.team/` holds

| File | Purpose |
|---|---|
| `protocol.md` | Core rules every seat reads on every assignment. Roles are generated from the seats; target 50 lines, cap 60 (`team.py check`). |
| `protocol-ref.md` | Details per type and flow (review loop, incidents, ops terminal, outcomes). |
| `kickoff/*.md` | Kickoff prompts for the supervisor and each seat role, filled by `team.py kickoff`. |
| `team.toml` | Parameters: team, seats, routing, metrics. **No ids**. |
| `team.local.json` | Session ids, project ids, linked threads, harvest and auth state. Personal, never committed. |
| `board.md`, `risks.md` | Assignments, open work files, decisions, retros; parked risks with re-check triggers. |
| `seats/<seat>/knowledge.jsonl` | Each seat's knowledge store (`kn.py`); `knowledge.md` is rendered from it. |
| `knowledge-schema.md`, `GENERIC.md` | Item schema; which files are generic, parametrized or team-specific. |
| `review/`, `cards/`, `out/`, `outcomes.jsonl`, `metrics/` | Reviewer files, seat cards, assignment outputs, verified outcomes, usage snapshots. |

**Message identity (0.4.0).** Board IDs such as `A-007` belong in message headers, not the app's
`assignment_id` field. Supervisors omit that field on new seat envelopes; seats use it in reports only
when the app supplied an assignment identity. An invented board ID can cause the app to reject delivery.
Existing teams keep their copied protocol/kickoff files; upgrading the plugin or refreshing `.team/bin/`
does not replace those files. Update their message guidance separately before relying on this fix.

**Sharing.** In a shared repo (repo mode, or any repo with a remote) `.team/` starts personal: it is added
to `.git/info/exclude` and the shared `.gitignore` never changes. In a folder the builder put under git,
`.team/` is committed by the supervisor (only `team.local.json` and the draft stay untracked).

**Sharing a team with teammates** (`sharing = "shared"`). `/team share` commits the team to its context
repo so others can start from it instead of building their own:

| Committed (shared) | Personal (`.git/info/exclude`) |
|---|---|
| `team.toml` (no machine paths or project ids), `protocol*.md`, `kickoff/`, `knowledge-schema.md`, `contracts/`, `cards/` | `team.local.json` (session ids, project ids, this machine's paths); `bin/` (the toolkit, installed from the plugin: context repos often allow no scripts) |
| `seats/<seat>/knowledge.jsonl` and `knowledge.md` (the reviewer's too), `review/patterns.md` | `board.md`, `risks.md`, `outcomes.jsonl`, `scorecard.md`, `metrics/`, `out/`, `incidents/`, `requests/`, `maintenance/`, `review/log.md` |

A teammate clones the repo and runs `/team join`: it writes their own `team.local.json` (checkouts and app
projects found on their machine), installs the toolkit into `.team/bin/` (rerun `/team join` after a plugin
update to refresh it), a fresh board, and starts their supervisor, whose seats begin from the
committed knowledge, with no canvas and no harvest. Machine paths are resolved per person
(`team.py paths`). Knowledge changes go back as PRs: `team.py share` copies changed shared files onto a
branch off the default branch in a worktree (the checkout never switches), and stops on a file a teammate
changed there too. After the PR merges, `team.py sync` brings the checkout's `.team/` up to date.
Teammates need capsule-team 0.4.0 or later for join-time toolkit installation; older releases
expect a committed `bin/`. If an older team still tracks toolkit files, join leaves them unchanged and
prints untracking guidance, so versions are not mixed. Custom local helpers are kept during refresh.
A context repo usually ignores its sub repo checkouts by name at any depth, which also hides
`.team/seats/<repo>/`; `share` stops and asks for `!/.team/seats/*/` in the repo's `.gitignore`, then carries only that line to the share branch (other local `.gitignore` edits stay local).
Two people adding items to the same seat at once can pick the same item id; `kn.py validate` flags it when
the PRs meet.

## Toolkit (`.team/bin/`, copied as-is, configured by `team.toml`)

| Tool | Does |
|---|---|
| `team.py` | Supervisor bookkeeping in one command each: `assign`, `close`, `decision`, `retro`, `outcome`, `risk`, `open incident\|request\|maintenance`, `kickoff`, `staff`, `harvest start\|status\|import`, `status` (`--json`: the open board rows), `check`, `paths`, `share`, `sync`, `link`/`unlink` (threads as a seat's harvest sources after creation), `context` (each session's context size, idle time, prompt-cache state and next cold-call cost; monitoring only, see protocol-ref "Context and cost"), `owner PATH...|-` (the seats whose `owns` cover each path; `--seat S` exits 1 listing the paths outside S's, for a report's edits-outside-owns line; 2 is a usage error), `worktree A-<id> [--branch <slug>]` (the task worktree on `team/A-<id>`, or `team/<slug>` for a public repo; PR work happens there, never in a session's own checkout, because the app renames a session after any PR whose branch that checkout has). `close` refuses a done seat assignment whose knowledge.jsonl did not change since `assign`, unless given `--knowledge "unchanged: <why>"`; `check` flags seats still on a hand-written knowledge.md. On a `host = "claude"` team, `staff --job --launched-at [--reseat]` also records the member's job, launch time and generation in `team.local.json` `members`, `member` reads those records and sets the cmux ids, and `paths --set claude_team_plugin=<dir>` points the `.team/bin/team` shim at a plugin checkout. Atomic writes under a lock. |
| `kn.py` | Seat knowledge store: add / update / supersede / retire / archive / render (12 KB budget) / query / stale / `due` / validate / `import-md` (moves a hand-written knowledge.md onto the store), with a secret scan on every write. Kinds include runbook, resource, secret_ref (names only), contact. |
| `capsule2kn.py` | Imports `capsule harvest export --all` JSONL (or a capsule) into seats: subkind → kind, `observed_at` → `as_of`, everything `observed`; walk-backs in the thread supersede or retire items imported earlier; `--route` sends items by kind, date or entity to the right seat. |
| `metrics.py` | Outcome ledger and scorecard: headline rows from `team.toml`, AI credits per team session from each session's `events.jsonl` (usage checkpoints; the session store as a fallback) with the supervisor's share, shown as unknown when no usage snapshot is newer than 48 h; human interventions counted from team sessions' events. |
| `opsterm.sh` | Shared tmux ops terminal with a safety gate: mutations need `--approved`, secret reads are refused, prose is not mistaken for commands; team-specific helpers and token paths come from `[ops]`. `classify` shows the gate's verdict; `human <helper>` prints the line a human types to run a human-only helper. `auth` stops at the first login prompt (30 s), and long waits print the pane's last line to stderr every 10 s; open the terminal canvas on the session before the first `auth`. Ops seats run a read-only readiness drill (auth, logs, pod exec, version trace) with the human after onboarding. |
| `present.py` | Presenter seat readiness: `check` reports what it can make now (HTML, silent video, narrated video) and what is missing, with the fix for each. Narration readiness comes from `[tts]`. Installs nothing and logs in nowhere. |
| `test-opsterm-gate.sh` | Gate regression test (268 cases), plus `bin/gate-cases.local` for team cases. Run after every gate edit. |
| `token-helper.example.sh` | Pattern for a secret helper that never prints a value. |
| `tts.py` | Text to speech for demos and presenter seats: `tts.py say "text" -o out.mp3`. Endpoint and auth come from `[tts]` (below); the token or key is never printed. Unchanged lines come from a cache (`~/.cache/team-tts`, or `[tts] cache_dir`; `--no-cache` to refresh); a response that is not audio is refused. |

### Models per seat (`[models]`)

Each new session gets a model from `team.toml`: the seat's own `model`, else `[models].<role>`
(supervisor, repo, service, reviewer, ops, access, presenter), else `[models].default`, else the app's default.
`team.py model <seat>` prints the choice; the supervisor passes it to `create_session`. A running session keeps
its model; a change applies to sessions created afterwards.
`team.py context` reports the last recorded input-token count, idle time and estimated prompt-cache
state, without changing sessions. Cold-call estimates use recorded cache-write prices, with bundled
model-rate estimates as a fallback; unknown rates stay unknown. Cache expiry comes from the usage record
when available, otherwise a five-minute estimate. Actual pricing and cache behavior may differ.

### Text to speech (`[tts]`)

Configure an OpenAI-compatible speech endpoint in `.team/team.toml`. Authentication uses an API key
from an environment variable or an Entra token obtained with the Azure CLI:

```toml
[tts]
url = "https://speech.example.com/openai/deployments/my-tts/audio/speech?api-version=2025-03-01-preview"
key_env = "TTS_API_KEY"          # export this variable outside the repository
# entra_resource = "<app-id>"   # alternatively, use an Entra token for your endpoint
voice = "alloy"
speed = 1.12
# login = "az"                  # auto (default) and az both use the Azure CLI
```

For token authentication, install the Azure CLI and sign in with `az login` (with `--tenant` if needed).
`tts.py` obtains a token with `az account get-access-token --resource <entra_resource>`.
Tokens and keys are never printed; redirects are refused so credentials cannot be forwarded to
another host. HTTPS is required except for loopback development endpoints.

## Presenter seat (optional)

Tick **Presenter** in the canvas (or answer yes to the last wizard question) to add a seat that turns the
team's write-ups into HTML explainers, slide decks, diagrams and short narrated videos. It is off by
default; once ticked it is `active` (staffed during the supervisor's onboarding), long-lived, and runs in the context root. It owns
`.team/seats/presenter/` and `.team/out/present/`, has no code repo, and is read-only on seat repos. It
never adds claims the source write-up does not support; each artifact has a `sources.md`. Skills it uses
when the session has them (none is required): `html-artifacts`, `html-slides`, `archify`, `docking`.

**What it needs.** HTML pages, slides and diagrams need nothing. Video and narration need:

| Need | For | Notes |
|---|---|---|
| ffmpeg (with libx264, aac, loudnorm) | video | system package (Homebrew: `brew install ffmpeg`) |
| cairo, pkg-config | installing Manim | system packages (`brew install cairo pkg-config`); not needed once Manim is installed |
| pango | optional | only if ManimPango has no wheel for the venv's Python and builds from source (`brew install pango`) |
| uv | creating the venv | or `python3.12 -m venv` + pip |
| Python 3.12 venv at `.team/seats/presenter/venv` | Manim | the newest Python may lack wheels for Manim's C extensions; 3.12 is known to work |
| Manim Community (0.22 tested) | video | `uv pip install --python .team/seats/presenter/venv/bin/python manim`; with Homebrew prefix it with `PKG_CONFIG_PATH=$(brew --prefix)/lib/pkgconfig` |
| LaTeX | optional | only for Manim `MathTex` / `Tex` |
| A speech endpoint and a login for it | narration | `[tts]` in `team.toml` ("Text to speech" above): an Entra token through the Azure CLI, or an api-key from an env var; without it the seat makes silent video |

**Readiness steps** (the seat's onboarding does these; the human only runs system installs):

1. `python3 .team/bin/present.py check` lists each need as `ok` or `MISS`, with the fix. It installs
   nothing, logs in nowhere and calls no service. Exit 0 means the full pipeline (video and narration)
   is ready.
2. System packages: the seat sends the supervisor `needs_input` with the printed command; the human runs
   it. The seat never installs outside its venv (a Python that uv has to download counts as outside).
3. venv and Manim: the seat runs the printed `uv venv` and `uv pip install` commands.
4. Narration (optional): add `[tts]` to `team.toml` ("Text to speech" above), then export the configured
   key or sign in with `az login`. The seat records each line with `tts.py say "<line>" -o clip.mp3`,
   which sends only that text and never prints the token or key.
5. Smoke test: a ~5 s Manim render with one narration line under `.team/out/present/_smoke/`, muxed to
   the output spec, then a look at an extracted frame. Then the seat writes `seats/presenter/style.md`
   (palette, installed fonts, pacing, scene patterns) and reports to the supervisor.

Videos follow `protocol-ref.md` "Presenting": Manim rendered silent, one narration clip per shot padded
to the shot length, two-pass loudnorm to -16 LUFS, AAC 48 kHz, SRT captions also embedded (`mov_text`),
1920x1080 30 fps H.264 `yuv420p` `+faststart`, no `-shortest` when muxing captions. The venv and
`*.mp4` under `out/present/` are git-ignored (new teams get the ignore lines; `present.py check` flags an
older team that lacks them).

## Capsule (optional)

The team needs only its own files and toolkit. When the `capsule-mem` plugin (same marketplace,
`copilot plugin install capsule-mem@capsule`) is installed:
- `/team create` estimates harvest cost with `capsule harvest estimate` and starts `capsule harvest` for
  each linked thread.
- The supervisor tracks harvests with `team.py harvest status` (capsule's `harvest status --json`) and
  imports finished ones with `team.py harvest import`. `team.py harvest start` re-runs threads that have
  new turns; the next import adds only new items and applies walk-backs to items imported earlier.
- Long-lived seats can run `capsule on` to survive compaction.

Needs capsule 0.20+ (`harvest status --json`). The CLI is found at `$CAPSULE_CLI`, team.toml
`[toolkit].capsule_cli`, or `~/.copilot/capsule/bin/capsule`; the last one exists only after capsule's
inject hook has run once (any prompt in any session after installing capsule). The harvest export format
is a contract between the two plugins, pinned by `tests/test_capsule_contract.py`. Without capsule,
seats harvest their linked threads themselves during onboarding (they read the transcripts directly;
nothing is woken). Without capsule:
- Linking threads in the canvas works the same; the picker notes there is no harvest cost.
- `draft-check` shows windows but no credits.
- Each seat's kickoff says its store starts empty and its offline harvest fills it.
- `team.py harvest status` reports capsule as not installed, without failing.
- A `~/.copilot/capsule/bin/capsule` link left behind by an uninstalled capsule counts as not installed.

## Requirements

- Python 3.11+ (`tomllib`), git, bash. A presenter seat needs more for video (see "Presenter seat"). When the first `python3` on PATH is older (macOS ships 3.9), `/team` uses a newer installed one; if there is none, it offers to install one (`brew install python@3.12`). tmux only for `opsterm.sh`. Node is provided by the app for the canvas.
- The Copilot app for the canvas and for `create_session`. On Claude Code, `/team create` stops after
  apply and prints the supervisor kickoff.

## Troubleshooting

- `No canvas "team-builder" is registered` in a folder with its own app config (`.github/extensions`,
  hooks, `github-app.yml`): the app loads a session's extensions only after you trust that config, and
  only when the session is idle. Accept the trust banner, let the turn end, and say `retry`. Preflight's
  `canvas:` line says which case applies.
- `No canvas "team-builder" is registered` and preflight says `DISABLED`: the app has the extension disabled. It is listed as
  `plugin:capsule-team:team-builder` under `extensions.disabledExtensions` in `~/.copilot/settings.json`. Enable it
  in the app's extension settings and reload, or answer the agent's questions instead.
- The canvas says `No Python 3.11+ found`: the app's PATH only has an older `python3`. Set `TEAM_PYTHON`
  to a 3.11+ interpreter in the environment the app starts with.

## Development

```bash
python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests
claude plugin validate plugins/capsule-team
```

`claude plugin validate` reports the `extensions` field as unknown; Claude Code ignores it, and the
Copilot app uses it to load the canvas. Tests use stdlib only, synthetic fixtures and a fake HOME. They make no LLM calls and touch no real
sessions or tmux. `tests/fixtures/canvas_harness.mjs` runs the canvas server with a stub SDK.

| Path | Role |
|---|---|
| `commands/team.md` | The `/team` command: the agent's flow |
| `scripts/team_cli.py` | Backend for the command and the canvas (`create preflight\|sessions\|suggest\|projects\|map\|propose\|estimate\|draft-*\|apply\|harvest\|kickoff\|record`). `propose` suggests members from the sub repo checkouts of a repo-mode folder; for any other folder it proposes seats by area from `map` (CLI only). |
| `scripts/seatmap.py` | `create map` (areas, docs, coupling, activity, external knowledge, plan) and the seat proposal by area: budget, cohesion, distinct knowledge, timing, profile seats; each seat with `owns`, starting knowledge and `why`. |
| `scripts/preflight.py`, `catalog.py`, `draft.py`, `scaffold.py`, `harvest.py` | Folder checks; sessions and projects; draft schema and TOML; `.team/` scaffolding; capsule harvest estimate |
| `templates/{common,dev,ops}/` | `.team/` templates (`{{#profile}}` blocks, `{{keys}}`) |
| `toolkit/bin/` | The toolkit copied into every team |
| `extensions/team-builder/` | The canvas (`extension.mjs` wiring, `data.mjs` backend calls, `page.html` one-page form) |

## Later

The same canvas becomes a team dashboard (seats, status, board, scorecard). A broader toolkit upgrade
workflow for existing personal/local teams, and day-to-day `/team status|assign|retro` commands, are planned.
