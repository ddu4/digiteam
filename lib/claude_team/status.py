"""`team status --json`, schema version 1 (design §7.3): one document per call, built from
core's member records, `claude agents --json --all`, runtime's down and launch records, and core's board rows."""
import json

from . import launcher

SCHEMA = "claude-team/status"
VERSION = 1
STATES = ("working", "needs_input", "idle", "starting", "stopped", "down", "failed", "absent", "unknown")
PROBLEMS = ("not_staffed", "name_mismatch", "ids_mismatch", "duplicate_name", "foreground_copy",
            "down_record_but_running", "plugin_stale", "reseating",
            "compacting")
MEMBER_KEYS = ("member", "name", "role", "staffing", "staffed", "state", "waiting_for", "job_id", "session_id",
               "generation", "launched_at", "pid", "down", "problems", "claude")


def match(record, rows):
    """The member's background row: by recorded job id, else session id, else exact name (newest). Returns
    (row, how) with how in {"id", "session", "name", None}. Status only reports, so one key is enough."""
    job, sid, name = record.get("job_id"), record.get("session_id"), record.get("name")
    if job:
        row = launcher.by_id(rows, job)
        if row:
            return row, "id"
    if sid:
        row = launcher.by_session(rows, sid)
        if row:
            return row, "session"
    if name:
        named = launcher.named(rows, name)
        if named:
            return named[0], "name"
    return None, None


def member_state(row, down, source_ok=True):
    """The §1.3 table. A live process outranks a down record."""
    if not source_ok:
        return "unknown"
    if row is not None and row.live:
        return {"busy": "working", "waiting": "needs_input", "idle": "idle"}.get(row.status, "starting") \
            if row.status is not None else "starting"
    if down:
        return "down"
    if row is None:
        return "absent"
    if row.state == "working":
        return "starting"  # a fresh job; after 5 s without a process Claude reports it failed or blocked (design §7.3)
    if row.state == "failed":
        return "failed"
    return "stopped"


def member_entry(member, role, staffing, record, rows, *, down=None, launch=None, plugin_version=None,
                 source_ok=True, reseating=False, compacting=False):
    record = record or {}
    name, sid = record.get("name"), record.get("session_id")
    row, how = match(record, rows) if source_ok else (None, None)
    state = member_state(row, down, source_ok)
    problems = []
    if not sid:
        problems.append("not_staffed")
    if row is not None and how in ("id", "session") and name and row.name != name:
        problems.append("name_mismatch")
    if row is not None and how in ("id", "name") and sid and row.session_id != sid:
        problems.append("ids_mismatch")
    if name and source_ok and len(launcher.named(rows, name)) > 1:
        problems.append("duplicate_name")
    if sid and source_ok and launcher.by_session(rows, sid, kind="interactive"):
        problems.append("foreground_copy")  # attach clients aren't listed as rows (checked on 2.1.332)
    if down and row is not None and row.live:
        problems.append("down_record_but_running")
    if launch and plugin_version and launch.get("plugin_version") and launch["plugin_version"] != plugin_version:
        problems.append("plugin_stale")
    if reseating:
        problems.append("reseating")  # `team reseat` is running or was interrupted (runtime reseat/<m>.json)
    if compacting:
        problems.append("compacting")  # `team compact` is running (contract A8): stopped briefly, then working
    return {
        "member": member, "name": name, "role": role, "staffing": staffing, "staffed": bool(sid), "state": state,
        "waiting_for": row.waiting_for if row is not None and state == "needs_input" else None,
        "job_id": record.get("job_id"), "session_id": sid, "generation": record.get("generation"),
        "launched_at": record.get("launched_at"), "pid": row.pid if row is not None and row.live else None,
        "down": {"at": down.get("at"), "by": down.get("by")} if down else None, "problems": problems,
        "claude": row.raw() if row is not None else None,
    }


def orphans(records, rows, matched_ids):
    """Background rows that claim a member's name (exact or ` (N)`) or run under a member's earlier session,
    but match no member. `records` includes members no longer in team.toml (`in_team: false`)."""
    by_name = {r.get("name"): m for m, r in records.items() if r.get("name")}
    previous = {p.get("session_id"): m for m, r in records.items() for p in r.get("previous_sessions") or []}
    out = []
    for row in rows:
        if not row.background or row.id in matched_ids:
            continue
        if row.name in by_name:
            member, reason = by_name[row.name], "duplicate"
        elif launcher.collision_base(row.name) in by_name:
            member, reason = by_name[launcher.collision_base(row.name)], "collision"
        elif row.session_id in previous and row.live:
            member, reason = previous[row.session_id], "previous_generation"
        else:
            continue
        out.append({"id": row.id, "name": row.name, "member": member, "reason": reason, "state": row.state,
                    "status": row.status, "sessionId": row.session_id})
    return out


def build(team, records, rows, *, generated_at, source_ok=True, source_error=None, assignments=None,
          board_error=None, downs=None, launches=None, plugin_version=None, guard=None, reseats=None, compactions=None):
    downs, launches, records, reseats = downs or {}, launches or {}, records or {}, reseats or {}
    compactions = compactions or {}
    members, matched = [], set()
    for m in team.members():
        seat = team.seat(m)
        role, staffing = ("supervisor", "active") if m == "supervisor" else (seat.role, seat.staffing)
        entry = member_entry(m, role, staffing, records.get(m), rows if source_ok else [], down=downs.get(m),
                             launch=launches.get(m), plugin_version=plugin_version, source_ok=source_ok,
                             reseating=bool(reseats.get(m)), compacting=bool(compactions.get(m)))
        if entry["claude"]:
            matched.add(entry["claude"]["id"])
        members.append(entry)
    return {
        "schema": SCHEMA, "version": VERSION, "generated_at": generated_at, "team": team.name, "root": str(team.root),
        "source": {"ok": source_ok, "error": source_error, "board_error": board_error},
        "members": members,
        "orphans": orphans(records, rows, matched) if source_ok else [],
        "assignments": assignments,
        "guard": guard,
    }


def validate(doc):
    """Problems with a status document (consumers' and the fixture stub's check): [] when it is v1."""
    out = []
    if not isinstance(doc, dict):
        return ["not a JSON object"]
    if doc.get("schema") != SCHEMA or doc.get("version") != VERSION:
        return [f"schema/version is {doc.get('schema')!r}/{doc.get('version')!r}, not {SCHEMA!r}/{VERSION}"]
    for k in ("generated_at", "team", "root", "source", "members", "orphans", "assignments", "guard"):
        if k not in doc:
            out.append(f"missing key {k!r}")
    for m in doc.get("members") or []:
        missing = [k for k in MEMBER_KEYS if k not in m]
        if missing:
            out.append(f"member {m.get('member')!r} lacks {missing}")
        if m.get("state") not in STATES:
            out.append(f"member {m.get('member')!r} has unknown state {m.get('state')!r}")
    return out


def render_text(doc):
    """The human form (`team status`, `{{status}}` in templates). Not stable; use --json for scripts."""
    lines = [f"team {doc['team']} at {doc['root']}"]
    if not doc["source"]["ok"]:
        lines.append(f"  claude: {doc['source']['error']}")
    for m in doc["members"]:
        extra = [f"waiting: {m['waiting_for']}"] if m["waiting_for"] else []
        if m["down"]:
            extra.append(f"down since {m['down']['at']} by {m['down']['by']}")
        extra += m["problems"]
        lines.append(f"  {m['member']:<16} {m['state']:<12} {(m['job_id'] or '-'):<9} {m['name'] or '-'}"
                     + (f"  ({'; '.join(extra)})" if extra else ""))
    for o in doc["orphans"]:
        lines.append(f"  orphan {o['id']} {o['name']!r} ({o['reason']} of {o['member']}, {o['state']})")
    if doc["assignments"] is None:
        lines.append(f"board: unavailable ({doc['source']['board_error']})")
    else:
        lines.append(f"open assignments: {len(doc['assignments'])}")
        for a in doc["assignments"]:
            lines.append(f"  {a.get('id', '')} {a.get('seat', '')}: {str(a.get('summary', ''))[:80]} [{a.get('status', '')}]")
    if doc["guard"]:
        g = doc["guard"]
        lines.append(f"daemon: {g['daemon']}" + (f" (pid {g['pid']})" if g.get("pid") else "")
                     + (f"; terminal-control names: {', '.join(g['names'])}" if g.get("names") else ""))
    return "\n".join(lines)


def dumps(doc):
    return json.dumps(doc, indent=1, sort_keys=False)
