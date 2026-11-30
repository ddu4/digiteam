#!/usr/bin/env python3
"""A stand-in for the `claude` binary in unit tests: the background-session verbs over a JSON state file.

State file (FAKE_CLAUDE_STATE): {"version": "2.1.332", "rows": [...], "calls": [...], "agents_fail": false,
"daemon_pid": null}. Every call records its argv and the **names** of its environment.

With CLAUDE_CONFIG_DIR set, a launch writes a transcript (`projects/<slug>/<sid>.jsonl`). A flagless
`--bg --resume <sid> <prompt>` wakes that session's stopped job (2.1.332); with `/compact` as the prompt it appends
what 2.1.332 writes, per `compact`: "ok" (default), "error" (no boundary), or "hang" (nothing, and no inbox).
"""
import json
import os
import re
import secrets
import sys
from datetime import datetime, timezone


def transcript(sid):
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if not cfg:
        return None
    d = os.path.join(cfg, "projects", re.sub(r"[^A-Za-z0-9]", "-", os.getcwd()))
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{sid}.jsonl")


def append(sid, *entries):
    path = transcript(sid)
    if path:
        with open(path, "a") as f:
            for e in entries:
                f.write(json.dumps({"sessionId": sid, **e}) + "\n")


def turn(prompt):
    """A prompt and its answer, the answer stamped now (team compact's warm check reads it)."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return [{"type": "user", "timestamp": now, "message": {"role": "user", "content": prompt}},
            {"type": "assistant", "timestamp": now, "message": {"role": "assistant", "content": [
                {"type": "text", "text": "FAKE-OK"}]}}]


def compact_entries(prompt, mode):
    args = prompt[len("/compact"):].strip()
    cmd = {"type": "user", "message": {"role": "user", "content": (
        "<command-name>/compact</command-name>\n            <command-message>compact</command-message>\n"
        f"            <command-args>{args}</command-args>")}}
    if mode == "error":
        return [cmd, {"type": "user", "message": {"role": "user", "content":
                "<local-command-stdout>\x1b[31mError: Error during compaction: API error</local-command-stdout>"}}]
    return [{"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted",
             "compactMetadata": {"trigger": "manual", "preTokens": 151000, "postTokens": 4100}},
            {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": "This session is being "
                                                                   "continued from a previous conversation..."}},
            cmd, {"type": "user", "message": {"role": "user", "content":
                  "<local-command-stdout>\x1b[2mCompacted (ctrl+o to see full summary)\x1b[22m</local-command-stdout>"}}]


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"rows": [], "calls": []}


def save(path, st):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, path)


def main(argv):
    path = os.environ.get("FAKE_CLAUDE_STATE")
    if not path:
        print("fake claude: FAKE_CLAUDE_STATE not set (was it stripped?)", file=sys.stderr)
        return 9
    st = load(path)
    st.setdefault("calls", []).append({"argv": argv, "env_names": sorted(os.environ), "cwd": os.getcwd()})
    rows = st.setdefault("rows", [])
    find = lambda job: next((r for r in rows if r.get("id") == job), None)
    rc, out = 0, ""
    if argv[:1] == ["--version"]:
        out = f"{st.get('version', '2.1.332')} (Claude Code)"
    elif argv[:1] == ["agents"]:
        if st.get("agents_fail"):
            rc, out = 1, "control socket unreachable"
        else:
            out = json.dumps(rows if "--all" in argv else [r for r in rows if r.get("pid")])
    elif argv[:1] == ["--bg"] and st.get("bg_fails"):
        rc, out = 1, "fake claude: the launch failed"
    elif argv[:1] == ["--bg"] and st.get("untrusted"):  # 2.1.332's error in a folder without accepted trust
        rc, out = 1, (f"Workspace not trusted. Run `claude` in {os.getcwd()} once and accept the trust prompt, "
                      "then retry.")
    elif argv[:2] == ["--bg", "--resume"] and len(argv) == 4 and next(
            (r for r in rows if r.get("sessionId") == argv[2] and r.get("kind") == "background"), None):
        sid, prompt = argv[2], argv[3]  # no flags: wake the stopped job with its saved options (same ids)
        r = next(r for r in rows if r.get("sessionId") == sid and r.get("kind") == "background")
        if st.get("resume_copy"):
            job = secrets.token_hex(4)
            rows.append({**r, "id": job, "pid": 40000 + len(rows), "status": "idle", "state": "working",
                         "name": f"{r['name']} (2)"})
            out = f"backgrounded · {job} · {r['name']} (2)"
        else:
            mode = st.get("compact", "ok") if prompt.startswith("/compact") else "ok"
            r.update(pid=50000 + len(st["calls"]), status=None if mode == "hang" else "idle", state="working")
            if prompt.startswith("/compact") and mode != "hang":
                append(sid, *compact_entries(prompt, mode))
            elif not prompt.startswith("/compact"):
                append(sid, *turn(prompt))
            out = f"backgrounded · {r['id']} · {r['name']}"
            st.setdefault("resumed", []).append([r["id"], prompt])
    elif argv[:1] == ["--bg"]:
        name = argv[argv.index("--name") + 1] if "--name" in argv else "unnamed"
        taken = {r.get("name") for r in rows}
        final, n = name, 1
        while final in taken:
            n += 1
            final = f"{name} ({n})"
        if "--resume" in argv:
            sid = argv[argv.index("--resume") + 1]
            job = secrets.token_hex(4) if st.get("resume_copy") else sid[:8]  # resume_copy: Claude forks a copy
        else:
            job = secrets.token_hex(4)
            sid = f"{job}-0000-4000-8000-{secrets.token_hex(6)}"
        rows.append({"pid": 40000 + len(rows), "id": job, "cwd": os.getcwd(), "kind": "background",
                     "startedAt": 1764300000000 + len(rows), "sessionId": sid, "name": final, "status": "idle",
                     "state": "done"})
        append(sid, *turn(argv[-1]))
        out = f"backgrounded · {job} · {final}"
    elif argv[:1] in (["stop"], ["kill"], ["respawn"], ["rm"]):
        r = find(argv[1]) if len(argv) > 1 else None
        if not r:
            rc, out = 1, f"no background session {argv[1:2]}"
        elif argv[0] == "rm":
            rows.remove(r)
            out = f"removed {r['id']}"
        elif argv[0] == "respawn" and st.get("respawn_untrusted"):
            rc, out = 1, f"Workspace not trusted. Run `claude` in {r.get('cwd')} once and accept the trust prompt, then retry."
        elif argv[0] == "respawn":
            st.setdefault("respawned_live", []).append(r["id"]) if r.get("pid") else None
            if st.get("respawn_fails"):  # exits 0, but the job never comes up (a crash loop)
                r.update(pid=None, status=None, state="failed")
            else:
                r.update(pid=50000 + len(st["calls"]), status="idle")
            out = f"restarted {r['id']}"
        else:
            r.update(pid=None, status=None, state="stopped")
            out = f"stopped {r['id']}"
    elif argv[:2] == ["plugin", "list"]:
        out = json.dumps(st.get("plugins", []))
    elif argv[:2] == ["daemon", "status"]:
        pid = st.get("daemon_pid")
        out = f"pid:     {pid}\nversion: {st.get('version', '2.1.332')}" if pid else "not running"
    else:
        rc, out = 2, f"fake claude: unsupported {argv}"
    save(path, st)
    (sys.stdout if rc == 0 else sys.stderr).write(out + "\n")
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
