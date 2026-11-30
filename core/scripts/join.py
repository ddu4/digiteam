"""join.py: share a team through its context repo, and set a shared team up for one more person.

A shared team (`sharing = "shared"` in team.toml) is committed to the context repo: rules, kickoffs and seat
knowledge. Everything tied to one person or machine stays out of git (.git/info/exclude): team.local.json
(session ids, project ids, paths), the board, outcomes, incidents and other working files, and the toolkit
(`bin/`, installed from the plugin; context repos often allow no scripts).

- convert(folder): turn an existing personal team into a shared one. Moves machine paths and project ids
  from team.toml into team.local.json, sets sharing = "shared", and swaps the exclude lines.
- join(folder): a teammate cloned the context repo with a committed shared team. Writes their own
  team.local.json (paths and app projects found on this machine), fresh personal files (board, risks,
  outcomes), the toolkit, the exclude lines, and the supervisor's onboarding row. No canvas, no harvest: the seats
  start from the committed knowledge.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib

import catalog as C
import draft as D
import preflight as PF
import scaffold as S
import hostdata as HD  # noqa: E402  (scaffold put toolkit/bin on sys.path)

PERSONAL_NEW = ("board.md", "risks.md", "outcomes.jsonl")
MACHINE_TEAM_KEYS = ("context_root", "worktree_root")
MACHINE_SEAT_KEYS = ("repo_paths", "project_id")


def _team(folder):
    return os.path.join(folder, ".team")


def install_toolkit(folder):
    """Copy the plugin's toolkit into .team/bin/ (files the team added are kept) and return the names copied.
    A bin/ the repo still tracks (an older shared team committed it) is left whole, so it never mixes versions:
    returns [] and tracked_toolkit() names the files to untrack."""
    b = os.path.join(_team(folder), "bin")
    os.makedirs(b, exist_ok=True)
    if tracked_toolkit(folder):
        return []
    done = []
    for f in S.toolkit_files():
        dst = os.path.join(b, f)
        shutil.copyfile(os.path.join(S.TOOLKIT, f), dst)
        os.chmod(dst, 0o755 if f.endswith((".py", ".sh")) else 0o644)
        done.append(f)
    try:
        host = HD.host(_load_toml(folder))
    except RuntimeError:
        host = HD.DEFAULT_HOST
    for f, src, mode in S.host_files(host):  # claude: the .team/bin/team shim (design §7.1)
        dst = os.path.join(b, f)
        shutil.copyfile(src, dst)
        os.chmod(dst, mode)
        done.append(f)
    return done


def tracked_toolkit(folder):
    """Toolkit files the repo still tracks under .team/bin/ (empty outside git)."""
    b = os.path.join(_team(folder), "bin")
    if not os.path.isdir(b):
        return []
    r = subprocess.run(["git", "ls-files", "-z", "."], capture_output=True, text=True, cwd=b)
    if r.returncode:
        if PF.git_state(folder)["is_repo"]:
            raise RuntimeError("could not check tracked toolkit files: " + r.stderr.strip())
        return []
    return sorted(f for f in r.stdout.split("\0") if f)


UNTRACK_NOTE = ("the repo still tracks .team/bin/ (left as is, not refreshed): run `git rm -r --cached .team/bin` "
                "in the next share PR so each person installs it from the plugin")


def _load_toml(folder):
    p = os.path.join(_team(folder), "team.toml")
    try:
        with open(p, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        raise RuntimeError(f"no team here: {p} is missing")
    except tomllib.TOMLDecodeError as e:
        raise RuntimeError(f"team.toml: {e}")


def _load_local(folder):
    try:
        with open(os.path.join(_team(folder), "team.local.json")) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as e:
        raise RuntimeError(f"team.local.json: {e}")


def _write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)
    os.chmod(path, mode)


def _write_local(folder, loc):
    _write(os.path.join(_team(folder), "team.local.json"), json.dumps(loc, indent=1) + "\n", 0o600)


def strip_machine(text):
    """team.toml text without machine paths and project ids, with sharing = "shared". Line-based, so
    comments and layout survive. Each [[seat]] table is resolved at its end, so keys may come before `name`.
    Returns (new_text, removed: {"team": {...}, "seat": {name: {...}}})."""
    out, removed = [], {"team": {}, "seat": {}}
    keys = re.compile(r"^\s*(" + "|".join(MACHINE_TEAM_KEYS + MACHINE_SEAT_KEYS) + r")\s*=")
    state = {"table": None, "seat": None, "pending": {}}
    have_sharing = False

    def close_seat():
        if state["table"] == "seat" and state["pending"]:
            if not state["seat"]:
                raise RuntimeError("team.toml: a [[seat]] table with repo_paths or project_id has no name")
            removed["seat"].setdefault(state["seat"], {}).update(state["pending"])
        state["seat"], state["pending"] = None, {}

    for line in text.splitlines():
        head = re.match(r"^\s*\[\[?\s*([\w.-]+)\s*\]\]?", line)
        if head:
            close_seat()
            state["table"] = head.group(1)
        table = state["table"]
        if table == "seat":
            m = re.match(r'^\s*name\s*=\s*"([^"]+)"', line)
            if m:
                state["seat"] = m.group(1)
        m = keys.match(line)
        if m and table in ("team", "seat"):
            try:
                val = tomllib.loads(line)[m.group(1)]
            except tomllib.TOMLDecodeError:
                raise RuntimeError(f"team.toml: move `{m.group(1)}` by hand (it spans lines): {line.strip()}")
            if table == "team" and m.group(1) in MACHINE_TEAM_KEYS:
                removed["team"][m.group(1)] = val
                continue
            if table == "seat" and m.group(1) in MACHINE_SEAT_KEYS:
                state["pending"][m.group(1)] = val
                continue
        if table == "team" and re.match(r"^\s*sharing\s*=", line):
            line = 'sharing = "shared"'
            have_sharing = True
        out.append(line)
    close_seat()
    text = "\n".join(out) + "\n"
    if not have_sharing:
        text = re.sub(r"^(\[team\]\s*\n)", '\\1sharing = "shared"\n', text, count=1, flags=re.M)
    return text, removed


def convert(folder, dry_run=False):
    """Personal (or local) team -> shared. Idempotent."""
    folder = os.path.abspath(folder)
    _load_toml(folder)
    tp = os.path.join(_team(folder), "team.toml")
    with open(tp) as f:
        text, removed = strip_machine(f.read())
    tomllib.loads(text)  # still valid TOML
    loc = _load_local(folder)
    paths = loc.setdefault("paths", {})
    for k, v in removed["team"].items():
        paths.setdefault(k, v)
    for seat, kv in removed["seat"].items():
        if "repo_paths" in kv:
            paths.setdefault("repo_paths", {}).setdefault(seat, {}).update(kv["repo_paths"])
        if "project_id" in kv:
            loc.setdefault("projects", {}).setdefault(seat, kv["project_id"])
    rep = {"folder": folder, "moved": removed, "kickoff": None, "git": [],
           "toolkit": [] if tracked_toolkit(folder) else S.toolkit_files()}
    if tracked_toolkit(folder):
        rep["git"].append(UNTRACK_NOTE)
    if dry_run:
        rep["team_toml"] = text
        return rep
    # this plugin's toolkit (share, sync, paths; machine paths from team.local.json); files the team added
    # to bin/ (helpers, gate-cases.local) are kept
    rep["toolkit"] = install_toolkit(folder)
    _write(tp, text)
    _write_local(folder, loc)
    p = PF.ignore_team(folder, "shared")
    if p:
        rep["git"].append(f"exclude lines for a shared team in {p}")
    rep["kickoff"] = _rerender_supervisor_kickoff(folder)
    rep["hidden_seats"] = _hidden_seats(folder)
    return rep


def _hidden_seats(folder):
    """[{"seat", "file", "line"}] for seat folders a committed .gitignore hides; `line` re-includes them in `file`
    (repo-relative). In a group folder of a monorepo it is usually the group's own .gitignore."""
    top = PF.git_state(folder).get("root")
    if not top:
        return []
    rel = os.path.relpath(os.path.join(os.path.realpath(folder), ".team"), top)
    out = []
    for s in _load_toml(folder).get("seat") or []:
        r = subprocess.run(["git", "check-ignore", "-v", os.path.join(rel, "seats", s.get("name", ""), "knowledge.jsonl")],
                           capture_output=True, text=True, cwd=top)
        src = r.stdout.split(":", 1)[0]
        if r.returncode == 0 and "info/exclude" not in src:
            gi = os.path.relpath(src if os.path.isabs(src) else os.path.join(top, src), top)
            out.append({"seat": s["name"], "file": gi, "line": seat_fix(gi, rel)})
    return out


def seat_fix(gi_rel, team_rel):
    """The re-include line for seat folders, for the .gitignore at `gi_rel` (same rule as team.py gitignore_fix)."""
    d = os.path.dirname(gi_rel)
    return f"!/{os.path.relpath(team_rel, d) if d else team_rel}/seats/*/"


GITIGNORE_FIX = "!/.team/seats/*/"


def _draft_from_toml(folder):
    c = _load_toml(folder)
    t = dict(c.get("team") or {})
    t["folder"] = folder
    t.pop("context_root", None)
    t.pop("worktree_root", None)
    seats = [dict(s) for s in c.get("seat") or []]
    return D.normalize({"team": t, "seat": seats})


def _rerender_supervisor_kickoff(folder):
    """A plugin-made team gets its kickoffs re-rendered: the shared commit rules, and machine paths left for
    team.py to fill on each machine. A hand-made team is left alone (returns a note)."""
    c = _load_toml(folder)
    if not (c.get("toolkit") or {}).get("version"):
        return "kickoff/ not touched (team not made by /team create): add the shared commit rules by hand"
    d = _draft_from_toml(folder)
    done = []
    for rel, content, _src, mode in S.plan(d):
        if rel.startswith("kickoff/") and os.path.exists(os.path.join(_team(folder), rel)):
            _write(os.path.join(_team(folder), rel), content, mode)
            done.append(rel)
    return f"re-rendered {', '.join(done)} for a shared team" if done else None


def _open_onboarding(folder):
    """Id of an open supervisor onboarding row on this person's board, if any."""
    try:
        with open(os.path.join(_team(folder), "board.md")) as f:
            rows = f.read().splitlines()
    except OSError:
        return None
    for line in rows:
        c = [x.strip() for x in line.strip().strip("|").split("|")]
        if len(c) >= 5 and re.match(r"^A-\d{3,}$", c[0]) and c[2] == "supervisor" \
                and c[3].startswith("Onboarding") and not c[4].lower().startswith("done"):
            return c[0]
    return None


def refuse_worktree(folder):
    main = PF.worktree_of(folder)
    if main:
        raise RuntimeError(f"{folder} is a git worktree of {main}. A team lives in the main checkout (worktrees "
                           f"come and go, and seats share its .team/): run /team there, with --folder {main}")


def join(folder, projects=None, force=False, dry_run=False, pi_paths_for=None):
    """pi_paths_for(host, team.local.json path) -> `paths.pi_*` to record, or None (team_cli resolves the flags)."""
    folder = os.path.abspath(os.path.expanduser(folder))
    refuse_worktree(folder)
    c = _load_toml(folder)
    t = c.get("team") or {}
    if t.get("sharing") != "shared":
        raise RuntimeError(f"{folder}/.team is not a shared team (sharing = {t.get('sharing')!r}); "
                           "its owner shares it with `/team share` first")
    loc = _load_local(folder)
    if loc.get("supervisor") and not force:  # a rerun after a plugin update refreshes this person's toolkit
        note = ""
        if not dry_run:
            PF.ignore_team(folder, "shared")  # a join from before bin/ was personal lacks its exclude line
            n = len(install_toolkit(folder))
            note = "; " + (f"toolkit refreshed ({n} files)" if n else UNTRACK_NOTE)
        raise RuntimeError(f"already set up here: supervisor {loc['supervisor'][:8]} in team.local.json{note}"
                           " (use --force to set it up again)")
    host = HD.host(c)
    pi, claude = host == "pi", host == "claude"
    pi_paths = pi_paths_for(host, os.path.join(_team(folder), "team.local.json")) if pi_paths_for else None
    # app projects are a Copilot notion: a Pi or Claude Code join finds only `<folder>/<repo>` checkouts
    projects = [] if pi or claude else projects if projects is not None else C.app_projects()
    d = _draft_from_toml(folder)
    notes = C.fill_projects(d, projects)
    dormant = {s["name"] for s in d["seat"] if s.get("staffing") == "dormant"}
    skipped = sorted({n.split(":", 1)[0] for n in notes if n.split(":", 1)[0] in dormant})
    notes = [n for n in notes if n.split(":", 1)[0] not in dormant]
    if skipped:  # dormant seats are listed only; their checkouts matter once someone staffs them
        notes.append(f"{len(skipped)} dormant seat(s) without a checkout ({', '.join(skipped)}): fine until staffed")
    ctx = C.match_folder(projects, folder)
    seats = d["seat"]
    new = {"supervisor": None, "context_project_id": (ctx["pick"] or {}).get("id"), "seats": {},
           "projects": {s["name"]: s["project_id"] for s in seats if s.get("project_id")},
           "sources": {}, "reuse": {}, "harvest": {}, "ops_auth": {},
           "paths": D.local_paths(folder, PF.default_worktree_root(folder), seats)}
    # keep what this person set before (non-empty values win; repo_paths merge per seat)
    old = loc.get("paths") or {}
    for k in ("context_root", "worktree_root"):
        if old.get(k):
            new["paths"][k] = old[k]
    for k, v in old.items():  # any other key (pi_* among them) stays as the person set it
        if k not in new["paths"]:
            new["paths"][k] = v
    if pi_paths:
        new["paths"].update(pi_paths)
    if claude:
        # members are background jobs runtime owns (`team down --rm` removes them): a rerun keeps their records
        for k in ("supervisor", "seats", "members"):
            if loc.get(k):
                new[k] = loc[k]
        for k, v in S.claude_dev_plugin(folder).items():  # a --plugin-dir build, as apply records it
            new["paths"].setdefault(k, v)
    rp = new["paths"].setdefault("repo_paths", {})
    for seat, m in (old.get("repo_paths") or {}).items():
        rp[seat] = {**rp.get(seat, {}), **(m or {})}
    new["projects"] = {**new["projects"], **{k: v for k, v in (loc.get("projects") or {}).items() if v}}
    rep = {"folder": folder, "team": t.get("name"), "host": host, "context_project": ctx, "projects": new["projects"],
           "repo_paths": new["paths"].get("repo_paths", {}), "notes": notes, "created": [], "git": [],
           "onboarding_assignment": None, "checks": []}
    if not ctx["pick"] and not pi and not claude:
        rep["notes"].append("no app project for this folder yet: create one (create_project) for the supervisor")
    trust = HD.claude_trust_problem(folder) if claude else None
    if trust:
        rep["notes"].append(trust)
    if dry_run:
        rep["team_local"] = new
        return rep
    _write_local(folder, new)
    rep["toolkit"] = install_toolkit(folder)
    if not rep["toolkit"]:
        rep["notes"].append(UNTRACK_NOTE)
    p = PF.ignore_team(folder, "shared")
    if p:
        rep["git"].append(f"exclude lines for a shared team in {p}")
    for rel, content, _src, mode in S.plan(d):
        if rel in PERSONAL_NEW or rel.endswith(".keep"):
            dst = os.path.join(_team(folder), rel)
            if not os.path.exists(dst):
                _write(dst, content, mode)
                rep["created"].append(rel)
    py, tp = sys.executable, os.path.join(_team(folder), "bin", "team.py")
    rep["onboarding_assignment"] = _open_onboarding(folder)
    if not rep["onboarding_assignment"]:  # a second join (supervisor declined last time) reuses the open row
        r = subprocess.run([py, tp, "assign", "--type", "task", "--seat", "supervisor", "--summary",
                            "Onboarding (join): staff active seats from the committed knowledge, check"],
                           capture_output=True, text=True, cwd=folder)
        rep["onboarding_assignment"] = r.stdout.strip() or None
        if r.returncode:
            rep["notes"].append("could not add the onboarding row: " + r.stderr.strip()[:200])
    r = subprocess.run([py, tp, "check"], capture_output=True, text=True, cwd=folder)
    rep["checks"].append({"cmd": "team.py check", "ok": r.returncode == 0,
                          "out": (r.stdout + r.stderr).strip().splitlines()[-3:]})
    return rep
