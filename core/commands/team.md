---
description: "Build a team of long-lived sessions for a context too big for one thread: a supervisor plus expert seats that each own a repo or service, its setup and its knowledge. Subcommands: create [name], share, join, link <seat>."
argument-hint: 'create [name] [--light] | share | join | link <seat>'
allowed-tools: [Bash, bash, Read, view, Write, create, Edit, edit, AskUserQuestion, ask_user, Skill]
---

# /team

**Request**: `$ARGUMENTS`

With no subcommand, or an unknown one, explain `create`, `share`, `join` and `link` in one line each and stop.

**Folder rule (every subcommand):** a team lives in the main checkout, never in a git worktree (app worktree
sessions come and go, and seats share the live `.team/`). If preflight prints `WORKTREE: <main>` or join
says `is a git worktree of`, stop and tell the user to start `/team` in a chat on `<main>` (or rerun with
`--folder <main>` when they ask you to).

Every subcommand finds the scripts the same way (reuse `TEAM=` later). The plugin root is
`${CLAUDE_PLUGIN_ROOT}` on Claude Code (substituted in this exact form only; `${CLAUDE_PLUGIN_ROOT:-}` is not), else
the Copilot install (`~/.copilot/installed-plugins/capsule/capsule-team`, or `plugins/capsule-team` in a local
directory marketplace registered in `~/.copilot/settings.json`):

```bash
TEAM="${CLAUDE_PLUGIN_ROOT}/scripts/team_cli.py"
for c in ~/.copilot/installed-plugins/*/capsule-team $(sed -n 's#.*"path": *"\([^"]*\)".*#\1/plugins/capsule-team#p' ~/.copilot/settings.json 2>/dev/null); do [ -f "$TEAM" ] && break; TEAM="$c/scripts/team_cli.py"; done
```

**Host claude** (Claude Code with the claude-team `digiteam` plugin, which sets `TEAM` to its `core/scripts/team_cli.py`
and sends you here). Members are Claude Code background sessions, so `create` and `join` change like this:
- Pass `--host claude` to `create preflight`, `sessions`, `suggest`, `propose` and `estimate`; the draft's `team` gets
  `"host": "claude"`. No canvas: use step 2b, asking with `AskUserQuestion`. No `reuse`: a seat is a new session, so
  link that thread instead (the seat reads it during onboarding).
- Preflight prints `trust:`, judged as the folder will be after create's `git init` (a repo root doesn't inherit its
  parent's trust); `draft-check` judges it again for the draft's `git_init`. When either says the folder isn't trusted,
  give the human the warning line word for word (run `claude` in the folder once and choose "Yes, I trust this
  folder"): the supervisor can't start before that. If the folder isn't a git repo yet, ask for it after `apply` and
  before step 6: until create's `git init`, Claude Code inherits the parent's trust and shows no prompt to accept.
- Skip step 4 (no app projects) and step 5 (no capsule harvest: seats read linked threads with `team.py transcript`).
- Step 6: from the folder, run `"<folder>/.team/bin/team" staff supervisor --assignment A-001` (no `create_session`
  and no `create record`: `staff` records the supervisor). Exit 4 with "Claude Code doesn't trust …": relay the line
  and stop. Then `"<folder>/.team/bin/team" view command --write` adds "Team: <name>" to `<folder>/.cmux/cmux.json`
  for cmux; if this build has no `view` yet, tell the human to run it later. The file holds this machine's paths,
  so apply excludes `/.cmux/` in `.git/info/exclude`. A repo that already commits `.cmux/cmux.json` keeps tracking
  it (`git rm --cached .cmux/cmux.json`); a team made before this exclude existed adds `/.cmux/` there by hand.
- Step 7: name the supervisor as `"<folder>/.team/bin/team" status` shows it (no app URL). Then say: open the team
  in cmux, from a cmux terminal: the Command Palette's "Team: <name>", or `"<folder>/.team/bin/team" view`. Do it
  again after each cmux start (cmux restores the tabs as fresh shells; `view` restarts them). The supervisor's
  questions are answered in its tab.
- `join`: run `create join --folder "<folder>"` without `--kickoff` and skip `list_projects`. Relay a "doesn't
  trust" note word for word. The second response asks once, then runs
  `"<folder>/.team/bin/team" staff supervisor --assignment <onboarding id>` instead of `create_session` and
  `create record`. Its launch prompt can't carry the human's OK, so the supervisor asks for the staffing OK once
  more. A rerun with `--force` keeps the members' records: their jobs belong to `.team/bin/team` (`down --rm`
  removes them).

## create [name]: start fast

Your **first response** makes these two calls **together, in one batch**, with no other step before them:

1. bash (folder = the cwd, unless the user named another one; `[--name]` only if the user gave one):

```bash
TEAM="${CLAUDE_PLUGIN_ROOT}/scripts/team_cli.py"
for c in ~/.copilot/installed-plugins/*/capsule-team $(sed -n 's#.*"path": *"\([^"]*\)".*#\1/plugins/capsule-team#p' ~/.copilot/settings.json 2>/dev/null); do [ -f "$TEAM" ] && break; TEAM="$c/scripts/team_cli.py"; done
echo "TEAM=$TEAM"; python3 "$TEAM" create preflight --folder "<folder>" [--name "<name>"]
```

2. `open_canvas` with canvasId `team-builder`, instanceId `team-builder`, input `{"name": "<name>"}` (omit
   `name` when the user gave none; the canvas suggests one). Add `"folder": "<abs path>"` only when the
   user named a folder other than the cwd. The canvas defaults to this chat's folder and runs its own
   checks, so it does not wait for preflight. Skip this call on Claude Code.

Do not call `list_projects` or `set_projects` for the canvas: it reads the app's projects itself. Do not
ask anything before these two calls; questions come later.

Then read the preflight output. **If it has a `WORKTREE: <main>` line, this chat is in a git worktree:** say
that the team goes in the main checkout `<main>` (the canvas has already moved there), and use `<main>` as
the folder for every later step. Never create `.team/` in the worktree.

Then reply in a few lines:
- `folder ... (missing)` or `.team: team exists` (show `python3 <folder>/.team/bin/team.py status`): say
  so and stop. The canvas shows the same message.
- The bash output contains `PYTHON_UPGRADE`: the machine has no Python 3.11+. ask_user: "/team needs
  Python 3.11+. Install it with `brew install python@3.12`?" (offer the printed alternatives off macOS).
  On yes, run the install, check `python3.12 --version`, then start `/team` again. Never edit the
  scripts to work around it.
- a warning saying a shared team is committed here: say "this repo already has a shared team; use
  `/team join`" and stop.
- otherwise: the canvas is one page with the folder, the team name, and the members. Each member has
  **Link threads…** to pick local threads to harvest, and **Add sub repo** when the folder holds two or
  more git checkouts (repo mode). A reviewer, an ops and a presenter seat are optional.
- **Create team** saves the draft and messages you. Mention git init only as "I'll ask before running
  git init" when preflight says `not a git repo`.

**Seat proposal** (when preflight says `repo mode: no`; read-only and free): run
`python3 "$TEAM" create propose --folder "<folder>" --json` (`--presenter` only when the human asked for a
presenter; `--ref <path>` for another checkout or doc the team must know). It maps the folder (`create map`:
areas, docs, coupling, activity, external knowledge, plan) and proposes seats by design §8.1's rules: a seat
aims to start under a 60k-token budget, areas that change together stay in one seat (flagged when that seat is
over the budget; under 30 commits of history coupling is unknown, so seats split by size and docs and say so), an external system with its own
checkout, over 10k tokens of docs and two or more milestones gets its own read-only seat, later milestones
make a seat `lazy`. Show each proposed seat in one line: name, staffing, what it owns, and its first `why`
line (the numbers), then the `contracts` and `flags`. The canvas shows the same proposal ("Proposed seats",
every `why`) and "Use these seats" fills its members; say the human edits them there (or in the questions
in 2b) before anything is written. In repo mode, skip this: the canvas offers sub repos instead.

Then stop and wait. Reuse the printed `TEAM=` path in later steps.

Rules for every step: read-only steps are free; anything that writes outside `.team/`, creates a session
or spends credits needs the human's OK first (ask_user). Session and project ids never go into
`team.toml`; they go to `team.local.json`.

### 2. When the draft arrives

When the message "Team draft saved to <path>" arrives (or the user says the draft is ready), go to step 3.
`invoke_canvas_action` action `get_draft` returns what the canvas holds at any time.

Defaults the page does not ask about:
- members are repo seats named after their repo
- every member and a ticked reviewer, ops or presenter seat is staffed at the supervisor's onboarding
  (the presenter's onboarding sets up its toolchain)
- profile `dev`
- a folder outside git gets `git init` with a whitelist (asked at apply); in an existing repo `.team/`
  stays personal via `.git/info/exclude`

To change any of these, edit the draft TOML before applying ("Draft shape" below).

If `open_canvas` fails with `No canvas "team-builder" is registered`, read the preflight `canvas:` line:
- `DISABLED in app settings`: the extension is listed as `plugin:capsule-team:team-builder` under
  `extensions.disabledExtensions` in `~/.copilot/settings.json`. Tell the user to enable it in the app's
  extension settings, do not edit that file yourself, and offer the questions below instead.
- `enabled`: the session's extensions have not loaded yet. The cause is a brand-new session, a just-installed
  plugin, or a folder with its own app config (`repo config ...` on that line), whose extensions load
  only after the user trusts it and the session is idle. Run `sleep 10` and call `open_canvas` once more.
  If it still fails, do not ask anything (a pending question keeps the session busy and blocks the reload).
  Reply in two lines and end your turn: "The canvas hasn't loaded in this session yet. If the app shows a
  banner to trust this repository's configuration, accept it. Then reply `retry`." On `retry`, call
  `open_canvas` again. If it fails a third time, offer the questions below.

### 2b. Without the canvas (Claude Code, or the extension is disabled)

Ask with ask_user, one question at a time:

1. Team name (offer the preflight suggestion as the first choice).
2. Member names: freeform, comma-separated, one per repo or area. In repo mode, first list the
   sub repo checkouts (`create preflight --json`: `subrepos` with `checkout` and `is_git`) with
   your recent commit counts, and say a member may name one or more of them (`api=payments-api+payments-web`);
   those become the member's `repos` and `repo_paths`. Otherwise, show the seat proposal (above) with every
   `why` line of each seat, and ask "Use these seats (Recommended)", "Change them", "Name my own". A proposed
   seat goes into the draft with its `name`, `role`, `repos`, `repo_paths`, `owns`, `entities` and `staffing`, and its
   `knowledge` docs are named in the review (step 3) so the human knows what each seat reads first. The proposal's
   `contracts` go into the draft as `contract` (`seats`, `shared_commits`, `hints`); the first apply writes a stub for
   each in `contracts/`, and later runs (even `--force`) leave `contracts/` to the supervisor.
3. For each member: `python3 "$TEAM" create suggest --seat-json '{"name": "<m>", "repos": ["<m>"]}'`.
   Offer the top matches as choices, plus "None". The chosen threads are harvested into that member. A
   thread goes to one member only.
4. "Add a reviewer and an ops seat?" with choices "Both (Recommended)", "Reviewer only", "Ops only", "Neither". A chosen seat gets `staffing = "active"`.
5. "Add a presenter seat? It turns the team's write-ups into HTML pages, slides, diagrams and narrated
   videos; its onboarding checks and sets up the tools (ffmpeg, Manim, optional text-to-speech) and asks
   you before any system install." with choices "No (Recommended)", "Yes". Yes adds
   `{"name": "presenter", "role": "presenter", "staffing": "active"}`.

Then write the draft (JSON on stdin, same shape as "Draft shape"):
`python3 "$TEAM" create draft-write --draft -`. It fills in each member's project and checkout.

### 3. Review and apply

```bash
python3 "$TEAM" create draft-check --draft "<folder>/.team/team.draft.toml"
python3 "$TEAM" create apply --folder "<folder>" --dry-run
```

Fix `error:` lines with the user (canvas or questions) before going on. Show the user, in a few
lines: the members and optional seats, the linked threads with the harvest windows and credits, and the
approvals list (git init, harvest, sessions). Then ask_user: "Apply (Recommended)", "Edit the draft",
"Cancel". This one answer covers git init and writing `.team/`. On apply:

```bash
python3 "$TEAM" create apply --folder "<folder>"
```

It scaffolds `.team/` (protocol, kickoffs, templates, `team.toml`, `team.local.json`), copies the toolkit
to `.team/bin/`, runs git init or the exclude step, adds the supervisor's onboarding row `A-001`, runs
`team.py check` and `kn.py validate`, and in local mode commits `.team/`. Report any `FAIL` line. For who owns
what and which contracts exist, use apply's `owns (<seat>)` and `contracts:` lines: they come from the applied
`team.toml` and `contracts/`, which a re-run keeps, not from the draft.

### 4. Context project

The supervisor needs an app project for the folder. Call `list_projects` now and pick the project
whose `main_repo_path` is the folder (several: prefer the most recently opened). None: ask the user,
then `create_project` with `path: "<folder>"`. Keep its id; step 6 records it.

### 5. Harvest the linked threads (spends credits)

**Light team** (`/team create --light`, for demos): before applying, set `light = true` under `[team]`
in the draft (`create draft-write` with the draft's JSON plus `"light": true`). Skip this harvest step
entirely. Seats then do a one-minute onboarding (read rules, write a short card), so the team is up in
a few minutes instead of about ten. To upgrade later to a full team: delete the `light = true` line from both
`.team/team.draft.toml` (apply renders from the draft) and `.team/team.toml` (apply keeps an existing
team.toml), delete only `.team/kickoff/seat.md` and `.team/kickoff/supervisor.md` (the only light-rendered
files), then run `create apply` without `--force`: it recreates the missing kickoffs in full and keeps the
board, risks and other team state. Then run this harvest step and send each seat its new kickoff.

Only when the draft links threads and the preflight found capsule (0.20+). The `draft-check` output lists
windows and credits per thread (`capsule harvest estimate`; `basis` says whether the per-window cost is
measured or configured). Ask_user with the total, offering the model: the capsule default, or a cheaper
model (measured on gpt-5.6-luna: about 1.6 credits per window). Then:

```bash
python3 "$TEAM" create harvest start --folder "<folder>" [--model <model>]
```

Harvests run in the background; do not wait. The supervisor imports them when they finish. Without
capsule, skip this step: each seat harvests its linked threads offline during onboarding.

### 6. Start the supervisor (Copilot app)

```bash
python3 "$TEAM" create kickoff supervisor --folder "<folder>" --assignment A-001
```

Call `create_session` with:
- `project_id`: the context project from step 4
- `detached: true` (a top-level session, not nested under this one)
- `workspace_type`: set it from the project's `container_kind` in `list_projects`:
  - `repository` → `"branch"` (the session works in the live context root, not a worktree copy)
  - `folder` → omit it (folder sessions already run in the folder itself; `"branch"` is rejected there)

  Read `container_kind` from a `list_projects` call made just before `create_session`. The app can turn a
  `folder` project into a `repository` one after git init, so an earlier answer may be stale. Never omit
  `workspace_type` for a `repository` project: the session would get a worktree with a stale `.team/` copy.
- `name`: "<team> supervisor"
- `kickoff`: `{"prompt": <the launch prompt below>, "mode": "interactive"}`, plus `"model"` set to the output
  of `python3 <folder>/.team/bin/team.py model supervisor` when it is not empty. **Always pass
  `"mode": "interactive"`**: without it the app starts the session in plan mode, approving that plan can
  switch it to autopilot, and in autopilot `ask_user` cannot reach the human (staffing then stalls).

The launch prompt is short, so nothing gets lost or retyped (the full kickoff is about 5k characters; pasted
into `create_session` it has been cut off). The supervisor runs in the team folder, so it renders its own kickoff:

```text
You are the supervisor of the `<team>` team. Run `cd "<folder>" && python3 .team/bin/team.py kickoff supervisor
--assignment <A-id>` and follow its printed text exactly: it is your full kickoff.
```

Add `Staffing of the active seats (<names>) is already approved by the human; do not ask again.` only when the
human approved staffing in this conversation (join does; create leaves it to the supervisor).

Then record it:

```bash
python3 "$TEAM" create record --folder "<folder>" --supervisor <session id> --context-project <project id>
```

Claude Code has no `create_session`: with the claude-team plugin, follow "Host claude" above. Otherwise print the
kickoff and tell the user to start a session in the folder with it, then run the `record` command with that
session's id.

### 7. Report

In a few lines: where the team lives, seats by staffing, harvests started (thread → seat), the
supervisor session (link it with its app URL from `list_sessions_and_chats`), and that the supervisor
will ask before staffing seats. Mention `python3 <folder>/.team/bin/team.py status` for later.

---

## share: commit this team to its context repo

For a team in a repo with a remote (personal mode), so teammates can `/team join` it.

1. `python3 "$TEAM" create share --folder <folder> --dry-run`: show what moves out of `team.toml` (machine
   paths, project ids) into the personal `team.local.json`, and ask the human (ask_user).
2. `python3 "$TEAM" create share --folder <folder>`: sets `sharing = "shared"`, swaps the exclude lines so
   rules, kickoffs and seat knowledge become committable while the board, outcomes, work files,
   `team.local.json` and the toolkit (`bin/`, installed from the plugin by `join`) stay personal. Tell the
   human that teammates need capsule-team 0.4.0 or later for join-time toolkit installation; older releases
   expect committed toolkit files. Kickoffs of a team made by `/team create` are re-rendered.
3. If it warns that the repo's `.gitignore` hides seat folders, add the printed `!/.team/seats/*/` line to
   the repo's `.gitignore` (it goes into the same PR). Show `git status --short .team` and scan the files for anything private (names of people, internal
   URLs that should not be shared, secrets). Then, with the human's OK,
   `python3 <folder>/.team/bin/team.py share` puts them on a branch off the default branch (the checkout
   is untouched) and pushes it; open a draft PR from the worktree it prints with `gh pr create --draft`.
4. Tell the user to message their supervisor that the team is now shared (its kickoff rules changed).

## link <seat>: link existing threads to a seat after the team is made

Run in the team's folder. Find the threads: `python3 "$TEAM" create sessions --query "<words>" --json` (or
`create suggest --seat-json '{"name": "<seat>", "repos": [...]}'` for ranked matches), and show them with
names, folders and last activity. Ask the user which to link (ask_user, multi-select via a list). Then:

```bash
python3 <folder>/.team/bin/team.py link <seat> --session <id> [--session <id> ...]
python3 <folder>/.team/bin/team.py harvest start --session <id>   # per thread; asks nothing of the thread, spends credits
```

Ask before `harvest start` (it spends credits; `create estimate --session <id>` prices it). Without capsule,
skip the harvest: tell the user to message the seat to read those threads offline (its kickoff explains how).
The supervisor imports finished harvests with `team.py harvest import`.

## join: set up a teammate's shared team

For a context repo whose `.team/` is committed with `sharing = "shared"`. No canvas and no harvest: the
seats start from the committed knowledge. `join` writes only under `.team/` and `.git/info/exclude`, so it
runs without asking; the one question is before the supervisor session is created.

**First response**: these two calls together, in one batch:

1. bash (folder = the cwd unless the user named one):

```bash
TEAM="${CLAUDE_PLUGIN_ROOT}/scripts/team_cli.py"
for c in ~/.copilot/installed-plugins/*/capsule-team $(sed -n 's#.*"path": *"\([^"]*\)".*#\1/plugins/capsule-team#p' ~/.copilot/settings.json 2>/dev/null); do [ -f "$TEAM" ] && break; TEAM="$c/scripts/team_cli.py"; done
echo "TEAM=$TEAM"; python3 "$TEAM" create join --folder "<folder>" --kickoff
```

2. `list_projects` (for the context project's `id` and `container_kind`; Claude Code: skip).

The output lists the seats' checkouts, the context project, the onboarding assignment, and ends with the
supervisor kickoff between `--- kickoff` and `--- end kickoff`. If it says `is a git worktree of`, follow
the folder rule above. If it says `already set up here` (that rerun also refreshes `.team/bin/` after a plugin
update), show
`python3 <folder>/.team/bin/team.py status` and stop.

**Second response**: one ask_user: "Start your supervisor for <team> and staff its <n> active seats
(<names>)?" Mention a missing context project (offer `create_project`) or missing checkouts of **active** seats
only. On yes, `create_session` exactly as in create step 6: `detached: true`, `workspace_type` from
`container_kind`, name `<team> supervisor`, `"mode": "interactive"`, and the short launch prompt with the
`supervisor onboarding assignment` id from the output plus the "staffing already approved" line (the human
just approved it). Then `python3 "$TEAM" create record --folder <folder> --supervisor <id> --context-project
<project id>`, and report as in create step 7.

## Draft shape

`.team/team.draft.toml` (personal: it holds ids). JSON input to `draft-write` uses the same keys. The
canvas writes only the starred keys; the rest are defaults you can edit before applying.

```toml
[team]
name = "payments"                  # * lowercase kebab-case
folder = "/abs/context/root"       # *
profile = "dev"                    # dev | ops
sharing = "personal"               # personal (.git/info/exclude) | local (.team/ committed) | shared (see share)
git_init = false                   # true: apply runs git init + whitelist .gitignore

[[seat]]
name = "payments-api"              # * a member; role repo, repos = [name] unless given
sources = ["<session id>", ...]    # * linked threads, harvested into this member; one member per thread
repos = ["payments-api"]           # * sub repos picked in the canvas (repo mode), else [name]
repo_paths = { payments-api = "/abs/folder/payments-api" }   # * their checkouts (filled from projects otherwise)
staffing = "active"                # active | lazy (first assignment) | dormant (listed only)

[[seat]]
name = "reviewer"                  # * optional seat
role = "reviewer"                  # reviewer | ops | access | presenter | service | repo
staffing = "active"                # * ticked in the canvas: staffed at onboarding

[[seat]]
name = "presenter"                 # * optional seat: HTML pages, slides, diagrams, narrated videos
role = "presenter"
staffing = "active"                # * a selected presenter is staffed at onboarding
```

## Rules

- Never edit files under `.team/` by hand during creation; the scripts validate and write them.
- Never commit `.team/` in a shared (personal-mode) repo except through `share`, and never touch the shared `.gitignore` except to add the `!/.team/seats/*/` line that `share` prints.
- Never wake or message an existing thread during creation. Linking a thread only records its id.
- Ask before: git init, `create_project`, harvest (credits), `create_session`.
- No secrets in drafts, `team.toml`, kickoffs or messages.
