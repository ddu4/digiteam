#!/usr/bin/env python3
"""A stand-in for the cmux CLI in unit tests: the commands `team view`/`team watch` use, over a JSON state file.

State file (FAKE_CMUX_STATE): {"workspaces": [{"id", "title", "command", "layout", "group", "busy", "status": {},
"panes": []}], "groups": [{"id", "name", "anchor", "workspaces", "key"}], "notifications": [], "calls": [],
"fail": {<command>: <message>}, "deny": false, "selected": null, "list_lag": 0, "live_title": null}. Every call
records its argv and env names. Like cmux 0.65.2: `list-workspaces` shows a new workspace only after
`list_lag` more listings, and `title` is the live title (`live_title` when set) while `custom_title` is the --name.
"""
import json
import os
import sys
import uuid


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save(path, st):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, path)


def opt(argv, name, default=None):
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else default


def main(argv):
    path = os.environ.get("FAKE_CMUX_STATE")
    if not path:
        print("fake cmux: FAKE_CMUX_STATE not set", file=sys.stderr)
        return 9
    st = load(path)
    for k, v in (("workspaces", []), ("groups", []), ("notifications", []), ("calls", [])):
        st.setdefault(k, v)
    st["calls"].append({"argv": argv, "env_names": sorted(os.environ)})
    as_json = False
    notice = "" if os.environ.get("CMUX_QUIET") == "1" else \
        f"cmux: '{next((a for a in argv if not a.startswith('-') and a not in ('uuids', 'both')), '')}' is now an alias\n"
    while argv and argv[0] in ("--json", "--id-format"):
        as_json |= argv[0] == "--json"
        argv = argv[2:] if argv[0] == "--id-format" else argv[1:]
    cmd = argv[0] if argv else ""
    ws_by = lambda i: next((w for w in st["workspaces"] if w["id"] == i), None)
    rc, out = 0, ""
    if st.get("deny"):
        rc, out = 1, "Error: ERROR: Access denied - only processes started inside cmux can connect"
    elif cmd in (st.get("fail") or {}) or " ".join(argv[:2]) in (st.get("fail") or {}):
        fail = st["fail"]
        rc, out = 1, "Error: " + (fail[cmd] if cmd in fail else fail[" ".join(argv[:2])])
    elif cmd == "ping":
        out = "PONG"
    elif cmd == "list-workspaces":
        shown = []
        for w in st["workspaces"]:
            if w.get("hidden"):
                w["hidden"] -= 1
            else:
                shown.append(w)
        rows = [{"id": w["id"], "ref": f"workspace:{i + 1}",  # "unnamed": a tab whose live title is all it has
                 "title": w["title"] if w.get("unnamed") else (st.get("live_title") or w["title"]),
                 "custom_title": None if w.get("unnamed") else w["title"], "has_custom_title": not w.get("unnamed"),
                 "panes": [{"id": str(uuid.uuid4())}]} for i, w in enumerate(shown)]
        out = json.dumps({"window": {"id": "window-1", "workspaces": rows}}) if as_json else \
            "\n".join(f"workspace:{i + 1} {r['id']} {r['title']}" for i, r in enumerate(rows))
    elif cmd == "new-workspace":
        w = {"id": str(uuid.uuid4()).upper(), "title": opt(argv, "--name", "Terminal"), "cwd": opt(argv, "--cwd"),
             "command": opt(argv, "--command"), "layout": json.loads(opt(argv, "--layout", "null")),
             "group": opt(argv, "--group"), "description": opt(argv, "--description"), "status": {}, "panes": [],
             "hidden": st.get("list_lag", 0)}
        cmds = [s.get("command") for c in (w["layout"] or {}).get("children", []) for s in c["pane"]["surfaces"]] \
            if w["layout"] else [w["command"]]
        w["surfaces"] = [{"id": str(uuid.uuid4()).upper(), "pane": i, "command": c, "respawns": 0}
                         for i, c in enumerate(cmds)]
        st["workspaces"].append(w)
        g = next((g for g in st["groups"] if g["id"] == w["group"]), None)
        if g:
            g["workspaces"].append(w["id"])
        out = f"OK surface:{uuid.uuid4()} workspace:{len(st['workspaces'])}"  # a misleading UUID, as cmux may print
    elif cmd == "new-pane":
        w = ws_by(opt(argv, "--workspace"))
        if not w:
            rc, out = 1, "Error: workspace not found"
        else:
            w["panes"].append(opt(argv, "--command"))
            w.setdefault("surfaces", []).append({"id": str(uuid.uuid4()).upper(), "pane": len(w["surfaces"]),
                                                 "command": opt(argv, "--command"), "respawns": 0})
            out = "OK"
    elif cmd == "tree":
        target = opt(argv, "--workspace")
        wss = [{"id": w["id"], "title": w["title"], "panes": [
            {"id": f"pane-{s['pane']}", "index": s["pane"], "surfaces": [{"id": s["id"], "index": 0}]}
            for s in w.get("surfaces", [])]} for w in st["workspaces"] if not target or w["id"] == target]
        out = json.dumps({"windows": [{"id": "window-1", "workspaces": wss}]})
    elif cmd == "respawn-pane":
        w = ws_by(opt(argv, "--workspace"))
        sf = next((x for x in (w or {}).get("surfaces", []) if x["id"] == opt(argv, "--surface")), None)
        if not sf:
            rc, out = 1, "Error: surface not found"
        else:
            sf.update(command=opt(argv, "--command"), respawns=sf["respawns"] + 1)
            out = "OK"
    elif cmd == "close-workspace":
        w = ws_by(opt(argv, "--workspace"))
        if not w:
            rc, out = 1, "Error: workspace not found"
        elif w.get("busy") and "--force" not in argv:
            rc, out = 1, "Error: "  # cmux 0.65.2 says no more
        else:
            st["workspaces"].remove(w)
            for g in st["groups"]:
                if w["id"] in g["workspaces"]:
                    g["workspaces"].remove(w["id"])
                    if g["anchor"] == w["id"]:
                        g["anchor"] = g["workspaces"][0] if g["workspaces"] else None
            st["groups"] = [g for g in st["groups"] if g["workspaces"]]
            out = "OK"
    elif cmd in ("set-status", "clear-status"):
        w = ws_by(opt(argv, "--workspace"))
        if not w:
            rc, out = 1, "Error: workspace not found"
        elif cmd == "set-status":
            w["status"][argv[1]] = {"value": argv[2], "icon": opt(argv, "--icon"), "color": opt(argv, "--color")}
            out = "OK"
        else:
            w["status"].pop(argv[1], None)
            out = "OK"
    elif cmd == "notify":
        st["notifications"].append({"workspace": opt(argv, "--workspace"), "title": opt(argv, "--title"),
                                    "body": opt(argv, "--body"), "desktop": opt(argv, "--desktop", "true")})
        out = json.dumps({"id": str(uuid.uuid4())})
    elif cmd == "workspace-group":
        sub = argv[1] if len(argv) > 1 else ""
        shape = lambda g: {"id": g["id"], "name": g["name"], "anchor_workspace_id": g["anchor"],  # cmux 0.65.2
                           "member_workspace_ids": list(g["workspaces"]), "member_count": len(g["workspaces"]),
                           "idempotency_key": g.get("key")}
        if sub == "list":
            out = json.dumps({"groups": [shape(g) for g in st["groups"]], "window_id": "window-1"})
        elif sub == "create":
            key = opt(argv, "--idempotency-key")
            g = next((g for g in st["groups"] if key and g.get("key") == key), None)
            created = g is None
            if created:
                src = opt(argv, "--from")
                g = {"id": str(uuid.uuid4()).upper(), "name": opt(argv, "--name"), "key": key, "anchor": src,
                     "workspaces": [src] if src else []}
                st["groups"].append(g)
            out = json.dumps({"created": created, "group": shape(g)})
        elif sub in ("add", "set-anchor"):
            g = next((g for g in st["groups"] if g["id"] == opt(argv, "--group")), None)
            w = opt(argv, "--workspace")
            if not g or not ws_by(w):
                rc, out = 1, "Error: group or workspace not found"
            elif sub == "set-anchor" and w not in g["workspaces"]:
                rc, out = 1, "Error: workspace is not a member of the group"
            else:
                if w not in g["workspaces"]:
                    g["workspaces"].append(w)
                if sub == "set-anchor":
                    g["anchor"] = w
                out = "OK"
        else:
            rc, out = 2, f"fake cmux: unsupported workspace-group {sub}"
    elif cmd in ("select-workspace", "workspace-action"):
        st["selected"] = opt(argv, "--workspace") if cmd == "select-workspace" else st.get("selected")
        out = "OK"
    else:
        rc, out = 2, f"fake cmux: unsupported {argv}"
    save(path, st)
    sys.stderr.write(notice)
    (sys.stdout if rc == 0 else sys.stderr).write(out + "\n")
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
