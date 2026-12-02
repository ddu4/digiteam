#!/usr/bin/env python3
"""team_cli.py: backend for `/team create` (the command doc and the team-builder canvas call it).

  team_cli.py create preflight   --folder F [--name N] [--host copilot|pi|claude] [--json]
  team_cli.py create git-init    --folder F [--force]
  team_cli.py create sessions    [--query Q] [--cwd-under P] [--limit N] [--offset N] [--exclude SID] [HOST] [--json]
  team_cli.py create suggest     --seat-json '<seat>' [--limit N] [HOST] [--json]
  team_cli.py create projects    [--projects FILE|-] [--json]
  team_cli.py create map         --folder F [--ref PATH ...] [--budget N] [HOST] [--json]
  team_cli.py create propose     --folder F [--projects FILE|-] [--profile dev|ops] [--ref PATH ...] [--budget N]
                                 [--presenter] [HOST] [--json]
  team_cli.py create estimate    --session S [--session S ...] [--model M] [--host copilot|pi|claude] [--json]
  team_cli.py create draft-show  --folder F [--json]
  team_cli.py create draft-check --draft FILE|- [--no-estimate] [--json]
  team_cli.py create draft-write --folder F --draft FILE|- [--allow-errors] [--json]
  team_cli.py create apply       --folder F [--dry-run] [--force] [PI] [--json]
  team_cli.py create harvest     start|status --folder F [--model M]
  team_cli.py create kickoff     supervisor|<seat> --folder F [--assignment A-<nnn>]
  team_cli.py create record      --folder F --supervisor SID [--context-project ID]
  team_cli.py create share       --folder F [--dry-run] [--json]        turn this personal team into a shared one
  team_cli.py create join        --folder F [--projects FILE|-] [--dry-run] [--force] [--kickoff] [PI] [--json]
                                                                        set a committed shared team up for you
  PI (host = pi only): --pi-agent-dir A --pi-session-dir S [--pi-session-root R ...] are recorded in
  team.local.json `paths` from flag > recorded > Pi's default (toolkit/bin/hostdata.py).
  HOST: [--host copilot|pi|claude] plus, for pi, the PI flags (read here, not recorded; TEAM_PI_* env counts).

Drafts are TOML (`.team/team.draft.toml`) or JSON on input. Exit 1 on validation errors.
"""
import argparse
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
UPGRADE = ("/team needs Python 3.11+ (tomllib); this is {v} and no newer python3 was found.\n"
           "PYTHON_UPGRADE: install one, then run /team again:\n"
           "  macOS (Homebrew): brew install python@3.12\n"
           "  other: uv python install 3.12, or https://www.python.org/downloads/\n"
           "The toolkit then runs with that python3 (put it first on PATH, e.g. /opt/homebrew/bin).")


def _newer_python():
    """An installed Python 3.11+ other than this one, or None."""
    import shutil
    import subprocess
    for c in ("python3.14", "python3.13", "python3.12", "python3.11", "/opt/homebrew/bin/python3",
              "/usr/local/bin/python3"):
        exe = shutil.which(c) or (c if os.path.isabs(c) and os.access(c, os.X_OK) else None)
        if exe and os.path.realpath(exe) != os.path.realpath(sys.executable):
            r = subprocess.run([exe, "-c", "import sys, tomllib; print(sys.executable)"], capture_output=True, text=True)
            if r.returncode == 0:
                return r.stdout.strip() or exe
    return None


if sys.version_info < (3, 11):
    _py = None if os.environ.get("TEAM_PY_REEXEC") else _newer_python()
    if not _py:
        sys.exit(UPGRADE.format(v=sys.version.split()[0]))
    os.environ["TEAM_PY_REEXEC"] = "1"  # an older python3 is first on PATH, but a newer one is installed
    sys.stderr.write(f"team: python3 is {sys.version.split()[0]}; using {_py}. The toolkit picks it too, but putting a "
                     "3.11+ python3 first on PATH is faster.\n")
    os.execv(_py, [_py, os.path.abspath(__file__), *sys.argv[1:]])
import catalog as C  # noqa: E402
import draft as D  # noqa: E402
import harvest as H  # noqa: E402
import join as J  # noqa: E402
import preflight as PF  # noqa: E402
import seatmap as SM  # noqa: E402
import scaffold as S  # noqa: E402
import hostdata as HD  # noqa: E402  (scaffold put toolkit/bin on sys.path)


def emit(obj, as_json, text=None):
    if as_json:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    else:
        sys.stdout.write((text if text is not None else json.dumps(obj, indent=1, default=str)) + "\n")


def read_input(spec):
    if spec == "-":
        raw = sys.stdin.read()
    elif os.path.isfile(spec):
        with open(spec) as f:
            raw = f.read()
    else:
        raw = spec
    raw = raw.strip()
    if raw.startswith("{") or raw.startswith("["):
        try:
            return json.loads(raw)
        except ValueError:
            pass  # TOML also starts with "[" (a table header)
    return D.loads(raw)


def draft_path(folder):
    return os.path.join(os.path.abspath(os.path.expanduser(folder)), ".team", "team.draft.toml")


# ---------- read-only ----------
def cmd_preflight(a):
    p = PF.preflight(a.folder, a.name, host=a.host)
    if a.json:
        return emit(p, True)
    g = p.get("git") or {}
    lines = [f"folder:     {p['folder']}" + ("" if p["exists"] else " (missing)")]
    if p["exists"]:
        lines.append(f"git:        {'repo ' + (g['root'] or '') if g.get('is_repo') else 'not a git repo (git init needed)'}"
                     + (f", remote {g['owner']}/{g['repo']}" if g.get("owner") else ""))
        lines.append(f"repo mode:  {'yes (' + ', '.join(p['repo_mode_reasons']) + ')' if p['repo_mode'] else 'no'}")
        if p["subrepos"]:
            names = [m["name"] for m in p["subrepos"]]
            lines.append(f"sub repos:  {', '.join(names[:12])}" + (f" (+{len(names) - 12} more)" if len(names) > 12 else ""))
        lines.append(f"sharing:    {p['sharing']} ({'.team/ committed by the supervisor' if p['sharing'] == 'local' else '.team/ ignored via .git/info/exclude'})")
        td = p["team_dir"]
        lines.append(f".team:      {'team exists' if td['toml'] else 'draft ' + td['draft'] if td['draft'] else 'none'}")
        lines.append(f"name:       {p['name_suggestion']}")
        cv = p.get("canvas")
        if cv is not None:
            lines.append("canvas:     " + ("DISABLED in app settings (plugin:capsule-team:team-builder)" if cv.get("disabled")
                                           else "enabled") + (f"; repo config {', '.join(cv['repo_config'])}: the app asks "
                                                              "to trust it and loads extensions after"
                                                              if cv.get("repo_config") else ""))
        c = p["capsule"]
        if c.get("copilot_only"):
            lines.append("capsule:    Copilot-only in v1 (seats harvest linked threads offline)")
        else:
            lines.append(f"capsule:    {c['cli'] + ' ' + (c['version'] or '?') if c['cli'] else 'not installed (harvest skipped; seats harvest offline)'}")
        lines.append(f"python:     {p['python']['version']}{'' if p['python']['ok'] else ' (needs 3.11+)'}")
        if "trust" in p:  # host claude: Claude Code starts no session in an untrusted folder
            lines.append("trust:      " + ("Claude Code trusts this folder" if not p["trust"] else
                                           "NOT TRUSTED (see the warning)"))
    lines += [f"warning:    {w}" for w in p["warnings"]]
    emit(p, False, "\n".join(lines))


def read_pi_paths(a, folder=None):
    """Pi paths for the read-only create actions (host = pi): flag > TEAM_PI_* > the folder's team.local.json >
    Pi's default; None for Copilot, where --pi-* flags are an error."""
    flags = HD.pi_flags(a)
    if a.host != "pi":
        if HD.any_pi_flag(flags):
            sys.exit('team: --pi-agent-dir/--pi-session-dir/--pi-session-root need --host pi')
        return None
    try:
        with open(os.path.join(folder, ".team", "team.local.json")) as f:
            loc = json.load(f)
    except (OSError, TypeError, ValueError):
        loc = {}
    return HD.pi_paths(flags, loc)


def cmd_sessions(a):
    ss = C.list_sessions(exclude=set(a.exclude or []), with_archived=not a.no_archived, pi_paths=read_pi_paths(a),
                         host=a.host)
    r = C.search(ss, a.query or "", a.cwd_under, a.limit, a.offset)
    if a.json:
        return emit(r, True)
    rows = [f"{s['id']}  {(s['last_activity'] or '')[:10]}  {s['turns'] if s['turns'] is not None else '-':>4}t  "
            f"{'C' + str(s['capsule']['active']) if s['capsule'] else '  '}  {(s['name'] or '(untitled)')[:60]}  {s['cwd'] or ''}"
            for s in r["items"]]
    emit(r, False, "\n".join(rows + [f"-- {len(r['items'])} of {r['total']}"]))


def cmd_suggest(a):
    seat = read_input(a.seat_json)
    r = C.suggest(C.list_sessions(exclude=set(a.exclude or []), pi_paths=read_pi_paths(a), host=a.host), seat, a.limit)
    emit(r, a.json, "\n".join(f"{x['score']:>3}  {x['id']}  {(x['name'] or '')[:50]}  ({'; '.join(x['reasons'])})" for x in r))


def load_projects(spec):
    if spec:
        return C.normalize_projects(read_input(spec))
    return C.app_projects()


def cmd_projects(a):
    emit(load_projects(a.projects), a.json)


def cmd_map(a):
    pi = read_pi_paths(a, a.folder)
    folder = os.path.abspath(os.path.expanduser(a.folder))
    if not os.path.isdir(folder):
        sys.exit(f"team: {folder} does not exist")
    m = SM.map_folder(folder, a.ref or [], C.list_sessions(pi_paths=pi, host=a.host), budget=a.budget)
    emit(m, a.json, SM.render_map(m))


def cmd_propose(a):
    pi = read_pi_paths(a, a.folder)
    pre = PF.preflight(a.folder, host=a.host)
    claude = a.host == "claude"
    sessions = C.list_sessions(exclude=set(a.exclude or []), pi_paths=pi, host=a.host)
    source = ("none (Pi has no app projects)" if pi else "none (Claude Code has no app projects)" if claude
              else "list_projects" if a.projects else "data.db (fallback)")
    if pre.get("exists") and not pre.get("repo_mode"):  # one repo or a plain folder: seats by area (design §8.1)
        m = SM.map_folder(pre["folder"], a.ref or [], sessions, budget=a.budget)
        r = {**SM.propose(m, a.profile, a.presenter, a.budget), "mode": "areas", "projects_source": source}
        return emit(r, a.json, SM.render_proposal(r))
    r = C.propose(pre, [] if pi or claude else load_projects(a.projects), sessions, a.profile)
    r.update(version=SM.VERSION, mode="repos", projects_source=source)
    if a.json:
        return emit(r, True)
    lines = [f"{s['name']:<26} {s['role']:<8} {s['staffing']:<8} {', '.join(s.get('why') or [])}" for s in r["seats"]]
    lines += [f"flag: {f}" for f in r["flags"]]
    emit(r, False, "\n".join(lines))


def cmd_estimate(a):
    r = H.estimate(a.session, a.model, host=a.host)
    if a.json:
        return emit(r, True)
    lines = [f"{t['session'][:8]}  {t.get('windows', '?')} window(s)  {t.get('credits_estimate') or '?'} credits  "
             f"{t.get('model') or ''}  [{t.get('basis') or t.get('error')}]" for t in r["threads"]]
    lines.append(f"total: {r['windows']} window(s), {r['credits_estimate'] if r['credits_estimate'] is not None else 'unknown'} credits")
    emit(r, False, "\n".join(lines))


def cmd_draft_show(a):
    p = draft_path(a.folder)
    if not os.path.isfile(p):
        emit({"draft": None, "path": p}, a.json, f"no draft at {p}")
        return
    d = D.load(p)
    emit({"draft": d, "path": p}, a.json, D.draft_toml(d))


def pi_thread_warnings(d, paths):
    """Linked and reused threads of a Pi draft that aren't among this machine's Pi sessions (a warning: the thread
    may be on another machine, or under a root the caller didn't pass)."""
    out = []
    for s in d.get("seat") or []:
        threads = [(x, "linked thread") for x in s.get("sources") or []]
        if s.get("reuse"):
            threads.append((s["reuse"], "reused thread"))
        for sid, what in threads:
            if not HD.pi_find_file(paths, sid):
                out.append(f"seat {s['name']}: {what} {sid} is not among this machine's Pi sessions (agent dir "
                           f"{paths['agent_dir']}, {len(paths['session_roots'])} extra root(s); --pi-agent-dir / "
                           "--pi-session-root point elsewhere)")
    return out


def review(d, with_estimate=True, pi_paths=None):
    errs, warns = D.validate(d)
    t = d.get("team") or {}
    out = {"errors": errs, "warnings": warns, "draft": d}
    host = HD.host(d)
    pi, claude = host == "pi", host == "claude"
    if pi:
        warns += pi_thread_warnings(d, pi_paths or HD.pi_paths())
    trust = HD.claude_trust_problem(t["folder"], repo_root=bool(t.get("git_init"))) if claude and t.get("folder") else None
    if trust:  # judged as the folder will be after apply's git init (a repo root inherits no trust)
        warns.append(trust)
    if errs:
        return out
    cap = None if pi or claude else H.capsule_cli()
    out["team_toml"] = D.to_team_toml(d, S.plugin_version(), cap)
    out["team_local"] = D.to_local(d)
    try:
        items = S.plan(d, cap)
    except ValueError as e:
        out["errors"].append(str(e))
        return out
    exists = lambda rel: os.path.exists(os.path.join(t["folder"], ".team", rel))
    out["files"] = [{"path": ".team/" + rel, "exists": exists(rel)} for rel, *_ in items if not rel.endswith(".keep")]
    seats = d.get("seat") or []
    out["sessions"] = [{"who": "supervisor", "how": "a new Pi session in the team's tmux session" if pi else
                        "a Claude Code background session (`.team/bin/team staff supervisor`)" if claude else
                        "create_session (detached, branch workspace, interactive)", "when": "now, by the builder"}]
    for s in seats:
        if s.get("staffing") == "dormant":
            continue
        how = (f"a fork of {s['reuse']}" if s.get("reuse") else "a new Pi session (team_staff)") if pi else \
            "a Claude Code background session (`.team/bin/team staff <seat>`)" if claude else \
            f"reuse {s['reuse'][:8]}" if s.get("reuse") else "create_session (branch workspace)"
        out["sessions"].append({"who": s["name"], "how": how,
                                "when": "onboarding, by the supervisor" if s.get("staffing") == "active" else "first assignment"})
    links = [(s["name"], sid) for s in seats for sid in s.get("sources") or []]
    model = (d.get("harvest") or {}).get("model") or None
    if links and with_estimate:
        est = H.estimate(sorted({sid for _, sid in links}), model, host=host)
        by = {r["session"]: r for r in est["threads"]}
        out["harvest"] = {"threads": [{"seat": n, **by.get(sid, {"session": sid})} for n, sid in links],
                          "windows": est["windows"], "credits_estimate": est["credits_estimate"], "capsule": est["capsule"]}
    else:
        out["harvest"] = {"threads": [{"seat": n, "session": sid} for n, sid in links], "capsule": bool(cap)}
    appr = []
    if t.get("git_init"):
        appr.append("git init in the folder with a whitelist .gitignore (only .team/ tracked)")
    elif t.get("sharing") == "personal":
        appr.append("add `.team/` to .git/info/exclude (nothing in the shared repo changes)")
    if not t.get("context_project_id") and not pi and not claude:
        appr.append("create an app project for the folder (create_project), so the supervisor has a home")
    if links and (pi or claude):
        appr.append(f"link {len({s for _, s in links})} thread(s): each seat reads its own with `team.py transcript` "
                    f"(no capsule harvest on {'Pi' if pi else 'Claude Code'})")
    elif links:
        h = out["harvest"]
        cr = h.get("credits_estimate")
        appr.append(f"harvest {len({s for _, s in links})} thread(s)" + (f": ~{h.get('windows', '?')} window(s), ~{cr} credits"
                    if cr is not None else "") + (" (capsule not installed: skipped)" if not h.get("capsule") else ""))
    appr.append("start the supervisor in the team's tmux session" if pi else
                "start the supervisor as a Claude Code background session (spends tokens; Claude Code must trust the "
                "folder)" if claude else "create the supervisor session (detached, interactive)")
    if pi:
        appr.append("answer project trust once if the folder has Pi resources that need it (`/team trust` changes it)")
    appr.append("the supervisor asks again before staffing seats")
    out["approvals"] = appr
    return out


def cmd_draft_check(a):
    d = D.normalize(split_input(a.draft)[0])
    flags = HD.pi_flags(a)
    if HD.host(d) != "pi" and HD.any_pi_flag(flags):
        sys.exit('team: --pi-agent-dir/--pi-session-root need a draft with host = "pi"')
    r = review(d, not a.no_estimate, HD.pi_paths(flags) if HD.host(d) == "pi" else None)
    if a.json:
        emit(r, True)
    else:
        lines = [f"error: {e}" for e in r["errors"]] + [f"warn: {w}" for w in r["warnings"]]
        if not r["errors"]:
            lines += ["", "--- team.toml", r["team_toml"], "--- sessions"]
            lines += [f"  {s['who']}: {s['how']} ({s['when']})" for s in r["sessions"]]
            h = r.get("harvest") or {}
            if h.get("threads"):
                lines.append("--- harvest")
                lines += [f"  {x['session'][:8]} -> {x['seat']}: {x.get('windows', '?')} window(s), "
                          + (f"{x['credits_estimate']} credits" if x.get('credits_estimate') is not None else "credits n/a")
                          + f" [{x.get('basis') or x.get('error') or ''}]" for x in h["threads"]]
            lines.append("--- approvals")
            lines += [f"  - {x}" for x in r["approvals"]]
        emit(r, False, "\n".join(lines))
    sys.exit(1 if r["errors"] else 0)


def split_input(spec):
    """A draft, or {"draft": ..., "projects": [...]} (the canvas sends the agent's list_projects)."""
    raw = read_input(spec)
    if isinstance(raw, dict) and "draft" in raw and "team" not in raw:
        return raw["draft"], C.normalize_projects(raw.get("projects") or [])
    return raw, None


def cmd_draft_write(a):
    raw, projects = split_input(a.draft)
    d = D.normalize(raw)
    if a.folder:
        d["team"]["folder"] = os.path.abspath(os.path.expanduser(a.folder))
    errs, warns = D.validate(d)
    if errs and not a.allow_errors:
        emit({"ok": False, "errors": errs, "warnings": warns}, a.json, "\n".join(f"error: {e}" for e in errs))
        sys.exit(1)
    try:
        J.refuse_worktree(d["team"]["folder"])
    except RuntimeError as e:
        emit({"ok": False, "errors": [str(e)], "warnings": warns}, a.json, f"error: {e}")
        sys.exit(1)
    # app projects are a Copilot notion: a Pi draft finds only `<folder>/<repo>` checkouts (no data.db read)
    notes = C.fill_projects(d, [] if HD.host(d) == "pi" else projects if projects else C.app_projects())
    folder = d["team"]["folder"]
    p = draft_path(folder)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if PF.git_state(folder)["is_repo"]:
        PF.ignore_team(folder, d["team"].get("sharing", "personal"), HD.host(d))
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        f.write(D.draft_toml(d))
    os.replace(tmp, p)
    os.chmod(p, 0o600)
    emit({"ok": True, "path": p, "errors": errs, "warnings": warns + notes}, a.json,
         "\n".join([f"draft written: {p}"] + [f"note: {n}" for n in warns + notes]))


def cmd_apply(a):
    p = draft_path(a.folder)
    if not os.path.isfile(p):
        sys.exit(f"team: no draft at {p}; build one with the canvas or the wizard first")
    d = D.normalize(D.load(p))
    errs, warns = D.validate(d)
    if errs:
        emit({"ok": False, "errors": errs}, a.json, "\n".join(f"error: {e}" for e in errs))
        sys.exit(1)
    try:
        J.refuse_worktree(d["team"]["folder"])
    except RuntimeError as e:
        sys.exit(f"team: {e}")
    if not d["team"].get("git_init") and not PF.git_state(d["team"]["folder"])["is_repo"]:
        sys.exit("team: the folder is not a git repo and the draft does not ask for git init")
    local_path = os.path.join(d["team"]["folder"], ".team", "team.local.json")
    pi_paths = resolve_pi_paths(HD.host(d), HD.pi_flags(a), local_path)
    if pi_paths:
        guard_pi_apply(d, pi_paths, local_path)
    try:
        rep = S.apply(d, force=a.force, dry_run=a.dry_run, pi_paths=pi_paths,
                      capsule_cli=None if pi_paths else H.capsule_cli())
    except (RuntimeError, ValueError) as e:
        sys.exit(f"team: {e}")
    rep["warnings"] = warns + rep["warnings"]
    if pi_paths:
        rep["pi_paths"] = pi_paths
    if a.json:
        return emit(rep, True)
    verb = "would create" if a.dry_run else "created"
    lines = [f"{verb} {len(rep['created'])} file(s) under {rep['folder']}/.team"]
    if rep["overwritten"]:
        lines.append(f"{'would overwrite' if a.dry_run else 'overwrote'}: {', '.join(rep['overwritten'])}")
    if rep["kept"]:
        lines.append(f"kept (exists; --force to overwrite): {', '.join(rep['kept'][:12])}" + (" ..." if len(rep["kept"]) > 12 else ""))
    lines += [f"git: {g}" for g in rep["git"]]
    if pi_paths:
        lines.append(f"pi paths: {', '.join(f'{k} = {v}' for k, v in pi_paths.items())}")
    for c in rep.get("checks", []):
        lines.append(f"{'ok' if c['ok'] else 'FAIL'}: {c['cmd']}: {' / '.join(c['out'])}")
    if rep.get("owners") is not None:  # from the applied team.toml: the closing summary reports these
        lines += [f"owns ({n}): {', '.join(o) or '-'}" for n, o in rep["owners"].items()]
    lines.append(f"contracts: {', '.join(rep['contracts'])}" if rep.get("contracts") else "contracts: none")
    if rep.get("onboarding_assignment"):
        lines.append(f"supervisor onboarding assignment: {rep['onboarding_assignment']}")
    lines += [f"warn: {w}" for w in rep["warnings"]]
    emit(rep, False, "\n".join(lines))
    if any(not c["ok"] for c in rep.get("checks", [])):
        sys.exit(1)


def resolve_pi_paths(host, flags, local_path):
    """`paths.pi_*` to record for a Pi team (flag > what team.local.json already has > Pi's default), or None
    for a Copilot team. TEAM_PI_* overrides are for tests and one-off runs, so they are never recorded.
    A Pi team needs its member session dir; --pi-* flags need a Pi team."""
    if host != "pi":
        if HD.any_pi_flag(flags):
            sys.exit('team: --pi-agent-dir/--pi-session-dir/--pi-session-root need a team with host = "pi"')
        return None
    try:
        with open(local_path) as f:
            loc = json.load(f)
    except (OSError, ValueError):
        loc = {}
    p = HD.pi_paths(flags, loc, {k: v for k, v in os.environ.items() if not k.startswith("TEAM_PI_")})
    if not p["session_dir"]:
        sys.exit("team: a Pi team needs --pi-session-dir (its members' session dir; the Pi extension computes it)"
                 + ("; TEAM_PI_SESSION_DIR is a one-off override and is never recorded"
                    if os.environ.get("TEAM_PI_SESSION_DIR") else ""))
    return HD.to_record(p)


def guard_pi_apply(d, pi_paths, local_path):
    """A Pi team's session dir is set once: once a member is recorded, apply never moves it (their files would be
    orphaned; --force doesn't change that). A reused thread must come from outside the team's own session dir."""
    try:
        with open(local_path) as f:
            loc = json.load(f)
    except (OSError, ValueError):
        loc = {}
    new = pi_paths["pi_session_dir"]
    old = (loc.get("paths") or {}).get("pi_session_dir")
    if old and old != new and (loc.get("supervisor") or any((loc.get("seats") or {}).values())):
        sys.exit(f"team: this team's members live in {old}; apply won't move them to {new} (their session files "
                 "would be orphaned). A Pi team's session dir is set once, at create.")
    for s in d.get("seat") or []:
        r = s.get("reuse")
        if r and glob.glob(os.path.join(glob.escape(new), f"*_{r}.jsonl")):
            sys.exit(f"team: seat {s['name']}: the reused thread {r} is a member file in the team's own session dir "
                     f"{new}; reuse a thread from outside the team")


def cmd_harvest(a):
    sys.exit(H.team_py(a.folder, "harvest", a.action, *(["--model", a.model] if a.model else [])).returncode)


def cmd_kickoff(a):
    sys.exit(H.team_py(a.folder, "kickoff", a.name, *(["--assignment", a.assignment] if a.assignment else [])).returncode)


def cmd_record(a):
    r = H.team_py(a.folder, "staff", "supervisor", "--session", a.supervisor)
    if r.returncode:
        sys.exit(r.returncode)
    if a.context_project:
        sys.exit(H.team_py(a.folder, "context-project", a.context_project).returncode)


def cmd_share(a):
    try:
        rep = J.convert(a.folder, dry_run=a.dry_run)
    except RuntimeError as e:
        sys.exit(f"team: {e}")
    if a.json:
        return emit(rep, True)
    mv = rep["moved"]
    lines = [("would move" if a.dry_run else "moved") + " to team.local.json: "
             + (", ".join([*mv["team"], *(f"{s}.{k}" for s, kv in mv["seat"].items() for k in kv)]) or "nothing")]
    lines += [f"git: {g}" for g in rep["git"]]
    if rep["toolkit"]:
        lines.append(f"{'would refresh' if a.dry_run else 'refreshed'} toolkit in .team/bin: {', '.join(rep['toolkit'])}")
    if rep.get("kickoff"):
        lines.append(rep["kickoff"])
    if rep.get("hidden_seats"):
        hs = rep["hidden_seats"]
        fixes = sorted({(h["file"], h["line"]) for h in hs})
        lines.append(f"warn: a committed .gitignore hides seat folders {', '.join(h['seat'] for h in hs)}: add "
                     + "; ".join(f"`{line}` at the end of {f}" for f, line in fixes) + " in the share PR")
    if not a.dry_run:
        lines.append("next: python3 .team/bin/team.py share  (puts the shared files on a branch for a PR)")
        lines.append("note: teammates need capsule-team with join-time toolkit installation "
                     "(older releases expect a committed toolkit)")
    emit(rep, False, "\n".join(lines))


def cmd_join(a):
    projects = C.normalize_projects(read_input(a.projects)) if a.projects else None
    try:
        rep = J.join(a.folder, projects, force=a.force, dry_run=a.dry_run,
                     pi_paths_for=lambda host, loc_path: resolve_pi_paths(host, HD.pi_flags(a), loc_path))
    except RuntimeError as e:
        sys.exit(f"team: {e}")
    if a.json:
        return emit(rep, True)
    ctx = rep["context_project"]["pick"]
    lines = [f"team {rep['team']} at {rep['folder']}"]
    if rep.get("host") != "claude":  # Claude Code has no app projects
        lines.append(f"context project: {ctx['id'] + ' ' + (ctx.get('main_repo_path') or '') if ctx else 'none (create one)'}")
    for s, rp in rep["repo_paths"].items():
        lines.append(f"  {s}: " + ", ".join(f"{r} at {p}" for r, p in rp.items()))
    lines += [f"note: {n}" for n in rep["notes"]]
    if not a.dry_run:
        lines.append(f"created: {', '.join(rep['created']) or 'nothing new'}")
        lines += [f"git: {g}" for g in rep["git"]]
        for c in rep["checks"]:
            lines.append(f"{'ok' if c['ok'] else 'FAIL'}: {c['cmd']}: {' / '.join(c['out'])}")
        lines.append(f"supervisor onboarding assignment: {rep['onboarding_assignment']}")
    emit(rep, False, "\n".join(lines))
    if any(not c["ok"] for c in rep.get("checks", [])):
        sys.exit(1)
    if a.kickoff and not a.dry_run and rep.get("onboarding_assignment"):
        sys.stdout.write("--- kickoff\n")
        sys.stdout.flush()
        r = H.team_py(a.folder, "kickoff", "supervisor", "--assignment", rep["onboarding_assignment"])
        sys.stdout.write("--- end kickoff\n")
        sys.exit(r.returncode)


def cmd_git_init(a):
    try:
        print(f"git init done; whitelist {PF.git_init(os.path.abspath(a.folder), a.force)}")
    except RuntimeError as e:
        sys.exit(f"team: {e}")


def main():
    ap = argparse.ArgumentParser(prog="team_cli.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    top = ap.add_subparsers(dest="top", required=True)
    cr = top.add_parser("create", help="build a team").add_subparsers(dest="action", required=True)

    def pi_args(p):
        p.add_argument("--host", choices=HD.HOSTS, default=HD.DEFAULT_HOST)
        HD.add_pi_args(p)

    def sp(name, fn, folder=False, json_flag=True):
        p = cr.add_parser(name)
        if folder:
            p.add_argument("--folder", required=True)
        if json_flag:
            p.add_argument("--json", action="store_true")
        p.set_defaults(fn=fn)
        return p

    p = sp("preflight", cmd_preflight, True); p.add_argument("--name")
    p.add_argument("--host", choices=HD.HOSTS, default=HD.DEFAULT_HOST)
    p = sp("git-init", cmd_git_init, True, False); p.add_argument("--force", action="store_true")
    p = sp("sessions", cmd_sessions)
    p.add_argument("--query"); p.add_argument("--cwd-under"); p.add_argument("--limit", type=int, default=100)
    p.add_argument("--offset", type=int, default=0); p.add_argument("--exclude", action="append")
    p.add_argument("--no-archived", action="store_true")
    pi_args(p)
    p = sp("suggest", cmd_suggest); p.add_argument("--seat-json", required=True); p.add_argument("--limit", type=int, default=5)
    p.add_argument("--exclude", action="append")
    pi_args(p)
    p = sp("projects", cmd_projects); p.add_argument("--projects")
    p = sp("map", cmd_map, True); p.add_argument("--ref", action="append"); p.add_argument("--budget", type=int)
    pi_args(p)
    p = sp("propose", cmd_propose, True); p.add_argument("--projects"); p.add_argument("--profile", choices=D.PROFILES, default="dev")
    p.add_argument("--exclude", action="append"); p.add_argument("--ref", action="append")
    p.add_argument("--budget", type=int); p.add_argument("--presenter", action="store_true")
    pi_args(p)
    p = sp("estimate", cmd_estimate); p.add_argument("--session", action="append", required=True); p.add_argument("--model")
    p.add_argument("--host", choices=HD.HOSTS, default=HD.DEFAULT_HOST)
    p = sp("draft-show", cmd_draft_show, True)
    p = sp("draft-check", cmd_draft_check); p.add_argument("--draft", required=True); p.add_argument("--no-estimate", action="store_true")
    HD.add_pi_args(p)
    p = sp("draft-write", cmd_draft_write); p.add_argument("--folder"); p.add_argument("--draft", required=True)
    p.add_argument("--allow-errors", action="store_true")
    p = sp("apply", cmd_apply, True); p.add_argument("--dry-run", action="store_true"); p.add_argument("--force", action="store_true")
    HD.add_pi_args(p)
    p = sp("harvest", cmd_harvest, True, False); p.add_argument("action", choices=["start", "status"]); p.add_argument("--model")
    p = sp("kickoff", cmd_kickoff, True, False); p.add_argument("name"); p.add_argument("--assignment")
    p = sp("record", cmd_record, True, False); p.add_argument("--supervisor", required=True); p.add_argument("--context-project")
    p = sp("share", cmd_share, True); p.add_argument("--dry-run", action="store_true")
    p = sp("join", cmd_join, True); p.add_argument("--projects"); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--kickoff", action="store_true", help="also print the supervisor kickoff for the onboarding row")
    p.add_argument("--force", action="store_true")
    HD.add_pi_args(p)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
