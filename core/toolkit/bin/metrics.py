#!/usr/bin/env python3
"""metrics.py: team outcome ledger + scorecard (standard library only).

Outcomes, not tasks. The supervisor appends verified outcomes to .team/outcomes.jsonl; this tool
refreshes pending GitHub facts, snapshots AI usage, and writes .team/scorecard.md.

  metrics.py add --json '<obj>'          validate + append one outcome (id auto-assigned)
  metrics.py refresh                     update PR state / review-thread facts via `gh`
  metrics.py usage --local [--db PATH] [--state-dir DIR]
                                         snapshot cumulative AI credits of the team's sessions: each session's
                                         ~/.copilot/session-state/<id>/events.jsonl (session.usage_checkpoint
                                         totalNanoAiu / 1e9), else the local session store
                                         (assistant_usage_events.total_nano_aiu / 1e9)
  metrics.py usage --input usage.json    same, from a file: [{"session_id", "credits", "calls", "last_at"}]
                                         (host = pi: --local reads the members' Pi session files; "credits" is
                                         then the cost in USD, Pi's usage.cost, and the scorecard says so)
  metrics.py render                      write .team/scorecard.md
  metrics.py run [--local | --input F]   refresh + (usage) + render

Team sessions are the ids in team.local.json (supervisor, seats, reuse); a reused session counts only from
its reuse_since time, when it joined the team. Cloud session_usage and the local session store's
assistant_usage_events often have no rows for team sessions, so events.jsonl is read first. The scorecard
shows credits as unknown when there is no snapshot, or the last one is over USAGE_STALE_H hours old. It sums
only the team's current host's unit (rows from before a host switch are left out, and counted). The
supervisor's share of credits is
reported separately. Human interventions are counted from the team sessions' events.jsonl: ask_user and
exit_plan_mode calls (the human answers each) and messages the human typed into a team session.
Headline rows come from team.toml [metrics].headline_types. Copied as-is into every team.
"""
import argparse, json, os, re, statistics, subprocess, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

if sys.version_info < (3, 11) and not os.environ.get("TEAM_PY_REEXEC"):
    # an older python3 is first on PATH: rerun under an installed 3.11+ (tomllib) when there is one
    import shutil as _sh
    for _c in ("python3.14", "python3.13", "python3.12", "python3.11", "/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
        _p = _sh.which(_c)
        if _p and subprocess.run([_p, "-c", "import tomllib"], capture_output=True).returncode == 0:
            os.environ["TEAM_PY_REEXEC"] = "1"
            os.execv(_p, [_p, os.path.abspath(__file__), *sys.argv[1:]])
    sys.exit(f"{os.path.basename(__file__)} needs Python 3.11+ (tomllib); this is {sys.version.split()[0]}. "
             "Install one, e.g. brew install python@3.12.")

TEAM = Path(__file__).resolve().parent.parent
LEDGER = TEAM / "outcomes.jsonl"
SNAP = TEAM / "metrics" / "usage-snapshots.jsonl"
SCORE = TEAM / "scorecard.md"
BOARD = TEAM / "board.md"
INCIDENTS = TEAM / "incidents"
LOCAL = TEAM / "team.local.json"
SESSION_STORE = Path.home() / ".copilot" / "session-store.db"
SESSION_STATE = Path.home() / ".copilot" / "session-state"
USAGE_STALE_H = 48
ASK_TOOLS = {"ask_user", "exit_plan_mode", "AskUserQuestion", "ExitPlanMode"}

LABELS = {  # outcome type -> headline label. Which rows show is set in team.toml [metrics].headline_types
    "feature_delivered": "Features delivered (deployed + accepted)",
    "bug_found": "Bugs found (staging/prod)",
    "bug_resolved": "Bugs resolved (deployed + verified)",
    "incident_triaged": "Incidents triaged",
    "incident_mitigated": "Incidents mitigated",
    "pr_reviewed": "PRs reviewed",
    "request_fulfilled": "Service requests fulfilled",
    "maintenance_done": "Maintenance done (rotations, renewals, cleanups)",
    "access_granted": "Access granted (PIM / JIT / approvals)",
    "escaped_defect": "Escaped defects",
    "reopened": "Reopened",
    "expiry_missed": "Expiries missed (secret/cert expired before rotation)",
}
TYPES = set(LABELS)
DEFAULT_HEADLINES = ["feature_delivered", "bug_found", "bug_resolved", "incident_triaged",
                     "incident_mitigated", "pr_reviewed"]
STATUS = {"pending", "verified", "reverted"}
ENVS = {"dev", "staging", "stg", "prod", "corp", None}
EVIDENCE = {"gh", "jira", "incident", "request", "azure", "appinsights", "kusto",
            "slack", "kms", "pim"}
TIMINGS = {"opened_at", "localized_at", "mitigated_at", "resolved_at", "brief_at", "prod_at",
           "requested_at", "fulfilled_at", "granted_at", "due_at", "done_at", "target_at"}


def team_cfg():
    try:
        import tomllib
        return tomllib.loads((TEAM / "team.toml").read_text())
    except (ImportError, OSError):
        return {}
FIELDS = {"id", "type", "date", "env", "refs", "seats", "evidence", "timings", "status", "notes", "gh"}
PR_RE = re.compile(r"^([\w.-]+)/([\w.-]+)#(\d+)$")


def now():
    return datetime.now(timezone.utc)


def team_lock():
    """team.py's bookkeeping lock, held around every load-change-save of the ledger and snapshots."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from team import Lock
    return Lock()


def hd():
    """bin/hostdata.py through team.py's loader (a toolkit copy without it counts as Copilot)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from team import hd as team_hd
    return team_hd()


def host():
    try:
        cfg = team_cfg()
    except ValueError:  # a broken team.toml: `team.py check` reports it; usage stays as it was (Copilot)
        return "copilot"
    return hd().host(cfg)


def team_local():
    try:
        return json.loads(LOCAL.read_text())
    except (OSError, ValueError):
        return {}


def load(p):
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []


def save(p, rows):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows))
    os.replace(tmp, p)


def parse_ts(s):
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        d = datetime.fromisoformat(s[:10])
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def safe_ts(s):
    try:
        return parse_ts(s) if isinstance(s, str) else None
    except ValueError:
        return None


def validate(o, ids):
    e = []
    if not re.match(r"^O-\d{3,}$", o.get("id", "")):
        e.append("id must be O-nnn")
    if o.get("id") in ids:
        e.append("duplicate id")
    if o.get("type") not in TYPES:
        e.append(f"type not in {sorted(TYPES)}")
    if o.get("status") not in STATUS:
        e.append(f"status not in {sorted(STATUS)}")
    if o.get("env", None) not in ENVS:
        e.append(f"env must be one of {sorted(x for x in ENVS if x)} or null")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(o.get("date", ""))):
        e.append("date must be YYYY-MM-DD")
    if set(o) - FIELDS:
        e.append(f"unknown fields {sorted(set(o) - FIELDS)}")
    if not o.get("seats"):
        e.append("seats[] required (attribution: a team session produced the PR/review/triage)")
    ev = o.get("evidence") or []
    if o.get("status") == "verified" and not ev:
        e.append("verified outcome needs evidence[]")
    for x in ev:
        if x.get("type") not in EVIDENCE or not x.get("ref"):
            e.append(f"bad evidence {x!r}")
    if set(o.get("timings") or {}) - TIMINGS:
        e.append(f"unknown timings {sorted(set(o['timings']) - TIMINGS)}")
    for p in (o.get("refs") or {}).get("prs", []):
        if not PR_RE.match(p):
            e.append(f"pr ref '{p}' must be owner/repo#n")
    return e


def cmd_add(a):
    o = json.loads(Path(a.json[1:]).read_text() if a.json.startswith("@") else a.json)
    with team_lock():
        add_row(o)


def add_row(o):
    rows = load(LEDGER)
    if not o.get("id"):
        n = max([int(r["id"][2:]) for r in rows] or [0]) + 1
        o["id"] = f"O-{n:03d}"
    o.setdefault("status", "pending")
    o.setdefault("env", None)
    errs = validate(o, {r["id"] for r in rows})
    if errs:
        sys.exit("metrics: " + "; ".join(errs))
    rows.append(o)
    save(LEDGER, rows)
    print(f"added {o['id']} ({o['type']}, {o['status']})")


# ---------- refresh via gh ----------
def gh_json(args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[:200])
    return json.loads(r.stdout)


THREADS_Q = """query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n){
reviewThreads(first:100){nodes{isResolved isOutdated comments(first:20){nodes{author{login}
pullRequestReview{databaseId} body}}}}}}}"""


def refresh_review(o, owner, repo, num):
    rid = str((o.get("refs") or {}).get("review_id") or "")
    if not rid:
        return
    d = gh_json(["api", "graphql", "-f", f"query={THREADS_Q}", "-F", f"o={owner}", "-F", f"r={repo}", "-F", f"n={num}"])
    nodes = d["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    mine = [t for t in nodes if t["comments"]["nodes"]
            and str((t["comments"]["nodes"][0].get("pullRequestReview") or {}).get("databaseId")) == rid]
    addressed = [t for t in mine if t["isResolved"] or t["isOutdated"]]
    blockers = [t for t in mine if re.match(r"\s*(\*\*)?blocker", t["comments"]["nodes"][0]["body"], re.I)]
    replied = [t for t in mine if len(t["comments"]["nodes"]) > 1]
    o.setdefault("gh", {})["review"] = {
        "findings": len(mine), "addressed": len(addressed), "replied": len(replied),
        "blockers": len(blockers), "checked_at": now().isoformat(timespec="seconds")}


def cmd_refresh(a):
    rows = load(LEDGER)  # gh calls run unlocked on a copy; the results are merged under the lock
    changed = 0
    for o in rows:
        if o["status"] == "reverted":
            continue
        for ref in (o.get("refs") or {}).get("prs", []):
            owner, repo, num = PR_RE.match(ref).groups()
            try:
                pr = gh_json(["pr", "view", num, "-R", f"{owner}/{repo}", "--json", "state,mergedAt,mergeCommit,author"])
                o.setdefault("gh", {}).setdefault("prs", {})[ref] = {
                    "state": pr["state"], "merged_at": pr.get("mergedAt"),
                    "merge_commit": (pr.get("mergeCommit") or {}).get("oid"),
                    "author": (pr.get("author") or {}).get("login")}
                if o["type"] == "pr_reviewed":
                    refresh_review(o, owner, repo, num)
                changed += 1
            except Exception as e:  # keep going; report the miss
                print(f"warn: {o['id']} {ref}: {e}", file=sys.stderr)
    fresh = {o["id"]: o["gh"] for o in rows if "gh" in o}
    with team_lock():
        cur = load(LEDGER)
        for o in cur:
            if o["id"] in fresh:
                o["gh"] = fresh[o["id"]]
        save(LEDGER, cur)
    print(f"refreshed {changed} PR ref(s)")


# ---------- usage snapshots ----------
def team_sessions():
    """{session_id: role} from team.local.json: supervisor, seats (by seat name), reused sessions, and a claude
    member's earlier generations (members.<m>.previous_sessions), so a seat's usage sums across reseats."""
    try:
        loc = json.loads(LOCAL.read_text())
    except (OSError, ValueError):
        return {}
    out = {}
    if loc.get("supervisor"):
        out[loc["supervisor"]] = "supervisor"
    for seat, sid in (loc.get("seats") or {}).items():
        for x in (sid if isinstance(sid, list) else [sid]):
            if x:
                out.setdefault(x, seat)
    for seat, sid in (loc.get("reuse") or {}).items():
        if sid:
            out.setdefault(sid, seat)
    members = loc.get("members") if isinstance(loc.get("members"), dict) else {}
    for name, rec in members.items():
        prevs = rec.get("previous_sessions") if isinstance(rec, dict) else None
        for prev in prevs if isinstance(prevs, list) else []:
            if isinstance(prev, dict) and isinstance(prev.get("session_id"), str) and prev["session_id"]:
                out.setdefault(prev["session_id"], name)
    return out


def reuse_since():
    """{session_id: datetime} for reused sessions: when each joined the team (team.local.json reuse_since)."""
    try:
        loc = json.loads(LOCAL.read_text())
    except (OSError, ValueError):
        return {}
    return {sid: ts for sid, s in (loc.get("reuse_since") or {}).items() if (ts := safe_ts(s))}


def local_usage(db, ids, since=None):
    """Usage per session; a session in `since` counts only events from that time on."""
    if host() != "copilot":
        return []  # only Copilot has a session store: Pi and Claude Code usage come from the session files
    import sqlite3
    if not ids or not Path(db).exists():
        return []
    since = since or {}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        where, args = [], []
        for sid in ids:
            if sid in since:
                where.append("(session_id = ? AND created_at >= ?)")
                args += [sid, since[sid].strftime("%Y-%m-%dT%H:%M:%S")]
            else:
                where.append("session_id = ?")
                args.append(sid)
        q = ("SELECT session_id, COALESCE(SUM(total_nano_aiu), 0) / 1e9, COUNT(*), MAX(created_at) "
             f"FROM assistant_usage_events WHERE {' OR '.join(where)} GROUP BY session_id")
        rows = con.execute(q, args).fetchall()
    finally:
        con.close()
    return [{"session_id": r[0], "credits": float(r[1]), "calls": int(r[2]), "last_at": r[3]} for r in rows]


def events_usage(state_dir, ids, since=None):
    """Usage per session from session-state/<id>/events.jsonl: credits = the last session.usage_checkpoint
    totalNanoAiu (cumulative) minus the last one before `since` (a reused session's join time); calls =
    session.usage_record events from then on."""
    if host() == "pi":
        return pi_usage_rows(ids)
    if host() == "claude":
        return claude_usage_rows(ids, since)
    since, out = since or {}, []
    for sid in ids:
        p = Path(state_dir) / sid / "events.jsonl"
        if not p.is_file():
            continue
        start, base, last, calls, last_at = since.get(sid), 0, None, 0, None
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"session.usage_' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                ts = safe_ts(e.get("timestamp"))
                if e.get("type") == "session.usage_checkpoint":
                    n = (e.get("data") or {}).get("totalNanoAiu")
                    if not isinstance(n, (int, float)):
                        continue
                    if start and ts and ts < start:
                        base = n
                    last = n
                elif e.get("type") == "session.usage_record" and not (start and ts and ts < start):
                    calls += 1
                    last_at = e.get("timestamp") or last_at
        if last is not None:
            out.append({"session_id": sid, "credits": max(last - base, 0) / 1e9, "calls": calls, "last_at": last_at})
    return out


def pi_usage_rows(ids):
    """Usage of the team's Pi sessions from their files (Pi's getSessionStats sum, all branches): credits is
    the cost in USD, calls the assistant messages. An adopted seat counts from when it joined (contract
    ext--core §1.8); an adopted thread's original id is skipped (its history is in the seat's own file)."""
    loc = team_local()
    paths, members, joined = hd().pi_paths(local=loc), hd().pi_members(loc), hd().pi_joined(loc)
    out = []
    for sid in ids:
        f = hd().pi_member_file(paths, sid) if sid in members else None
        if f:
            u = hd().pi_usage(hd().pi_read(f)[1], joined.get(sid))
            out.append({"session_id": sid, "credits": u["cost"], "calls": u["calls"], "last_at": u["last_at"]})
    return out


def claude_usage_rows(ids, since=None):
    """Usage of the team's Claude Code sessions (earlier generations included) from their transcripts, subagents
    counted once: credits holds tokens, input + cache write + output; cache reads are in tokens.cache_read. A reused
    session counts only from when it joined the team (`since`)."""
    out, since = [], since or {}
    for sid in ids:
        f = hd().claude_find_file(sid)
        if f:
            u = hd().claude_usage(hd().claude_read(f), [hd().claude_read(x) for x in hd().claude_subagent_files(f)],
                                  since.get(sid), sid=sid)
            out.append({"session_id": sid, "credits": u["tokens"]["total"], "calls": u["calls"], "last_at": u["last_at"],
                        "tokens": u["tokens"], "compactions": u["compactions"]})
    return out


def cmd_usage(a):
    roles, pi, claude = team_sessions(), host() == "pi", host() == "claude"
    if getattr(a, "local", False):
        ids, since = sorted(roles), reuse_since()
        data = events_usage(getattr(a, "state_dir", None) or SESSION_STATE, ids, since)
        have = {r["session_id"] for r in data}
        data += local_usage(a.db or SESSION_STORE, [s for s in ids if s not in have], since)
        if not data:
            print(f"metrics: no usage found for {len(ids)} team session(s) in events.jsonl or the session store; "
                  "the scorecard shows credits as unknown", file=sys.stderr)
    elif getattr(a, "input", None):
        data = json.loads(Path(a.input).read_text())
    else:
        sys.exit("metrics: usage needs --local or --input FILE")
    at = now().isoformat(timespec="seconds")
    with team_lock():
        snaps = load(SNAP)
        for r in data:
            snaps.append({"at": at, "session_id": r["session_id"], "credits": float(r["credits"]),
                          "calls": int(r.get("calls", 0)), "last_at": r.get("last_at"),
                          "role": roles.get(r["session_id"], r.get("role")), **({"unit": "usd"} if pi else {}),
                          **({"unit": "tokens", "tokens": r.get("tokens"), "compactions": r.get("compactions", 0)}
                             if claude else {})})
        save(SNAP, snaps)
    sup = sum(float(r["credits"]) for r in data if roles.get(r["session_id"]) == "supervisor")
    dp, unit = (2, "USD") if pi else (0, "tokens") if claude else (1, "credits")
    print(f"snapshot {at}: {len(data)} session(s), {sum(float(r['credits']) for r in data):.{dp}f} {unit} cumulative"
          f" (supervisor {sup:.{dp}f})")


SNAP_UNIT = {"copilot": None, "pi": "usd", "claude": "tokens"}  # a snapshot's unit per host (none: AI credits)


def credits_between(snaps, start, end, only=None):
    """Sum over sessions of (latest cumulative <= end) - (latest cumulative <= start; 0 if none).
    `only`: restrict to these session ids."""
    by = {}
    for s in snaps:
        if only is not None and s["session_id"] not in only:
            continue
        by.setdefault(s["session_id"], []).append(s)
    total = 0.0
    for rows in by.values():
        rows.sort(key=lambda s: s["at"])
        upto = lambda t: max([s["credits"] for s in rows if parse_ts(s["at"]) <= t] or [0.0])
        total += max(0.0, upto(end) - upto(start))
    return total


# ---------- human interventions ----------
def human_interventions(state_dir=None):
    """Count what the human had to do in team sessions: answer ask_user / approve plans
    (tool.execution_start of ASK_TOOLS) and type messages (user.message without an agent `source`,
    not a cross-session message, not the session's first message, which is its kickoff). A reused session
    counts only events from when it joined the team; its team kickoff arrives as a cross-session message."""
    if host() == "pi":
        return pi_human_interventions()
    if host() == "claude":
        return claude_human_interventions()
    root = Path(state_dir) if state_dir else SESSION_STATE
    asks = plans = typed = 0
    seen = 0
    joined = reuse_since()
    for sid in team_sessions():
        ev = root / sid / "events.jsonl"
        if not ev.exists():
            continue
        seen += 1
        since = joined.get(sid)
        first = since is None
        with open(ev, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"tool.execution_start"' not in line and '"user.message"' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if since and (safe_ts(e.get("timestamp")) or since) < since:
                    continue
                d = e.get("data") or {}
                if e.get("type") == "tool.execution_start" and d.get("toolName") in ASK_TOOLS:
                    if "plan" in d["toolName"].lower():
                        plans += 1
                    else:
                        asks += 1
                elif e.get("type") == "user.message":
                    if first:
                        first = False
                        continue
                    text = (d.get("transformedContent") or "") + (d.get("content") or "")
                    if d.get("source") or "cross_session_message" in text:
                        continue
                    typed += 1
    return asks + plans + typed, f"asks {asks}, plan approvals {plans}, typed messages {typed} ({seen} session(s) read)"


def pi_human_interventions():
    """human_interventions for Pi teams: ask_human calls (the human answers each) and user messages, which the
    human typed (team mail is custom_message). An adopted seat counts from when it joined."""
    loc = team_local()
    paths, joined = hd().pi_paths(local=loc), hd().pi_joined(loc)
    asks = typed = seen = 0
    for sid in hd().pi_members(loc):
        f = hd().pi_member_file(paths, sid)
        if not f:
            continue
        seen += 1
        h = hd().pi_human_input(hd().pi_read(f)[1], joined.get(sid))
        asks, typed = asks + h["asks"], typed + h["typed"]
    return asks + typed, f"ask_human answers {asks}, typed messages {typed} ({seen} session(s) read)"


def claude_human_interventions():
    """human_interventions for claude teams: AskUserQuestion answers and what the human typed (origin human, or a
    slash command), minus the prompts the team injected (the marker line, contract L4/A8)."""
    asks = typed = seen = 0
    joined = reuse_since()
    for sid in team_sessions():
        f = hd().claude_find_file(sid)
        if not f:
            continue
        seen += 1
        h = hd().claude_human_input(hd().claude_read(f), joined.get(sid), sid=sid)
        asks, typed = asks + h["asks"], typed + h["typed"]
    return asks + typed, f"AskUserQuestion answers {asks}, typed messages {typed} ({seen} session(s) read)"


# ---------- render ----------
def hours(a, b):
    a, b = parse_ts(a), parse_ts(b)
    return (b - a).total_seconds() / 3600 if a and b else None


def fmt_h(v):
    return "n/a" if v is None else (f"{v:.1f} h" if v < 48 else f"{v / 24:.1f} d")


def med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def session_generations():
    """{session_id: generation} of claude members: current sessions and members.<m>.previous_sessions (a session a
    repair replaced keeps its generation, so it is no new one)."""
    try:
        members = json.loads(LOCAL.read_text()).get("members") or {}
    except (OSError, ValueError, AttributeError):
        return {}
    out = {}
    for rec in members.values() if isinstance(members, dict) else []:
        if not isinstance(rec, dict):
            continue
        for p in [rec, *(rec.get("previous_sessions") if isinstance(rec.get("previous_sessions"), list) else [])]:
            if isinstance(p, dict) and isinstance(p.get("session_id"), str) and isinstance(p.get("generation"), int):
                out[p["session_id"]] = p["generation"]
    return out


def by_member(snaps, gens=None):
    """claude: tokens per member, summed over its generations (members.<m>.previous_sessions) from each session's
    latest snapshot; cache reads apart, compactions estimated in (contract A8). `gens`: session_generations()."""
    gens = gens or {}
    last = {}
    for x in snaps:
        if x.get("session_id") and (x["session_id"] not in last or x["at"] >= last[x["session_id"]]["at"]):
            last[x["session_id"]] = x
    rows = {}
    for x in last.values():
        r = rows.setdefault(x.get("role") or "?", {"gens": set(), "tokens": 0.0, "read": 0, "calls": 0, "compactions": 0})
        r["gens"].add(gens.get(x["session_id"], x["session_id"]))
        r["tokens"] += x.get("credits") or 0
        r["read"] += ((x.get("tokens") or {}).get("cache_read") or 0)
        r["calls"] += x.get("calls") or 0
        r["compactions"] += x.get("compactions") or 0
    if not rows:
        return []
    order = sorted(rows, key=lambda m: (m != "supervisor", -rows[m]["tokens"], m))
    return ["", "### Tokens by member (all generations)",
            "| member | generations | tokens | cache reads | calls | compactions |", "|---|---|---|---|---|---|"] + \
        [f"| {m} | {len(rows[m]['gens'])} | {rows[m]['tokens']:.0f} | {rows[m]['read']} | {rows[m]['calls']} | "
         f"{rows[m]['compactions']} |" for m in order]


def cmd_render(a):
    rows = load(LEDGER)
    snaps, unit = load(SNAP), SNAP_UNIT.get(host())
    other = sum(1 for s in snaps if s.get("unit") != unit)  # from before a host switch: another unit, never summed
    snaps = [s for s in snaps if s.get("unit") == unit]
    t = now()
    wk, pwk = t - timedelta(days=7), t - timedelta(days=14)
    ver = [o for o in rows if o["status"] == "verified"]

    def count(pred, since=None, until=None):
        return sum(1 for o in ver if pred(o)
                   and (since is None or parse_ts(o["date"]) >= since)
                   and (until is None or parse_ts(o["date"]) < until))

    cfg = team_cfg()
    team_name = (cfg.get("team") or {}).get("name", "team")
    head_types = (cfg.get("metrics") or {}).get("headline_types") or DEFAULT_HEADLINES
    def is_type(ty):
        if ty == "bug_found":
            return lambda o: o["type"] == ty and o.get("env") in ("staging", "stg", "prod")
        return lambda o: o["type"] == ty
    heads = [(LABELS[ty], is_type(ty)) for ty in head_types if ty in LABELS]
    tm = lambda o, k: (o.get("timings") or {}).get(k)
    reqs = [o for o in ver if o["type"] == "request_fulfilled"]
    t_fulfil = med([hours(tm(o, "requested_at"), tm(o, "fulfilled_at")) for o in reqs])
    in_target = [o for o in reqs if tm(o, "target_at") and tm(o, "fulfilled_at")]
    on_time = sum(1 for o in in_target if parse_ts(tm(o, "fulfilled_at")) <= parse_ts(tm(o, "target_at")))
    maint = [o for o in ver if o["type"] == "maintenance_done" and tm(o, "due_at") and tm(o, "done_at")]
    before_due = sum(1 for o in maint if parse_ts(tm(o, "done_at")) <= parse_ts(tm(o, "due_at")))
    missed = sum(1 for o in ver if o["type"] == "expiry_missed")
    acc = [o for o in ver if o["type"] == "access_granted"]
    t_grant = med([hours(tm(o, "requested_at"), tm(o, "granted_at")) for o in acc])
    feats = [o for o in ver if o["type"] == "feature_delivered"]
    lead = med([hours((o.get("timings") or {}).get("brief_at"), (o.get("timings") or {}).get("prod_at")) for o in feats])
    inc = [o for o in ver if o["type"] in ("incident_triaged", "incident_mitigated")]
    narrow = med([hours((o.get("timings") or {}).get("opened_at"), (o.get("timings") or {}).get("localized_at")) for o in inc])
    mitig = med([hours((o.get("timings") or {}).get("opened_at"), (o.get("timings") or {}).get("mitigated_at")) for o in inc])
    escaped = sum(1 for o in ver if o["type"] == "escaped_defect")
    resolved = sum(1 for o in ver if o["type"] == "bug_resolved")
    reopened = sum(1 for o in ver if o["type"] == "reopened")
    revs = [o["gh"]["review"] for o in ver if o["type"] == "pr_reviewed" and (o.get("gh") or {}).get("review")]
    f_tot = sum(r["findings"] for r in revs)
    f_addr = sum(r["addressed"] for r in revs)
    blockers = sum(r["blockers"] for r in revs)
    abandoned = sum(1 for o in rows if o["type"] in ("feature_delivered", "bug_resolved")
                    for p in ((o.get("gh") or {}).get("prs") or {}).values()
                    if p["state"] == "CLOSED" and not p.get("merged_at"))
    hi, hi_src = human_interventions()
    n_out = len(ver)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    cred_all = credits_between(snaps, epoch, t)
    cred_wk = credits_between(snaps, wk, t)
    sup_ids = {sid for sid, role in team_sessions().items() if role == "supervisor"} | \
              {x["session_id"] for x in snaps if x.get("role") == "supervisor"}
    cred_sup = credits_between(snaps, epoch, t, only=sup_ids)
    first_snap = min((s["at"] for s in snaps), default=None)
    last_snap = max((parse_ts(s["at"]) for s in snaps), default=None)
    per = lambda x: "n/a (no verified outcomes)" if not n_out else f"{x / n_out:.1f}"
    stale = None
    if last_snap is None:
        stale = "unknown (no usage snapshot; run `metrics.py usage --local`)"
    elif t - last_snap > timedelta(hours=USAGE_STALE_H):
        stale = (f"unknown (last usage snapshot {last_snap.strftime('%Y-%m-%d')}, over {USAGE_STALE_H} h old; "
                 "run `metrics.py usage --local`)")
    if stale:
        cr = lambda x: stale
        per_cr = lambda x: stale
        share = stale
    else:
        dp = 2 if host() == "pi" else 0 if host() == "claude" else 1  # Pi: USD; Claude Code: tokens; Copilot: AI credits
        cr = lambda x: f"{x:.{dp}f}"
        per_cr = per if dp == 1 else (lambda x: "n/a (no verified outcomes)" if not n_out else f"{x / n_out:.{dp}f}")
        share = 'n/a' if not cred_all else f'{cred_sup:.{dp}f} ({cred_sup / cred_all:.0%})'

    L = [f"# Team scorecard: {team_name}",
         f"> Generated by `.team/bin/metrics.py render` at {t.strftime('%Y-%m-%d %H:%M UTC')}. "
         f"Source of truth: `outcomes.jsonl` (verified outcomes only). Tasks and messages are diagnostics "
         f"in the board's Experiment log, not outcomes.", "",
         "## Headline (verified outcomes)",
         "| outcome | all time | last 7 d | prior 7 d | change |", "|---|---|---|---|---|"]
    for name, pred in heads:
        a7, p7 = count(pred, wk), count(pred, pwk, wk)
        L.append(f"| {name} | {count(pred)} | {a7} | {p7} | {a7 - p7:+d} |")
    pend = [o for o in rows if o["status"] == "pending"]
    L += ["", f"Pending (not counted): {len(pend)}" + (" (" + ", ".join(f"{o['id']} {o['type']}" for o in pend) + ")" if pend else ""), "",
          "## Counter-metrics",
          "| metric | value | note |", "|---|---|---|",
          f"| Lead time brief → prod (median) | {fmt_h(lead)} | {len(feats)} feature(s) |",
          f"| Time to fulfil a request (median) | {fmt_h(t_fulfil)} | {len(reqs)} request(s); requested → fulfilled |",
          f"| Requests within time target | {'n/a' if not in_target else f'{on_time}/{len(in_target)} ({on_time / len(in_target):.0%})'} | fulfilled_at <= target_at |",
          f"| Maintenance done before due | {'n/a' if not maint else f'{before_due}/{len(maint)} ({before_due / len(maint):.0%})'} | done_at <= due_at (expiry) |",
          f"| Expiries missed | {missed} | secret/cert expired before rotation |",
          f"| Time to grant access (median) | {fmt_h(t_grant)} | {len(acc)} grant(s); requested → granted |",
          f"| Time to narrow an incident (median) | {fmt_h(narrow)} | opened → localized |",
          f"| Time to mitigate (median) | {fmt_h(mitig)} | opened → mitigated |",
          f"| Escaped defects | {escaped} | prod bugs rooted in a team-merged PR |",
          f"| Reopen rate | {'n/a' if not resolved else f'{reopened / resolved:.0%}'} | reopened / bugs resolved |",
          f"| Review findings addressed | {'n/a' if not f_tot else f'{f_addr}/{f_tot} ({f_addr / f_tot:.0%})'} | thread resolved or code changed under it |",
          f"| Blockers caught in review | {blockers} | |",
          f"| Abandoned PRs | {abandoned} | team PRs closed unmerged (any status: abandoned work is rarely verified) |",
          "", "## Cost",
          "| metric | value | note |", "|---|---|---|",
          f"| Human interventions | {hi} | {hi_src} |",
          f"| Human interventions per outcome | {per(hi)} | |",
          f"| AI credits (tracked, cumulative) | {cr(cred_all)} | since first snapshot {first_snap or 'n/a'}; team sessions only"
          + (f"; {other} snapshot row(s) in another unit left out (a host switch)" if other else "") + " |",
          f"| AI credits last 7 d | {cr(cred_wk)} | difference between snapshots |",
          f"| Supervisor share of credits | {share} | bookkeeping and routing cost |",
          f"| AI credits per outcome | {per_cr(cred_all)} | includes setup/experiments until outcomes accrue |",
          *(by_member(snaps, session_generations()) if host() == "claude" and not stale else []),
          "", "## Ledger",
          "| id | type | status | date | refs | evidence |", "|---|---|---|---|---|---|"]
    for o in rows:
        refs = o.get("refs") or {}
        r = ", ".join([*refs.get("prs", []), *refs.get("jira", []), *(x for x in [refs.get("incident"), refs.get("feature"), refs.get("request")] if x)])
        ev = ", ".join(f"{x['type']}:{x['ref']}" for x in o.get("evidence") or [])
        rv = (o.get("gh") or {}).get("review")
        extra = f"; findings addressed {rv['addressed']}/{rv['findings']}" if rv else ""
        L.append(f"| {o['id']} | {o['type']} | {o['status']} | {o['date']} | {r} | {ev}{extra} |")
    if host() == "pi":  # the cost unit: USD (Pi's usage.cost), not Copilot AI credits
        L = [l.replace("AI credits", "Cost, USD").replace("share of credits", "share of cost") for l in L]
    if host() == "claude":  # tokens (input + cache write + output): a subscription and Bedrock share no currency
        L = [l.replace("AI credits", "Tokens").replace("share of credits", "share of tokens") for l in L]
    SCORE.write_text("\n".join(L) + "\n")
    print(f"wrote {SCORE.relative_to(TEAM.parent)} ({len(rows)} outcome(s), {n_out} verified)")


def cmd_run(a):
    cmd_refresh(a)
    if a.input or a.local:
        cmd_usage(a)
    cmd_render(a)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add"); p.add_argument("--json", required=True); p.set_defaults(fn=cmd_add)
    p = sub.add_parser("refresh"); p.set_defaults(fn=cmd_refresh)
    for name, fn in (("usage", cmd_usage), ("run", cmd_run)):
        p = sub.add_parser(name)
        g = p.add_mutually_exclusive_group(required=name == "usage")
        g.add_argument("--input", help="usage.json")
        g.add_argument("--local", action="store_true", help="read the local session store")
        p.add_argument("--db", help=f"session store (default {SESSION_STORE})")
        p.add_argument("--state-dir", help=f"session state root (default {SESSION_STATE})")
        p.set_defaults(fn=fn)
    p = sub.add_parser("render"); p.set_defaults(fn=cmd_render)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
