#!/usr/bin/env python3
"""preflight.py: what kind of folder a team is being created in.

- git state: repo or not, root, remote, owner/repo
- repo mode: two or more immediate subfolders are git checkouts (sub repos); then those checkouts and
  their git activity
- sharing: `local` when the team folder will be committed (fresh `git init`), `personal` when the
  folder belongs to a shared or existing repo (`.team/` goes to .git/info/exclude)
- an existing `.team/` (resume a draft, or stop)
Read-only except `git_init()` and `ignore_team()`, which apply asks for explicitly.
"""
import json
import os
import re
import subprocess
import sys
import tomllib
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "toolkit", "bin"))
import hostdata as HD  # noqa: E402  (host claude: Claude Code's folder trust)

REMOTE_RE = re.compile(r"(?:github\.com[:/]|^[\w.-]+@[\w.-]+:)([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")
WHITELIST = """# Whitelist (written by /team create): only the team folder is tracked here, and the
# supervisor is its only committer. Everything else in this folder stays untracked.
/*
!/.gitignore
!/.team/
.team/team.local.json
.team/team.draft.toml
.team/.lock/
.team/run/
.team/**/__pycache__/
.team/**/*.tmp
.team/**/tokens/
.team/**/*token*.d
.team/**/venv/
.team/out/present/**/*.mp4
"""
# .team/run/: a host runtime's state (the Pi extension's inboxes, events, locks); WHITELIST repeats this list
PERSONAL_FILES = [".team/team.local.json", ".team/team.draft.toml", ".team/.lock/", ".team/run/", ".team/**/__pycache__/",
                  ".team/**/*.tmp", ".team/**/tokens/", ".team/**/*token*.d", ".team/**/venv/",
                  ".team/out/present/**/*.mp4"]
# shared: the team (rules, kickoffs, knowledge) is committed to the context repo; each person's working files
# and toolkit (bin/, from the plugin) stay out of it
SHARED_PERSONAL = PERSONAL_FILES + [".team/board.md", ".team/risks.md", ".team/outcomes.jsonl", ".team/scorecard.md",
                                    ".team/metrics/", ".team/out/", ".team/incidents/", ".team/requests/",
                                    ".team/maintenance/", ".team/experiments/", ".team/review/log.md",
                                    ".team/seats/*/log.md", ".team/bin/"]
# host claude: cmux's "Team: <name>" entry (`.cmux/cmux.json`, from `team view command --write`) holds absolute
# paths, so it is per machine in every sharing mode; a git_init team's WHITELIST already ignores it (`/*`)
HOST_PERSONAL = {"claude": [".cmux/"]}
MARK = "# /team create"


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def git(cwd, *args, timeout=20):
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return r.returncode, r.stdout.strip()


def parse_remote(url):
    m = REMOTE_RE.search(url or "")
    return (m.group(1), m.group(2)) if m else (None, None)


def git_state(folder):
    rc, top = git(folder, "rev-parse", "--show-toplevel")
    if rc:
        return {"is_repo": False, "root": None, "is_root": False, "remote": None, "owner": None, "repo": None,
                "branch": None}
    top = os.path.realpath(top)
    _, remote = git(folder, "remote", "get-url", "origin")
    if not remote:
        _, remotes = git(folder, "remote")
        first = remotes.split()[0] if remotes else ""
        remote = git(folder, "remote", "get-url", first)[1] if first else ""
    owner, repo = parse_remote(remote)
    _, branch = git(folder, "rev-parse", "--abbrev-ref", "HEAD")
    return {"is_repo": True, "root": top, "is_root": top == os.path.realpath(folder), "remote": remote or None,
            "owner": owner, "repo": repo, "branch": branch or None, "worktree_of": worktree_of(folder)}


def worktree_of(folder):
    """The same folder in the main checkout when folder is in a linked worktree, else None."""
    rc, out = git(folder, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--show-toplevel")
    if rc or len(out.splitlines()) != 3:
        return None
    gd, common, top = (os.path.realpath(x) for x in out.splitlines())
    if gd == common or os.path.basename(common) != ".git":
        return None
    rel = os.path.relpath(os.path.realpath(folder), top)
    main = os.path.dirname(common)
    return main if rel == "." else os.path.join(main, rel)


def default_worktree_root(folder):
    """Keep nested teams' task worktrees outside their context folders without path collisions."""
    real = os.path.realpath(folder)
    rc, top = git(real, "rev-parse", "--show-toplevel") if os.path.isdir(real) else (1, "")
    top = os.path.realpath(top) if not rc and top else ""
    if not top or top == real or not real.startswith(top + os.sep):
        return folder.rstrip("/") + "-worktrees"
    return os.path.join(top, ".worktrees", "team", os.path.relpath(real, top))


def subrepo_names(folder):
    """Immediate, non-hidden subfolders that are git checkouts (a `.git` dir, or a `.git` file for a
    worktree or submodule), sorted by name."""
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    return [n for n in names if not n.startswith(".") and os.path.isdir(os.path.join(folder, n))
            and os.path.exists(os.path.join(folder, n, ".git"))]


def activity(path, email, now=None):
    """Git activity of one checkout: last commit and the user's commits in 30/90 days, over local and
    remote branches (not tags: some repos carry tens of thousands of release tags, which made `--all`
    take seconds). One walk covers the last 90 days; only a quiet repo needs a second call."""
    now = now or datetime.now(timezone.utc)
    out = {"last_commit": None, "my_commits_30d": 0, "my_commits_90d": 0}
    since = (now - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%S%z")
    rc, log = git(path, "log", "--branches", "--remotes", f"--since={since}", "--format=%cI %ae")
    rows = []
    for line in (log.splitlines() if rc == 0 else []):
        ts, _, ae = line.partition(" ")
        d = _parse(ts)
        if d:
            rows.append((d, ae.strip().lower()))
    if rows:
        out["last_commit"] = max(d for d, _ in rows).isoformat()
    else:
        rc, last = git(path, "log", "-1", "--branches", "--remotes", "--format=%cI")
        out["last_commit"] = last or None
    if email:
        mine = [d for d, ae in rows if ae == email.strip().lower() and now - d <= timedelta(days=90)]
        out["my_commits_90d"] = len(mine)
        out["my_commits_30d"] = sum(1 for d in mine if now - d <= timedelta(days=30))
    return out


def _parse(s):
    try:
        d = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _one_checkout(folder, name, now):
    path = os.path.join(folder, name)
    row = {"name": name, "checkout": None, "is_git": False, "remote": None,
           "last_commit": None, "my_commits_30d": 0, "my_commits_90d": 0}
    if os.path.isdir(path):
        row["checkout"] = path
        rc, top = git(path, "rev-parse", "--show-toplevel")
        if rc == 0 and os.path.realpath(top) == os.path.realpath(path):
            row["is_git"] = True
            row["remote"] = git(path, "remote", "get-url", "origin")[1] or None
            email = git(path, "config", "user.email")[1]
            row.update(activity(path, email, now))
    return row


def checkouts(folder, names, now=None):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as ex:
        return list(ex.map(lambda n: _one_checkout(folder, n, now), names))


def capsule_info():
    for c in (os.environ.get("CAPSULE_CLI"), os.path.expanduser("~/.copilot/capsule/bin/capsule"),
              os.path.expanduser("~/.claude/capsule/bin/capsule")):
        if c and os.path.isfile(c):
            try:
                r = subprocess.run(["bash", c, "version"], capture_output=True, text=True, timeout=20)
            except (OSError, subprocess.TimeoutExpired):
                r = None
            if r is None or r.returncode == 127:
                # the bin link outlives an uninstalled capsule; it then points at a missing script
                return {"cli": None, "version": None, "estimate": False, "ok": False, "broken": c}
            m = re.search(r"(\d+\.\d+\.\d+)", r.stdout)
            ver = m.group(1) if m else None
            v = tuple(int(x) for x in ver.split(".")) if ver else (0, 0, 0)
            return {"cli": c, "version": ver, "estimate": v >= (0, 19, 0), "ok": v >= (0, 20, 0)}
    return {"cli": None, "version": None, "estimate": False, "ok": False}


REPO_CONFIG = (".github/extensions", ".github/hooks", ".github/github-app.yml", ".github/copilot")


def canvas_state(folder):
    """Is the team-builder canvas disabled in the app, and does the folder carry its own app config (the
    app asks to trust it, and loads a session's extensions only after that, when the session is idle)?"""
    disabled = False
    try:
        with open(os.path.expanduser("~/.copilot/settings.json")) as f:
            import json
            ext = (json.load(f).get("extensions") or {}).get("disabledExtensions") or []
        disabled = any(str(x).endswith(":team-builder") for x in ext)
    except (OSError, ValueError, AttributeError):
        pass
    return {"disabled": disabled,
            "repo_config": [p for p in REPO_CONFIG if os.path.exists(os.path.join(folder, p))]}


def preflight(folder, name=None, now=None, with_capsule=True, host="copilot"):
    folder = os.path.abspath(os.path.expanduser(folder))
    out = {"folder": folder, "exists": os.path.isdir(folder), "warnings": []}
    if not out["exists"]:
        out["warnings"].append(f"{folder} does not exist")
        return out
    g = git_state(folder)
    out["git"] = g
    subs = subrepo_names(folder)
    reasons = [f"{len(subs)} git checkouts under the folder"] if len(subs) >= 2 else []
    out["repo_mode"] = bool(reasons)
    out["repo_mode_reasons"] = reasons
    out["subrepos"] = checkouts(folder, subs, now) if reasons else []
    out["git_init_needed"] = not g["is_repo"]
    out["sharing"] = "local" if not g["is_repo"] else "personal"
    if g.get("worktree_of"):
        out["warnings"].append(f"{folder} is a git worktree of {g['worktree_of']}: a team lives in the main "
                               f"checkout, so run /team there (WORKTREE: {g['worktree_of']})")
    if g["is_repo"] and not g["is_root"]:
        out["warnings"].append(f"{folder} is inside the repo {g['root']} (not its root); `.team/` will be "
                               "excluded relative to that root")
    td = os.path.join(folder, ".team")
    out["team_dir"] = {"exists": os.path.isdir(td),
                       "draft": os.path.join(td, "team.draft.toml") if os.path.isfile(os.path.join(td, "team.draft.toml")) else None,
                       "toml": os.path.isfile(os.path.join(td, "team.toml"))}
    if out["team_dir"]["toml"]:
        out["team_dir"].update(shared_team(folder, g))
        if out["team_dir"]["shared"] and out["team_dir"]["tracked"] and not out["team_dir"]["joined"]:
            out["warnings"].append("a shared team is committed here (.team/team.toml): run `/team join` to set it up "
                                   "for you instead of creating another")
        else:
            out["warnings"].append("a team already exists here (.team/team.toml); creating another would overwrite it")
    base = name or (g["repo"] if g.get("repo") and g.get("is_root") else os.path.basename(folder.rstrip("/")))
    out["name_suggestion"] = re.sub(r"[^a-z0-9-]+", "-", base.lower()).strip("-")[:40] or "team"
    v = sys.version_info
    out["python"] = {"version": f"{v.major}.{v.minor}.{v.micro}", "ok": v >= (3, 11)}
    if not out["python"]["ok"]:
        out["warnings"].append("the team toolkit needs Python 3.11+ (tomllib)")
    if host in ("pi", "claude"):  # no app canvas, and capsule harvest is Copilot-only in v1: probe neither
        out["host"] = host
        out["canvas"] = None
        out["capsule"] = {"cli": None, "version": None, "estimate": False, "ok": False, "copilot_only": True}
        if host == "claude":  # Claude Code starts no session in an untrusted folder (runtime exits 4)
            out["trust"] = HD.claude_trust_problem(folder, repo_root=out["git_init_needed"])  # as after git init
            if out["trust"]:
                out["warnings"].append(out["trust"])
        return out
    out["canvas"] = canvas_state(folder)
    out["capsule"] = capsule_info() if with_capsule else {"cli": None, "version": None, "estimate": False, "ok": False}
    if out["capsule"].get("broken"):
        out["warnings"].append(f"{out['capsule']['broken']} points at a capsule that is gone (uninstalled?): "
                               "linked threads are harvested by the seats themselves")
    if out["capsule"]["cli"] and not out["capsule"]["ok"]:
        out["warnings"].append(f"capsule {out['capsule']['version'] or '?'} is older than 0.20: update it, or "
                               "linked threads are harvested by the seats themselves")
    return out


# ---------- mutations (apply only) ----------
def git_init(folder, force=False):
    """`git init` + whitelist .gitignore. Refuses inside an existing repo or over a foreign .gitignore."""
    g = git_state(folder)
    if g["is_repo"]:
        raise RuntimeError(f"{folder} is already inside a git repo ({g['root']})")
    gi = os.path.join(folder, ".gitignore")
    if os.path.exists(gi) and "!/.team/" not in _read(gi):
        if not force:
            raise RuntimeError(f"{gi} exists; rerun with --force to replace it (kept as .gitignore.bak)")
        os.replace(gi, gi + ".bak")
    rc, out = git(folder, "init", "-q")
    if rc:
        raise RuntimeError(f"git init failed in {folder}")
    if not os.path.exists(gi):
        with open(gi, "w") as f:
            f.write(WHITELIST)
    return gi


def exclude_path(folder):
    rc, p = git(folder, "rev-parse", "--git-path", "info/exclude")
    if rc:
        return None
    return os.path.normpath(p if os.path.isabs(p) else os.path.join(folder, p))


def shared_team(folder, g=None):
    """{"shared": team.toml says sharing = "shared", "tracked": it is committed, "joined": this person has a supervisor}."""
    g = g or git_state(folder)
    td = os.path.join(folder, ".team")
    try:
        with open(os.path.join(td, "team.toml"), "rb") as f:
            sharing = (tomllib.load(f).get("team") or {}).get("sharing")
    except (OSError, ValueError):
        sharing = None
    rc, out = git(folder, "ls-files", "--error-unmatch", ".team/team.toml") if g["is_repo"] else (1, "")
    try:
        with open(os.path.join(td, "team.local.json")) as f:
            joined = bool(json.load(f).get("supervisor"))
    except (OSError, ValueError):
        joined = False
    return {"shared": sharing == "shared", "tracked": rc == 0, "joined": joined}


def _team_host(folder):
    try:
        with open(os.path.join(folder, ".team", "team.toml"), "rb") as f:
            return HD.host(tomllib.load(f))
    except (OSError, ValueError):
        return HD.DEFAULT_HOST


def ignore_team(folder, sharing, host=None):
    """personal: exclude the whole team folder; local in an existing repo: exclude its personal files;
    shared: exclude each person's working files (and drop an earlier personal-mode `.team/` line).
    Every mode adds the host's per-machine files (HOST_PERSONAL); `host` defaults to the team.toml's.
    Writes .git/info/exclude (never the shared .gitignore). Idempotent. A file the repo already tracks
    (an earlier `.cmux/cmux.json`) stays tracked: git applies excludes to untracked files only."""
    g = git_state(folder)
    if not g["is_repo"]:
        return None
    p = exclude_path(folder)
    if not p:
        return None
    rel = os.path.relpath(os.path.realpath(folder), g["root"])
    pre = "" if rel == "." else "/" + rel.strip("/")
    files = SHARED_PERSONAL if sharing == "shared" else PERSONAL_FILES
    lines = [f"{pre}/.team/"] if sharing == "personal" else [f"{pre}/{x}" for x in files]
    lines += [f"{pre}/{x}" for x in HOST_PERSONAL.get(host or _team_host(folder), [])]
    if pre:
        r = subprocess.run(["git", "check-ignore", "-q", ".worktrees/x"], cwd=g["root"], capture_output=True)
        if r.returncode != 0:
            lines.append("/.worktrees/")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    cur = _read(p)
    if sharing != "personal" and f"{pre}/.team/" in cur.splitlines():
        old = cur.splitlines()
        keep = [l for i, l in enumerate(old)
                if not (l == f"{pre}/.team/" and i and old[i - 1].startswith(MARK))]
        cur = "\n".join(keep) + ("\n" if keep else "")
        with open(p, "w") as f:
            f.write(cur)
    add = [l for l in lines if l not in cur.splitlines()]
    if add:
        with open(p, "a") as f:
            f.write(("" if cur.endswith("\n") or not cur else "\n") + f"{MARK} ({sharing})\n" + "\n".join(add) + "\n")
    return p
