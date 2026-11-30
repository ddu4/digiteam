"""The team in cmux (design §7.6, M2): `team view` and the attach wrapper; `team watch` is in watch.py.

cmux admits only processes started in its terminals (or holding its token), so `view` and `watch` run in a cmux
terminal. They are the only plugin processes that talk to cmux, they run no model, and they never run `claude`
with cmux's credentials (spikes C1/C2):
- `team status --json` runs as a child with `envguard.claude_env`, the allow-list of design §7.4;
- each member's tab runs `.team/bin/team view --attach <member>`, which drops the terminal-control names from its
  own env first, checks a fresh status, and runs the real `claude attach <job>` under the same allow-list, only on a
  live process: a member without one is woken through runtime's `team wake` first (its daemon check, lock and
  backoff), never by attach's own revive.

Layout (research Option A): one workspace group per team. Its anchor, `supervisor · <team>`, holds the supervisor's
attach and `team watch` side by side; each staffed seat gets a workspace `<seat> · <team>`. The view never
attaches a member that is down, removed or compacting, or whose job doesn't match its record: `claude attach` on a
stopped job revives it (checked at zero tokens on Claude Code 2.1.332), which would undo `team down` and skip wake's
daemon check.

Workspace and group UUIDs are hints (design §5): recorded through `team.py member --set` and
`run/cmux/view.json`. A tab is the team's only by its custom title in a fresh listing plus one of those UUIDs or
membership in the team's group (design §7.6). An unreadable listing opens and
closes nothing.

The "Team: <name>" entry of a project's `.cmux/cmux.json` (owned here; `/team create` writes it in M3):
- Python: `command_entry(root, team_name) -> dict`; CLI: `.team/bin/team view command [--write]` prints it, or
  merges it into `<root>/.cmux/cmux.json` (replacing an entry of the same name; plain JSON only).
- It is a workspace command with `restart: "recreate"`: picking it (re)creates the anchor, whose `team watch`
  then reconciles the group and the seat tabs. So it also repairs the view after a cmux restart.
"""
import fcntl
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import config, envguard
from . import status as status_mod
from .errors import FAILED, OK, USAGE, EnvironmentProblem, TeamError

APP_CLI = "/Applications/cmux.app/Contents/Resources/bin/cmux"
STATUS_KEY = "seat"
NOTE_KEY = "seat_note"
NOTE_MAX = 120
FRESH_TAB_S = 30.0  # a tab opened this recently counts as live while its wrapper starts
NEW_TAB_WAIT_S = 8.0  # cmux 0.65.2 lists a new workspace under its --name a moment after new-workspace returns

# The `seat` pill per `team status --json` state (status.STATES, design §7.6): label, SF Symbol, color.
PILLS = {
    "working": ("working", "hammer", "#4C8DFF"),
    "needs_input": ("needs input", "exclamationmark.bubble", "#FF9500"),
    "idle": ("idle", "checkmark.circle", "#34C759"),
    "starting": ("starting", "hourglass", "#5AC8FA"),
    "stopped": ("asleep", "moon.zzz", "#8E8E93"),
    "down": ("down", "pause.circle", "#8E8E93"),
    "failed": ("failed", "xmark.octagon", "#FF3B30"),
    "absent": ("not running", "questionmark.circle", "#8E8E93"),
    "unknown": ("unknown", "questionmark", "#8E8E93"),
    "compacting": ("compacting", "arrow.down.right.and.arrow.up.left", "#AF52DE"),  # a problem (design §7.5), shown as a pill
}
QUIET_PROBLEMS = frozenset({"not_staffed", "compacting"})
ATTACHABLE = frozenset({"working", "needs_input", "idle", "starting", "stopped"})
BLOCKING_PROBLEMS = frozenset({"name_mismatch", "ids_mismatch", "duplicate_name", "compacting"})
JOB_RE = re.compile(r"^[0-9a-f]{8}$")
UUID_RE = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")


class CmuxError(TeamError):
    code = FAILED


# ---------- text ----------

_BIDI = re.compile("[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_CTRL = re.compile("[\x00-\x1f\x7f-\x9f]")


def clean(text, limit=NOTE_MAX):
    """One line for cmux: no control or bidi characters, whitespace collapsed, cut to `limit` code points."""
    one = " ".join(_CTRL.sub(" ", _BIDI.sub("", str(text or ""))).split())
    return one if len(one) <= limit else one[:limit - 1].rstrip() + "…"


def pill_for(entry):
    """(label, icon, color) of a status member entry; a state this build doesn't know shows as unknown."""
    state = entry.get("state")
    if state != "unknown" and "compacting" in (entry.get("problems") or ()):
        return PILLS["compacting"]
    return PILLS[state] if state in status_mod.STATES else PILLS["unknown"]


def note_for(entry):
    """The problems worth a second pill, verbatim (codes this build doesn't know too), or None."""
    codes = [clean(p, 40) for p in entry.get("problems") or () if p not in QUIET_PROBLEMS]
    return clean(", ".join(codes), 80) if codes else None


# ---------- the attach rule ----------

def attach_decision(entry, error=None):
    """(True, job_id) when the view may attach this member's job, else (False, why)."""
    if entry is None:
        return False, error or "not in the team's status"
    m, st = entry.get("member"), entry.get("state")
    if not entry.get("staffed"):
        return False, f"{m} is not staffed"
    if st == "down":
        d = entry.get("down") or {}
        return False, f"{m} is down (since {d.get('at')}, by {d.get('by')}): `team up {m}` brings it back"
    if st == "absent":
        return False, f"{m} has no job (removed): the supervisor runs `team reseat {m}`"
    if st == "failed":
        return False, f"{m} failed to start: `team up {m}` retries"
    if st not in ATTACHABLE:
        return False, f"{m}'s state is {st}" + (f": {error}" if error else "")
    bad = BLOCKING_PROBLEMS & set(entry.get("problems") or ())
    if bad:
        return False, f"{m}: {', '.join(sorted(bad))} (see `team doctor`)"
    row = entry.get("claude") or {}
    job = row.get("id")
    if (row.get("kind") != "background" or not JOB_RE.match(job or "") or row.get("name") != entry.get("name")
            or (entry.get("job_id") and job != entry.get("job_id"))):
        return False, f"{m}: its job doesn't match the record (see `team doctor`)"
    return True, job


# ---------- the cmux CLI ----------

@dataclass(frozen=True)
class Tab:
    uuid: str
    name: str
    custom: bool | None = field(default=None, compare=False)  # the name is the workspace's custom title (--name)


@dataclass
class Group:
    uuid: str
    name: str | None = None
    anchor: str | None = None
    workspaces: list = field(default_factory=list)
    key: str | None = None  # its idempotency key: group_key(team, root) for the team's own group


ID_KEYS = ("id", "uuid", "workspace_id", "workspaceId", "workspace_uuid")
GROUP_ID_KEYS = ("id", "uuid", "group_id", "groupId", "workspace_group_id")
NAME_KEYS = ("title", "name", "display_name", "displayName")
CUSTOM_KEYS = ("custom_title", "customTitle")
ANCHOR_KEYS = ("anchor_workspace_id", "anchorWorkspaceId", "anchor_id", "anchorId", "anchor")


def _lists_under(value, key):
    """Every list under `key` (or a top-level list), never the lists nested inside their elements."""
    if isinstance(value, list):
        return [value]
    out = []

    def walk(x):
        if isinstance(x, list):
            for y in x:
                walk(y)
        elif isinstance(x, dict):
            for k, y in x.items():
                if k == key and isinstance(y, list):
                    out.append(y)
                else:
                    walk(y)
    walk(value)
    return out


def _first_uuid(obj, keys):
    for k in keys:
        v = obj.get(k)
        if isinstance(v, dict):
            v = next((v.get(kk) for kk in ID_KEYS if isinstance(v.get(kk), str)), None)
        if isinstance(v, str) and UUID_RE.match(v):
            return v
    return None


def tabs_from_json(value):
    """The elements of a `workspaces` list in `list-workspaces --json`. A tab's name is its custom title (--name),
    `custom=True`. A tab without one keeps its live `title`, which any process in the terminal can set (OSC 2), as
    `custom=False`, and is never taken for a team tab (a seat could retitle its tab). None without a list, or when the
    rows carry no custom-title fields at all (a cmux older than 0.65.2): then act on nothing."""
    lists = _lists_under(value, "workspaces")
    if not lists:
        return None
    rows = [x for lst in lists for x in lst if isinstance(x, dict)]
    if rows and not any(k in o for o in rows for k in (*CUSTOM_KEYS, "has_custom_title")):
        return None
    out = []
    for o in rows:
        uuid = _first_uuid(o, ID_KEYS)
        custom = next((o[k] for k in CUSTOM_KEYS if isinstance(o.get(k), str) and o.get(k)), None)
        if uuid and custom is not None and o.get("has_custom_title", True) is not False:
            out.append(Tab(uuid, custom, custom=True))
            continue
        name = next((o[k] for k in NAME_KEYS if isinstance(o.get(k), str)), None)
        if uuid and name is not None:
            out.append(Tab(uuid, name, custom=False))
    return out


def groups_from_json(value):
    """Groups in `workspace-group list --json` ({"groups": [...]}) or `create --json` ({"created", "group": {...}})."""
    lists = _lists_under(value, "groups") or _lists_under(value, "workspace_groups")
    if not lists and isinstance(value, dict) and isinstance(value.get("group"), dict):
        lists = [[value["group"]]]
    if not lists:
        return None
    out = []
    for o in (x for lst in lists for x in lst if isinstance(x, dict)):
        uuid = _first_uuid(o, GROUP_ID_KEYS)
        if not uuid:
            continue
        members = []
        for k in ("member_workspace_ids", "memberWorkspaceIds", "workspaces", "workspace_ids", "workspaceIds", "members"):
            for w in o.get(k) or ():
                wid = w if isinstance(w, str) else _first_uuid(w, ID_KEYS) if isinstance(w, dict) else None
                if wid and UUID_RE.match(wid):
                    members.append(wid)
        out.append(Group(uuid, next((o[k] for k in NAME_KEYS if isinstance(o.get(k), str)), None),
                         _first_uuid(o, ANCHOR_KEYS), members,
                         next((o[k] for k in ("idempotency_key", "idempotencyKey", "external_id")
                               if isinstance(o.get(k), str)), None)))
    return out


def surfaces_from_tree(value, workspace):
    """[[surface ids of pane 0], [pane 1], ...] of one workspace in `tree --json` output."""
    found = []

    def walk(x):
        if isinstance(x, list):
            for y in x:
                walk(y)
        elif isinstance(x, dict):
            if x.get("id") == workspace and isinstance(x.get("panes"), list):
                found.append(x)
            else:
                for y in x.values():
                    walk(y)
    walk(value)
    if not found:
        return []
    order = lambda d: d.get("index") if isinstance(d.get("index"), int) else 0
    out = []
    for pane in sorted((p for p in found[0]["panes"] if isinstance(p, dict)), key=order):
        ids = [s["id"] for s in sorted((s for s in pane.get("surfaces") or () if isinstance(s, dict)), key=order)
               if isinstance(s.get("id"), str)] or [s for s in pane.get("surface_ids") or () if isinstance(s, str)]
        if ids:
            out.append(ids)
    return out


def find_tab(tabs, name, preferred=(), owned=None):
    """The tab whose custom title is exactly `name`, preferring a recorded UUID. With `owned`, only a tab whose UUID
    is in it: the team acts (respawn, close, pills) only on a tab with that second signal, never a stranger's."""
    named = [t for t in tabs if t.name == name and t.custom and (owned is None or t.uuid in owned)]
    return next((t for t in named if t.uuid in preferred), named[0] if named else None)


def strangers(tabs, names, owned):
    """Tabs titled like a team tab that the team didn't open: left alone and reported."""
    return [t for t in tabs if t.name in names and t.custom and t.uuid not in owned]


def team_group(groups, team, root, recorded=None):
    """The team's group: its idempotency key is root-keyed (group_key), else the recorded UUID on a cmux whose
    groups carry no key. Never by name alone."""
    key = group_key(team.name, root)
    return next((g for g in groups or () if g.key == key), None) or \
        next((g for g in groups or () if g.key is None and recorded and g.uuid == recorded), None)


def owned_uuids(rec, view, group, extra=()):
    """The second signal: UUIDs recorded through `team.py member --set` or in run/cmux/view.json, and the members
    of the team's own group."""
    out = {r.get("cmux_workspace_id") for r in rec["members"].values()} | set((view.get("workspaces") or {}).values())
    out |= {view.get("anchor"), *extra}
    if group:
        out |= {*group.workspaces, group.anchor}
    out.discard(None)
    return out


def cmux_binary(env=None):
    env = os.environ if env is None else env
    for c in (env.get("CMUX_BUNDLED_CLI_PATH"), APP_CLI):
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    found = shutil.which("cmux", path=env.get("PATH"))
    if found:
        return found
    raise EnvironmentProblem("cmux not found: run this in a cmux terminal")


class Cmux:
    """The cmux CLI, one call per invocation (each is its own socket connection, research §2.2)."""

    def __init__(self, binary=None, env=None, timeout=10.0):
        self.env = dict(os.environ if env is None else env)
        self.env["CMUX_QUIET"] = "1"  # 0.65.2 prints "'<verb>' is now an alias for …" on stderr
        self.binary = binary or cmux_binary(self.env)
        self.timeout = timeout

    def run(self, *args, as_json=False):
        argv = [self.binary, *(("--json", "--id-format", "uuids") if as_json else ()), *args]
        try:
            p = subprocess.run(argv, env=self.env, capture_output=True, text=True, timeout=self.timeout,
                               stdin=subprocess.DEVNULL)
        except FileNotFoundError as e:
            raise EnvironmentProblem(f"can't run cmux: {e}") from e
        except subprocess.TimeoutExpired as e:
            raise CmuxError(f"cmux {args[0]} didn't answer in {e.timeout:.0f} s") from e
        if p.returncode != 0:
            lines = [ln for ln in (p.stderr or p.stdout).strip().splitlines() if "is now an alias for" not in ln]
            msg = clean(lines[-1] if lines else "", 200)
            msg = msg if msg.rstrip(":").strip().lower() not in ("", "error") else f"exit {p.returncode}"
            if re.search(r"access denied|only processes started inside cmux", msg, re.I):
                raise EnvironmentProblem(f"cmux refused this process; run it in a cmux terminal ({msg})")
            raise CmuxError(f"cmux {' '.join(args[:2])}: {msg}")
        if not as_json:
            return p.stdout
        try:
            return json.loads(p.stdout or "null")
        except ValueError as e:
            raise CmuxError(f"cmux {args[0]} printed no JSON: {e}") from e

    def ping(self):
        self.run("ping")

    def workspaces(self):
        """The caller window's workspaces, or None when the list can't be read (then act on nothing)."""
        try:
            return tabs_from_json(self.run("list-workspaces", as_json=True))
        except CmuxError:
            return None

    def groups(self):
        try:
            return groups_from_json(self.run("workspace-group", "list", as_json=True))
        except CmuxError:
            return None

    def new_workspace(self, name, description, cwd, *, command=None, layout=None, group=None):
        args = ["new-workspace", "--name", name, "--description", description, "--cwd", str(cwd), "--focus", "false"]
        args += ["--layout", json.dumps(layout)] if layout else ["--command", command]
        if group:
            args += ["--group", group, "--group-placement", "end"]
        self.run(*args)

    def surfaces(self, workspace):
        """Surface ids per pane, in pane order, from `tree --json --workspace W`; [] when unreadable."""
        try:
            doc = self.run("tree", "--workspace", workspace, as_json=True)
        except CmuxError:
            return []
        return surfaces_from_tree(doc, workspace)

    def respawn(self, workspace, surface, command):
        """Replace the surface's process with `command` (0.65.2: a fresh login session)."""
        self.run("respawn-pane", "--workspace", workspace, "--surface", surface, "--command", command)

    def new_pane(self, workspace, command):
        self.run("new-pane", "--workspace", workspace, "--direction", "right", "--command", command, "--focus", "false")

    def close(self, workspace):
        """Close one of the team's tabs (found by exact custom title in a fresh listing). They always run a process,
        and 0.65.2 refuses a plain close of a live tab with an empty "Error:", so --force."""
        self.run("close-workspace", "--workspace", workspace, "--force")

    def set_status(self, workspace, key, value, icon, color, priority=50):
        self.run("set-status", key, value, "--icon", icon, "--color", color, "--priority", str(priority),
                 "--workspace", workspace)

    def clear_status(self, workspace, key):
        self.run("clear-status", key, "--workspace", workspace)

    def notify(self, workspace, title, body, desktop=True):
        self.run("notify", "--workspace", workspace, "--title", title, "--body", body,
                 *(() if desktop else ("--desktop", "false")))

    def group_create(self, name, cwd, anchor, key):
        """The group's UUID. The key makes it idempotent: an existing group comes back with `created: false`, and
        --from doesn't add to it then (seen on 0.65.2)."""
        out = self.run("workspace-group", "create", "--name", name, "--cwd", str(cwd), "--from", anchor,
                       "--idempotency-key", key, as_json=True)
        gs = groups_from_json(out)
        return gs[0].uuid if gs else None

    def group_add(self, group, workspace):
        self.run("workspace-group", "add", "--group", group, "--workspace", workspace)

    def group_set_anchor(self, group, workspace):
        self.run("workspace-group", "set-anchor", "--group", group, "--workspace", workspace)

    def select(self, workspace):
        self.run("select-workspace", "--workspace", workspace)


# ---------- names, commands, files ----------

def tab_name(team_name, member):
    return clean(f"{member} · {team_name}", 60)


def group_key(team_name, root):
    return f"digiteam-{team_name}-{hashlib.sha256(str(root).encode()).hexdigest()[:10]}"


def shim(root):
    return Path(root) / ".team" / "bin" / "team"


def tab_command(root, *args):
    """Text for a tab's initial command: the team's shim and plain words only, never an env value or a secret
    (cmux stores it in its session file)."""
    return "exec " + " ".join(shlex.quote(str(a)) for a in (shim(root), *args))


def anchor_layout(root):
    return {"direction": "horizontal", "split": 0.72, "children": [
        {"pane": {"surfaces": [{"type": "terminal", "name": "supervisor", "focus": True,
                                "command": tab_command(root, "view", "--attach", "supervisor")}]}},
        {"pane": {"surfaces": [{"type": "terminal", "name": "team watch", "command": tab_command(root, "watch")}]}},
    ]}


def command_entry(root, team_name):
    """The "Team: <name>" entry for `<root>/.cmux/cmux.json` (see the module docstring)."""
    return {
        "name": f"Team: {team_name}",
        "description": f"Open team {team_name}: the supervisor, a tab per seat, status pills (digiteam)",
        "keywords": ["team", team_name, "digiteam", "seats"],
        "restart": "recreate",
        "workspace": {"name": tab_name(team_name, "supervisor"), "cwd": str(root), "layout": anchor_layout(root)},
    }


def write_command_entry(root, team_name):
    """Merge the entry into `<root>/.cmux/cmux.json`; returns its path. A file cmux reads as JSONC (comments) is
    left alone: the caller prints the entry for the human."""
    path = Path(root) / ".cmux" / "cmux.json"
    data = {}
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except ValueError as e:
            raise TeamError(f"{path} isn't plain JSON ({e}); add the entry by hand (`team view command`)") from e
        if not isinstance(data, dict) or not isinstance(data.get("commands", []), list):
            raise TeamError(f"{path}: `commands` isn't a list; add the entry by hand (`team view command`)")
    entry = command_entry(root, team_name)
    cmds = [c for c in data.get("commands", []) if not (isinstance(c, dict) and c.get("name") == entry["name"])]
    data["commands"] = [*cmds, entry]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, path)
    return path


def cmux_dir(root):
    return Path(root) / ".team" / "run" / "cmux"


def read_json(path):
    try:
        d = json.loads(Path(path).read_text())
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


@contextmanager
def flock(path, wait=0.0):
    """Hold an exclusive flock on `path` (the kernel drops it when the holder exits). Yields False when another
    process holds it after `wait` seconds."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        end = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    yield False
                    return
                time.sleep(0.1)
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        yield True
    finally:
        os.close(fd)


def held(path):
    """True when a live process holds the flock on `path`."""
    with flock(path) as got:
        return not got


def attach_lock(root, member):
    return cmux_dir(root) / f"attach-{member}.lock"


def watch_lock(root):
    return cmux_dir(root) / "watch.lock"


# ---------- children (never with cmux's credentials) ----------

def child_env(env_pass=(), base=None):
    return envguard.claude_env(os.environ if base is None else base, env_pass)


def fetch_status(root, env_pass=(), timeout=30.0):
    """`team status --json` through the team's shim, cwd = root, with the allow-listed env (design §7.4)."""
    if not shim(root).is_file():
        raise EnvironmentProblem(f"{shim(root)} is missing (core writes it with /team create)")
    try:
        p = subprocess.run([sys.executable, str(shim(root)), "status", "--json"], cwd=root, env=child_env(env_pass),
                           capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as e:
        raise TeamError(f"`team status --json` didn't finish in {e.timeout:.0f} s") from e
    if p.returncode != 0:
        tail = (p.stderr or p.stdout).strip().splitlines()[-1:] or [""]
        raise TeamError(f"`team status --json` exited {p.returncode}: {clean(tail[0], 200)}", p.returncode)
    try:
        doc = json.loads(p.stdout)
    except ValueError as e:
        raise TeamError(f"`team status --json` printed no JSON: {e}") from e
    problems = status_mod.validate(doc)
    if problems:
        raise TeamError("`team status --json`: " + "; ".join(problems[:3]))
    return doc


def team_py(root, *args, env_pass=()):
    """core's `team.py` (the only writer of team.local.json), with the allow-listed env."""
    p = subprocess.run([sys.executable, str(Path(root) / ".team" / "bin" / "team.py"), *args], cwd=root,
                       env=child_env(env_pass), capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        tail = (p.stderr or p.stdout).strip().splitlines()[-1:] or [""]
        raise TeamError(f"`team.py {' '.join(args[:2])}` failed: {clean(tail[0], 200)}")
    return p.stdout


def records(root, env_pass=()):
    """{"members": {m: record}, "cmux": {...}} from `team.py member --json`; empty on failure (ids are hints)."""
    try:
        doc = json.loads(team_py(root, "member", "--json", env_pass=env_pass))
    except (TeamError, ValueError):
        return {"members": {}, "cmux": {}}
    return {"members": doc.get("members") or {}, "cmux": doc.get("cmux") or {}}


# ---------- reconcile (view and watch) ----------

@dataclass
class Report:
    anchor: str | None = None
    group: str | None = None
    workspaces: dict = field(default_factory=dict)
    opened: list = field(default_factory=list)
    reopened: list = field(default_factory=list)
    kept: list = field(default_factory=list)
    errors: list = field(default_factory=list)


def _wrapper_alive(root, member, view, now):
    opened_at = (view.get("opened_at") or {}).get(member)
    return held(attach_lock(root, member)) or (isinstance(opened_at, (int, float)) and now - opened_at < FRESH_TAB_S)


def _new_tab(cmux, before, name, open_fn, wait=None, sleep=time.sleep):
    """Open a workspace, then find it in fresh listings: new-workspace may print other UUIDs, and
    0.65.2 lists the new workspace under its name only a moment later."""
    open_fn()
    known = {t.uuid for t in before}
    end = time.monotonic() + (NEW_TAB_WAIT_S if wait is None else wait)
    while True:
        after = cmux.workspaces() or []
        tab = next((t for t in after if t.name == name and t.uuid not in known), None)
        if tab:
            return tab.uuid, after
        if time.monotonic() >= end:
            raise CmuxError(f"cmux lists no new workspace named {name!r} (if one appears later, the next "
                            "`team view` keeps it, and `team view close` removes it)")
        sleep(0.25)


def respawn_in_place(cmux, workspace, command, pane=0, skip=None):
    """Restart a tab's process without closing it: its UUID, group and place stay (a restored or dead tab).
    False when its surfaces can't be read. `skip`: the caller's own surface, which it must not kill."""
    panes = cmux.surfaces(workspace)
    if len(panes) <= pane:
        return False
    surface = panes[pane][0]
    if surface == skip:
        raise CmuxError("it is the terminal running this command: run `team view` from another tab")
    cmux.respawn(workspace, surface, command)
    return True


def ensure_group(cmux, team, root, anchor, g, report):
    """`g` is team_group(...): None creates it (idempotent by the root-keyed key, even if the list was unreadable)."""
    try:
        if g is None:
            return cmux.group_create(team.name, root, anchor, group_key(team.name, root))
        if anchor not in g.workspaces:  # e.g. the Team entry recreated the anchor: cmux promoted a seat tab
            cmux.group_add(g.uuid, anchor)
        if g.anchor != anchor:
            cmux.group_set_anchor(g.uuid, anchor)
    except CmuxError as e:
        report.errors.append(str(e))
    return g.uuid if g else None


def reconcile(root, team, cmux, doc, *, anchor=None, full=False, tabs=None, clock=time.time):
    """Bring the group and the seat tabs in line with `doc`. `full` (view, watch start) also replaces tabs whose
    wrapper is gone (e.g. after a cmux restart); a watch tick only opens tabs for members it hasn't seen (a new
    staffing), so a tab the human closed stays closed until the next `team view`."""
    tabs = cmux.workspaces() if tabs is None else tabs
    if tabs is None:
        raise EnvironmentProblem("can't read cmux's workspace list, so nothing is opened or closed")
    rec = records(root, team.env_pass)
    view = read_json(cmux_dir(root) / "view.json") or {}
    hints = lambda m: {(rec["members"].get(m) or {}).get("cmux_workspace_id"), (view.get("workspaces") or {}).get(m)}
    report, now = Report(), clock()
    group = team_group(cmux.groups(), team, root, rec["cmux"].get("group_id") or view.get("group"))
    owned = owned_uuids(rec, view, group, extra=[anchor] if anchor else ())
    names = {tab_name(team.name, e["member"]) for e in doc["members"]} | {tab_name(team.name, "supervisor")}
    others = strangers(tabs, names, owned)
    if others:
        report.errors.append("left alone, not the team's: " + ", ".join(sorted({t.name for t in others})))
    anchor_tab = Tab(anchor, tab_name(team.name, "supervisor"), custom=True) if anchor else \
        find_tab(tabs, tab_name(team.name, "supervisor"), hints("supervisor"), owned=owned)
    if anchor_tab:
        report.anchor = report.workspaces["supervisor"] = anchor_tab.uuid
        report.group = ensure_group(cmux, team, root, anchor_tab.uuid, group, report)
    known = set(view.get("known") or ())
    opened_at = dict(view.get("opened_at") or {})
    for e in doc["members"]:
        m = e["member"]
        if m == "supervisor" or not e.get("staffed"):
            continue
        name = tab_name(team.name, m)
        tab = find_tab(tabs, name, hints(m), owned=owned)
        if tab and (not full or _wrapper_alive(root, m, view, now)):
            report.workspaces[m] = tab.uuid
            report.kept.append(m)
            continue
        if not tab and not full and m in known:
            continue
        try:
            if tab and respawn_in_place(cmux, tab.uuid, tab_command(root, "view", "--attach", m),
                                        skip=os.environ.get("CMUX_SURFACE_ID")):
                report.workspaces[m] = tab.uuid
                opened_at[m] = now
                report.reopened.append(m)
                continue
            if tab:
                cmux.close(tab.uuid)
                tabs = [t for t in tabs if t.uuid != tab.uuid]
            role = e.get("role") or "seat"
            uuid, tabs = _new_tab(cmux, tabs, name, lambda: cmux.new_workspace(
                name, clean(f"team {team.name}: {m} ({role})", 80), root,
                command=tab_command(root, "view", "--attach", m), group=report.group))
        except CmuxError as err:
            report.errors.append(str(err))
            continue
        report.workspaces[m] = uuid
        opened_at[m] = now
        (report.reopened if tab else report.opened).append(m)
    record_ids(root, team, rec, report)
    write_json(cmux_dir(root) / "view.json", {
        "at": now, "anchor": report.anchor, "group": report.group, "workspaces": report.workspaces,
        "known": sorted(known | set(report.workspaces)),  # a tab that failed to open is retried next round
        "opened_at": {m: t for m, t in opened_at.items() if now - t < 3600}})
    return report


def record_ids(root, team, rec, report):
    """Changed UUIDs through `team.py member --set` (core's only writer of team.local.json, design §5): hints for the
    next run."""
    for m, uuid in report.workspaces.items():
        if (rec["members"].get(m) or {}).get("cmux_workspace_id") != uuid:
            try:
                team_py(root, "member", m, "--set", f"cmux_workspace_id={uuid}", env_pass=team.env_pass)
            except TeamError as e:
                report.errors.append(str(e))
    if report.group and rec["cmux"].get("group_id") != report.group:
        try:
            team_py(root, "member", "--team", "--set", f"group_id={report.group}", env_pass=team.env_pass)
        except TeamError as e:
            report.errors.append(str(e))


# ---------- team view ----------

def _summary(team, report):
    parts = [f"team view: {team.name}"]
    for label, ms in (("opened", report.opened), ("reopened", report.reopened), ("kept", report.kept)):
        if ms:
            parts.append(f"{label} {', '.join(ms)}")
    if report.errors:
        parts.append("problems: " + "; ".join(clean(e, 120) for e in report.errors[:3]))
    return "; ".join(parts)


def view_open(root, *, cmux=None, out=sys.stdout, fetch=None):
    team = config.load_team(root)
    cmux = cmux or Cmux()
    cmux.ping()
    lockdir = cmux_dir(root)
    with flock(lockdir / "reconcile.lock", wait=20) as got:
        if not got:
            raise TeamError("another `team view` or `team watch` is reconciling; try again", FAILED)
        doc = (fetch or (lambda: fetch_status(root, team.env_pass)))()
        tabs = cmux.workspaces()
        if tabs is None:
            raise EnvironmentProblem("can't read cmux's workspace list, so nothing is opened or closed")
        rec = records(root, team.env_pass)
        view = read_json(lockdir / "view.json") or {}
        aname = tab_name(team.name, "supervisor")
        owned = owned_uuids(rec, view, team_group(cmux.groups(), team, root,
                                                  rec["cmux"].get("group_id") or view.get("group")))
        anchor = find_tab(tabs, aname, {(rec["members"].get("supervisor") or {}).get("cmux_workspace_id"),
                                         (view.get("workspaces") or {}).get("supervisor")}, owned=owned)
        stale, errors = None, []
        if anchor:
            uuid = anchor.uuid
            try:
                errors += _revive_anchor(cmux, root, uuid, view)
            except CmuxError as e:  # its panes can't be read or restarted: a new anchor replaces it
                errors.append(f"anchor: {e}")
                stale, anchor = anchor, None
        if not anchor:
            uuid, tabs = _new_tab(cmux, tabs, aname, lambda: cmux.new_workspace(
                aname, clean(f"team {team.name}: supervisor and team watch", 80), root, layout=anchor_layout(root)))
        view["opened_at"] = {**(view.get("opened_at") or {}), "supervisor": time.time()}
        write_json(lockdir / "view.json", view)
        report = reconcile(root, team, cmux, doc, anchor=uuid, full=True, tabs=tabs)
        report.errors[:0] = errors
        if stale and stale.uuid != os.environ.get("CMUX_WORKSPACE_ID"):
            try:
                cmux.close(stale.uuid)
            except CmuxError as e:
                report.errors.append(str(e))
    try:
        cmux.select(uuid)
    except CmuxError:
        pass
    print(_summary(team, report), file=out)
    return OK


def _revive_anchor(cmux, root, anchor, view):
    """Restart whatever of the anchor is dead, in place: the supervisor's attach (pane 0) and `team watch` (pane 1,
    or a new pane). A tab restored after a cmux restart holds only a fresh shell."""
    sup_dead = not _wrapper_alive(root, "supervisor", view, time.time())
    watch_dead = not held(watch_lock(root))
    if not (sup_dead or watch_dead):
        return []
    panes = cmux.surfaces(anchor)
    if not panes:
        raise CmuxError("can't read its panes")
    mine, notes = os.environ.get("CMUX_SURFACE_ID"), []
    jobs = ([(1, "watch")] if watch_dead else []) + ([(0, "supervisor")] if sup_dead else [])
    for pane, what in jobs:
        cmd = tab_command(root, "watch") if what == "watch" else tab_command(root, "view", "--attach", "supervisor")
        if pane >= len(panes):
            cmux.new_pane(anchor, cmd)
        elif panes[pane][0] == mine:  # never kill the terminal running this command
            notes.append(f"this terminal is the anchor's {what} pane: run `{cmd}` here")
        else:
            cmux.respawn(anchor, panes[pane][0], cmd)
    return notes


def view_close(root, *, cmux=None, out=sys.stdout):
    """Close the team's tabs (found by exact name in a fresh listing); the members keep running."""
    team = config.load_team(root)
    cmux = cmux or Cmux()
    tabs = cmux.workspaces()
    if tabs is None:
        raise EnvironmentProblem("can't read cmux's workspace list, so nothing is closed; close the tabs by hand")
    view = read_json(cmux_dir(root) / "view.json") or {}
    rec = records(root, team.env_pass)
    owned = owned_uuids(rec, view, team_group(cmux.groups(), team, root,
                                              rec["cmux"].get("group_id") or view.get("group")))
    members = [*team.members(), *(m for m in view.get("known") or () if m not in team.members())]
    names = {tab_name(team.name, m): m for m in members}
    mine = os.environ.get("CMUX_WORKSPACE_ID")
    anchor = tab_name(team.name, "supervisor")
    targets = sorted((t for t in tabs if t.name in names and t.custom and t.uuid in owned),
                     key=lambda t: (t.uuid == mine, t.name == anchor))
    closed, errors = [], []
    others = strangers(tabs, set(names), owned)
    note = ("; left alone, not the team's: " + ", ".join(sorted({t.name for t in others}))) if others else ""
    for t in targets:
        try:
            cmux.close(t.uuid)
            closed.append(names[t.name])
        except CmuxError as e:
            errors.append(str(e))
    for m, r in rec["members"].items():
        if r.get("cmux_workspace_id"):
            try:
                team_py(root, "member", m, "--unset", "cmux_workspace_id", env_pass=team.env_pass)
            except TeamError as e:
                errors.append(str(e))
    if rec["cmux"].get("group_id"):
        try:
            team_py(root, "member", "--team", "--unset", "group_id", env_pass=team.env_pass)
        except TeamError as e:
            errors.append(str(e))
    (cmux_dir(root) / "view.json").unlink(missing_ok=True)
    print(f"team view close: {team.name}: " + (f"closed {', '.join(closed)}" if closed else "no tabs to close")
          + "; the members keep running" + note + (f"; problems: {'; '.join(errors[:3])}" if errors else ""),
          file=out)
    return FAILED if errors else OK


# ---------- the attach wrapper (a member's tab) ----------

def scrub_environ(environ=None):
    """Drop terminal-control names from this process's env before it starts anything (design §7.4)."""
    environ = os.environ if environ is None else environ
    for k in [k for k in environ if envguard.is_terminal_control(k)]:
        del environ[k]


def _wait_line(stdin, timeout):
    """'line', 'timeout' or 'eof'."""
    try:
        fd = stdin.fileno()
    except (AttributeError, OSError, ValueError):
        fd = None
    if fd is not None and timeout is not None:
        r, _, _ = select.select([fd], [], [], timeout)
        if not r:
            return "timeout"
    return "line" if stdin.readline() else "eof"


def _run_attach(claude, job):
    p = subprocess.Popen(claude.attach_argv(job), env=claude.env)
    while True:
        try:
            return p.wait()
        except KeyboardInterrupt:  # Ctrl-C belongs to the attached seat
            continue


def _hint(root, member, max_age=10.0):
    """The member's entry in run/status.json when fresh: only a reason to skip a fresh check, never to act."""
    path = cmux_dir(root).parent / "status.json"
    try:
        if time.time() - path.stat().st_mtime > max_age:
            return None
    except OSError:
        return None
    doc = (read_json(path) or {}).get("status") or {}
    return next((e for e in doc.get("members") or () if isinstance(e, dict) and e.get("member") == member), None)


def _not_delivered(detail):
    return re.sub(r"^NOT delivered:\s*", "", str(detail or ""))


def attach_loop(root, member, *, status_fn, claude, wake_fn=None, precheck=None, stdin=None, out=None, poll=10.0):
    """Attach the member's job when the rule allows; wait and re-check otherwise. Ends on EOF (Ctrl-D).

    `claude attach` itself runs only on a live process. A member without one (asleep, starting, failed) is woken
    through `wake_fn` (runtime's `team wake`: the daemon check, the member lock, the down re-read, the backoff), never
    by attach's own revive: when the tab opens or on Enter, a failed member only on Enter.
    `precheck(entry, job)` runs right before the attach and returns a reason to hold off (a `team down` or a stop
    since the check)."""
    stdin, out = stdin or sys.stdin, out or sys.stdout
    say = lambda msg: print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=out, flush=True)
    first, asked, fresh, last = True, False, False, None
    while True:
        hint = None if (first or asked or fresh) else _hint(root, member)
        if hint is not None and (hint.get("pid") is None or attach_decision(hint)[0] is False):
            ok, what, entry = False, None, hint
        else:
            try:
                doc = status_fn()
                entry = next((e for e in doc["members"] if e.get("member") == member), None)
                ok, what = attach_decision(entry)
            except TeamError as e:
                entry, (ok, what) = None, attach_decision(None, f"status unavailable: {e}")
        state, live = (entry or {}).get("state"), (entry or {}).get("pid") is not None
        msg = None
        if ok and live:
            why = precheck(entry, what) if precheck else None
            if why is None:
                say(f"{member}: attaching to job {what}")
                rc = _run_attach(claude, what)
                say(f"{member}: attach ended (exit {rc}). Enter attaches again; Ctrl-D ends this tab.")
                last = None
                if _wait_line(stdin, None) == "eof":
                    return OK
                first, asked, fresh = False, True, False
                continue
            msg = f"{member}: not attaching: {clean(why, 200)}. Enter checks again."
        elif wake_fn and entry and ((ok and (first or asked)) or (state == "failed" and asked)):
            say(f"{member} has no running process: waking it through `team wake`")
            r = wake_fn()
            first, asked, fresh = False, False, True
            if r.code == OK:
                continue  # a fresh check next, then attach to the live job
            msg = f"{member}: not attaching: {clean(_not_delivered(r.detail), 200)}. Enter tries again."
        elif ok:
            msg = f"{member} is asleep: Enter wakes it (team wake) and attaches"
        elif what is not None:
            msg = f"{member}: not attaching: {clean(what, 200)}" + \
                (". Enter retries through `team wake`." if state == "failed" else ". Enter checks again.")
        if msg and msg != last:
            say(msg)
            last = msg
        r = _wait_line(stdin, poll)
        if r == "eof":
            return OK
        first, asked, fresh = False, r == "line", False


def attach_main(root, member):
    scrub_environ()
    from . import lifecycle  # the wrapper's fresh check and wake (runtime's lifecycle, read-only)
    team = config.load_team(root)
    if member not in team.members():
        raise TeamError(f"{member} is not a member of team {team.name}", USAGE)
    with flock(attach_lock(root, member)) as got:
        if not got:
            print(f"{member} is attached in another tab already; Ctrl-D ends this one.", flush=True)
            sys.stdin.readline()
            return OK
        ctx = lifecycle.make_ctx(root)
        return attach_loop(root, member, status_fn=lambda: lifecycle.status_doc(ctx), claude=ctx.claude,
                           wake_fn=lambda: lifecycle.wake(ctx, member),
                           precheck=lambda entry, job: still_live(ctx, member, entry, job))


def still_live(ctx, member, entry, job):
    """Right before an attach: None when no down record appeared and the job is still live under the member's exact
    name and session; else the reason (attach on a stopped job would revive it)."""
    from . import launcher
    if ctx.run.down(member):
        return f"{member} was taken down just now (`team up {member}` brings it back)"
    try:
        row = launcher.action_row(ctx.claude.agents(), entry.get("name"), entry.get("session_id"))
    except TeamError as e:
        return f"can't re-check its job: {e}"
    return None if row is not None and row.id == job and row.live else f"{member}'s job stopped just now"


# ---------- CLI (runtime's cli.py hands view/watch here) ----------

def add_parsers(sub):
    v = sub.add_parser("view", help="the team in cmux: open or repair its tabs (run in a cmux terminal)")
    v.add_argument("action", nargs="?", choices=("open", "close", "command"), default="open",
                   help="open (default), close the team's tabs, or print the .cmux/cmux.json entry")
    v.add_argument("--attach", metavar="MEMBER", help="in a team tab: attach the member's job when allowed")
    v.add_argument("--write", action="store_true", help="with `command`: merge it into <root>/.cmux/cmux.json")
    w = sub.add_parser("watch", help="status pills and notifications in cmux (team view starts it)")
    w.add_argument("--interval", type=float, default=2.0)
    w.add_argument("--once", action="store_true", help="one round, then exit")


def run(args, root):
    root = Path(root)
    if args.verb == "watch":
        from . import watch
        if args.interval < 0.5:
            raise TeamError("--interval must be at least 0.5 s", USAGE)
        return watch.run_watch(root, interval=args.interval, once=args.once)
    if args.attach:
        return attach_main(root, args.attach)
    if args.action == "command":
        team = config.load_team(root)
        if args.write:
            print(f"wrote {write_command_entry(root, team.name)}")
        else:
            print(json.dumps(command_entry(root, team.name), indent=2, ensure_ascii=False))
        return OK
    if args.action == "close":
        return view_close(root)
    return view_open(root)
