#!/usr/bin/env python3
"""hostdata.py: which host a team runs on ("copilot", the default, "pi" or "claude"), for Pi where its session
files are, and for Claude Code the member names and where the team plugin is. Copied with the toolkit
into .team/bin/ (team.py imports it from there); the plugin's scripts/ import it from toolkit/bin/. Standard
library only; nothing here writes. Keep it importable on Python 3.9: the claude `.team/bin/team` shim imports
it before it has found a 3.11+ (design §7.1).

Pi paths resolve per value: CLI flag > TEAM_PI_* env > team.local.json paths.pi_* > Pi's own default, and
an empty value counts as unset at every source. The Pi extension resolves them the same way.

  value          flag                       env override            team.local.json paths    default
  agent dir      --pi-agent-dir DIR         TEAM_PI_AGENT_DIR       pi_agent_dir             PI_CODING_AGENT_DIR (~ expanded), else ~/.pi/agent
  team sessions  --pi-session-dir DIR       TEAM_PI_SESSION_DIR     pi_session_dir           none: require_session_dir() exits 1
  extra roots    --pi-session-root DIR ...  TEAM_PI_SESSION_ROOTS   pi_session_roots (list)  [PI_CODING_AGENT_SESSION_DIR] if set, else []
                                            (os.pathsep-separated)
"""
import glob
import json
import os
import re
import sys
from datetime import datetime, timezone

HOSTS = ("copilot", "pi", "claude")
DEFAULT_HOST = "copilot"
PATH_KEYS = ("pi_agent_dir", "pi_session_dir", "pi_session_roots")
MISSING_SESSION_DIR = "paths.pi_session_dir is not set (run /team create on Pi)"
COPILOT_ONLY_HARVEST = ("capsule harvest is Copilot-only in v1: linked threads are not harvested on Pi; each seat "
                        "reads its linked threads itself (offline harvest, `team.py transcript <id>`).")


# ---------- host ----------
def host(cfg):
    """The host of a parsed team.toml or draft ({"team": {...}}): [team] host, "copilot" when unset or empty.
    A value outside HOSTS is returned as is (so it never counts as "pi"); host_error() reports it."""
    h = ((cfg or {}).get("team") or {}).get("host")
    return h if h else DEFAULT_HOST


def host_error(cfg):
    h = ((cfg or {}).get("team") or {}).get("host")
    if h in (None, "") or h in HOSTS:
        return None
    return f"[team].host must be one of {', '.join(HOSTS)} (got {h!r})"


# ---------- Pi paths ----------
def _set(v):
    """An empty value counts as unset (and so does a non-string)."""
    return v if isinstance(v, str) and v else None


def _tilde(p, env):
    home = env.get("HOME") or os.path.expanduser("~")
    return home if p == "~" else os.path.join(home, p[2:]) if p.startswith("~/") else p


def pi_default_agent_dir(env=None):
    """Pi's getAgentDir(): PI_CODING_AGENT_DIR (~ expanded), else ~/.pi/agent."""
    env = os.environ if env is None else env
    d = _set(env.get("PI_CODING_AGENT_DIR"))
    return _tilde(d, env) if d else _tilde("~/.pi/agent", env)


def pi_paths(flags=None, local=None, env=None, cwd=None):
    """Resolve the Pi paths: {"agent_dir", "session_dir" (None when nothing records it), "session_roots",
    "source": {key: "flag" | "env" | "paths" | "default" | "unset"}}.
    flags: {"pi_agent_dir", "pi_session_dir", "pi_session_roots"} from the command line (pi_flags());
    local: the parsed team.local.json; env: os.environ by default; cwd: resolves a relative
    PI_CODING_AGENT_SESSION_DIR, as Pi does."""
    flags, env = flags or {}, os.environ if env is None else env
    rec = (local or {}).get("paths") or {}
    src = {}

    def first(key, var):
        for where, v in (("flag", flags.get(key)), ("env", env.get(var)), ("paths", rec.get(key))):
            if _set(v):
                src[key] = where
                return v
        return None

    agent = first("pi_agent_dir", "TEAM_PI_AGENT_DIR")
    if agent is None:
        agent, src["pi_agent_dir"] = pi_default_agent_dir(env), "default"
    session = first("pi_session_dir", "TEAM_PI_SESSION_DIR")
    if session is None:
        src["pi_session_dir"] = "unset"
    by_flag = [r for r in flags.get("pi_session_roots") or [] if _set(r)]
    by_env = [r for r in (_set(env.get("TEAM_PI_SESSION_ROOTS")) or "").split(os.pathsep) if r]
    recorded = rec.get("pi_session_roots")
    if by_flag:
        roots, src["pi_session_roots"] = by_flag, "flag"
    elif by_env:
        roots, src["pi_session_roots"] = by_env, "env"
    elif isinstance(recorded, list):  # [] is a recorded value: no extra roots
        roots, src["pi_session_roots"] = [r for r in recorded if _set(r)], "paths"
    else:
        custom = _set(env.get("PI_CODING_AGENT_SESSION_DIR"))
        if custom:
            custom = _tilde(custom, env)
            custom = custom if os.path.isabs(custom) else os.path.normpath(os.path.join(cwd or os.getcwd(), custom))
        roots, src["pi_session_roots"] = ([custom] if custom else []), "default"
    return {"agent_dir": agent, "session_dir": session, "session_roots": roots, "source": src}


def require_session_dir(paths):
    """The team's member session dir, or exit 1 in team.py's die() format when nothing records it."""
    if not paths.get("session_dir"):
        sys.exit(f"team: {MISSING_SESSION_DIR}")
    return paths["session_dir"]


def to_record(paths):
    """team.local.json `paths.pi_*` for resolved paths: realpath'ed, as the writer stores them."""
    out = {"pi_agent_dir": os.path.realpath(paths["agent_dir"]),
           "pi_session_roots": [os.path.realpath(r) for r in paths["session_roots"]]}
    if paths.get("session_dir"):
        out["pi_session_dir"] = os.path.realpath(paths["session_dir"])
    return out


# ---------- command line ----------
def add_pi_args(parser):
    """--pi-agent-dir, --pi-session-dir and --pi-session-root (repeatable), as the contract names them."""
    parser.add_argument("--pi-agent-dir", metavar="DIR", help="Pi agent dir (host = pi)")
    parser.add_argument("--pi-session-dir", metavar="DIR", help="the team's member session dir (host = pi)")
    parser.add_argument("--pi-session-root", metavar="DIR", action="append", dest="pi_session_roots",
                        help="an extra Pi session root (host = pi; repeatable)")


def pi_flags(args):
    return {k: getattr(args, k, None) for k in PATH_KEYS}


def any_pi_flag(flags):
    return bool(_set(flags.get("pi_agent_dir")) or _set(flags.get("pi_session_dir"))
                or any(_set(r) for r in flags.get("pi_session_roots") or []))


# ---------- project trust (team.local.json pi_trust; contract ext--core §1.9) ----------
# The human's answer to "trust this project's Pi resources?". The Pi extension finds the gated resources and
# computes the digest; this side only checks the shape (closed schema) and never recomputes the digest.
TRUST_KEYS = ("approve", "root", "resources", "ancestor_resources", "digest", "at")
TRUST_RESOURCES = (".pi/settings.json", ".pi/mcp.json", ".pi/extensions", ".pi/skills", ".pi/prompts", ".pi/themes",
                   ".pi/SYSTEM.md", ".pi/APPEND_SYSTEM.md", ".agents/skills")
ANCESTOR_SKILLS = "/.agents/skills"
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")  # fullmatch: `$` would let a trailing newline through
AT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,3})?Z")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")  # C0, DEL and C1


def _real_time(s):
    try:
        datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
        return True
    except ValueError:
        return False


def _str_list(v):
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def trust_errors(value, root, home=None):
    """What is wrong with a pi_trust value for the team whose context root is `root` ([] when it is valid).
    home: the human's home dir (Pi doesn't gate its .agents/skills); default ~. Untrusted values are quoted
    with repr() in the messages, so a control character can't reach the terminal."""
    if not isinstance(value, dict):
        return ["pi_trust must be a JSON object"]
    errs = [f"pi_trust: unknown key {k!r}" for k in value if k not in TRUST_KEYS]
    errs += [f"pi_trust: missing key {k!r}" for k in TRUST_KEYS if k not in value]
    if errs:
        return errs
    root = os.path.realpath(root)
    if not isinstance(value["approve"], bool):
        errs.append("pi_trust.approve must be true or false")
    if value["root"] != root:
        errs.append(f"pi_trust.root {value['root']!r} must be the team's context root {root!r} (a realpath)")
    res = value["resources"]
    if not _str_list(res):
        errs.append("pi_trust.resources must be a list of strings")
    else:
        errs += [f"pi_trust.resources: {x!r} is not one of Pi's gated entries ({', '.join(TRUST_RESOURCES)})"
                 for x in res if x not in TRUST_RESOURCES]
        if len(set(res)) != len(res):
            errs.append("pi_trust.resources lists an entry twice")
    anc = value["ancestor_resources"]
    if not _str_list(anc):
        errs.append("pi_trust.ancestor_resources must be a list of strings")
    else:
        home = os.path.realpath(home or os.path.expanduser("~"))
        for x in anc:
            a = (x[:-len(ANCESTOR_SKILLS)] or "/") if x.endswith(ANCESTOR_SKILLS) else None
            if CONTROL_RE.search(x) or not os.path.isabs(x) or os.path.normpath(x) != x or a is None:
                errs.append(f"pi_trust.ancestor_resources: {x!r} must be an absolute, normalized <dir>{ANCESTOR_SKILLS}")
            elif a == root or not (a == "/" or root.startswith(a + "/")):
                errs.append(f"pi_trust.ancestor_resources: {x!r} is not in a proper ancestor of {root!r}")
            elif a == home:
                errs.append(f"pi_trust.ancestor_resources: {x!r} is in the home dir, whose .agents/skills Pi doesn't gate")
        if len(set(anc)) != len(anc):
            errs.append("pi_trust.ancestor_resources lists an entry twice")
    if not (isinstance(value["digest"], str) and DIGEST_RE.fullmatch(value["digest"])):
        errs.append("pi_trust.digest must be sha256:<64 lowercase hex>")
    if not (isinstance(value["at"], str) and AT_RE.fullmatch(value["at"]) and _real_time(value["at"])):
        errs.append("pi_trust.at must be an ISO 8601 UTC time like 2026-11-22T17:00:00Z (milliseconds allowed)")
    return errs


# ---------- Pi session files (contract ext--core §1.3, §1.4) ----------
# Read as text, never through Pi's SessionManager (opening a file can write to it). A line that has no newline
# yet is still being written by its owner and is skipped, and so is any line that isn't a JSON object.
TEAM_MAIL = "team.message"
ASK_TOOL = "ask_human"


def pi_read(path):
    """(header, entries) of a Pi session file; header is None when line 1 isn't a session header."""
    with open(path, "rb") as f:
        lines = f.read().decode("utf-8", errors="replace").split("\n")
    lines.pop()  # the incomplete last line, or "" after the final newline
    if lines and lines[0].startswith("\ufeff"):
        lines[0] = lines[0][1:]
    header, entries = None, []
    for i, line in enumerate(lines):
        try:
            e = json.loads(line) if line.strip() else None
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if i == 0 and e.get("type") == "session":
            header = e
        else:
            entries.append(e)
    return header, entries


def pi_branch(entries):
    """Pi's active branch: the leaf is the last entry (with an id) in file order, then its parentId chain.
    A file whose entries have no ids (an old linear format) is one branch in file order."""
    by_id = {e["id"]: e for e in entries if e.get("id")}
    leaf = next((e for e in reversed(entries) if e.get("id")), None)
    if leaf is None:
        return list(entries)
    out, seen, e = [], set(), leaf
    while e is not None and e["id"] not in seen:
        seen.add(e["id"])
        out.append(e)
        e = by_id.get(e.get("parentId"))
    return out[::-1]


def _msg(e):
    m = e.get("message") if e.get("type") == "message" else None
    return m if isinstance(m, dict) else {}


def _num(v):
    """A usage number, or 0 (a bool, a string or a missing value counts as none)."""
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def _parts(m):
    c = m.get("content")
    return [x for x in c if isinstance(x, dict)] if isinstance(c, list) else []


def pi_name(entries):
    """The session's name as Pi shows it: the latest session_info entry's name, trimmed; an empty name is
    an explicit clear (Pi session-manager: "use latest, including explicit clears")."""
    e = next((e for e in reversed(entries) if e.get("type") == "session_info"), None)
    n = e.get("name") if e else None
    return (n.strip() or None) if isinstance(n, str) else None


def pi_text(content):
    """Text of a message's content: text parts, and tool calls as `→ name(args)` lines; thinking is left out."""
    if isinstance(content, str):
        return content
    out = []
    for c in content if isinstance(content, list) else []:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "text" and isinstance(c.get("text"), str) and c["text"]:
            out.append(str(c["text"]))
        elif c.get("type") == "toolCall":
            out.append(f"→ {c.get('name')}({json.dumps(c.get('arguments'), separators=(',', ':'), ensure_ascii=False)})")
    return "\n".join(out)


def pi_turns(entries, all_branches=False):
    """[{role, text, at}]: the active branch (or every entry in file order) as a transcript. Roles: user,
    assistant, toolResult, custom:<customType> (team mail is custom:team.message), branch_summary, compaction."""
    out = []
    for e in entries if all_branches else pi_branch(entries):
        m, t = _msg(e), e.get("type")
        if t == "message" and m.get("role") and m.get("role") != "system":
            out.append({"role": m["role"], "text": pi_text(m.get("content")), "at": e.get("timestamp")})
        elif t == "custom_message":
            out.append({"role": f"custom:{e.get('customType')}", "text": pi_text(e.get("content")), "at": e.get("timestamp")})
        elif t in ("branch_summary", "compaction"):
            out.append({"role": t, "text": str(e.get("summary") or ""), "at": e.get("timestamp")})
    return out


def _ts(s):
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _after(e, since):
    return since is None or (_ts(e.get("timestamp")) or since) >= since


def pi_usage(entries, since=None):
    """Pi's getSessionStats sum over every branch: assistant and toolResult usage plus usage, compaction and
    branch_summary entries. since (a datetime) leaves out what came before (an adopted seat's own history).
    {"tokens": {input, output, cacheRead, cacheWrite, total}, "cost" (USD), "calls" (assistant messages),
     "user_messages", "tool_calls", "tool_results", "messages", "last_at"}"""
    tok = dict.fromkeys(("input", "output", "cacheRead", "cacheWrite"), 0)
    out = {"cost": 0.0, "calls": 0, "user_messages": 0, "tool_calls": 0, "tool_results": 0, "messages": 0, "last_at": None}

    def add(u):
        if isinstance(u, dict):
            for k in tok:
                tok[k] += _num(u.get(k))
            out["cost"] += _num(u["cost"].get("total")) if isinstance(u.get("cost"), dict) else 0

    for e in entries:
        if not _after(e, since):
            continue
        t, m = e.get("type"), _msg(e)
        if t == "message":
            out["messages"] += 1
            role = m.get("role")
            if role == "assistant":
                out["calls"] += 1
                out["tool_calls"] += sum(1 for c in _parts(m) if c.get("type") == "toolCall")
                out["last_at"] = e.get("timestamp") or out["last_at"]
                add(m.get("usage"))
            elif role == "toolResult":
                out["tool_results"] += 1
                add(m.get("usage"))
            elif role == "user":
                out["user_messages"] += 1
        elif t in ("usage", "compaction", "branch_summary"):
            add(e.get("usage"))
    out["tokens"] = {**tok, "total": sum(tok.values())}
    return out


def pi_context(entries):
    """Context size as Pi computes it, usage only: the last assistant message on the active branch after the
    latest compaction or context edit that isn't aborted, isn't an error and has usage: totalTokens, else
    input + output + cacheRead + cacheWrite. tokens is None after a compaction or context edit until an
    assistant answers (Pi trusts no usage recorded before either). Pi adds an estimate for later messages;
    this doesn't. {"tokens", "at", "model"}"""
    branch = pi_branch(entries)
    start = max((i for i, e in enumerate(branch) if e.get("type") in ("compaction", "context_edit")), default=-1) + 1
    best = {"tokens": None, "at": None, "model": None}
    for e in branch[start:]:
        m = _msg(e)
        if m.get("role") != "assistant" or m.get("stopReason") in ("aborted", "error"):
            continue
        u = m.get("usage") if isinstance(m.get("usage"), dict) else {}
        n = _num(u.get("totalTokens")) or sum(_num(u.get(k)) for k in ("input", "output", "cacheRead", "cacheWrite"))
        if n:
            best = {"tokens": n, "at": e.get("timestamp"), "model": m.get("model")}
    return best


def pi_human_input(entries, since=None):
    """What the human did in a session: ask_human calls they answered and user messages they typed (team mail
    is custom_message, never a user message). {"asks", "typed"}"""
    asks = typed = 0
    for e in entries:
        m = _msg(e)
        if not m or not _after(e, since):
            continue
        if m.get("role") == "user":
            typed += 1
        elif m.get("role") == "assistant":
            asks += sum(1 for c in _parts(m) if c.get("type") == "toolCall" and c.get("name") == ASK_TOOL)
    return {"asks": asks, "typed": typed}


# ---------- where Pi session files are ----------
def _jsonl(pattern):
    return [p for p in glob.glob(pattern) if os.path.isfile(p)]


def pi_files(paths):
    """Every Pi session file on this machine (contract §1.3), deduplicated by realpath: <agent>/sessions/*/,
    each session root (flat), <agent>/teams/*/sessions/ and the team's own session dir."""
    agent = paths["agent_dir"]
    found = _jsonl(os.path.join(glob.escape(agent), "sessions", "*", "*.jsonl"))
    for r in paths["session_roots"]:
        found += _jsonl(os.path.join(glob.escape(r), "*.jsonl"))
    found += _jsonl(os.path.join(glob.escape(agent), "teams", "*", "sessions", "*.jsonl"))
    if paths.get("session_dir"):
        found += _jsonl(os.path.join(glob.escape(paths["session_dir"]), "*.jsonl"))
    out, seen = [], set()
    for f in found:
        r = os.path.realpath(f)
        if r not in seen:
            seen.add(r)
            out.append(f)
    return out


def _newest(files):
    return max(files, key=lambda f: os.stat(f).st_mtime) if files else None


def pi_member_file(paths, sid):
    """A member's session file: <pi_session_dir>/*_<id>.jsonl, the newest by mtime if several match.
    Exits 1 (require_session_dir) when the team records no session dir."""
    d = require_session_dir(paths)
    return _newest(_jsonl(os.path.join(glob.escape(d), f"*_{glob.escape(sid)}.jsonl")))


def pi_find_file(paths, sid):
    """Any Pi thread's file by session id, across pi_files() (the newest by mtime if several match)."""
    return _newest([f for f in pi_files(paths) if os.path.basename(f).endswith(f"_{sid}.jsonl")])


def pi_list_threads(paths, exclude=()):
    """Every Pi thread as catalog rows (scripts/catalog.py list_sessions' shape), newest activity first."""
    rows = []
    for f in pi_files(paths):
        try:
            header, entries = pi_read(f)
        except OSError:
            continue
        sid = (header or {}).get("id")
        if not sid or sid in exclude:
            continue
        name = pi_name(entries)
        first = next((pi_text(_msg(e).get("content")) for e in entries if _msg(e).get("role") == "user"), "") or ""
        stamps = [d for d in (_ts(e.get("timestamp")) for e in entries) if d]
        last = max(stamps, default=None) or datetime.fromtimestamp(os.stat(f).st_mtime, timezone.utc)
        rows.append({"id": sid, "name": name or first[:80], "name_source": "pi" if name else ("first_message" if first else "none"),
                     "summary": first[:200], "cwd": header.get("cwd"), "repository": None, "branch": None,
                     "created_at": header.get("timestamp"), "last_activity": last.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "turns": sum(1 for e in entries if _msg(e).get("role") == "user"),
                     "automation": header.get("cwd") == "/", "archived": False, "capsule": None, "harvest": None,
                     "file": f, "format": header.get("version")})
    rows.sort(key=lambda r: r["last_activity"], reverse=True)
    return rows


# ---------- team members ----------
def pi_members(local):
    """{session id: member name} of the supervisor and the seats: their files are in the team's session dir.
    Adopted threads are read through the seat's own (forked) id, never the original (contract §1.8)."""
    out = {}
    if (local or {}).get("supervisor"):
        out[local["supervisor"]] = "supervisor"
    for n, sid in ((local or {}).get("seats") or {}).items():
        for x in sid if isinstance(sid, list) else [sid]:
            if x:
                out.setdefault(x, n)
    return out


def pi_joined(local):
    """{seat session id: datetime} for adopted seats: the fork copied the thread's history, so the seat
    counts only from reuse_since of its original thread (keyed by the original id, contract §1.8)."""
    loc = local or {}
    since, seats = loc.get("reuse_since") or {}, loc.get("seats") or {}
    out = {}
    for seat, orig in (loc.get("reuse") or {}).items():
        d = _ts(since.get(orig)) if orig in since else None
        if d and isinstance(seats.get(seat), str):
            out[seats[seat]] = d
    return out


# ---------- Claude Code (host = "claude"; design §5, §7.1) ----------
CLAUDE_PLUGIN = "digiteam"  # the plugin's name in Claude Code (claude-team's .claude-plugin/plugin.json)
CLAUDE_PLUGIN_ENV = "CLAUDE_TEAM_PLUGIN_ROOT"


def claude_member_name(team, member):
    """A member's Claude session name, the SendMessage address. Only core builds it; everything else reads
    team.local.json members.<m>.name (design §5)."""
    return f"{team}:{member}"


def claude_trust_problem(root, env=None, repo_root=False):
    """Claude Code runs a session only in a trusted folder: the nearest folder at or above `root` whose trust prompt was
    accepted (`projects.<dir>.hasTrustDialogAccepted` in ~/.claude.json, or $CLAUDE_CONFIG_DIR/.claude.json), looking no
    higher than the git repo root, so a repo doesn't inherit its parent's trust. `repo_root`: `root` becomes a repo root
    before any session starts (create's git init) unless it is inside a repo already. Returns runtime's one line
    (claude-team PR #9) when untrusted, None when trusted or when the config can't be read.

    The rule and its wording belong to runtime (lib/claude_team/lifecycle.py trust_problem, launcher.py trust_line),
    which checks again at `staff`; this copy only warns earlier, in create. One difference: core expands a leading ~
    in CLAUDE_CONFIG_DIR (as claude_config_dir does), runtime takes it literally."""
    env = os.environ if env is None else env
    d = _set(env.get("CLAUDE_CONFIG_DIR"))
    cfg = os.path.join(_tilde(d, env), ".claude.json") if d else _tilde("~/.claude.json", env)
    projects = _read_obj(cfg).get("projects")
    if not isinstance(projects, dict):
        return None
    real = os.path.realpath(root)
    chain = [real]
    while os.path.dirname(chain[-1]) != chain[-1]:
        chain.append(os.path.dirname(chain[-1]))
    repo = next((p for p in chain if os.path.exists(os.path.join(p, ".git"))), real if repo_root else None)
    for p in chain:
        entry = projects.get(p)
        if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
            return None
        if p == repo:
            break
    return (f"Claude Code doesn't trust {root}" + (" (a git repo root doesn't inherit its parent folder's trust)" if repo
            else "") + f": run `claude` in {root} once and choose \"Yes, I trust this folder\", then retry")


def claude_config_dir(env=None):
    """Claude Code's config dir: CLAUDE_CONFIG_DIR (~ expanded), else ~/.claude."""
    env = os.environ if env is None else env
    d = _set(env.get("CLAUDE_CONFIG_DIR"))
    return _tilde(d, env) if d else _tilde("~/.claude", env)


def _read_obj(path):
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f)
    except (OSError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def _contains(parent, path):
    """True when `path` is `parent` or inside it (both resolved)."""
    if not (_set(parent) and _set(path)):
        return False
    p, q = os.path.realpath(parent), os.path.realpath(path)
    return q == p or q.startswith(p.rstrip(os.sep) + os.sep)


def _marketplace_dir(known):
    """For a local-directory marketplace: the plugin's dir inside it (`source.path` joined with the plugin entry's
    relative `source`), which is where Claude Code runs the plugin's hooks from. None for any other marketplace or
    an entry whose source isn't a relative path."""
    s = known.get("source") if isinstance(known, dict) else None
    if not isinstance(s, dict) or s.get("source") != "directory" or not _set(s.get("path")):
        return None
    base = s["path"]
    for p in _read_obj(os.path.join(base, ".claude-plugin", "marketplace.json")).get("plugins") or []:
        if isinstance(p, dict) and p.get("name") == CLAUDE_PLUGIN:
            src = p.get("source")
            if isinstance(src, str) and src and not os.path.isabs(src) and "://" not in src:
                return os.path.normpath(os.path.join(base, src))
            return None
    return None


def _plugin_enabled(key, cfgdir, root):
    """enabledPlugins[key] from the user settings, then the project's .claude/settings.json and
    .claude/settings.local.json (the last one that sets it wins); None when none does."""
    files = [os.path.join(cfgdir, "settings.json")]
    if root:
        files += [os.path.join(root, ".claude", "settings.json"), os.path.join(root, ".claude", "settings.local.json")]
    val = None
    for f in files:
        ep = _read_obj(f).get("enabledPlugins")
        if isinstance(ep, dict) and isinstance(ep.get(key), bool):
            val = ep[key]
    return val


def _installed(env, root):
    """[(dir, source, enabled)] for each install of the plugin: a local- then a project-scope entry whose project
    contains the root, then the user-scope one; a directory marketplace gives its source dir before the cache copy."""
    cfgdir = claude_config_dir(env)
    plugins = _read_obj(os.path.join(cfgdir, "plugins", "installed_plugins.json")).get("plugins")
    known = _read_obj(os.path.join(cfgdir, "plugins", "known_marketplaces.json"))
    rank = {"local": 0, "project": 1, "user": 2}  # across every marketplace: this checkout's, project's, then user's
    ranked = []
    for key in sorted(plugins) if isinstance(plugins, dict) else []:
        name, _, mkt = key.partition("@")
        if name != CLAUDE_PLUGIN or not mkt or not isinstance(plugins[key], list):
            continue
        for e in plugins[key]:
            scope = e.get("scope") if isinstance(e, dict) else None
            if scope in ("local", "project") and _contains(e.get("projectPath"), root) or scope == "user":
                ranked.append((rank[scope], key, mkt, e))
    out = []
    for _, key, mkt, e in sorted(ranked, key=lambda r: r[0]):
        enabled = _plugin_enabled(key, cfgdir, root)
        src = _marketplace_dir(known.get(mkt))
        if src:
            out.append((src, "marketplace-dir", enabled))
        if _set(e.get("installPath")):
            out.append((e["installPath"], "installed", enabled))
    return out


def claude_team_plugin(local=None, env=None, root=None):
    """Where the team plugin (CLAUDE_PLUGIN) is, resolved fresh on every call (its installPath changes on every update):
    env CLAUDE_TEAM_PLUGIN_ROOT, then team.local.json paths.claude_team_plugin (a dev checkout), then the
    installed copy (installed_plugins.json; a local-directory marketplace gives its source dir). The first
    candidate holding bin/team wins. {"root": dir | None, "source": "env" | "paths" | "marketplace-dir" |
    "installed" | "none", "enabled": enabledPlugins value | None} (design §7.1)."""
    env = os.environ if env is None else env
    cands = []
    e = _set(env.get(CLAUDE_PLUGIN_ENV))
    if e:
        cands.append((_tilde(e, env), "env", None))
    paths = (local or {}).get("paths") if isinstance(local, dict) else None
    p = _set(paths.get("claude_team_plugin")) if isinstance(paths, dict) else None
    if p:
        cands.append((p, "paths", None))
    cands += _installed(env, root)
    for d, source, enabled in cands:
        if os.path.isfile(os.path.join(d, "bin", "team")):
            return {"root": os.path.abspath(d), "source": source, "enabled": enabled}
    return {"root": None, "source": "none", "enabled": None}


# ---------- Claude Code transcripts (host = "claude"; design §7.5, §8) ----------
# Read as text: ~/.claude/projects/<cwd slug>/<session id>.jsonl, subagents in <session id>/subagents/*.jsonl. An
# assistant message is written once per content block with the same message.id and usage, so usage counts each id
# once. A prompt the team injected starts with the marker line, and a plugin /compact carries it in its arguments.
CLAUDE_ASK_TOOL = "AskUserQuestion"
CLAUDE_CACHE_TTL_S = 300  # the warm window when a transcript records no cache tier (older Claude Code)
# warm window per cache tier of the latest write: the lifetime runs from the request's start, not the answer's
# time, so a margin is kept (1 h cache: 55 min; 5 min cache: about 4 min, approximate). A write in both tiers
# counts as 1 h (the longer-lived part stays warm). runtime's lifecycle applies the same rule and test vectors.
CLAUDE_CACHE_WINDOW_S = (("ephemeral_1h_input_tokens", 3300), ("ephemeral_5m_input_tokens", 240))
CLAUDE_MARKER_RE = re.compile(r"\[team prompt: (kickoff|resume|revive|compact)\b")
_COMMAND_RE = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.S)


def claude_projects_dir(env=None):
    return os.path.join(claude_config_dir(env), "projects")


def claude_read(path):
    """Entries of a Claude Code transcript: complete JSON-object lines only (the last line may still be written)."""
    with open(path, "rb") as f:
        lines = f.read().decode("utf-8", errors="replace").split("\n")
    lines.pop()
    out = []
    for line in lines:
        try:
            e = json.loads(line) if line.strip() else None
        except ValueError:
            continue
        if isinstance(e, dict):
            out.append(e)
    return out


def claude_find_file(sid, env=None):
    """A session's transcript (the newest by mtime if several projects hold one), or None."""
    return _newest(_jsonl(os.path.join(glob.escape(claude_projects_dir(env)), "*", f"{glob.escape(sid)}.jsonl")))


def claude_subagent_files(path):
    """The subagent transcripts of a session file (<session id>/subagents/*.jsonl next to it)."""
    base = os.path.splitext(str(path))[0]
    return sorted(_jsonl(os.path.join(glob.escape(base), "subagents", "*.jsonl")))


def _cmsg(e):
    m = e.get("message")
    return m if isinstance(m, dict) else {}


def claude_text(content):
    """Text of a message: text blocks, and tool calls as `→ name(args)` lines; thinking and tool results left out."""
    if isinstance(content, str):
        return content
    out = []
    for c in content if isinstance(content, list) else []:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "text" and isinstance(c.get("text"), str) and c["text"]:
            out.append(c["text"])
        elif c.get("type") == "tool_use":
            out.append(f"→ {c.get('name')}({json.dumps(c.get('input'), separators=(',', ':'), ensure_ascii=False)})")
    return "\n".join(out)


def _user_text(e):
    """A user entry's own text: "" for tool results, meta entries and compaction summaries."""
    if e.get("type") != "user" or e.get("isMeta") or e.get("isCompactSummary"):
        return ""
    return claude_text(_cmsg(e).get("content")).strip()


def _injected_text(text):
    """A prompt the team injected: a kickoff, resume or revive prompt (its first line is the marker) or a plugin
    /compact (the marker starts its arguments), as Claude records the command or as typed (a queued command)."""
    if CLAUDE_MARKER_RE.match(text):
        return True
    c = _COMMAND_RE.search(text)
    if c:
        m = _ARGS_RE.search(text)
        return c.group(1).strip() == "/compact" and bool(m and CLAUDE_MARKER_RE.match(m.group(1).strip()))
    parts = text.split(None, 1)
    return len(parts) == 2 and parts[0] == "/compact" and bool(CLAUDE_MARKER_RE.match(parts[1]))


def claude_injected(e):
    """True for a user entry the team injected (_injected_text)."""
    return _injected_text(_user_text(e))


def claude_own(entries, sid):
    """The entries a session wrote itself: a resume with flags or a fork copies the earlier history into the new file,
    and the copies keep their source's sessionId (subagent entries carry their parent's). sid None: all of them."""
    return entries if sid is None else [e for e in entries if not isinstance(e.get("sessionId"), str)
                                        or e["sessionId"] == sid]


def claude_name(entries):
    """The session's name: the latest /rename title, else the latest agent name; None when it has neither."""
    for key, field in (("custom-title", "customTitle"), ("agent-name", "agentName")):
        e = next((e for e in reversed(entries) if e.get("type") == key and isinstance(e.get(field), str)), None)
        if e and e[field].strip():
            return e[field].strip()
    return None


def claude_turns(entries):
    """[{role, text, at}]: user and assistant text in file order. A peer's message is role peer:<name>, a prompt the
    team injected is role team, a compaction summary is role compaction; tool results and meta entries are left out."""
    out = []
    for e in entries:
        t = e.get("type")
        if t == "user" and e.get("isCompactSummary"):
            out.append({"role": "compaction", "text": claude_text(_cmsg(e).get("content")), "at": e.get("timestamp")})
            continue
        if t == "user":
            o = e.get("origin") if isinstance(e.get("origin"), dict) else {}
            if o.get("kind") == "peer":  # team mail is written as a meta entry
                text = claude_text(_cmsg(e).get("content")).strip()
                if text:
                    out.append({"role": f"peer:{o.get('name') or o.get('from') or '?'}", "text": text,
                                "at": e.get("timestamp")})
                continue
            text = _user_text(e)
            if text:
                out.append({"role": "team" if claude_injected(e) else "user", "text": text, "at": e.get("timestamp")})
        elif t == "attachment" and _queued_human(e) and not _injected_text(_queued_human(e)):
            out.append({"role": "user", "text": _queued_human(e), "at": e.get("timestamp")})
        elif t == "assistant":
            text = claude_text(_cmsg(e).get("content"))
            if text:
                out.append({"role": "assistant", "text": text, "at": e.get("timestamp")})
    return out


def _synthetic(e):
    """An assistant entry Claude wrote itself (an API error, "No response requested."): model <synthetic> or zero
    usage. It is no answer: it neither counts as a call nor sets the context size or the cache time."""
    m = _cmsg(e)
    u = m.get("usage") if isinstance(m.get("usage"), dict) else {}
    return m.get("model") == "<synthetic>" or not any(_num(u.get(k)) for k in (
        "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def _compact_meta(e):
    cm = e.get("compactMetadata")
    return cm if isinstance(cm, dict) else {}


def _queued_human(e):
    """The text of a message the human typed while the session was busy: an attachment queued_command of origin
    human (no user entry is written for it); "" for anything else."""
    a = e.get("attachment") if e.get("type") == "attachment" else None
    if not isinstance(a, dict) or a.get("type") != "queued_command" or not isinstance(a.get("prompt"), str):
        return ""
    return a["prompt"].strip() if ((a.get("origin") or {}) if isinstance(a.get("origin"), dict) else {}).get("kind") == "human" else ""


def _cusage(u):
    return {"input": _num(u.get("input_tokens")), "output": _num(u.get("output_tokens")),
            "cache_read": _num(u.get("cache_read_input_tokens")), "cache_write": _num(u.get("cache_creation_input_tokens"))}


def _cache_window(e):
    """The warm window an assistant entry's cache write sets, or None when it records no tiered write."""
    u = _cmsg(e).get("usage")
    cc = u.get("cache_creation") if isinstance(u, dict) else None
    if isinstance(cc, dict):
        for k, secs in CLAUDE_CACHE_WINDOW_S:
            if _num(cc.get(k)) > 0:
                return secs
    return None


def claude_cache_window_s(entries):
    """Seconds after the last answer that the session's prompt cache is still warm: from the tier of the latest
    cache write (1 h: 3300; 5 min: about 240; both tiers in one write: 1 h), CLAUDE_CACHE_TTL_S when the
    transcript records none. Read-only turns keep the tier of the write before them. Contract runtime--core A16
    (runtime's lifecycle implements the same rule and test vectors)."""
    for e in reversed(entries):
        if e.get("type") == "assistant" and not _synthetic(e):
            w = _cache_window(e)
            if w:
                return w
    return CLAUDE_CACHE_TTL_S


def claude_usage(entries, subagents=(), since=None, sid=None):
    """Token usage of session `sid` and its subagents: each assistant message.id counted once (its last line), plus an
    estimate for each compaction (Claude records no usage for it: its preTokens as a cache read when the previous
    answer was within the cache TTL, else as a cache write); history copied from another session is left out
    (claude_own). {"tokens": {input, output, cache_read, cache_write, total = input + cache_write + output}, "calls",
    "compactions", "last_at"}"""
    tok = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    calls = compactions = 0
    last_at = None
    for es in [claude_own(x, sid) for x in [entries, *subagents]]:
        by_id, last_answer, window = {}, None, CLAUDE_CACHE_TTL_S
        for e in es:
            if e.get("type") == "assistant" and not _synthetic(e):
                window = _cache_window(e) or window  # the tier as of this point, also before `since`
            if not _after(e, since):
                continue
            if e.get("type") == "assistant" and not _synthetic(e):
                m = _cmsg(e)
                by_id[m.get("id") or e.get("uuid") or id(e)] = _cusage(m["usage"])
                last_answer = _ts(e.get("timestamp")) or last_answer
                last_at = max(filter(None, [last_at, e.get("timestamp")]), default=None)
            elif e.get("type") == "system" and e.get("subtype") == "compact_boundary":
                pre = _num(_compact_meta(e).get("preTokens"))
                if pre:
                    at = _ts(e.get("timestamp"))
                    warm = bool(at and last_answer and (at - last_answer).total_seconds() <= window)
                    tok["cache_read" if warm else "cache_write"] += pre
                    compactions += 1
        for u in by_id.values():
            for k in tok:
                tok[k] += u[k]
        calls += len(by_id)
    tok["total"] = tok["input"] + tok["cache_write"] + tok["output"]
    return {"tokens": tok, "calls": calls, "compactions": compactions, "last_at": last_at}


def claude_context(entries):
    """The context a session sends now: the last answer's input + cache tokens, or after a newer compaction its
    postTokens. {"tokens", "at", "model", "compactions"}; tokens None until either exists."""
    out = {"tokens": None, "at": None, "model": None,
           "compactions": sum(1 for e in entries if e.get("type") == "system" and e.get("subtype") == "compact_boundary")}
    for e in reversed(entries):
        if e.get("type") == "system" and e.get("subtype") == "compact_boundary":
            post = _compact_meta(e).get("postTokens")
            if isinstance(post, int) and post > 0:
                out.update(tokens=post, at=e.get("timestamp"))
            return out
        if e.get("type") == "assistant" and not _synthetic(e):
            u = _cusage(_cmsg(e)["usage"])
            out.update(tokens=u["input"] + u["cache_read"] + u["cache_write"], at=e.get("timestamp"),
                       model=_cmsg(e).get("model"))
            return out
    return out


def claude_human_input(entries, since=None, sid=None):
    """What the human did in session `sid`: AskUserQuestion calls they answered, and what they typed: user entries of
    origin human (or a slash command, which carries no origin) and queued human messages, minus the prompts the team
    injected (the marker) and history copied from another session (claude_own)."""
    asks, typed, seen = 0, 0, set()
    for e in claude_own(entries, sid):
        if not _after(e, since):
            continue
        if e.get("type") == "assistant":
            for c in _cmsg(e).get("content") if isinstance(_cmsg(e).get("content"), list) else []:
                if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") == CLAUDE_ASK_TOOL \
                        and c.get("id") not in seen:
                    seen.add(c.get("id"))
                    asks += 1
        elif e.get("type") == "user" and _user_text(e) and not claude_injected(e):
            o = e.get("origin") if isinstance(e.get("origin"), dict) else None
            if (o or {}).get("kind") == "human" or (o is None and _COMMAND_RE.search(_user_text(e))):
                typed += 1
        elif _queued_human(e) and not _injected_text(_queued_human(e)):
            typed += 1  # typed while the session was busy: only an attachment records it
    return {"asks": asks, "typed": typed}


def claude_list_threads(env=None, exclude=()):
    """Every Claude Code session on this machine as catalog rows (scripts/catalog.py list_sessions' shape)."""
    rows = []
    for f in _jsonl(os.path.join(glob.escape(claude_projects_dir(env)), "*", "*.jsonl")):
        sid = os.path.basename(f)[:-len(".jsonl")]
        if sid in exclude:
            continue
        try:
            entries = claude_read(f)
        except OSError:
            continue
        name = claude_name(entries)
        first = next((_user_text(e) for e in entries if _user_text(e) and not claude_injected(e)
                      and ((e.get("origin") or {}) if isinstance(e.get("origin"), dict) else {}).get("kind") != "peer"), "")
        cwd = next((e.get("cwd") for e in entries if isinstance(e.get("cwd"), str)), None)
        branch = next((e.get("gitBranch") for e in reversed(entries) if isinstance(e.get("gitBranch"), str)), None)
        stamps = [d for d in (_ts(e.get("timestamp")) for e in entries) if d]
        last = max(stamps, default=None) or datetime.fromtimestamp(os.stat(f).st_mtime, timezone.utc)
        rows.append({"id": sid, "name": name or first[:80], "name_source": "claude" if name else ("first_message" if first else "none"),
                     "summary": first[:200], "cwd": cwd, "repository": None, "branch": branch,
                     "created_at": min(stamps).strftime("%Y-%m-%dT%H:%M:%SZ") if stamps else None,
                     "last_activity": last.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "turns": sum(1 for e in entries if _user_text(e) and not claude_injected(e)),
                     "automation": False, "archived": False, "capsule": None, "harvest": None, "file": f, "format": None})
    rows.sort(key=lambda r: r["last_activity"], reverse=True)
    return rows
