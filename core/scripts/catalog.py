#!/usr/bin/env python3
"""catalog.py: local sessions and app projects, for linking threads and projects to seats.

Read-only. Sources, all optional (a missing one is skipped, never fatal):
  ~/.copilot/session-store.db  sessions(id, cwd, repository, branch, summary, created_at, updated_at), turns
  ~/.copilot/data.db           workspaces(session_id, name, archived_at, updated_at): the app sidebar name;
                               projects(id, name, main_repo_path, github_owner, github_repo, last_opened_at)
  ~/.copilot/session-state/<id>/workspace.yaml   id, cwd, repository, branch, timestamps (fallback)
  ~/.copilot/capsule/<id>/capsule.json           capsule badge (label, active items)
  ~/.copilot/capsule/.harvest/<id>/harvest.jsonl harvest badge (records)
Projects pushed by the agent (`list_projects`) win over data.db, which is only a fallback.
"""
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import preflight

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "toolkit", "bin"))
import hostdata as HD  # noqa: E402  (Pi threads, when the team's host is pi)

STOP = {"the", "and", "for", "with", "team", "seat", "repo", "service", "from", "into", "this", "that", "web",
        "api", "app", "fix", "add", "new", "can", "you", "use", "let", "make", "read", "plan"}


from functools import lru_cache


@lru_cache(maxsize=8192)
def _real(p):
    return os.path.realpath(p) if p else ""


def home():
    return os.path.expanduser("~")


def paths(h=None):
    h = h or home()
    c = os.path.join(h, ".copilot")
    return {"store": os.path.join(c, "session-store.db"), "app": os.path.join(c, "data.db"),
            "state": os.path.join(c, "session-state"), "capsule": os.environ.get("CAPSULE_HOME") or os.path.join(c, "capsule")}


def _ro(db):
    if not os.path.isfile(db):
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        con.execute("SELECT 1")
        return con
    except sqlite3.Error:
        return None


def _query(db, sql, args=()):
    con = _ro(db)
    if con is None:
        return []
    try:
        return con.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()


def _ts(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _iso(d):
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if d else None


def _yaml(path):
    out = {}
    try:
        with open(path) as f:
            for line in f:
                m = re.match(r"^([a-z_]+):\s*(.*)$", line.rstrip("\n"))
                if m:
                    out[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _capsule(cdir, sid):
    p = os.path.join(cdir, sid, "capsule.json")
    try:
        with open(p) as f:
            cap = json.load(f)
    except (OSError, ValueError):
        return None
    items = cap.get("items") if isinstance(cap.get("items"), list) else []
    return {"label": cap.get("thread_label") or "", "active": sum(1 for i in items if (i.get("status") or "active") == "active"),
            "injecting": not os.path.exists(os.path.join(cdir, sid, "inject-off"))}


def _harvest(cdir, sid):
    d = os.path.join(cdir, ".harvest", sid)
    p = os.path.join(d, "harvest.jsonl")
    if not os.path.isfile(p):
        return None
    n = 0
    with open(p) as f:
        for line in f:
            if '"status": "active"' in line or '"status":"active"' in line:
                n += 1
    return {"active": n, "running": os.path.isdir(os.path.join(d, ".harvest.lock"))}


def list_sessions(h=None, exclude=(), with_archived=True, pi_paths=None, host=None):
    """Every local session, newest activity first. pi_paths (hostdata.pi_paths): Pi threads instead; host "claude":
    Claude Code sessions (~/.claude/projects)."""
    if pi_paths is not None:
        return HD.pi_list_threads(pi_paths, set(exclude))
    if host == "claude":
        return HD.claude_list_threads(exclude=set(exclude))
    P = paths(h)
    rows = {}
    for sid, cwd, repo, branch, summary, created, updated in _query(
            P["store"], "SELECT id, cwd, repository, branch, summary, created_at, updated_at FROM sessions"):
        rows[sid] = {"id": sid, "cwd": cwd, "repository": repo, "branch": branch, "summary": summary or "",
                     "created_at": created, "updated_at": updated}
    turns = dict(_query(P["store"], "SELECT session_id, COUNT(*) FROM turns GROUP BY session_id"))
    names = {}
    for sid, name, archived, updated in _query(
            P["app"], "SELECT session_id, name, archived_at, updated_at FROM workspaces WHERE session_id IS NOT NULL"):
        names[sid] = (name or "", archived, updated)
    try:
        dirs = os.listdir(P["state"])
    except OSError:
        dirs = []
    for sid in dirs:
        if not re.match(r"^[0-9a-f]{8}-", sid):
            continue
        sd = os.path.join(P["state"], sid)
        try:
            mtime = os.stat(os.path.join(sd, "events.jsonl")).st_mtime
        except OSError:
            continue  # no transcript: nothing to link or harvest
        if sid not in rows:
            y = _yaml(os.path.join(sd, "workspace.yaml"))
            rows[sid] = {"id": sid, "cwd": y.get("cwd"), "repository": y.get("repository"), "branch": y.get("branch"),
                         "summary": y.get("summary", ""), "created_at": y.get("created_at"), "updated_at": y.get("updated_at")}
        rows[sid]["_mtime"] = mtime
    for sid in names:
        rows.setdefault(sid, {"id": sid, "cwd": None, "repository": None, "branch": None, "summary": "",
                              "created_at": None, "updated_at": None})
    out = []
    cap_home = _real(P["capsule"])
    for sid, r in rows.items():
        if sid in exclude:
            continue
        name, archived, wupd = names.get(sid, ("", None, None))
        if archived and not with_archived:
            continue
        times = [_ts(r.get("updated_at")), _ts(wupd)]
        if r.get("_mtime"):
            times.append(datetime.fromtimestamp(r["_mtime"], timezone.utc))
        last = max((t for t in times if t), default=None)
        out.append({"id": sid, "name": name or r.get("summary") or "", "name_source": "app" if name else
                    ("summary" if r.get("summary") else "none"), "summary": r.get("summary") or "",
                    "cwd": r.get("cwd"), "repository": r.get("repository"), "branch": r.get("branch"),
                    "created_at": r.get("created_at"), "last_activity": _iso(last),
                    "turns": int(turns[sid]) if sid in turns else None,
                    "automation": _automation(r.get("cwd"), cap_home),
                    "archived": bool(archived), "capsule": _capsule(P["capsule"], sid),
                    "harvest": _harvest(P["capsule"], sid)})
    out.sort(key=lambda x: x["last_activity"] or "", reverse=True)
    return out


def _automation(cwd, cap_home):
    """Background runs nobody links: capsule reducer/harvest runs (cwd in the capsule home) and
    sessions started at the filesystem root."""
    if not cwd:
        return False
    c = _real(cwd)
    return c == "/" or bool(cap_home) and (c == cap_home or c.startswith(cap_home + os.sep))


def _words(s):
    return {w for w in re.findall(r"[a-z0-9][a-z0-9_.-]*[a-z0-9]", (s or "").lower()) if len(w) >= 3 and w not in STOP}


def search(sessions, query="", cwd_under=None, limit=100, offset=0):
    toks = [t for t in (query or "").lower().split() if t]
    res = []
    for s in sessions:
        if cwd_under and not (s.get("cwd") or "").startswith(cwd_under.rstrip("/")):
            continue
        hay = " ".join(str(s.get(k) or "") for k in ("id", "name", "summary", "cwd", "repository", "branch")).lower()
        if s.get("capsule"):
            hay += " " + s["capsule"]["label"].lower()
        if all(t in hay for t in toks):
            res.append(s)
    return {"total": len(res), "offset": offset, "items": res[offset:offset + limit]}


def suggest(sessions, seat, limit=5, now=None):
    """Rank sessions that look like they belong to a seat. Returns [{id, score, reasons, ...}]."""
    now = now or datetime.now(timezone.utc)
    repos = [r.lower() for r in seat.get("repos") or []]
    rpaths = [_real(p) for p in (seat.get("repo_paths") or {}).values() if p]
    words = _words(" ".join([seat.get("name", ""), seat.get("service", "")] + list(seat.get("entities") or []) + repos))
    ranked = []
    for s in sessions:
        if s.get("automation"):
            continue
        score, why = 0, []
        cwd = _real(s.get("cwd"))
        if cwd and any(cwd == p or cwd.startswith(p + os.sep) for p in rpaths):
            score += 6
            why.append("cwd in the seat's checkout")
        elif cwd and any(re.search(rf"(^|/){re.escape(r)}(/|$|-)", cwd.lower()) for r in repos):
            score += 4
            why.append("cwd names a seat repo")
        repo = (s.get("repository") or "").lower()
        if repo and any(repo.endswith("/" + r) for r in repos):
            score += 4
            why.append(f"repository {s['repository']}")
        hit = words & _words(" ".join([s.get("name") or "", s.get("summary") or "",
                                       (s.get("capsule") or {}).get("label", "")]))
        if hit:
            score += 2 * min(len(hit), 3)
            why.append("title mentions " + ", ".join(sorted(hit)[:3]))
        if score < 4:
            continue
        if s.get("capsule"):
            score += 1
            why.append(f"capsule ({s['capsule']['active']} items)")
        if s.get("harvest"):
            score += 1
            why.append("already harvested")
        la = _ts(s.get("last_activity"))
        if la and now - la < timedelta(days=30):
            score += 1
        if (s.get("turns") or 0) >= 10:
            score += 1
        ranked.append({**s, "score": score, "reasons": why})
    ranked.sort(key=lambda x: x.get("last_activity") or "", reverse=True)
    ranked.sort(key=lambda x: -x["score"])
    return ranked[:limit]


# ---------- projects ----------
def app_projects(h=None):
    rows = _query(paths(h)["app"], "SELECT id, name, main_repo_path, github_owner, github_repo, last_opened_at, "
                                   "container_kind FROM projects")
    return [{"id": r[0], "name": r[1], "main_repo_path": r[2],
             "github_repo": (f"{r[3]}/{r[4]}" if r[3] and r[4] else r[4]) or None,
             "last_opened_at": r[5], "container_kind": r[6], "source": "data.db"} for r in rows]


def normalize_projects(items):
    """Accept list_projects output in its common shapes."""
    if isinstance(items, dict):
        items = items.get("projects") or items.get("items") or []
    out = []
    for p in items or []:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        gh = p.get("github_repo") or p.get("repo") or p.get("githubRepo")
        out.append({"id": p["id"], "name": p.get("name") or "", "main_repo_path": p.get("main_repo_path") or p.get("path"),
                    "github_repo": gh, "last_opened_at": p.get("last_opened_at") or p.get("lastOpenedAt"),
                    "container_kind": p.get("container_kind") or p.get("kind"), "source": p.get("source", "list_projects")})
    return out


def _pick(cands, root, prefer=None):
    """Deterministic order: the project at `prefer` (a known checkout), then under the context root,
    then most recently opened, then name."""
    root = _real(root) or None
    prefer = _real(prefer) or None

    def key(p):
        mp = _real(p.get("main_repo_path"))
        under = bool(root and mp and (mp == root or mp.startswith(root + os.sep)))
        return (0 if prefer and mp == prefer else 1, 0 if under else 1,
                -(_ts(p.get("last_opened_at")) or datetime.min.replace(tzinfo=timezone.utc)).timestamp(),
                p.get("name") or "", p["id"])
    return sorted(cands, key=key)


def match_repo(projects, repo, root=None, prefer=None):
    """Projects for one repo name (e.g. a sub repo). Returns {pick, candidates, flag}."""
    r = repo.lower()
    cands = [p for p in projects
             if (p.get("github_repo") or "").lower().split("/")[-1] == r
             or os.path.basename((p.get("main_repo_path") or "").rstrip("/")).lower() == r]
    ordered = _pick(cands, root, prefer)
    flag = "missing" if not cands else ("duplicate" if len(cands) > 1 else None)
    return {"pick": ordered[0] if ordered else None, "candidates": ordered, "flag": flag}


def match_folder(projects, folder, gh_repo=None):
    f = os.path.realpath(folder)
    cands = [p for p in projects if p.get("main_repo_path") and os.path.realpath(p["main_repo_path"]) == f]
    if not cands and gh_repo:
        cands = [p for p in projects if (p.get("github_repo") or "").lower() == gh_repo.lower()]
    ordered = _pick(cands, folder)
    return {"pick": ordered[0] if ordered else None, "candidates": ordered,
            "flag": "missing" if not cands else ("duplicate" if len(cands) > 1 else None)}


@lru_cache(maxsize=64)
def _own_repo(folder):
    """(name, top) of the git repo holding the folder, else (None, None)."""
    rc, top = preflight.git(folder, "rev-parse", "--show-toplevel")
    top = top.strip() if rc == 0 else ""
    return (os.path.basename(top), top) if top else (None, None)


def fill_projects(draft, projects):
    """Give each repo/service seat without a project or checkout its best match: the app project for its
    repo (deterministic pick, see match_repo), else a checkout `<folder>/<repo>`. Returns notes."""
    folder = (draft.get("team") or {}).get("folder") or ""
    notes = []
    for s in draft.get("seat") or []:
        if s.get("role") not in ("repo", "service"):
            continue
        paths = dict(s.get("repo_paths") or {})
        for repo in s.get("repos") or []:
            if repo in paths:
                continue
            m = match_repo(projects, repo, folder)
            pick = next((c for c in m["candidates"] if c.get("main_repo_path") and os.path.isdir(c["main_repo_path"])), None)
            if pick:  # the first candidate whose checkout exists on this machine
                p = pick["main_repo_path"]
                paths[repo] = p
                if not s.get("project_id") and len(s.get("repos") or []) == 1:
                    s["project_id"] = pick["id"]
                if m["flag"] == "duplicate":
                    notes.append(f"{s['name']}: {len(m['candidates'])} projects for {repo}; picked {p}")
            elif folder and repo == _own_repo(folder)[0] and not os.path.exists(os.path.join(folder, repo, ".git")):
                paths[repo] = _own_repo(folder)[1]  # a seat by area (seatmap) works in the folder's own repo
            elif folder and os.path.isdir(os.path.join(folder, repo)):
                paths[repo] = os.path.join(folder, repo)
            else:
                notes.append(f"{s['name']}: no checkout found for {repo}; the seat clones or asks")
        if paths:
            s["repo_paths"] = paths
    return notes


# ---------- repo-mode seat proposal ----------
def staffing_hint(row, sessions, now=None):
    now = now or datetime.now(timezone.utc)
    path = _real(row.get("checkout")) or None
    recent14 = recent90 = 0
    if path:
        for s in sessions:
            cwd = _real(s.get("cwd"))
            if cwd == path or cwd.startswith(path + os.sep):
                la = _ts(s.get("last_activity"))
                if la and now - la < timedelta(days=14):
                    recent14 += 1
                if la and now - la < timedelta(days=90):
                    recent90 += 1
    why = []
    if row.get("my_commits_30d"):
        why.append(f"{row['my_commits_30d']} of your commits in 30 days")
    if recent14:
        why.append(f"{recent14} session(s) there in 14 days")
    if why:
        return "active", why
    if row.get("my_commits_90d") or recent90:
        return "lazy", [f"{row.get('my_commits_90d', 0)} of your commits / {recent90} session(s) in 90 days"]
    return "dormant", ["no commits of yours or sessions in 90 days" if row.get("checkout") else "not checked out here"]


def propose(pre, projects, sessions, profile="dev", now=None):
    """Seats for a repo-mode folder: one per active/lazy sub repo, dormant ones grouped by their first
    name token when two or more share it, plus profile seats (dev: reviewer, ops; ops: access, reviewer)."""
    folder = pre["folder"]
    seats, flags = [], []
    rows = pre.get("subrepos") or []
    def measure(r):
        m = match_repo(projects, r["name"], folder, prefer=r.get("checkout"))
        alt = (m["pick"] or {}).get("main_repo_path")
        if not r.get("checkout") and alt and os.path.isdir(alt):
            # checked out elsewhere (an app project): measure activity there
            email = preflight.git(alt, "config", "user.email")[1]
            r = {**r, "checkout": alt, "is_git": True, **preflight.activity(alt, email, now)}
        st, why = staffing_hint(r, sessions, now)
        return r, st, why, m

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as ex:
        hinted = list(ex.map(measure, rows))
    groups = {}
    for r, st, why, m in hinted:
        tok = r["name"].split("-")[0]
        if st == "dormant" and len(tok) >= 3:
            groups.setdefault(tok, []).append((r, st, why, m))
    # a group seat may not take the name of another repo's seat or a profile default seat
    taken = {"reviewer", "ops", "access"} | {r["name"] for r, *_ in hinted}
    grouped = {k: v for k, v in groups.items()
               if len(v) >= 2 and k not in taken - {r["name"] for r, *_ in v}}
    in_group = {r["name"] for v in grouped.values() for r, *_ in v}
    role = "repo" if profile == "dev" else "service"
    for r, st, why, m in hinted:
        if r["name"] in in_group:
            continue
        seat = {"name": r["name"], "role": role, "repos": [r["name"]], "staffing": st, "why": why,
                "repo_paths": {r["name"]: r["checkout"] or (m["pick"] or {}).get("main_repo_path")}}
        if not seat["repo_paths"][r["name"]]:
            seat["repo_paths"] = {}
        if m["pick"]:
            seat["project_id"] = m["pick"]["id"]
        seat["project_flag"] = m["flag"]
        seat["project_candidates"] = [{"id": p["id"], "name": p["name"], "main_repo_path": p.get("main_repo_path")}
                                      for p in m["candidates"]]
        if m["flag"]:
            flags.append(f"{r['name']}: {m['flag']} project" + (f" ({len(m['candidates'])} candidates, picked "
                         f"{m['pick']['main_repo_path']})" if m["flag"] == "duplicate" else ""))
        seats.append(seat)
    for tok, members in sorted(grouped.items()):
        names = [r["name"] for r, *_ in members]
        seats.append({"name": tok, "role": role, "repos": names, "staffing": "dormant",
                      "why": [f"grouped: {len(names)} dormant repos share '{tok}-'"],
                      "repo_paths": {r["name"]: r["checkout"] for r, *_ in members if r.get("checkout")},
                      "project_flag": None, "project_candidates": []})
    if profile == "dev":
        seats += [{"name": "reviewer", "role": "reviewer", "staffing": "lazy", "why": ["profile default"]},
                  {"name": "ops", "role": "ops", "staffing": "lazy", "why": ["profile default"]}]
    else:
        seats += [{"name": "access", "role": "access", "staffing": "active", "why": ["profile default"]},
                  {"name": "reviewer", "role": "reviewer", "staffing": "active", "why": ["profile default"]}]
    ctx = match_folder(projects, folder, f"{pre['git']['owner']}/{pre['git']['repo']}" if (pre.get("git") or {}).get("repo") else None)
    if ctx["flag"]:
        flags.append(f"context folder: {ctx['flag']} project")
    for s in seats:
        s["suggested_threads"] = [{"id": x["id"], "name": x["name"], "score": x["score"], "reasons": x["reasons"]}
                                  for x in suggest(sessions, s, limit=3, now=now)] if s.get("repos") else []
    return {"seats": seats, "flags": flags, "context_project": ctx}
