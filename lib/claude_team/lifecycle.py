"""The seat lifecycle (runtime--core §2.2): `staff`, `up` (and `up --revive`), `reseat`, `compact`, `down`, `wake`,
`status`, `doctor`.

Every `claude` call goes through launcher.Claude (the env guard, job ids, `--all`). A verb acts on a job only when
a fresh row matches both the member's exact name and its recorded session id (core--runtime inv. 3); ids from
team.local.json are hints. One command acts on a member at a time (`.team/run/locks/<m>`).
"""
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import config, envguard, launcher
from . import status as status_mod
from .core import Core
from .errors import (ENVIRONMENT, FAILED, OK, REFUSED, TIMEOUT, USAGE, Busy, EnvironmentProblem, Refused, TeamError,
                     TimedOut)
from .launcher import Claude, LaunchSpec
from .runstate import RunState

ROLE_AGENTS = {"supervisor": "supervisor", "reviewer": "reviewer", "ops": "ops", "access": "access",
               "presenter": "presenter"}  # every other role runs the `seat` agent
MARKER_RE = re.compile(r"^\[team prompt: (kickoff|resume|revive|compact)\b")  # contract A11 (L4)


def team_prompt(kind, text, assignment=None):
    """`text` with the A11 marker `[team prompt: <kind> [<A-id>]]` as its first line, unless it already has one: core's
    readers tell a prompt the team injected from human input by it (`--bg` prompts are recorded as origin human)."""
    if MARKER_RE.match(text):
        return text
    return f"[team prompt: {kind}{' ' + assignment if assignment else ''}]\n{text}"


REVIVE_PROMPT = team_prompt("revive", (
    "You were revived with `team up --revive` after `team down --rm`. Resume from your card, your knowledge "
    "(seats/<you>/knowledge.md) and the board, and tell the supervisor you are back before starting new work."))
LIVE_STATES = ("working", "needs_input", "idle")
RESEAT_BUSY = ("a reseat of {m} is in progress (or was interrupted): `team reseat {m} --yes --assignment A-<nnn>` "
               "finishes it")


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Result:
    member: str
    action: str
    detail: str = ""
    code: int = OK
    job_id: str | None = None
    session_id: str | None = None
    extra: dict = field(default_factory=dict)  # verb-specific keys (reseat: old, new, generation)

    def as_json(self):
        return {"member": self.member, "action": self.action, "job_id": self.job_id, "session_id": self.session_id,
                "detail": self.detail or None, **self.extra}

    def text(self):
        ids = f" (job {self.job_id})" if self.job_id else ""
        return f"{self.member}: {self.action}{ids}" + (f": {self.detail}" if self.detail else "")


def exit_code(results):
    codes = {r.code for r in results}
    for c in (FAILED, TIMEOUT, ENVIRONMENT, REFUSED):
        if c in codes:
            return c
    return OK


@dataclass
class Ctx:
    root: Path
    team: config.Team
    core: Core
    run: RunState
    claude_factory: object = None  # () -> Claude; lazy, so `status` still prints when claude is missing
    plugin_root: Path = config.PLUGIN_ROOT
    caller_session: str | None = None
    settings_extra: dict = field(default_factory=dict)  # tests: a fake gateway (apiKeyHelper + ANTHROPIC_BASE_URL)
    clock: object = utc_now
    wake_timeout: float = 30.0
    compact_grace: float = 1.5  # `team compact`: a send that already passed its hook lands before the stop
    err: object = sys.stderr
    _claude: Claude | None = None

    @property
    def claude(self):
        if self._claude is None:
            self._claude = self.claude_factory() if self.claude_factory else Claude(env_pass=self.team.env_pass)
        return self._claude

    def warn(self, msg):
        print(f"team: warning: {msg}", file=self.err)

    def caller(self, records):
        """The member whose session runs this command (CLAUDE_CODE_SESSION_ID is per session, spikes E-B8)."""
        if not self.caller_session:
            return None
        return next((m for m, r in records.items() if r.get("session_id") == self.caller_session), None)


def make_ctx(root):
    team = config.load_team(root)
    return Ctx(root=Path(root), team=team, core=Core(root), run=RunState(Path(root) / ".team" / "run"),
               caller_session=os.environ.get("CLAUDE_CODE_SESSION_ID") or None)


# ---------- the daemon check (design §7.4, contract A-E1) ----------

def provider_of(names):
    names = set(names)
    for n, p in (("CLAUDE_CODE_USE_BEDROCK", "bedrock"), ("CLAUDE_CODE_USE_VERTEX", "vertex"),
                 ("CLAUDE_CODE_USE_FOUNDRY", "foundry")):
        if n in names:
            return p
    return "firstParty"


def launch_settings(ctx):
    """`--settings` for a launch: team mail accepted, no auto-worktree, the team's own tools pre-allowed (team mail and
    the team CLI), and the non-secret provider selectors the call passes (a gateway set only in the launching env
    would be lost on respawn, design §6)."""
    env = {k: v for k, v in ctx.claude.env.items() if k in envguard.PROVIDER_NAMES}
    extra = dict(ctx.settings_extra)
    env.update(extra.pop("env", {}) or {})
    perms = extra.pop("permissions", None) or {}
    s = {"crossSessionInbound": "accept", "worktree": {"bgIsolation": "none"}}
    if env:
        s["env"] = env
    s.update(extra)
    s["disableClaudeAiConnectors"] = True  # no Claude cloud features (design decision 4); extra settings can't undo it
    # A guard: idle compaction doesn't run in --bg today (design §6); if it ever does, a seat's conversation must not be
    # compacted behind the team's back (design §7.5). The team's extra settings can't undo it; managed (policy)
    # settings still outrank --settings in Claude Code's precedence.
    s["idleCompaction"] = False
    s["permissions"] = {**perms,
                        "allow": ["SendMessage", f"Bash({ctx.root}/.team/bin/team:*)",
                                  *[a for a in perms.get("allow") or [] if not a.startswith("mcp__claude_ai_")]],
                        "deny": [CONNECTOR_DENY, *[d for d in perms.get("deny") or [] if d != CONNECTOR_DENY]]}
    return s


def daemon_findings(ctx):
    seat_env = set(launch_settings(ctx).get("env", {}))
    st = ctx.claude.daemon_status()
    if not st.running:
        return {"daemon": "not_running", "pid": None, "tainted": False, "names": [], "secret_shaped": [],
                "unexpected": [], "provider": provider_of(set(ctx.claude.env) | seat_env)}
    names = launcher.process_env_names(st.pid)
    if names is None:
        return {"daemon": "unknown", "pid": st.pid, "tainted": None, "names": [], "secret_shaped": [],
                "unexpected": [], "provider": provider_of(seat_env)}
    f = envguard.daemon_env_findings(names, ctx.team.env_pass)
    return {"daemon": "running", "pid": st.pid, "tainted": bool(f["refuse"]), "names": f["refuse"],
            "secret_shaped": f["secret_shaped"], "unexpected": f["unexpected"],
            "provider": provider_of(set(names) | seat_env)}


AUTO_MODES = (None, "", "auto")
CONNECTOR_DENY = "mcp__claude_ai_*"  # every claude.ai connector's tools (servers named claude_ai_<connector>)


def connectors_denied(settings):
    return bool(settings.get("disableClaudeAiConnectors")) and CONNECTOR_DENY in (
        (settings.get("permissions") or {}).get("deny") or [])


def _global_config(env):
    d = env.get("CLAUDE_CONFIG_DIR")
    return Path(d) / ".claude.json" if d else Path(env.get("HOME") or Path.home()) / ".claude.json"


def claude_config_dir(env):
    return Path(env.get("CLAUDE_CONFIG_DIR") or Path(env.get("HOME") or Path.home()) / ".claude")


def transcript_path(env, session_id):
    """The session's transcript, `<config>/projects/<cwd slug>/<session id>.jsonl` (2.1.332), or None."""
    found = list(claude_config_dir(env).glob(f"projects/*/{session_id}.jsonl")) if session_id else []
    return max(found, key=lambda f: f.stat().st_mtime) if found else None


def trust_problem(ctx):
    """Claude Code (2.1.332) runs a session only in a trusted folder: the nearest folder at or above the root whose
    trust prompt was accepted (`projects.<dir>.hasTrustDialogAccepted` in its global config), looking no higher than
    the git repo root, so a repo doesn't inherit its parent's trust. None when trusted, or when the config can't be
    read (then Claude's own error is mapped to the same line, launcher.NOT_TRUSTED)."""
    try:
        projects = json.loads(_global_config(ctx.claude.env).read_text()).get("projects")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(projects, dict):
        return None
    root = Path(os.path.realpath(ctx.root))
    repo = next((d for d in (root, *root.parents) if (d / ".git").exists()), None)
    for d in (root, *root.parents):
        if (projects.get(str(d)) or {}).get("hasTrustDialogAccepted") is True:
            return None
        if d == repo:
            break
    return launcher.trust_line(ctx.root, repo=repo is not None)


def trust_check(ctx):
    problem = trust_problem(ctx)
    if problem:
        raise EnvironmentProblem(problem)


def _user_default_mode(env):
    base = Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    try:
        return (json.loads((base / "settings.json").read_text()).get("permissions") or {}).get("defaultMode")
    except (OSError, ValueError, AttributeError):
        return None


def gateway_mode_problem(ctx):
    """Background sessions default to auto mode, whose safety check runs on Anthropic's servers: behind a gateway
    (ANTHROPIC_BASE_URL or apiKeyHelper) it denies every checked action, SendMessage included (2.1.332)."""
    s = launch_settings(ctx)
    if not ((s.get("env") or {}).get("ANTHROPIC_BASE_URL") or s.get("apiKeyHelper")):
        return None
    mode = ctx.team.permission_mode or _user_default_mode(ctx.claude.env)
    if mode not in AUTO_MODES:
        return None
    return (f"a gateway is set (ANTHROPIC_BASE_URL or apiKeyHelper) and the seats' permission mode is "
            f"{mode or 'unset (auto)'}: auto mode's safety check runs on Anthropic's servers, so behind a gateway it "
            "denies every seat action, SendMessage included. Set team.toml [claude] permission_mode to acceptEdits, "
            "manual or dontAsk (team mail and the team CLI are pre-allowed), or bypassPermissions")


def mode_check(ctx):
    problem = gateway_mode_problem(ctx)
    if problem:
        raise EnvironmentProblem(problem)


def card_inline(text):
    """The member's card as the `--append-system-prompt` value (documented; it survives reap and respawn, spike 2)."""
    return text if not text.startswith("-") else "Card:\n" + text


def card_text(path):
    """The card from its file under .team/run/launch/ (its source and a human-readable copy)."""
    return card_inline(Path(path).read_text())


def daemon_check(ctx):
    """Before anything that can start or respawn a job: refuse on a tainted daemon, on a daemon whose env can't be
    read (fail closed, A-E1), or on a provider mismatch; warn on secret-shaped and unexpected names (names only)."""
    g = daemon_findings(ctx)
    if g["tainted"] is None:
        raise Refused(f"can't verify the claude daemon's env (pid {g['pid']}: `ps -E` gave no names), so it might hand "
                      "terminal control to every seat: `team doctor`")
    if g["tainted"]:
        raise Refused(f"the claude daemon (pid {g['pid']}) holds terminal-control names ({', '.join(g['names'])}), "
                      "so every seat could drive the terminal: run `team down`, `claude daemon stop --any`, "
                      "then `team up`")
    if g["secret_shaped"]:
        ctx.warn(f"the claude daemon's env has secret-shaped names: {', '.join(g['secret_shaped'])}")
    if g["unexpected"]:
        ctx.warn(f"the claude daemon's env has names outside the allow-list and env_pass: {', '.join(g['unexpected'])}")
    want = ctx.team.provider_check
    if want not in (None, "", "any") and g["provider"] != want:
        raise Refused(f"seats would use provider {g['provider']}, but team.toml [claude] provider_check is {want}")
    return g


# ---------- shared steps ----------

def agent_for(ctx, member):
    role = "supervisor" if member == "supervisor" else ctx.team.seat(member).role
    agent = ROLE_AGENTS.get(role, "seat")
    if (ctx.plugin_root / "agents" / f"{agent}.md").is_file():
        return f"{config.plugin_name(ctx.plugin_root)}:{agent}"
    ctx.warn(f"the plugin has no agents/{agent}.md; {member} launches without --agent")
    return None


def loads_installed(ctx, src):
    """Whether Claude loads this very copy for the installed plugin (core's resolver `src`, contract A1/A2)."""
    return bool(src and src.get("source") in ("installed", "marketplace-dir") and src.get("enabled") is True
                and src.get("root") and os.path.realpath(src["root"]) == os.path.realpath(ctx.plugin_root))


def plugin_dir_for(ctx):
    """None when Claude already loads this very copy for the installed plugin (contract A1/A2), else our root."""
    return None if loads_installed(ctx, ctx.core.plugin_source()) else str(ctx.plugin_root)


def role_rules(ctx, member):
    """The plugin's static rules for this member's role (`roles/common.md`, then `roles/<agent>.md` when present),
    with `<root>` filled in. They go in the card file, not in the role agent: with `--agent`, a non-empty agent body
    replaces Claude Code's whole default system prompt (2.1.332), while the card file is appended to it."""
    role = "supervisor" if member == "supervisor" else ctx.team.seat(member).role
    parts = []
    for f in ("common", ROLE_AGENTS.get(role, "seat")):
        try:
            parts.append((ctx.plugin_root / "roles" / f"{f}.md").read_text().strip())
        except OSError:
            continue
    return "\n\n".join(parts).replace("<root>", str(ctx.root))


def fallback_card(ctx, member, name, records):
    """The seat card until core renders one (`team.py kickoff --split`, M3)."""
    sup = (records.get("supervisor") or {}).get("name") or "the supervisor"
    return (f"You are `{member}`, a member of the team `{ctx.team.name}`. Your Claude session name, the address "
            f"teammates use with SendMessage, is `{name}`.\nThe context root is {ctx.root}; the team's home is "
            f"{ctx.root}/.team (protocol.md, cards/{member}.md, seats/{member}/knowledge.md).\nThe supervisor is "
            f"`{sup}`. `{ctx.root}/.team/bin/team status` lists every member and its state.\n")


def duplicates(rows, name):
    """Contract A5: two background jobs with the member's exact name split its address, so acting verbs refuse."""
    named = launcher.named(rows, name) if name else []
    return named if len(named) > 1 else []


def duplicate_detail(member, name, dups):
    return (f"{member}'s name {name!r} is carried by {len(dups)} jobs ({', '.join(r.id for r in dups)}): "
            "duplicate_name; `team doctor`")


def ensure_up(ctx, member, row, timeout=None):
    """A matched row: leave a live job running, wait for a starting one, respawn a stopped or failed one (never a
    live or starting one: a respawn restarts a running job; design §7.2)."""
    timeout = timeout or ctx.wake_timeout
    state = status_mod.member_state(row, None)
    if state in LIVE_STATES:
        return "running", row
    if state == "starting":
        return "running", ctx.claude.wait_inbox(row.id, timeout=timeout)
    daemon_check(ctx)
    ctx.claude.respawn(row.id)
    try:
        back = ctx.claude.wait_inbox(row.id, timeout=timeout)
    except TimedOut as e:
        ctx.run.set_failed(member, str(e), ctx.clock())
        raise
    ctx.run.note_respawn(member, ctx.clock())
    ctx.run.clear_failed(member)
    return "respawned", back


def _known(ctx, members):
    unknown = [m for m in members if m not in ctx.team.members()]
    if unknown:
        raise TeamError(f"unknown member(s): {', '.join(unknown)} (members: {', '.join(ctx.team.members())})", USAGE)


# ---------- staff ----------

def staff(ctx, member, assignment, adopt=None):
    _known(ctx, [member])
    ctx.claude.require_version()
    mode_check(ctx)
    trust_check(ctx)
    with ctx.run.lock(member):
        records = ctx.core.members()  # under the lock: a concurrent staff --adopt/--replace may have changed them
        rec = records.get(member) or {}
        name, sid = rec.get("name"), rec.get("session_id")
        if not name:
            raise EnvironmentProblem(f"core gave no session name for {member}")
        if ctx.run.reseating(member):
            return [Result(member, "refused", RESEAT_BUSY.format(m=member), REFUSED, rec.get("job_id"), sid)]
        rows = ctx.claude.agents()
        dups = duplicates(rows, name)
        if dups:
            return [Result(member, "refused", duplicate_detail(member, name, dups), REFUSED)]
        if sid:
            return [_staff_staffed(ctx, member, rec, rows, adopt)]
        return [_staff_unstaffed(ctx, member, rec, rows, assignment, adopt, records)]


def _record(ctx, member, row, launched_at, **kw):
    ctx.core.record_staff(member, row.session_id, row.id, launched_at, **kw)
    ctx.run.clear_down(member)


def _staff_staffed(ctx, member, rec, rows, adopt):
    name, sid = rec["name"], rec["session_id"]
    row = launcher.action_row(rows, name, sid)
    if row:
        action, row = ensure_up(ctx, member, row)
        _record(ctx, member, row, rec.get("launched_at") or ctx.clock())
        return Result(member, action, job_id=row.id, session_id=row.session_id)
    other = launcher.by_session(rows, sid)
    if other:
        return Result(member, "refused", f"its session is named {other.name!r}, not {name!r}: `team doctor`",
                      REFUSED, other.id, sid)
    if launcher.named(rows, name):
        if adopt:
            return _adopt(ctx, member, name, rows, adopt, replace=True)
        ids = ", ".join(r.id for r in launcher.named(rows, name))
        return Result(member, "refused", f"jobs named {name!r} ({ids}) carry another session than the recorded "
                      "one (ids_mismatch); adopt one with --adopt <job>", REFUSED)
    return Result(member, "refused", f"removed (no job with its session): `team up {member} --revive` or "
                  f"`team reseat {member}`", REFUSED, rec.get("job_id"), sid)


def _adopt(ctx, member, name, rows, job_id, replace=False):
    target = launcher.by_id(rows, job_id)
    if not target or target.name != name:
        return Result(member, "refused", f"--adopt {job_id}: no background job with that id named {name!r}", REFUSED)
    action, target = ensure_up(ctx, member, target)
    _record(ctx, member, target, ctx.clock(), replace=replace)
    return Result(member, "adopted", job_id=target.id, session_id=target.session_id)


def _staff_unstaffed(ctx, member, rec, rows, assignment, adopt, records):
    name = rec["name"]
    named = launcher.named(rows, name)
    mine = ctx.run.launch(member) or {}
    ours = next((r for r in named if r.id == mine.get("job_id")
                 and (not mine.get("session_id") or r.session_id == mine["session_id"])), None)
    if ours:  # an earlier run launched it and stopped before recording (contract R2)
        action, ours = ensure_up(ctx, member, ours)
        _record(ctx, member, ours, mine.get("launched_at") or ctx.clock())
        return Result(member, "launched", "recorded the job an earlier run launched", job_id=ours.id,
                      session_id=ours.session_id)
    if adopt:
        return _adopt(ctx, member, name, rows, adopt)
    if named:
        r = named[0]
        return Result(member, "refused", f"a job named {name!r} exists ({r.id}, {r.state}) that team staff didn't "
                      f"launch; adopt it with --adopt {r.id} or remove it", REFUSED, r.id, r.session_id)
    return _launch_new(ctx, member, name, assignment, records)


def _first_prompt(kick, kind, member, assignment):
    """Core's prompt with the A11 marker first (core's `marker`, else runtime's for this kind)."""
    prompt = (kick.get("prompt") or "").strip()
    if not prompt:
        raise EnvironmentProblem(f"core's {kind} prompt for {member} is empty: `team.py kickoff {member}`")
    if kick.get("marker") and not MARKER_RE.match(prompt):
        prompt = f"{kick['marker']}\n{prompt}"
    return team_prompt(kind, prompt, assignment)  # the fallback text has no marker (A11)


def _prepare_job(ctx, member, name, kick, prompt, records):
    """Every input of a launch (design §6), resolved before anything changes: the card (role rules + core's card, else
    the fallback), core's model, the agent, the plugin dir, the settings, and the flags checked. Returns (spec, card)."""
    rules = role_rules(ctx, member)
    card = kick["card"] or fallback_card(ctx, member, name, records)
    card = f"{rules}\n\n# Your card\n\n{card}" if rules else card
    spec = LaunchSpec(name=name, prompt=prompt, agent=agent_for(ctx, member), model=ctx.core.model(member) or None,
                      permission_mode=ctx.team.permission_mode, settings=launch_settings(ctx),
                      append_system_prompt=card_inline(card), plugin_dir=plugin_dir_for(ctx),
                      autocompact=ctx.team.autocompact)
    try:
        spec.argv()
    except ValueError as e:
        raise EnvironmentProblem(f"can't launch {member}: {e}") from e
    return spec, card


def _start_job(ctx, member, spec, card, on_launch=None):
    """Write the card file, launch the job, call `on_launch(record)` with its new launch record (the first write
    after `claude --bg` returns, so a re-run of the reseat finds the job), write the launch record, and wait for the inbox. Returns
    (row, stamp)."""
    card_file = ctx.run.card_path(member)
    card_file.parent.mkdir(parents=True, exist_ok=True)
    card_file.write_text(card)
    stamp = ctx.clock()
    launched = ctx.claude.launch(spec, cwd=ctx.root)
    record = {"argv": spec.flags(), "plugin_root": str(ctx.plugin_root),
              "plugin_version": config.plugin_version(ctx.plugin_root), "launched_at": stamp,
              "job_id": launched.job_id, "session_id": None, "card_file": str(card_file), "respawns": []}
    if on_launch:
        on_launch(dict(record))
    ctx.run.write_launch(member, record)
    row = ctx.claude.wait_inbox(launched.job_id, timeout=ctx.wake_timeout)
    record["session_id"] = row.session_id
    ctx.run.write_launch(member, record)
    return row, stamp


def _launch_new(ctx, member, name, assignment, records):
    daemon_check(ctx)
    kick = ctx.core.kickoff(member, assignment)
    prompt = _first_prompt(kick, "kickoff", member, assignment)
    row, stamp = _start_job(ctx, member, *_prepare_job(ctx, member, name, kick, prompt, records))
    if row.name != name:
        return Result(member, "failed", f"the new job is named {row.name!r}, not {name!r}", FAILED, row.id,
                      row.session_id)
    _record(ctx, member, row, stamp)
    ctx.run.clear_failed(member)
    return Result(member, "launched", job_id=row.id, session_id=row.session_id)


# ---------- up ----------

def default_up_targets(ctx, records):
    return [m for m in ctx.team.members() if (records.get(m) or {}).get("session_id")
            and (m == "supervisor" or ctx.team.seat(m).staffing != "dormant")]


def up(ctx, members=(), revive=False):
    if revive and not members:
        raise TeamError("--revive needs the member(s) to revive", USAGE)
    _known(ctx, members)
    ctx.claude.require_version()
    mode_check(ctx)
    trust_check(ctx)
    records = ctx.core.members()
    targets = list(members) or default_up_targets(ctx, records)
    try:
        daemon_check(ctx)
    except Refused as e:
        return [Result(m, "refused", str(e), REFUSED) for m in targets]
    out = []
    for m in targets:
        try:
            with ctx.run.lock(m):
                rec = ctx.core.members().get(m) or {}  # re-read under the lock
                out.append(_up_one(ctx, m, rec, revive))
        except TimedOut as e:
            out.append(Result(m, "timeout", str(e), TIMEOUT))
        except TeamError as e:
            out.append(Result(m, "busy" if isinstance(e, Busy) else "failed", str(e), e.code))
    return out


def _up_one(ctx, member, rec, revive):
    name, sid = rec.get("name"), rec.get("session_id")
    if not sid:
        return Result(member, "refused", f"not staffed: `team staff {member} --assignment A-<nnn>`", REFUSED)
    if ctx.run.reseating(member):
        return Result(member, "refused", RESEAT_BUSY.format(m=member), REFUSED, rec.get("job_id"), sid)
    rows = ctx.claude.agents()
    dups = duplicates(rows, name)
    if dups:
        return Result(member, "refused", duplicate_detail(member, name, dups), REFUSED, None, sid)
    row = launcher.action_row(rows, name, sid)
    if row:
        ctx.run.clear_down(member)
        action, row = ensure_up(ctx, member, row)
        return Result(member, action, job_id=row.id, session_id=row.session_id)
    other = launcher.by_session(rows, sid)
    if other:
        return Result(member, "refused", f"its session is named {other.name!r}, not {name!r}: `team doctor`",
                      REFUSED, other.id, sid)
    if revive:
        return _revive(ctx, member, rec, rows)
    return Result(member, "refused", f"removed: `team up {member} --revive` (same session) or `team reseat {member}`",
                  REFUSED, rec.get("job_id"), sid)


def _revive(ctx, member, rec, rows):
    """Contract A-RT1: only explicitly, with every guard."""
    name, sid, job = rec["name"], rec["session_id"], rec.get("job_id")
    claims = [r for r in rows if (job and r.id == job) or r.session_id == sid or r.name == name
              or launcher.collision_base(r.name) == name]  # every kind: an open interactive session counts too
    if claims:
        held = sorted({r.id or f"{r.kind} {r.session_id}" for r in claims})
        return Result(member, "refused", f"a session still claims it ({', '.join(held)}): not removed, so nothing to "
                      "revive", REFUSED)
    if ctx.run.reseating(member):
        return Result(member, "refused", "a reseat is in progress", REFUSED)
    record = ctx.run.launch(member) or {}
    argv = record.get("argv") or []
    if not argv:
        return Result(member, "refused", "no launch record to revive from: `team reseat` instead", REFUSED)
    if "--name" not in argv or argv[argv.index("--name") + 1:argv.index("--name") + 2] != [name] or (
            record.get("session_id") not in (None, sid)):
        return Result(member, "refused", f"the launch record doesn't match {name!r} and its session: `team reseat`",
                      REFUSED)
    card = ctx.run.card_path(member)
    if not card.is_file():
        return Result(member, "refused", f"its card {card} is missing: `team reseat` instead", REFUSED)
    # The record is a file any member session can edit, so its values are never replayed: the flags come from
    # the same trusted sources as a launch (core's model, the team's permission mode, runtime's own settings).
    spec = LaunchSpec(name=name, prompt=REVIVE_PROMPT, agent=agent_for(ctx, member),
                      model=ctx.core.model(member) or None, permission_mode=ctx.team.permission_mode,
                      settings=launch_settings(ctx), append_system_prompt=card_text(card),
                      plugin_dir=plugin_dir_for(ctx), autocompact=ctx.team.autocompact)
    daemon_check(ctx)
    launched = ctx.claude.revive(sid, spec, REVIVE_PROMPT, cwd=ctx.root)
    if job and launched.job_id != job:  # a copy (RT1a), not the removed job: take it away again
        ctx.claude.run(["stop", launched.job_id], check=False)
        ctx.claude.run(["rm", launched.job_id], check=False)
        return Result(member, "failed", f"Claude started a copy ({launched.job_id}) instead of reviving job {job}; "
                      "the copy was removed: `team doctor`", FAILED, launched.job_id, sid)
    back = launcher.by_session(ctx.claude.agents(), sid)
    if not back or back.name != name or (job and back.id != job):
        return Result(member, "failed", "the revived job doesn't carry the recorded ids: `team doctor`", FAILED,
                      back.id if back else None, sid)
    back = ctx.claude.wait_inbox(back.id, timeout=ctx.wake_timeout)
    ctx.run.note_respawn(member, ctx.clock())
    ctx.run.clear_down(member)
    return Result(member, "revived", job_id=back.id, session_id=back.session_id)


# ---------- reseat (design §7.5, runtime--core §2.2) ----------

def reseat(ctx, member, assignment=None, yes=False):
    """Replace a seat's session with a fresh one that resumes from its knowledge, the board and core's resume prompt.
    Without `yes`: the plan, nothing changed. With `yes` (the supervisor, after the human's approval)."""
    if member == "supervisor":
        raise TeamError("team reseat is for a seat: the supervisor isn't reseated (core's `kickoff --resume` refuses "
                        "it)", USAGE)
    _known(ctx, [member])
    if yes and not assignment:
        raise TeamError("team reseat --yes needs --assignment A-<nnn>: the resume prompt reports to it", USAGE)
    ctx.claude.require_version()
    rec = ctx.core.members().get(member) or {}
    if not rec.get("session_id"):
        return Result(member, "refused", f"not staffed: `team staff {member} --assignment A-<nnn>`", REFUSED)
    if not yes:
        return _reseat_plan(ctx, member, rec, assignment)
    comp = ctx.run.compacting(member)
    if comp:
        return Result(member, "refused", f"{member} is being compacted (team compact since {comp.get('at')}): retry "
                      "after it finishes", REFUSED, rec.get("job_id"), rec.get("session_id"))
    mode_check(ctx)
    trust_check(ctx)
    with ctx.run.lock(member):
        try:
            return _reseat(ctx, member, assignment)
        except TeamError as e:
            if not ctx.run.reseating(member):
                raise  # nothing changed yet
            return Result(member, "failed", f"{e}; {member} stays down: `team reseat {member} --yes --assignment "
                          f"{assignment}` finishes the reseat", e.code)


def _reseat_plan(ctx, member, rec, assignment):
    name, sid, job, gen = rec["name"], rec["session_id"], rec.get("job_id"), rec.get("generation") or 1
    row = launcher.action_row(ctx.claude.agents(), name, sid)
    down_rec = ctx.run.down(member)
    steps = [
        "precondition: the seat has written its knowledge (kn.py, card) and reported",
        (f"{member} is down now (since {down_rec.get('at')}, by {down_rec.get('by')}): the reseat brings it back up"
         if down_rec else "write a down record: sends are refused \"NOT delivered\" until the reseat ends"),
        (f"stop and remove job {row.id} (session {sid}; its transcript stays for harvest)" if row
         else f"the old job is already gone (session {sid})"),
        f"launch a new job named {name!r}: same agent, the card from core, core's resume prompt "
        f"([team prompt: resume {assignment or 'A-<nnn>'}])",
        f"team.py staff --reseat: generation {gen} -> {gen + 1}; the old session joins previous_sessions",
        "remove the down record",
    ]
    return Result(member, "plan", "nothing changed; after the human approves, run `team reseat "
                  f"{member} --yes --assignment {assignment or 'A-<nnn>'}`:\n  " + "\n  ".join(steps),
                  job_id=row.id if row else job, session_id=sid,
                  extra={"old": {"job_id": job, "session_id": sid}, "new": None, "generation": gen, "plan": steps})


def _reseat(ctx, member, assignment):
    records = ctx.core.members()  # under the lock
    rec = records.get(member) or {}
    name, old_sid, old_job = rec["name"], rec["session_id"], rec.get("job_id")
    old = {"job_id": old_job, "session_id": old_sid}
    rows = ctx.claude.agents()
    dups = duplicates(rows, name)
    if dups:
        return Result(member, "refused", duplicate_detail(member, name, dups), REFUSED, None, old_sid)
    state = ctx.run.reseat_state(member) or {}
    saved = (state.get("new") or {}).get("job_id")
    new = launcher.by_id(rows, saved or "")
    if saved and rec.get("job_id") == saved:  # an earlier run got as far as core's record: only the cleanup is left
        return _reseat_done(ctx, member, new, state, state.get("old") or old, rec, assignment)
    if new is not None and new.name == name and new.session_id != old_sid:  # an earlier run launched it: finish
        old = state.get("old") or old
        action, new = ensure_up(ctx, member, new)
        _restore_launch_record(ctx, member, new, state)
        return _reseat_record(ctx, member, new, state["new"].get("launched_at") or ctx.clock(), old)
    strangers = [x for x in launcher.named(rows, name) if x.session_id != old_sid]
    if strangers:
        s = strangers[0]
        if state:  # a run killed inside `claude --bg` leaves a job no record names
            return Result(member, "refused", f"job {s.id} is named {name!r} but no record names it: if an interrupted "
                          f"reseat launched it, remove it with `claude rm {s.id}`, then run `team reseat {member} "
                          f"--yes --assignment {assignment}` again", REFUSED, s.id, old_sid)
        return Result(member, "refused", f"job {s.id} is named {name!r} but isn't {member}'s recorded "
                      "session (ids_mismatch): `team doctor`", REFUSED, s.id, old_sid)
    kick = ctx.core.kickoff(member, assignment, resume=True)  # every core call and launch input before any change
    prompt = _first_prompt(kick, "resume", member, assignment)
    spec, card = _prepare_job(ctx, member, name, kick, prompt, records)
    daemon_check(ctx)
    at = ctx.clock()
    ctx.run.start_reseat(member, {"at": at, "assignment": assignment, "old": old})
    if not ctx.run.down(member):
        ctx.run.set_down(member, "reseat", at)  # sends in the window are refused, never queued (§7.2)
    row = launcher.action_row(rows, name, old_sid)
    if row is not None:
        if row.live:
            ctx.claude.stop(row.id)
        ctx.claude.rm(row.id)  # the transcript stays (harvest, previous_sessions)
    new, stamp = _start_job(ctx, member, spec, card, on_launch=lambda record: ctx.run.update_reseat(
        member, new={"job_id": record["job_id"], "launched_at": record["launched_at"]}, launch=record))
    if new.name != name:
        return Result(member, "failed", f"the new job is named {new.name!r}, not {name!r}: `team doctor`", FAILED,
                      new.id, new.session_id)
    return _reseat_record(ctx, member, new, stamp, old)


def _reseat_done(ctx, member, new, state, old, rec, assignment):
    """Core already holds the new job (its record step succeeded, but the run that made it stopped before the
    cleanup): bring the job up if it is stopped, then clean up. No stop, no launch, no second `staff --reseat`."""
    if new is None:
        ctx.run.end_reseat(member)
        return Result(member, "failed", f"core records job {rec.get('job_id')} for {member}, but that job is gone: "
                      f"`team reseat {member} --yes --assignment {assignment}` again", FAILED, rec.get("job_id"),
                      rec.get("session_id"))
    action, new = ensure_up(ctx, member, new)
    _restore_launch_record(ctx, member, new, state)
    return _reseat_finish(ctx, member, new, old, rec.get("generation"))


def _restore_launch_record(ctx, member, new, state):
    """A re-run's repair: the launch record names the new job and its session (`up --revive` and `doctor` read it).
    A run stopped right after `claude --bg` left the old record; the reseat state holds the new one."""
    record = ctx.run.launch(member) or {}
    if record.get("job_id") != new.id:
        record = state.get("launch") or {}
    if record.get("job_id") == new.id and record.get("session_id") != new.session_id:
        ctx.run.write_launch(member, {**record, "session_id": new.session_id})


def _reseat_record(ctx, member, new, stamp, old):
    doc = ctx.core.record_staff(member, new.session_id, new.id, stamp, reseat=True)
    return _reseat_finish(ctx, member, new, old, (doc.get("record") or {}).get("generation"))


def _reseat_finish(ctx, member, new, old, gen):
    ctx.run.clear_down(member)
    ctx.run.end_reseat(member)
    ctx.run.clear_failed(member)
    return Result(member, "reseated", f"generation {gen}", job_id=new.id, session_id=new.session_id,
                  extra={"old": old, "new": {"job_id": new.id, "session_id": new.session_id}, "generation": gen})


# ---------- compact (design §7.5, contract A8) ----------

COMPACT_TIMEOUT = 600.0
FOCUS_MAX = 1000
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# How long after its last answer a member's prompt cache still counts as warm (protocol-ref "Context and cost"; the
# same rule as core's hostdata.claude_cache_window_s: the runtime–core contract's cache-window rule, A16). The lifetime
# runs from a request's start, so each window keeps a margin: a subscription's one-hour cache 55 min, a five-minute
# cache 4 min, no tiered write recorded the old 300 s.
CACHE_WINDOW_1H_S = 3300.0
CACHE_WINDOW_5M_S = 240.0
CACHE_TTL_S = 300.0  # the fallback when a transcript records no cache write
TAIL_BYTES = 4 << 20
COLD = ("so a compaction would be one uncached call over the whole transcript: compact right after its next turn, or "
        "propose `team reseat {m}` for a cold large seat (design §7.5); `--cold` compacts anyway")
NOT_IDLE = {
    "stopped": "{m} is stopped, so its prompt cache is likely cold, " + COLD,
    "failed": "{m} failed: `team doctor`",
}


def _write_tier(d):
    """An assistant entry's cache-write tier as its warm window, or None when it wrote nothing tiered (A16: both
    tiers in one entry count as one hour)."""
    msg = d.get("message") if isinstance(d.get("message"), dict) else {}
    usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
    cc = usage.get("cache_creation")
    if not isinstance(cc, dict):
        return None
    if (cc.get("ephemeral_1h_input_tokens") or 0) > 0:
        return CACHE_WINDOW_1H_S
    if (cc.get("ephemeral_5m_input_tokens") or 0) > 0:
        return CACHE_WINDOW_5M_S
    return None


def _age(ts, now):
    try:
        return (time.time() if now is None else now) - datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def cache_state(transcript, now=None):
    """(age in seconds, warm window in seconds) by the runtime–core cache-window rule (contract A16): the latest
    assistant entry with a tiered cache write sets the window (1h → 3300 s, 5m → 240 s; none → 300 s), and the clock
    runs from the last assistant entry (a cache read refreshes the lifetime, so read-only turns keep it warm).
    `<synthetic>` entries (no API call) count for neither. Age
    None: no assistant entry. Reads the tail first: an idle session's last turn is near the end."""
    size = transcript.stat().st_size
    for start in ((max(0, size - TAIL_BYTES), 0) if size > TAIL_BYTES else (0,)):
        with open(transcript, "rb") as f:
            f.seek(start)
            data = f.read()
        last = tiered = None  # each pass reads its whole range, the second one the whole file
        for line in data.splitlines():
            if b'"assistant"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("type") != "assistant" or not isinstance(d.get("timestamp"), str):
                continue
            if isinstance(d.get("message"), dict) and d["message"].get("model") == "<synthetic>":
                continue  # no API call: counts for neither the tier nor the clock (A16)
            last = d["timestamp"]
            tiered = _write_tier(d) or tiered
        if tiered:
            break  # the tail had a tiered write: no need for the rest
    return (_age(last, now) if last else None), (tiered or CACHE_TTL_S)


def last_turn_age(transcript, now=None):
    """Seconds since the transcript's last assistant entry (its `timestamp`), or None when it has none."""
    return cache_state(transcript, now)[0]


def compact_prompt(focus=None):
    """The plugin's `/compact`: the A11 marker leads its arguments, then the focus (what the summary must keep)."""
    return "/compact [team prompt: compact]" + (f" {focus}" if focus else "")


def compact(ctx, member, focus=None, timeout=None, cold=False):
    """Compact an idle member's conversation in place (design §7.5, contract A8): `claude stop`, then
    `claude --bg --resume <sid> "/compact …"` with no other flags. Same job, session, name and flags."""
    _known(ctx, [member])
    focus = " ".join((focus or "").split()) or None
    if focus and len(focus) > FOCUS_MAX:
        raise TeamError(f"--focus has {len(focus)} characters; at most {FOCUS_MAX}", USAGE)
    ctx.claude.require_version()
    mode_check(ctx)
    trust_check(ctx)
    records = ctx.core.members()
    rec = records.get(member) or {}
    if not rec.get("session_id"):
        return Result(member, "refused", f"not staffed: `team staff {member} --assignment A-<nnn>`", REFUSED)
    if ctx.caller(records) == member:
        return Result(member, "refused", f"{member} runs this command, and a compaction stops it first: ask the "
                      "supervisor or the human (Claude's own auto-compaction covers a busy session)", REFUSED,
                      rec.get("job_id"), rec["session_id"])
    with ctx.run.lock(member):
        return _compact(ctx, member, focus, timeout or COMPACT_TIMEOUT, cold)


def _compact(ctx, member, focus, timeout, cold=False):
    rec = ctx.core.members().get(member) or {}  # re-read under the lock
    name, sid, job = rec.get("name"), rec.get("session_id"), rec.get("job_id")
    if ctx.run.reseating(member):
        return Result(member, "refused", RESEAT_BUSY.format(m=member), REFUSED, job, sid)
    down_rec = ctx.run.down(member)
    if down_rec:
        return Result(member, "refused", f"{member} is down (since {down_rec.get('at')}, by {down_rec.get('by')}) and "
                      f"a compaction would start it: `team up {member}` first", REFUSED, job, sid)
    if ctx.run.in_backoff(member):
        return Result(member, "refused", f"{member} failed to start at {(ctx.run.failed(member) or {}).get('at')}: "
                      "`team doctor`", REFUSED, job, sid)
    transcript = transcript_path(ctx.claude.env, sid)
    if transcript is None:
        raise EnvironmentProblem(f"can't find {member}'s transcript ({sid}.jsonl under "
                                 f"{claude_config_dir(ctx.claude.env)}/projects), so a compaction can't be confirmed")
    age, window = cache_state(transcript)
    if not cold and (age is None or age > window):  # warm only (design §7.5 "When"): an idle seat can be cold
        when = "has no turn yet" if age is None else f"last turn ended {age / 60:.0f} min ago, past the {window / 60:.0f}-minute prompt cache"
        return Result(member, "refused", f"{member} {when}, " + COLD.format(m=member), REFUSED, job, sid)
    daemon_check(ctx)  # the resume starts the job (A-E1)
    ctx.run.start_compact(member, {"at": ctx.clock(), "phase": "stopping", "job_id": job, "session_id": sid,
                                   "focus": focus})
    try:
        time.sleep(ctx.compact_grace)  # a send that passed its hook just before the record reaches a live job
        return _compact_job(ctx, member, name, sid, job, transcript, focus, timeout)
    finally:
        ctx.run.end_compact(member)


def _compact_job(ctx, member, name, sid, job, transcript, focus, timeout):
    rows = ctx.claude.agents()  # right before the stop (design §7.5)
    dups = duplicates(rows, name)
    if dups:
        return Result(member, "refused", duplicate_detail(member, name, dups), REFUSED, None, sid)
    row = launcher.action_row(rows, name, sid)
    if row is None:
        return Result(member, "refused", f"no job carries {name!r} with {member}'s session: `team status`", REFUSED,
                      job, sid)
    state = status_mod.member_state(row, None)
    if state != "idle":
        why = NOT_IDLE.get(state, "{m} is " + state + ": compact right after its turn ends (design §7.5)")
        return Result(member, "refused", why.format(m=member), REFUSED, row.id, sid)
    offset = transcript.stat().st_size
    left = f"{member} may be left stopped, not compacted (a send wakes it): `team status`"
    try:
        ctx.claude.stop(row.id)
        rows = ctx.claude.agents()  # and again before the resume
        again = launcher.by_id(rows, row.id)
        if again is None or again.live or again.session_id != sid or again.name != name or duplicates(rows, name):
            return Result(member, "failed", f"{member}'s job changed while it was stopped for the compaction, so it "
                          "wasn't resumed: `team status` (a send wakes a stopped member)", FAILED, row.id, sid)
        launched = ctx.claude.resume(sid, compact_prompt(focus), cwd=ctx.root)
    except TimedOut as e:  # the resume may still have woken the job: then the compaction runs
        try:
            back = launcher.by_id(ctx.claude.agents(), row.id)
        except TeamError:
            back = None
        if back is not None and back.live and back.session_id == sid and back.name == name:
            ctx.run.update_compact(member, phase="resumed")
            return _await_compaction(ctx, member, row.id, name, sid, transcript, offset, timeout)
        return Result(member, "timeout", f"{e}; {left}", TIMEOUT, row.id, sid)
    except TeamError as e:  # review: never leave the member stopped without saying so
        return Result(member, "failed", f"{e}; {left}", e.code, row.id, sid)
    if launched.job_id != row.id:  # a copy (RT1a), not the stopped job: take it away again
        ctx.claude.run(["stop", launched.job_id], check=False)
        ctx.claude.run(["rm", launched.job_id], check=False)
        return Result(member, "failed", f"Claude started a copy ({launched.job_id}) instead of waking job {row.id}; the "
                      f"copy was removed and {member} stays stopped (a send wakes it): `team doctor`", FAILED, row.id,
                      sid)
    ctx.run.update_compact(member, phase="resumed")
    return _await_compaction(ctx, member, row.id, name, sid, transcript, offset, timeout)


def _entry_text(d):
    content = (d.get("message") or {}).get("content") if d.get("type") == "user" else None
    if isinstance(content, list):
        return "".join(str(x.get("text") or "") for x in content if isinstance(x, dict))
    return content if isinstance(content, str) else None


def compaction_result(transcript, offset):
    """What the transcript says after `offset` about the plugin's `/compact` (2.1.332): the `compact_boundary`
    entry's `compactMetadata` (or None), and the output of the command whose arguments carry the A11 marker."""
    try:
        with open(transcript, "rb") as f:
            f.seek(offset)
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return None, None
    boundary, out, ours = None, None, False
    for line in data.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue  # a line still being written
        if not isinstance(d, dict):
            continue
        if d.get("type") == "system" and d.get("subtype") == "compact_boundary":
            boundary = d.get("compactMetadata") or {}
            continue
        text = _entry_text(d) or ""
        if "<command-name>/compact</command-name>" in text and "<command-args>[team prompt: compact]" in text:
            ours = True
        elif ours and out is None and "<local-command-stdout>" in text:
            out = ANSI_RE.sub("", text.split("<local-command-stdout>", 1)[1].split("</local-command-stdout>")[0])
            out = out.strip()
    return boundary, out


def _await_compaction(ctx, member, job, name, sid, transcript, offset, timeout):
    end = time.monotonic() + timeout
    while True:
        boundary, out = compaction_result(transcript, offset)
        row = launcher.by_id(ctx.claude.agents(), job)
        if row is not None and row.inbox_bound and (out is not None or (boundary is not None and row.status == "idle")):
            break
        if row is None or (not row.live and row.state == "failed"):
            return Result(member, "failed", f"job {job} {'is gone' if row is None else 'failed'} during the compaction: "
                          "`team doctor`", FAILED, job, sid)
        if time.monotonic() >= end:
            return Result(member, "timeout", f"no compaction result in {timeout:.0f} s; job {job} is "
                          f"{status_mod.member_state(row, None)}: `team status`", TIMEOUT, job, sid)
        time.sleep(0.5)
    if row.session_id != sid or row.name != name:
        return Result(member, "failed", f"job {job} came back as {row.name!r} ({row.session_id}): `team doctor`",
                      FAILED, job, sid)
    if boundary is None:
        return Result(member, "failed", f"Claude's /compact didn't compact: {(out or 'no output')[:200]}", FAILED,
                      job, sid)
    meta = {k: boundary.get(k) for k in ("trigger", "preTokens", "postTokens")}
    return Result(member, "compacted", f"{meta['preTokens']} -> {meta['postTokens']} tokens", job_id=job,
                  session_id=sid, extra={"compaction": meta})


# ---------- down ----------

def down(ctx, members=(), rm=False):
    _known(ctx, members)
    records = ctx.core.members()
    caller = ctx.caller(records)
    targets = list(members) or [m for m in ctx.team.members() if m != caller]
    out = []
    for m in targets:
        try:
            with ctx.run.lock(m):
                ctx.run.set_down(m, caller or "human", ctx.clock())
                out.append(_down_one(ctx, m, ctx.core.members().get(m) or {}, rm))  # records re-read under the lock
        except TeamError as e:
            out.append(Result(m, "busy" if isinstance(e, Busy) else "failed", str(e), e.code))
    return out


def _down_one(ctx, member, rec, rm):
    name, sid = rec.get("name"), rec.get("session_id")
    rows = ctx.claude.agents()
    row = launcher.action_row(rows, name, sid) if sid else None
    if row is None:
        other = launcher.by_session(rows, sid) if sid else None
        if other:
            return Result(member, "refused", f"its session is named {other.name!r}, not {name!r}: `team doctor`",
                          REFUSED, other.id, sid)
        return Result(member, "absent", "no job; marked down", job_id=rec.get("job_id"), session_id=sid)
    action = "already_stopped"
    if row.live:
        ctx.claude.stop(row.id)
        action = "stopped"
    if rm:
        ctx.claude.rm(row.id)
        action = "removed"
    return Result(member, action, job_id=row.id, session_id=row.session_id)


# ---------- wake (the PreToolUse hook's verb) ----------

def wake(ctx, member, timeout=None, records=None):
    """One Result; its detail is the line the hook relays. Every refusal and every error says "NOT delivered"
    (design §7.2). `records`: core's member records when the caller already read them (the hook)."""
    _known(ctx, [member])
    try:
        return _wake(ctx, member, timeout or ctx.wake_timeout, records)
    except TeamError as e:
        return Result(member, "error", f"NOT delivered: {e}", e.code)


def _wake(ctx, member, timeout, records, again=False):
    records = records if records is not None else ctx.core.members()
    rows = ctx.claude.agents()
    rec = records.get(member) or {}
    name, sid = rec.get("name"), rec.get("session_id")
    if not sid:
        return Result(member, "not_staffed", f"NOT delivered: {member} is not staffed; "
                      f"`team staff {member} --assignment A-<nnn>`", REFUSED)
    refusal = _wake_refusal(member, rec, rows)
    if refusal:
        return refusal
    row, _ = status_mod.match(rec, rows)
    down_rec = ctx.run.down(member)
    state = status_mod.member_state(row, down_rec)
    comp = ctx.run.compacting(member)
    if comp and not (state in LIVE_STATES and comp.get("phase") == "resumed"):
        waited = _wait_compacting(ctx, member, (row.id if row else None) or comp.get("job_id"), sid, timeout)
        if waited or again:
            return waited or Result(member, "error", f"NOT delivered: {member} is being compacted again; resend",
                                    TIMEOUT, None, sid)
        return _wake(ctx, member, timeout, None, again=True)  # the compaction ended: decide again from fresh state
    if state in LIVE_STATES:
        return Result(member, "alive", f"{member} is running", job_id=row.id, session_id=sid)
    if state == "starting":
        return _wait_starting(ctx, member, row, sid, timeout)
    if state == "down":
        return _held(member, down_rec, rec.get("job_id"), sid)
    if state == "absent":
        return _removed(member, rec.get("job_id"), sid)
    with ctx.run.lock(member, wait=timeout + 10):
        return _wake_respawn(ctx, member, timeout)


def _wake_refusal(member, rec, rows):
    """A row that carries the member's id or name but not both of its recorded name and session, or a split name."""
    name, sid = rec.get("name"), rec.get("session_id")
    row, how = status_mod.match(rec, rows)
    if row is not None and how in ("id", "session") and row.name != name:
        return Result(member, "refused", f"NOT delivered: {member}'s session is named {row.name!r}; `team doctor`",
                      REFUSED, row.id, sid)
    if row is not None and how in ("id", "name") and row.session_id != sid:
        return Result(member, "refused", f"NOT delivered: job {row.id} ({row.name!r}) isn't {member}'s recorded "
                      "session (ids_mismatch); `team doctor`", REFUSED, row.id, sid)
    dups = duplicates(rows, name)
    if dups:
        return Result(member, "refused", "NOT delivered: " + duplicate_detail(member, name, dups), REFUSED, None, sid)
    return None


def held_line(member, down_rec):
    """The NOT-delivered line for a member with a down record (the hook's too). A reseat's down record says so:
    `team up` refuses during a reseat."""
    if down_rec.get("by") == "reseat":
        return (f"NOT delivered: {member} is being reseated (since {down_rec.get('at')}); resend after the reseat "
                "finishes (`team status`)")
    return (f"NOT delivered: {member} is down (team down at {down_rec.get('at')}); ask the supervisor or the human "
            f"to run `team up {member}`")


def _held(member, down_rec, job, sid):
    return Result(member, "held", held_line(member, down_rec), REFUSED, job, sid)


def _removed(member, job, sid):
    return Result(member, "removed", f"NOT delivered: {member} was removed; the supervisor runs "
                  f"`team up {member} --revive` or `team reseat {member}`", REFUSED, job, sid)


def _wait_starting(ctx, member, row, sid, timeout):
    """A live job without a status yet, or one created seconds ago: wait for its inbox, never respawn it."""
    try:
        ctx.claude.wait_inbox(row.id, timeout=timeout)
    except TimedOut:
        return Result(member, "timeout", f"NOT delivered: {member} is still starting after {timeout:.0f} s",
                      TIMEOUT, row.id, sid)
    return Result(member, "alive", f"{member} is running", job_id=row.id, session_id=sid)


def _wait_compacting(ctx, member, job, sid, timeout):
    """`team compact` is running (contract A8): never respawn. Its job is stopped briefly, then resumed with `/compact`;
    once resumed and live, a send queues natively like for any busy member. None: the compaction ended meanwhile."""
    end = time.monotonic() + timeout
    while True:
        comp = ctx.run.compacting(member)
        if comp is None:
            return None
        row = launcher.by_id(ctx.claude.agents(), job) if job else None
        if comp.get("phase") == "resumed" and row is not None and row.inbox_bound:
            return Result(member, "alive", f"{member} is running", job_id=row.id, session_id=sid)
        if time.monotonic() >= end:
            return Result(member, "timeout", f"NOT delivered: {member} is being compacted (team compact since "
                          f"{comp.get('at')}); resend after it finishes (`team status`)", TIMEOUT, job, sid)
        time.sleep(0.5)


def _wake_respawn(ctx, member, timeout):
    """Under the member's lock, everything is read again: `team down`, a re-staff or another sender's wake may
    have happened while this one waited."""
    down_rec = ctx.run.down(member)
    rec = ctx.core.members().get(member) or {}
    name, sid = rec.get("name"), rec.get("session_id")
    if down_rec:
        return _held(member, down_rec, rec.get("job_id"), sid)
    if not sid:
        return Result(member, "not_staffed", f"NOT delivered: {member} is not staffed", REFUSED)
    rows = ctx.claude.agents()
    refusal = _wake_refusal(member, rec, rows)
    if refusal:
        return refusal
    row = launcher.action_row(rows, name, sid)
    if row is None:
        return _removed(member, rec.get("job_id"), sid)
    state = status_mod.member_state(row, None)
    if state in LIVE_STATES:
        return Result(member, "alive", f"{member} is running", job_id=row.id, session_id=sid)
    if state == "starting":
        return _wait_starting(ctx, member, row, sid, timeout)
    if ctx.run.in_backoff(member):  # a failed start (or a start that never came up) less than 5 minutes ago
        f = ctx.run.failed(member) or {}
        return Result(member, "backoff", f"NOT delivered: {member} failed to start at {f.get('at')}; the next try is "
                      "5 minutes after that, or `team doctor`", FAILED, row.id, sid)
    try:
        daemon_check(ctx)
        trust_check(ctx)
    except (Refused, EnvironmentProblem) as e:
        return Result(member, "refused" if e.code == REFUSED else "error", f"NOT delivered: {e}", e.code, row.id, sid)
    try:
        ctx.claude.respawn(row.id)
        back = ctx.claude.wait_inbox(row.id, timeout=timeout)
    except TimedOut:
        ctx.run.set_failed(member, f"did not come up in {timeout:.0f} s", ctx.clock())  # the next send backs off
        return Result(member, "timeout", f"NOT delivered: {member} did not come up in {timeout:.0f} s", TIMEOUT,
                      row.id, sid)
    except EnvironmentProblem as e:  # e.g. Claude's "Workspace not trusted": the setup, not a crash, so no backoff
        return Result(member, "error", f"NOT delivered: {e}", e.code, row.id, sid)
    except TeamError as e:
        ctx.run.set_failed(member, str(e), ctx.clock())
        return Result(member, "failed", f"NOT delivered: {member} failed to start: {e}", FAILED, row.id, sid)
    ctx.run.note_respawn(member, ctx.clock())
    ctx.run.clear_failed(member)
    return Result(member, "woken", f"{member} woken", job_id=back.id, session_id=sid)


# ---------- status ----------

def status_doc(ctx, guard=False):
    records = ctx.core.members()  # names come only from core: without it there is no document (exit 4)
    source_ok, source_error, rows = True, None, []
    try:
        rows = ctx.claude.agents()
    except TeamError as e:
        source_ok, source_error = False, str(e)
    assignments, board_error = None, None
    try:
        assignments = ctx.core.board()
    except TeamError as e:
        board_error = str(e)
    g = None
    if guard:
        try:
            g = daemon_findings(ctx)
        except TeamError as e:
            g = {"daemon": "unknown", "pid": None, "tainted": None, "names": [], "secret_shaped": [],
                 "unexpected": [], "provider": None, "error": str(e)}
    members = ctx.team.members()
    return status_mod.build(
        ctx.team, records, rows, generated_at=ctx.clock(), source_ok=source_ok, source_error=source_error,
        assignments=assignments, board_error=board_error, downs={m: ctx.run.down(m) for m in members},
        launches={m: ctx.run.launch(m) for m in members}, plugin_version=config.plugin_version(ctx.plugin_root),
        guard=g, reseats={m: ctx.run.reseating(m) for m in members},
        compactions={m: ctx.run.compacting(m) for m in members})


# ---------- the install (M4 packaging) ----------

PLUGIN_FILES = (".claude-plugin/plugin.json", "bin/team", "hooks/hooks.json", "commands/team.md", "roles/common.md",
                "core/commands/team.md", "core/scripts/team_cli.py", "core/toolkit/bin/team.py")
HOOK_EVENTS = ("PreToolUse", "PostToolUse", "SessionStart")


def plugin_files_problems(root):
    """What a copy of the plugin (a checkout, or Claude's installed copy) lacks to run a team: [] when complete."""
    root = Path(root)
    need = [*PLUGIN_FILES, *(f"agents/{a}.md" for a in sorted({*ROLE_AGENTS.values(), "seat"}))]
    missing = [f for f in need if not (root / f).is_file()]
    out = [f"missing {', '.join(missing)}"] if missing else []
    if (root / "bin" / "team").is_file() and not os.access(root / "bin" / "team", os.X_OK):
        out.append("bin/team isn't executable")
    if "hooks/hooks.json" not in missing:
        try:
            hooks = json.loads((root / "hooks" / "hooks.json").read_text()).get("hooks") or {}
            lacking = [e for e in HOOK_EVENTS if e not in hooks]
        except (OSError, ValueError, AttributeError) as e:
            lacking = [f"its hooks (unreadable: {e})"]
        if lacking:
            out.append(f"hooks/hooks.json lacks {', '.join(lacking)}")
    return out


def marketplace_name(root):
    try:
        return json.loads((Path(root) / ".claude-plugin" / "marketplace.json").read_text())["name"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def install_hint(root):
    """The two commands that install this plugin from its GitHub marketplace (README "Install")."""
    m = re.match(r"https://github\.com/([^/]+/[^/]+?)(?:\.git)?/?$", str(config.plugin_manifest(root).get("repository") or ""))
    return (f"`claude plugin marketplace add {m.group(1) if m else '<owner>/<repo>'}`, then "
            f"`claude plugin install {config.plugin_name(root)}@{marketplace_name(root) or '<marketplace>'}`")


def install_check(ctx, src):
    """Claude Code's own view of the install (`claude plugin list --json` from the root) → (level, detail)."""
    name, version = config.plugin_name(ctx.plugin_root), config.plugin_version(ctx.plugin_root)
    seats = "seats load it" if loads_installed(ctx, src) else f"seats get --plugin-dir {ctx.plugin_root}"
    try:
        found = [p for p in ctx.claude.plugins(cwd=ctx.root) if str(p.get("id") or "").split("@")[0] == name]
    except TeamError as e:
        return "warn", f"can't list Claude Code's plugins: {e}"
    if not found:
        return "warn", (f"{name} isn't installed for Claude Code, so sessions outside the team have no /team and "
                        f"{seats}: {install_hint(ctx.plugin_root)}")
    if len(found) > 1:
        ids = ", ".join(f"{p.get('id')} ({p.get('scope')})" for p in found)
        return "warn", f"{name} is installed {len(found)} times ({ids}): keep one (`claude plugin uninstall <id>`)"
    p = found[0]
    pid, where = p.get("id"), p.get("readFromFolder") or p.get("installPath")
    have = p.get("folderVersion") or p.get("version")
    if p.get("enabled") is not True:
        return "warn", f"{pid} is installed but disabled: `claude plugin enable {pid}`; meanwhile {seats}"
    if have != version:
        return "warn", (f"{pid} {have} is installed at {where}, but this team runs {version} at {ctx.plugin_root}: "
                        f"`claude plugin update {pid}`; {seats}")
    market = marketplace_name(ctx.plugin_root)
    other = str(pid).partition("@")[2]
    note = f"; from the marketplace {other}, not {market} (an older or dev install)" if market and other != market else ""
    return "ok", f"{pid} {have} ({p.get('scope')}, enabled) at {where}; {seats}{note}"


# ---------- doctor ----------

def _settings_cleanup_days(env):
    base = Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    try:
        return json.loads((base / "settings.json").read_text()).get("cleanupPeriodDays")
    except (OSError, ValueError):
        return None


def _launch_flag(record, flag):
    argv = (record or {}).get("argv") or []
    return argv[argv.index(flag) + 1] if flag in argv[:-1] else None


def _launch_settings_of(record):
    """The `--settings` a member was launched with, {} when unreadable, None without a launch record (adopted or
    launched elsewhere: nothing to report)."""
    if record is None:
        return None
    argv = record.get("argv") or []
    try:
        s = json.loads(argv[argv.index("--settings") + 1])
    except (IndexError, ValueError):
        return {}
    return s if isinstance(s, dict) else {}


def _launched_with_connectors_denied(record):
    s = _launch_settings_of(record)
    return True if s is None else connectors_denied(s)


def _launched_with_idle_compaction_off(record):
    s = _launch_settings_of(record)
    return True if s is None else s.get("idleCompaction") is False


def privacy_check(env, daemon):
    """macOS privacy (TCC) blames the app a process was started from, through any detach: a claude daemon first started
    from a cmux terminal makes every seat "cmux" when it walks Photos, Music or App Data (design §7.4)."""
    if daemon == "not_running" and any(n.startswith("CMUX_") for n in env):
        return "warn", ("this is a cmux terminal and the claude daemon isn't running: the next team command here starts "
                        "it, and macOS then counts every seat as cmux for privacy prompts (Photos, Music, App Data). "
                        "Answer such prompts with deny; seats must not search the whole disk (the Bash hook refuses it)")
    return "ok", ("seats search only their own paths (protocol rule 12, the Bash hook); deny any privacy prompt "
                  "(Photos, Music, App Data) that names cmux or claude")


def doctor(ctx):
    checks = []
    add = lambda name, level, detail: checks.append({"check": name, "level": level, "detail": detail})
    try:
        v = ctx.claude.require_version()
        add("claude", "ok", f"{ctx.claude.binary}, {launcher.fmt_version(v)}")
    except TeamError as e:
        add("claude", "fail", str(e))
        return checks
    daemon = None
    try:
        g = daemon_findings(ctx)
        daemon = g["daemon"]
        if g["tainted"]:
            add("daemon", "fail", f"pid {g['pid']} holds terminal-control names: {', '.join(g['names'])}")
        elif g["tainted"] is None:
            add("daemon", "fail", f"pid {g['pid']}: its env can't be read (`ps -E` gave no names), so staff, up and "
                "wake refuse until it can")
        else:
            add("daemon", "ok", f"{g['daemon']}" + (f", pid {g['pid']}" if g["pid"] else ""))
        if g["secret_shaped"]:
            add("daemon env", "warn", f"secret-shaped names: {', '.join(g['secret_shaped'])}")
        if g["unexpected"]:
            add("daemon env", "warn", f"names outside the allow-list and env_pass: {', '.join(g['unexpected'])}")
        want = ctx.team.provider_check
        ok = want in (None, "", "any") or g["provider"] == want
        add("provider", "ok" if ok else "fail", f"{g['provider']} (provider_check: {want})")
    except TeamError as e:
        add("daemon", "warn", str(e))
    problem = gateway_mode_problem(ctx)
    add("permission mode", "fail" if problem else "ok", problem or (ctx.team.permission_mode or "unset"))
    problem = trust_problem(ctx)
    add("trust", "fail" if problem else "ok", problem or f"Claude Code trusts {ctx.root}")
    denied = connectors_denied(launch_settings(ctx))
    add("claude.ai connectors", "ok" if denied else "fail",
        f"denied at launch (disableClaudeAiConnectors, permissions.deny {CONNECTOR_DENY}; decision 4)" if denied
        else "launch settings don't deny them")
    idle_off = launch_settings(ctx).get("idleCompaction") is False
    add("idle compaction", "ok" if idle_off else "fail",
        "off for new launches and reseats (idleCompaction: false); members launched without it are named below" if idle_off
        else "launch settings don't turn it off")
    add("autocompact", "ok", f"{ctx.team.autocompact or 'unset (Claude default)'}: team.toml [claude] autocompact, "
        "`--autocompact` at launch")
    passed = sorted(ctx.claude.env)
    dropped = envguard.dropped_names(os.environ, ctx.team.env_pass)
    add("env", "ok", f"passed: {', '.join(passed)}; dropped: {len(dropped)} names"
        + (f" ({', '.join(dropped[:12])}{'…' if len(dropped) > 12 else ''})" if dropped else ""))
    add("privacy", *privacy_check(os.environ, daemon))
    days = _settings_cleanup_days(os.environ)
    add("retention", "warn" if isinstance(days, (int, float)) and days < 30 else "ok",
        f"cleanupPeriodDays {days if days is not None else '30 (default)'}; knowledge lives in kn.py")
    try:
        src = ctx.core.plugin_source()
    except TeamError:
        src = None
    name, here = config.plugin_name(ctx.plugin_root), f"{config.plugin_version(ctx.plugin_root)} at {ctx.plugin_root}"
    if src is None:
        add("plugin", "warn", f"{name} {here}; core's resolver (`team.py paths --json`) is unavailable")
    elif not src.get("root"):
        add("plugin", "fail", f"the team's shim (.team/bin/team) finds no {name} plugin: {install_hint(ctx.plugin_root)}, "
            "or `team.py paths --set claude_team_plugin=<dir>` for a checkout")
    else:
        pin = src.get("source") == "paths" and "/.claude/plugins/cache/" in str(src.get("root"))
        other = os.path.realpath(src["root"]) != os.path.realpath(ctx.plugin_root)
        add("plugin", "warn" if pin or other else "ok", f"{name} {here}; the shim runs {src['root']} ({src.get('source')})"
            + ("; paths.claude_team_plugin pins an installed copy" if pin else "")
            + ("; that isn't this copy" if other else ""))
    add("plugin install", *install_check(ctx, src))
    problems = plugin_files_problems(ctx.plugin_root)
    add("plugin files", "fail" if problems else "ok", "; ".join(problems) or f"complete at {ctx.plugin_root}")
    try:
        doc = status_doc(ctx)
    except TeamError as e:
        add("core", "fail", str(e))
        return checks
    add("core", "ok", "team.py member/status --json")
    for m in doc["members"]:
        probs = [p for p in m["problems"] if p != "not_staffed" or m["staffing"] == "active"]
        if probs:
            add(f"member {m['member']}", "warn", ", ".join(probs))
        if m["staffed"] and not _launched_with_connectors_denied(ctx.run.launch(m["member"])):
            add(f"member {m['member']}", "warn", "launched before claude.ai connectors were denied (the flags are fixed "
                f"per job): `team reseat {m['member']}` applies it")
        if m["staffed"] and not _launched_with_idle_compaction_off(ctx.run.launch(m["member"])):
            add(f"member {m['member']}", "ok", "launched before idleCompaction: false; picks it up at its next reseat or "
                "--revive (no action needed: --bg seats don't idle-compact)")
        launch = ctx.run.launch(m["member"])
        if m["staffed"] and launch and _launch_flag(launch, "--autocompact") != ctx.team.autocompact:
            add(f"member {m['member']}", "warn", f"launched with --autocompact {_launch_flag(launch, '--autocompact')}, "
                f"but team.toml says {ctx.team.autocompact} (the flags are fixed per job): the next launch or "
                f"`team reseat {m['member']}` applies it")
        if m["state"] == "stopped" and not m["down"]:
            add(f"member {m['member']}", "ok", "stopped by the idle reap; a send wakes it")
    for o in doc["orphans"]:
        add("orphan", "warn", f"job {o['id']} {o['name']!r}: {o['reason']} of {o['member']} ({o['state']})")
    return checks
