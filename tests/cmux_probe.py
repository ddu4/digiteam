#!/usr/bin/env python3
"""cmux probe for M2: the cmux behaviours `team view`/`team watch` rely on, checked in the human's cmux.

Run it in a cmux terminal from this checkout (Python 3.11+), with the human at the screen:

    python3 tests/cmux_probe.py                  # stages 1-5, about 5 minutes, ends by asking you to restart cmux
    python3 tests/cmux_probe.py --after-restart  # stage 6 after cmux is back, then cleans everything up
    python3 tests/cmux_probe.py --recheck        # about 3 minutes: the checks the first run (212731) couldn't reach
    python3 tests/cmux_probe.py --sweep          # only close what earlier probe runs left behind

Zero tokens: no model is called. It opens throwaway workspaces named `cmux-probe … · <stamp>` and a scratch team
`probe-<stamp>` (a temp root whose status comes from a fixture; any `claude` call it makes goes to an isolated
CLAUDE_CONFIG_DIR, never your own). It never types into, reads or closes any other workspace. Results go to
/tmp/cmux-probe-<stamp>/result.json (strings from your own workspaces are reduced to their length).
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "lib"), str(REPO / "tests")]
from claude_team import cmux as cm, config, launcher, status  # noqa: E402
from claude_team.errors import TeamError  # noqa: E402
from claude_team.launcher import Row  # noqa: E402

STATE = Path("/tmp/cmux-probe-state.json")
MARK = """#!/bin/sh
# $1 = label: record how this command was started, then wait a little and end.
M="$(dirname "$0")/mark-$1.txt"
{
  echo "argv0=$0"; echo "pid=$$"; echo "ppid=$PPID"; echo "pcomm=$(ps -o comm= -p $PPID)"
  echo "tty=$(tty)"; echo "shlvl=$SHLVL"; echo "at=$(date +%s)"
  echo "cmux_names=$(env | cut -d= -f1 | grep '^CMUX_' | sort | tr '\\n' ' ')"
  echo "claude_on_path=$(command -v claude)"
} >> "$M"
echo "cmux-probe $1: started"
sleep "${2:-3}"
echo "cmux-probe $1: done"
"""


def shape(v):
    """JSON structure without the human's own strings: UUIDs, refs and probe names stay, other strings become
    their length."""
    if isinstance(v, dict):
        return {k: shape(x) for k, x in v.items()}
    if isinstance(v, list):
        return [shape(x) for x in v[:3]] + ([f"... {len(v) - 3} more"] if len(v) > 3 else [])
    if isinstance(v, str) and not (cm.UUID_RE.match(v) or re.match(r"^[a-z_]+:\d+$", v) or "probe" in v):
        return f"<str {len(v)}>"
    return v


class Probe:
    def __init__(self, base, stamp):
        self.base, self.stamp = base, stamp
        self.cmux = cm.Cmux()
        self.results, self.created = [], []
        self.base.mkdir(parents=True, exist_ok=True)
        self.script = self.base / "mark.sh"
        self.script.write_text(MARK)
        self.script.chmod(0o755)
        old = self.base / "result.json"
        if old.exists():
            self.results = json.loads(old.read_text()).get("results", [])

    def log(self, stage, verdict, **data):
        self.results.append({"stage": stage, "verdict": verdict, "at": time.time(), **data})
        print(f"{verdict:<5} {stage}: " + json.dumps({k: v for k, v in data.items() if k != "raw"})[:300], flush=True)
        (self.base / "result.json").write_text(json.dumps({"stamp": self.stamp, "results": self.results}, indent=1))

    def raw(self, *args, as_json=False, timeout=15):
        argv = [self.cmux.binary, *(["--json", "--id-format", "uuids"] if as_json else []), *args]
        p = subprocess.run(argv, env=self.cmux.env, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr.strip()

    def name(self, label):
        return f"cmux-probe {label} · {self.stamp}"

    def new_ws(self, label, command=None, layout=None):
        tabs = self.cmux.workspaces() or []
        name = self.name(label)
        uuid, _ = cm._new_tab(self.cmux, tabs, name, lambda: self.cmux.new_workspace(
            name, "cmux probe: safe to close", self.base, command=command, layout=layout))
        self.created.append(uuid)
        return uuid

    def listed(self, uuid):
        return any(t.uuid == uuid for t in self.cmux.workspaces() or [])

    def screen(self, uuid, lines=8):
        rc, out, err = self.raw("read-screen", "--workspace", uuid, "--lines", str(lines))
        return out[-600:] if rc == 0 else f"read-screen failed: {err}"

    def mark(self, label):
        p = self.base / f"mark-{label}.txt"
        return p.read_text() if p.exists() else None

    def ask(self, question):
        try:
            return input(f"\n>>> {question} [y/n] ").strip().lower().startswith("y")
        except EOFError:
            return None

    def pause(self, text):
        try:
            input(f"\n>>> {text}\n    Press Enter when done. ")
        except EOFError:
            pass

    def close_all(self):
        for u in self.created:
            try:
                if self.listed(u):
                    self.cmux.close(u)
            except TeamError as e:
                print(f"could not close {u}: {e}")
        self.created = []

    def stage(self, name, fn):
        try:
            fn()
        except Exception as e:  # a probe goes on: every stage is independent
            self.log(name, "FAIL", error=f"{type(e).__name__}: {e}")


# ---------- stage 1: environment and output shapes ----------

def s1(p):
    rc, out, err = p.raw("version")
    names = sorted(k for k in os.environ if k.startswith("CMUX_"))
    path_claude = subprocess.run(["sh", "-c", "command -v claude"], capture_output=True, text=True).stdout.strip()
    try:
        real = launcher.find_claude()
    except TeamError as e:
        real = str(e)
    p.log("1a environment", "INFO", cmux=out.strip() or err, cmux_names=names, claude_on_path=path_claude,
          path_claude_is_wrapper=bool(path_claude) and launcher._is_wrapper(path_claude), real_claude=real,
          caller_workspace=os.environ.get("CMUX_WORKSPACE_ID"))
    for label, args in (("list-workspaces", ("list-workspaces",)), ("workspace-group list", ("workspace-group", "list")),
                        ("identify", ("identify",)), ("tree", ("tree",))):
        rc, out, err = p.raw(*args, as_json=True)
        try:
            doc = json.loads(out)
        except ValueError:
            doc = None
        extra = {}
        if label == "list-workspaces":
            tabs = cm.tabs_from_json(doc)
            extra = {"parsed": len(tabs) if tabs is not None else None,
                     "finds_caller": any(t.uuid == os.environ.get("CMUX_WORKSPACE_ID") for t in tabs or [])}
        if label == "workspace-group list":
            gs = cm.groups_from_json(doc)
            extra = {"parsed": None if gs is None else [(g.uuid, g.anchor, len(g.workspaces)) for g in gs][:3]}
        p.log(f"1b shape {label}", "INFO" if rc == 0 and doc is not None else "FAIL", rc=rc, err=err[:200],
              shape=shape(doc) if doc is not None else out[:200], **extra)


# ---------- stage 2: commands, close, groups, pills, notifications, respawn, events, ancestry ----------

def s2_command(p):
    ev = subprocess.Popen([p.cmux.binary, "events", "--category", "workspace", "--category", "surface",
                           "--no-heartbeat", "--timeout", "40"], env=p.cmux.env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True)
    try:
        plain = p.new_ws("plain", command=f"{shlex.quote(str(p.script))} plain 3")
        execd = p.new_ws("exec", command=f"exec {shlex.quote(str(p.script))} exec 3")
        time.sleep(9)
        p.log("2a --command (plain)", "INFO", mark=p.mark("plain"), still_listed=p.listed(plain),
              screen=p.screen(plain))
        p.log("2b --command (exec)", "INFO", mark=p.mark("exec"), still_listed=p.listed(execd),
              screen=p.screen(execd) if p.listed(execd) else None)
        busy = p.new_ws("busy", command="sleep 600")
        rc, out, err = p.raw("close-workspace", "--workspace", busy)
        first = {"rc": rc, "out": out.strip()[:200], "err": err[:200]}
        rc2, out2, err2 = p.raw("close-workspace", "--workspace", busy, "--force") if p.listed(busy) else (None, "", "")
        p.log("2c close with a live process", "PASS" if not p.listed(busy) else "FAIL", plain=first,
              plain_refused=first["rc"] != 0, force={"rc": rc2, "err": err2[:200]}, closed=not p.listed(busy))
    finally:
        time.sleep(1)
        ev.terminate()
        try:
            out, _ = ev.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            ev.kill()
            out, _ = ev.communicate()
    names = []
    for line in out.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        names.append(next((d[k] for k in ("name", "event", "type") if isinstance(d.get(k), str)), "?"))
    p.log("2d events seen", "INFO", names=sorted(set(names)), sample=shape(json.loads(out.splitlines()[0]))
          if out.strip().startswith("{") else out[:200])


def s2_group(p):
    a, b = p.new_ws("group-a", command="sleep 600"), p.new_ws("group-b", command="sleep 600")
    key = f"cmux-probe-{p.stamp}"
    g1 = p.cmux.group_create(f"probe group {p.stamp}", p.base, a, key)
    rc, out, err = p.raw("workspace-group", "create", "--name", f"probe group {p.stamp}", "--cwd", str(p.base),
                         "--from", b, "--idempotency-key", key, as_json=True)
    g2 = cm.groups_from_json(json.loads(out)) if rc == 0 else None
    tabs = p.cmux.workspaces() or []
    name = p.name("group-c")
    uuid, _ = cm._new_tab(p.cmux, tabs, name, lambda: p.cmux.new_workspace(
        name, "cmux probe", p.base, command="sleep 600", group=g1))
    p.created.append(uuid)
    groups = {g.uuid: g for g in p.cmux.groups() or []}
    g = groups.get(g1)
    p.log("2e group create/idempotency", "PASS" if g1 and g else "FAIL", first=g1, again_shape=shape(json.loads(out))
          if rc == 0 else err, again_same=bool(g2) and g2[0].uuid == g1,
          members=None if not g else {"anchor_is_a": g.anchor == a, "has_b": b in g.workspaces,
                                      "has_c": uuid in g.workspaces, "n": len(g.workspaces)})
    try:
        if b not in (g.workspaces if g else []):
            p.cmux.group_add(g1, b)
        p.cmux.group_set_anchor(g1, b)
        g = {x.uuid: x for x in p.cmux.groups() or []}.get(g1)
        set_ok = bool(g) and g.anchor == b
        p.cmux.close(b)
        g = {x.uuid: x for x in p.cmux.groups() or []}.get(g1)
        p.log("2f set-anchor, close the anchor", "PASS" if set_ok and g else "FAIL", set_anchor_ok=set_ok,
              group_survives=bool(g), new_anchor=g.anchor if g else None)
    except TeamError as e:
        p.log("2f set-anchor, close the anchor", "FAIL", error=str(e))


def s2_pills(p):
    w = p.new_ws("pills", command="sleep 600")
    p.cmux.set_status(w, "seat", "working", "hammer", "#4C8DFF")
    rc, out, err = p.raw("list-status", "--workspace", w)
    rcj, outj, _ = p.raw("list-status", "--workspace", w, as_json=True)
    t0, errors = time.monotonic(), []
    for i in range(20):
        try:
            p.cmux.set_status(w, "seat", ["idle", "working"][i % 2], "hammer", "#4C8DFF")
        except TeamError as e:
            errors.append(str(e)[:120])
    dt = time.monotonic() - t0
    p.cmux.clear_status(w, "seat")
    rc2, out2, _ = p.raw("list-status", "--workspace", w)
    p.log("2g pills", "PASS" if "working" in out and not errors else "FAIL", list_status=out.strip()[:200],
          list_status_json=shape(json.loads(outj)) if rcj == 0 and outj.strip().startswith(("{", "[")) else None,
          twenty_calls_s=round(dt, 2), errors=errors[:3], after_clear=out2.strip()[:100])
    p.cmux.notify(w, f"cmux-probe {p.stamp}", "a banner (desktop true)")
    time.sleep(1)
    p.cmux.notify(w, f"cmux-probe {p.stamp}", "no banner (desktop false)", desktop=False)
    seen = p.ask("Did macOS notify you (a banner or a sound) for 'a banner' only, and does cmux's own Notifications "
                 "panel list 'no banner (desktop false)'?")
    p.log("2h notify --desktop", "PASS" if seen else "FAIL", human=seen)


def s2_respawn_and_ancestry(p):
    w = p.new_ws("respawn", command="sleep 600")
    rc, out, err = p.raw("respawn-pane", "--workspace", w, "--command", f"{shlex.quote(str(p.script))} respawn 600")
    time.sleep(4)
    p.log("2i respawn-pane on a busy surface", "INFO", rc=rc, err=err[:200], mark=p.mark("respawn"),
          screen=p.screen(w))
    out_file = p.base / "ancestry.txt"
    cmd = (f"env -i HOME=\"$HOME\" PATH=\"$PATH\" {shlex.quote(p.cmux.binary)} ping > {shlex.quote(str(out_file))} 2>&1;"
           f" echo rc=$? >> {shlex.quote(str(out_file))}; sleep 60")
    p.new_ws("ancestry", command=cmd)
    time.sleep(5)
    text = out_file.read_text() if out_file.exists() else None
    p.log("2j a cmux descendant with no CMUX_* env", "INFO", result=text)


# ---------- stages 3-5: the scratch team through team view / team watch ----------

SHIM = """#!{py}
# Probe-only shim: the status comes from a fixture; every other verb runs this checkout's plugin with an isolated
# CLAUDE_CONFIG_DIR, so no claude call touches the human's own config.
import os, sys
if sys.argv[1:3] == ["status", "--json"]:
    sys.stdout.write(open({fixture!r}).read())
    sys.exit(0)
os.environ["CLAUDE_CONFIG_DIR"] = {iso!r}
os.execv({py!r}, [{py!r}, {cli!r}, "--root", {root!r}, *sys.argv[1:]])
"""
STATES = {"supervisor": ("working", "idle", 1), "s1": ("working", "busy", 2), "s2": ("blocked", "waiting", 3),
          "s3": ("working", "idle", 4), "s4": ("stopped", None, None), "s5": ("stopped", None, None),
          "s6": ("failed", None, None), "s7": None}


def scratch_team(p):
    from support import make_team_root
    name = f"probe-{p.stamp}"
    root = make_team_root(p.base / "root", name=name, core=True,
                          seats=tuple((f"s{i}", "repo", "active") for i in range(1, 8)))
    team_py = lambda *a: subprocess.run([sys.executable, str(root / ".team" / "bin" / "team.py"), *a], cwd=root,
                                        capture_output=True, text=True, check=True).stdout
    for i, m in enumerate(STATES):
        job = f"{i + 1:x}" * 8
        team_py("staff", m, "--session", f"{job}-0000-4000-8000-{job}0000", "--job", job,
                "--launched-at", "2026-11-28T00:00:00Z")
    iso = p.base / "claude-config"
    iso.mkdir(exist_ok=True)
    (iso / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True, "projects": {
        str(root): {"hasTrustDialogAccepted": True}}}))
    fixture = root / ".team" / "probe-status.json"
    (root / ".team" / "bin" / "team").write_text(SHIM.format(py=sys.executable, fixture=str(fixture), iso=str(iso),
                                                             cli=str(REPO / "bin" / "team"), root=str(root)))
    (root / ".team" / "bin" / "team").chmod(0o755)
    write_fixture(root, STATES)
    return root, name


def write_fixture(root, states):
    team = config.load_team(root)
    recs = json.loads(subprocess.run([sys.executable, str(root / ".team" / "bin" / "team.py"), "member", "--json"],
                                     cwd=root, capture_output=True, text=True, check=True).stdout)["members"]
    rows = [Row(kind="background", id=r["job_id"], session_id=r["session_id"], name=r["name"], state=s[0],
                status=s[1], pid=s[2], started_at=1, waiting_for="cmux probe: s2 asks you something" if s[1] ==
                "waiting" else None) for m, r in recs.items() if (s := states.get(m))]
    doc = status.build(team, recs, rows, generated_at="2026-11-28T00:00:00Z", assignments=[],
                       downs={"s5": {"at": "2026-11-28T00:00:00Z", "by": "cmux-probe"}})
    next(e for e in doc["members"] if e["member"] == "s3")["problems"].append("compacting")
    tmp = root / ".team" / "probe-status.json.tmp"
    tmp.write_text(json.dumps(doc))
    os.replace(tmp, root / ".team" / "probe-status.json")


EXPECT = {"s1": "working", "s2": "needs input", "s3": "compacting", "s4": "asleep", "s5": "down", "s6": "failed",
          "s7": "not running"}


def pills_now(p, name):
    tabs = p.cmux.workspaces() or []
    got = {}
    for m in EXPECT:
        t = cm.find_tab(tabs, cm.tab_name(name, m))
        if t:
            rc, out, _ = p.raw("list-status", "--workspace", t.uuid)
            got[m] = next((lbl for lbl in sorted(set(EXPECT.values()) | {"idle", "unknown"}, key=len, reverse=True)
                           if lbl in out), out.strip()[:60])
        else:
            got[m] = None
    return got


def s3_view(p, root, name):
    out = Path(p.base / "view-open.txt")
    with out.open("w") as f:
        cm.view_open(root, cmux=p.cmux, out=f)
    time.sleep(8)
    got = pills_now(p, name)
    p.log("3a team view + watch pills", "PASS" if got == EXPECT else "FAIL", summary=out.read_text().strip(),
          pills=got, status_json=(cm.read_json(root / ".team" / "run" / "status.json") or {}).get("watch"))
    print("(cmux may have switched to the scratch team's anchor tab: come back to this tab to answer)")
    seen = p.ask(f"In the sidebar group '{name}': tabs s1..s7 with pills working, needs input, compacting, asleep, "
                 "down, failed, not running; a 'needs you' banner for s2; every tab saying 'not attaching' (the "
                 "scratch members have no real jobs); and 'team watch' running beside the supervisor tab?")
    p.log("3b human: group, pills, needs-input banner, refusals", "PASS" if seen else "FAIL", human=seen)
    write_fixture(root, {**STATES, "s1": ("working", "idle", 2)})
    time.sleep(6)
    seen = p.ask("s1 went working → idle: a quiet notification (badge/ring, no banner) on its tab?")
    p.log("3c human: busy → idle quiet notification", "PASS" if seen else "FAIL", human=seen,
          s1=pills_now(p, name).get("s1"))


def s4_palette(p, root, name):
    path = cm.write_command_entry(root, name)
    p.raw("reload-config")
    tabs = p.cmux.workspaces() or []
    before = {m: (cm.find_tab(tabs, cm.tab_name(name, m)) or cm.Tab(None, "")).uuid for m in ["supervisor", *EXPECT]}
    for run in (1, 2):
        p.pause(f"Run {run}/2: in any cmux terminal, `cd {shlex.quote(str(root))}`, then open the Command Palette and "
                f"run 'Team: {name}' (trust it if asked).")
        time.sleep(8)
        tabs = p.cmux.workspaces() or []
        now = {m: (cm.find_tab(tabs, cm.tab_name(name, m)) or cm.Tab(None, "")).uuid for m in before}
        anchors = [t.uuid for t in tabs if t.name == cm.tab_name(name, "supervisor")]
        g = next((x for x in p.cmux.groups() or [] if x.name == name), None)
        p.log(f"4{'ab'[run - 1]} palette 'Team: {name}' run {run}", "PASS" if len(anchors) == 1 and g and
              g.anchor == anchors[0] and all(now[m] == before[m] for m in EXPECT) else "FAIL",
              anchor_replaced=now["supervisor"] != before["supervisor"], anchors=len(anchors),
              group_anchor_ok=bool(g) and g.anchor in anchors, seat_tabs_kept=[m for m in EXPECT if now[m] == before[m]],
              entry=str(path))
        before = now


def s5_prepare_restart(p, root, name):
    keep = p.new_ws("restore", command=f"{shlex.quote(str(p.script))} restore 100000")
    tabs = p.cmux.workspaces() or []
    STATE.write_text(json.dumps({
        "stamp": p.stamp, "base": str(p.base), "root": str(root), "team": name, "created": p.created,
        "restore": keep, "tabs": {t.name: t.uuid for t in tabs if p.stamp in t.name},
        "groups": [(g.uuid, g.name, g.anchor) for g in p.cmux.groups() or [] if g.name and p.stamp in g.name]}))
    p.log("5 prepared for the restart", "INFO", tabs=len([t for t in tabs if p.stamp in t.name]))
    print(f"\n>>> Now quit cmux (Cmd-Q), open it again, open a terminal, and run:\n"
          f"    cd {shlex.quote(str(REPO))} && python3 tests/cmux_probe.py --after-restart\n")


# ---------- stage 6: after the restart ----------

def s6_after_restart(p, st):
    root, name = Path(st["root"]), st["team"]
    tabs = p.cmux.workspaces() or []
    names = {t.name: t.uuid for t in tabs}
    p.log("6a restored workspaces", "INFO", kept_same_uuid=sum(names.get(n) == u for n, u in st["tabs"].items()),
          present=sum(n in names for n in st["tabs"]), of=len(st["tabs"]),
          groups=[(g.uuid, g.name, g.anchor) for g in p.cmux.groups() or [] if g.name and p.stamp in g.name],
          restore_command_runs=(p.mark("restore") or "").count("argv0="),
          restore_screen=p.screen(st["restore"]) if st["restore"] in names.values() else None,
          wrappers_alive={m: cm.held(cm.attach_lock(root, m)) for m in ["supervisor", *EXPECT]},
          watch_alive=cm.held(cm.watch_lock(root)))
    with (p.base / "view-reopen.txt").open("w") as f:
        cm.view_open(root, cmux=p.cmux, out=f)
    time.sleep(8)
    got = pills_now(p, name)
    tabs = p.cmux.workspaces() or []
    dupes = [n for n in {t.name for t in tabs} if sum(t.name == n for t in tabs) > 1 and name in n]
    p.log("6b team view reconciles after the restart", "PASS" if got == {**EXPECT, "s1": "idle"} and not dupes
          else "FAIL", summary=(p.base / "view-reopen.txt").read_text().strip(), pills=got, duplicates=dupes)
    seen = p.ask(f"Group '{name}' is back: one tab per seat, pills set, no duplicate tabs?")
    p.log("6c human: reconcile after restart", "PASS" if seen else "FAIL", human=seen)


def cleanup(p, root, final_sweep=False):
    if root:
        try:
            with (p.base / "view-close.txt").open("w") as f:
                cm.view_close(Path(root), cmux=p.cmux, out=f)
        except TeamError as e:
            print(f"view close: {e}")
    p.close_all()
    STATE.unlink(missing_ok=True)
    if final_sweep:
        closed, groups = sweep(p)
        p.log("final sweep", "INFO", closed=closed, groups=groups)
    verdicts = [r["verdict"] for r in p.results]
    print(f"\nDone: {verdicts.count('PASS')} pass, {verdicts.count('FAIL')} fail, {verdicts.count('INFO')} info.\n"
          f"Results: {p.base / 'result.json'} (tell the supervisor; the cmux seat reads it)")


# ---------- sweep and the targeted re-check (after run 212731) ----------

PROBE_NAMES = (re.compile(r"^cmux-probe [\w-]+ · \d{6}$"), re.compile(r"^[\w-]+ · probe-\d{6}$"))
PROBE_GROUPS = re.compile(r"^(probe-\d{6}|probe group \d{6})$")


def sweep(p, keep_stamp=None):
    """Close workspaces whose custom title matches a probe pattern exactly (never anything else), then dissolve
    probe groups that are left."""
    closed = []
    for t in p.cmux.workspaces() or []:
        if t.custom and any(rx.match(t.name) for rx in PROBE_NAMES) and not (keep_stamp and keep_stamp in t.name):
            try:
                p.cmux.close(t.uuid)
                closed.append(t.name)
            except TeamError as e:
                print(f"could not close {t.name!r}: {e}")
    groups = []
    for g in p.cmux.groups() or []:
        if g.name and PROBE_GROUPS.match(g.name) and not (keep_stamp and keep_stamp in g.name):
            rc, _, err = p.raw("workspace-group", "delete", g.uuid)
            groups.append((g.name, rc, err[:80]))
    return closed, groups


def kill_team_processes(root):
    """SIGTERM the scratch team's wrappers and watch (pids from their flock files), as a cmux quit would; only
    processes whose command line names the scratch root."""
    import signal
    killed = []
    for lock in sorted((root / ".team" / "run" / "cmux").glob("*.lock")):
        try:
            pid = int(lock.read_text().strip() or 0)
        except (OSError, ValueError):
            continue
        cmdline = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
        if pid and str(root) in cmdline and cm.held(lock):
            os.kill(pid, signal.SIGTERM)
            killed.append(lock.stem)
    return killed


def recheck(p):
    closed, groups = sweep(p, keep_stamp=p.stamp)
    p.log("R0 sweep of earlier runs", "INFO", closed=closed, groups=groups)

    def r1():
        before = {t.uuid for t in p.cmux.workspaces() or []}
        name = p.name("timing")
        rc, out, err = p.raw("new-workspace", "--name", name, "--description", "cmux probe", "--cwd", str(p.base),
                             "--command", "sleep 120", "--focus", "false")
        t0, seen = time.monotonic(), []
        while time.monotonic() - t0 < 8:
            _, lst, _ = p.raw("list-workspaces", as_json=True)
            for w in (json.loads(lst) or {}).get("workspaces", []) if lst.strip() else []:
                if w.get("id") not in before:
                    row = (round(time.monotonic() - t0, 2), w.get("title"), w.get("custom_title"),
                           w.get("has_custom_title"))
                    if not seen or seen[-1][1:] != row[1:]:
                        seen.append(row)
                    if w["id"] not in p.created:
                        p.created.append(w["id"])
            time.sleep(0.1)
        p.log("R1 new-workspace: when and how it is listed", "INFO", rc=rc, stdout=out.strip()[:200],
              err=err[:120], seen=seen[:6], found_by_parser=bool(cm.find_tab(p.cmux.workspaces() or [], name)))
        ex = p.new_ws("exit", command="exec sleep 2")
        time.sleep(6)
        p.log("R1b a tab whose exec'd process ended", "INFO", still_listed=p.listed(ex),
              surfaces=p.cmux.surfaces(ex) if p.listed(ex) else None, screen=p.screen(ex) if p.listed(ex) else None)
        busy = p.new_ws("busy", command="sleep 600")
        rc, out, err = p.raw("close-workspace", "--workspace", busy)
        rc2, _, err2 = p.raw("close-workspace", "--workspace", busy, "--force") if p.listed(busy) else (None, "", "")
        p.log("R2 close with a live process (cmux 0.65.2 refuses a plain close; view always passes --force)",
              "PASS" if not p.listed(busy) else "FAIL", plain_refused=rc != 0, plain={"rc": rc, "err": err[-160:]},
              force={"rc": rc2, "err": err2[-160:]})
    p.stage("R1/R2", r1)
    p.stage("R3 groups", lambda: s2_group(p))
    p.stage("R4 pills/notify", lambda: s2_pills(p))
    root, name = scratch_team(p)

    def r5():
        with (p.base / "view-open.txt").open("w") as f:
            cm.view_open(root, cmux=p.cmux, out=f)
        time.sleep(8)
        got = pills_now(p, name)
        tabs = {t.name: t.uuid for t in p.cmux.workspaces() or [] if name in t.name}
        p.log("R5 team view + watch pills", "PASS" if got == EXPECT else "FAIL",
              summary=(p.base / "view-open.txt").read_text().strip(), pills=got, tabs=len(tabs),
              status_json=(cm.read_json(root / ".team" / "run" / "status.json") or {}).get("watch"))
        print("(cmux may have switched to the scratch team's anchor tab: come back to this tab to answer)")
        seen = p.ask(f"Group '{name}': tabs s1..s7 with pills working, needs input, compacting, asleep, down, failed, "
                     "not running; a 'needs you' banner for s2; 'team watch' beside the supervisor tab?")
        p.log("R5 human", "PASS" if seen else "FAIL", human=seen)
        killed = kill_team_processes(root)
        time.sleep(3)
        mid = {t.name: t.uuid for t in p.cmux.workspaces() or [] if name in t.name}
        with (p.base / "view-reopen.txt").open("w") as f:
            cm.view_open(root, cmux=p.cmux, out=f)
        time.sleep(8)
        after = {t.name: t.uuid for t in p.cmux.workspaces() or [] if name in t.name}
        alive = {m: cm.held(cm.attach_lock(root, m)) for m in ["supervisor", *EXPECT]}
        got = pills_now(p, name)
        p.log("R6 view after the team's processes died (a cmux quit, simulated)",
              "PASS" if got == EXPECT and all(alive.values()) and cm.held(cm.watch_lock(root)) and len(after) == 8
              else "FAIL", killed=killed, listed_after_kill=len(mid), same_uuids=after == tabs,
              summary=(p.base / "view-reopen.txt").read_text().strip(), alive=alive, pills=got)
        cm.write_command_entry(root, name)
        p.raw("reload-config")
        before = after
        p.pause(f"In any cmux terminal: `cd {shlex.quote(str(root))}`, then Command Palette → 'Team: {name}' (trust it "
                "if asked).")
        time.sleep(8)
        now = {t.name: t.uuid for t in p.cmux.workspaces() or [] if name in t.name}
        anchor = cm.tab_name(name, "supervisor")
        g = next((x for x in p.cmux.groups() or [] if x.name == name), None)
        p.log("R7 palette 'Team' with the anchor open", "INFO", anchor_replaced=now.get(anchor) != before.get(anchor),
              anchors=sum(1 for t in p.cmux.workspaces() or [] if t.name == anchor),
              seat_tabs_kept=sorted(m for m in EXPECT if now.get(cm.tab_name(name, m)) == before.get(cm.tab_name(name, m))),
              group_anchor_ok=bool(g) and g.anchor == now.get(anchor), watch_alive=cm.held(cm.watch_lock(root)))
    try:
        p.stage("R5-R7 team view", r5)
    finally:
        cleanup(p, root, final_sweep=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--after-restart", action="store_true")
    ap.add_argument("--recheck", action="store_true")
    ap.add_argument("--sweep", action="store_true")
    a = ap.parse_args()
    if not os.environ.get("CMUX_WORKSPACE_ID"):
        sys.exit("cmux_probe: run this in a cmux terminal")
    if a.sweep or a.recheck:
        stamp = time.strftime("%H%M%S")
        p = Probe(Path(f"/tmp/cmux-probe-{stamp}"), stamp)
        if a.sweep:
            print("closed: %s; groups: %s" % sweep(p))
            return
        print(f"cmux probe re-check {stamp}: about 3 minutes; results in {p.base}/result.json")
        recheck(p)
        return
    if a.after_restart:
        st = json.loads(STATE.read_text())
        p = Probe(Path(st["base"]), st["stamp"])
        p.created = st["created"]
        try:
            p.stage("6 after restart", lambda: s6_after_restart(p, st))
        finally:
            cleanup(p, st["root"])
        return
    stamp = time.strftime("%H%M%S")
    p = Probe(Path(f"/tmp/cmux-probe-{stamp}"), stamp)
    print(f"cmux probe {stamp}: results in {p.base}/result.json; workspaces named 'cmux-probe … · {stamp}'")
    root = None
    try:
        p.stage("1 environment", lambda: s1(p))
        p.stage("2 command/close/events", lambda: s2_command(p))
        p.stage("2 groups", lambda: s2_group(p))
        p.stage("2 pills/notify", lambda: s2_pills(p))
        p.stage("2 respawn/ancestry", lambda: s2_respawn_and_ancestry(p))
        root, name = scratch_team(p)
        p.stage("3 team view", lambda: s3_view(p, root, name))
        p.stage("4 palette entry", lambda: s4_palette(p, root, name))
        go_on = p.ask("Continue with the cmux restart check (stage 6)? (n cleans up now)")
        if go_on:
            for u in list(p.created):  # keep only what the restart check needs
                try:
                    p.cmux.close(u)
                except TeamError:
                    pass
            p.created = []
            p.stage("5 prepare restart", lambda: s5_prepare_restart(p, root, name))
            return
    except KeyboardInterrupt:
        print("\ninterrupted: cleaning up")
    cleanup(p, root)


if __name__ == "__main__":
    main()
