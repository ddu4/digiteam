#!/usr/bin/env python3
"""M2 exit check (design §10), guided: about 10 minutes of the human's time with one cmux restart, zero tokens.

Run it in a cmux terminal from the checkout to check (Python 3.11+, Claude Code >= 2.1.332, cmux 0.65.2+):

    python3 tests/m2_exit_check.py                   # steps 1-6, ends by asking you to restart cmux
    python3 tests/m2_exit_check.py --after-restart   # after cmux is back: step 7, then everything is cleaned up
    python3 tests/m2_exit_check.py --cleanup         # only clean up (if a run was interrupted)
    python3 tests/m2_exit_check.py --selftest        # outside cmux: the non-cmux steps, a pty plays the human

Checks: the group appears; pills track state; a needs-input notification; no seat holds CMUX_*; the "Team" palette
entry leaves the supervisor at the head of the group; after a cmux restart `team view` reconciles.
tests/test_m2_exit.py runs `--selftest` with the live tests, and replays every check against the fake cmux in the
regular suite.

A scratch team `m2-<stamp>` (supervisor, s1, s2) runs as real Claude Code background sessions, on an isolated
CLAUDE_CONFIG_DIR and daemon, against a local fake Messages API (`--serve-api`, this file in its own process, so it
outlives a cmux quit): no model, no tokens, never your own Claude sessions or settings. Its `.team/bin/team` runs
this checkout with that config dir. Everything lives under /tmp/cmux-m2-<stamp>/ (`--base`), results in result.json
there; cleanup removes the scratch root
and the isolated config, and keeps result.json and api.log.

The fake API: a user turn containing "hello" answers after 6 s, so the seat's pill shows `working`. One containing
"please run" answers with a Bash call that writes a file outside the seat's cwd (`touch <base>/approved.txt`; a
read-only command like `echo` is allowed without asking), which a seat in `default` permission mode holds for
approval, so it shows `needs input`. Everything else answers at once.
"""
import argparse
import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "lib"), str(REPO / "tests")]
from claude_team import cmux as cm, envguard, launcher  # noqa: E402
from claude_team.errors import TeamError  # noqa: E402

SEATS = ("s1", "s2")
SCRATCH_ASSIGNMENT = "A-001"  # `team staff` needs one; the scratch team's board has no others
MEMBERS = ("supervisor", *SEATS)
STATE = Path("/tmp/cmux-m2-state.json")  # --state; where --after-restart finds the run
A = None  # the parsed arguments (main)


class Run:
    def __init__(self, st):
        self.st = st
        self.base = Path(st["base"])
        self.root = Path(st["root"])
        self.shim = self.root / ".team" / "bin" / "team"
        res = self.base / "result.json"
        self.results = json.loads(res.read_text())["results"] if res.exists() else []
        self.cmux = None if A.selftest else cm.Cmux()

    # ---------- bookkeeping ----------
    def log(self, step, verdict, **data):
        self.results.append({"step": step, "verdict": verdict, "at": time.strftime("%H:%M:%S"), **data})
        print(f"{verdict:<5} {step}: " + json.dumps(data, ensure_ascii=False)[:400], flush=True)
        (self.base / "result.json").write_text(json.dumps({"stamp": self.st["stamp"], "repo": str(REPO),
                                                           "results": self.results}, indent=1, ensure_ascii=False))

    def ask(self, q):
        if A.selftest:
            return None
        try:
            return input(f"\n>>> {q} [y/n] ").strip().lower().startswith("y")
        except EOFError:
            return None

    def pause(self, text):
        if A.selftest:
            return
        try:
            input(f"\n>>> {text}\n    Then come back to this tab and press Enter. ")
        except EOFError:
            pass

    # ---------- the scratch team ----------
    def team(self, *args, timeout=180):
        p = subprocess.run([sys.executable, str(self.shim), *args], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout, p.stderr.strip()

    def status(self, guard=False):
        rc, out, err = self.team("status", "--json", *(["--guard"] if guard else []), timeout=60)
        if rc:
            raise TeamError(f"team status: {err[-200:]}")
        return {m["member"]: m for m in json.loads(out)["members"]}, json.loads(out)

    def wait_states(self, want, timeout=120):
        end, got = time.monotonic() + timeout, {}
        while time.monotonic() < end:
            got = {m: e["state"] for m, e in self.status()[0].items()}
            if all(got.get(m) in (s if isinstance(s, tuple) else (s,)) for m, s in want.items()):
                return got
            time.sleep(1)
        return got

    def iso_claude(self):
        return launcher.Claude(base_env={k: v for k, v in os.environ.items() if not envguard.is_terminal_control(k)},
                               extra_env={"CLAUDE_CONFIG_DIR": self.st["iso"], "ANTHROPIC_BASE_URL": self.st["url"]})

    # ---------- cmux side ----------
    def tabs(self):
        return {t.name: t.uuid for t in self.cmux.workspaces() or [] if t.custom}

    def tab(self, m):
        return self.tabs().get(cm.tab_name(self.st["team"], m))

    def pill(self, m, key=cm.STATUS_KEY):
        ws = self.tab(m)
        if not ws:
            return None
        try:
            out = self.cmux.run("list-status", "--workspace", ws)
        except TeamError:
            return None
        line = next((ln for ln in out.splitlines() if ln.startswith(f"{key}=")), "")
        return line.split("=", 1)[1].split(" icon=")[0] if line else None

    def group(self):
        key = cm.group_key(self.st["team"], self.root)
        return next((g for g in self.cmux.groups() or [] if g.key == key), None)

    def no_cmux_names(self):
        """Names only: the seats' processes, the claude daemon and the attach clients in the tabs."""
        rows, doc = self.status(guard=True)
        found = {}
        for m, e in rows.items():
            if e.get("pid"):
                found[f"seat {m}"] = [n for n in launcher.process_env_names(e["pid"]) or [] if n.startswith("CMUX_")]
        for m, e in rows.items():
            job = e.get("job_id")
            pids = subprocess.run(["pgrep", "-f", f"attach {job}"], capture_output=True, text=True).stdout.split() \
                if job else []
            for pid in pids:
                found[f"attach {m} ({pid})"] = [n for n in launcher.process_env_names(pid) or [] if n.startswith("CMUX_")]
        g = doc.get("guard") or {}
        return {"guard": {k: g.get(k) for k in ("daemon", "tainted", "names")}, "processes": found,
                "clean": g.get("tainted") is False and not g.get("names") and not any(found.values())}


def setup(stamp):
    from support import make_team_root  # the plugin tests' scratch root: team.toml, team.local.json, core's team.py
    base = Path(A.base or f"/tmp/cmux-m2-{stamp}")
    base.mkdir(parents=True)
    name = f"m2-{stamp}"
    root = make_team_root(base / "root", name=name, core=True, claude={"permission_mode": "default"},
                          seats=tuple((s, "repo", "active") for s in SEATS)).resolve()  # /tmp is /private/tmp
    iso = base / "claude-config"
    iso.mkdir()
    helper = base / "key-helper.sh"
    helper.write_text("#!/bin/sh\necho fake-zero-token-key\n")
    helper.chmod(0o755)
    (iso / "settings.json").write_text(json.dumps({"apiKeyHelper": str(helper)}))
    (iso / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True, "projects": {
        str(root): {"hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True}}}))
    api_state = base / "api.json"
    env = {k: v for k, v in os.environ.items() if not envguard.is_terminal_control(k)}
    with open(base / "api.log", "w") as log:
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--serve-api", str(api_state)],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env, start_new_session=True)
    try:  # until the run's state names the fake API's pid, nothing else would stop it
        return _setup_team(stamp, base, name, root, iso, api_state, proc)
    except BaseException:
        proc.kill()
        proc.wait()
        raise


def _setup_team(stamp, base, name, root, iso, api_state, proc):
    end = time.monotonic() + 10
    while not api_state.exists():
        if proc.poll() is not None or time.monotonic() > end:
            raise RuntimeError(f"the fake API didn't start (see {base / 'api.log'})")
        time.sleep(0.1)
    api = json.loads(api_state.read_text())
    shim = root / ".team" / "bin" / "team"
    shim.write_text(f"""#!{sys.executable}
# M2 exit check only: the plugin checkout with an isolated Claude config and a fake API (zero tokens).
import os, sys
os.environ["CLAUDE_CONFIG_DIR"] = {str(iso)!r}
os.environ["ANTHROPIC_BASE_URL"] = {api["url"]!r}
os.execv({sys.executable!r}, [{sys.executable!r}, {str(REPO / "bin" / "team")!r}, "--root", {str(root)!r}, *sys.argv[1:]])
""")
    shim.chmod(0o755)
    st = {"stamp": stamp, "base": str(base), "root": str(root), "team": name, "iso": str(iso), "url": api["url"],
          "api_pid": api["pid"]}
    STATE.write_text(json.dumps(st))
    return st


def human_types(r, member, text, approve_after=None, seconds=25):
    """--selftest only: attach to the member's job on a pty and type, as the human would in its tab."""
    c = r.iso_claude()
    job = r.status()[0][member]["job_id"]
    pid, fd = pty.fork()
    if pid == 0:
        os.execve(c.binary, [c.binary, "attach", job], c.env)
    seen, end, typed, approved = [], time.monotonic() + seconds, False, False
    t0 = time.monotonic()
    while time.monotonic() < end:
        if select.select([fd], [], [], 0.3)[0]:
            try:
                os.read(fd, 65536)
            except OSError:
                break
        if not typed and time.monotonic() - t0 > 3:
            os.write(fd, text.encode())
            time.sleep(0.3)
            os.write(fd, b"\r")
            typed = True
        if typed:
            s = r.status()[0][member]["state"]
            if not seen or seen[-1] != s:
                seen.append(s)
            if approve_after and s == approve_after and not approved:
                time.sleep(1)
                os.write(fd, b"\r")
                approved = True
            if len(seen) > 1 and s == "idle" and (not approve_after or approved):
                break
    os.kill(pid, signal.SIGTERM)
    end = time.monotonic() + 10
    while not os.waitpid(pid, os.WNOHANG)[0]:  # drain the pty, or the client can't finish exiting
        try:
            if select.select([fd], [], [], 0.2)[0]:
                os.read(fd, 65536)
        except OSError:
            pass
        if time.monotonic() > end:
            os.kill(pid, signal.SIGKILL)
    os.close(fd)
    return seen


def sample_pills(r, member, until, seconds=40):
    """Sample the member's pill (cmux list-status) in the background; `until(seq)` ends it."""
    seq, stop = [], threading.Event()

    def run():
        end = time.monotonic() + seconds
        while time.monotonic() < end and not stop.is_set():
            p = r.pill(member)
            if p and (not seq or seq[-1] != p):
                seq.append(p)
            if until(seq):
                return
            time.sleep(0.4)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return seq, stop, t


# ---------- steps ----------

def step_staff(r):
    st = r.st
    print(f"scratch team {st['team']} at {st['root']}; staffing supervisor, s1, s2 (zero tokens, about a minute)")
    for m in MEMBERS:
        rc, out, err = r.team("staff", m, "--assignment", SCRATCH_ASSIGNMENT)
        if rc:
            r.log(f"1 staff {m}", "FAIL", error=err[-300:])
            raise RuntimeError(f"team staff {m} failed")
    got = r.wait_states({m: "idle" for m in MEMBERS})
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                          text=True).stdout.strip()
    r.log("1 scratch team staffed", "PASS" if all(v == "idle" for v in got.values()) else "FAIL", states=got,
          root=st["root"], fake_api=st["url"], repo=str(REPO), repo_head=head)


def step_view(r):
    rc, out, err = r.team("view")
    time.sleep(6)
    tabs, g = r.tabs(), r.group()
    want = {cm.tab_name(r.st["team"], m) for m in MEMBERS}
    anchor = tabs.get(cm.tab_name(r.st["team"], "supervisor"))
    alive = {m: cm.held(cm.attach_lock(r.root, m)) for m in MEMBERS}
    pills = {m: r.pill(m) for m in SEATS}
    ok = rc == 0 and want <= set(tabs) and g and g.anchor == anchor and \
        {tabs[n] for n in want} <= {*g.workspaces, g.anchor} and all(alive.values()) and \
        cm.held(cm.watch_lock(r.root)) and pills == {"s1": "idle", "s2": "idle"}
    r.log("2 team view: group, tabs, attach, watch, pills", "PASS" if ok else "FAIL", out=(out or err).strip()[-300:],
          group_anchor_is_supervisor=bool(g) and g.anchor == anchor, wrappers_alive=alive,
          watch_alive=cm.held(cm.watch_lock(r.root)), pills=pills)
    print(f"(cmux switched to the team's supervisor tab: come back to this tab for the questions)")
    seen = r.ask(f"In the sidebar: a group '{r.st['team']}' headed by 'supervisor · {r.st['team']}', with tabs "
                 f"'s1 · …' and 's2 · …' showing the pill 'idle'; each tab shows its Claude session; the supervisor "
                 "tab has 'team watch' beside it. All as described?")
    r.log("2 human: the group appears", "PASS" if seen else "FAIL", human=seen)


def step_pills(r):
    if A.selftest:
        seq = human_types(r, "s1", "hello")
        r.log("3 states track a turn (selftest)", "PASS" if "working" in seq and seq[-1] == "idle" else "FAIL", states=seq)
        return
    seq, stop, t = sample_pills(r, "s1", lambda s: "working" in s and s[-1] == "idle")
    r.pause(f"Go to the tab 's1 · {r.st['team']}', type  hello  and press Enter (the fake API answers after 6 s).")
    t.join(timeout=40)
    stop.set()
    r.log("3 pills track state (s1: idle → working → idle)",
          "PASS" if "working" in seq and seq[-1] == "idle" else "FAIL", pills_seen=seq)


def step_needs_input(r):
    if A.selftest:
        seq = human_types(r, "s2", "please run the check", approve_after="needs_input", seconds=40)
        r.log("4 needs input, then approved (selftest)", "PASS" if "needs_input" in seq and seq[-1] == "idle"
              else "FAIL", states=seq, approved_file=(r.base / "approved.txt").exists())
        return
    seq, stop, t = sample_pills(r, "s2", lambda s: "needs input" in s)
    r.pause(f"Go to the tab 's2 · {r.st['team']}', type  please run the check  and press Enter. When Claude asks to "
            "run 'touch …/approved.txt', do NOT answer yet.")
    t.join(timeout=30)
    stop.set()
    waiting = r.status()[0]["s2"].get("waiting_for")
    r.log("4a needs-input pill", "PASS" if "needs input" in seq else "FAIL", pills_seen=seq, waiting_for=waiting)
    seen = r.ask(f"Did a notification '{r.st['team']}: s2 needs you' arrive (a macOS banner or sound, and in cmux's "
                 "Notifications panel)?")
    r.log("4b human: needs-input notification", "PASS" if seen else "FAIL", human=seen)
    seq, stop, t = sample_pills(r, "s2", lambda s: s and s[-1] == "idle", seconds=30)
    r.pause(f"Go back to 's2 · {r.st['team']}' and approve the command (Enter on 'Yes').")
    t.join(timeout=30)
    stop.set()
    r.log("4c answered: back to idle", "PASS" if seq and seq[-1] == "idle" else "FAIL", pills_seen=seq)


def step_markers(r):
    """runtime's `team compact` (s1) and `team reseat` (s2) markers, as those verbs write them, for a few seconds:
    the status problems `compacting`/`reseating`, the `compacting` pill and the `reseating` note pill."""
    from claude_team.runstate import RunState
    rs = RunState(r.root / ".team" / "run")
    rows = r.status()[0]
    comp = r.root / ".team" / "run" / "compact" / "s1.json"
    pills, probs = {}, {}
    with rs.lock("s1", wait=10):  # a compaction holds the member's lock while its record is live
        cm.write_json(comp, {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "pid": os.getpid(),
                             "phase": "m2-check", "job_id": rows["s1"]["job_id"],
                             "session_id": rows["s1"]["session_id"], "focus": None})
        rs.start_reseat("s2", {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "assignment": SCRATCH_ASSIGNMENT,
                               "old": None, "new": None, "launch": None})
        try:
            rows = r.status()[0]
            probs = {m: rows[m]["problems"] for m in SEATS}
            if not A.selftest:
                end = time.monotonic() + 12
                while time.monotonic() < end:
                    pills = {"s1": r.pill("s1"), "s2_note": r.pill("s2", cm.NOTE_KEY)}
                    if pills == {"s1": "compacting", "s2_note": "reseating"}:
                        break
                    time.sleep(0.5)
        finally:
            comp.unlink(missing_ok=True)
            (r.root / ".team" / "run" / "reseat" / "s2.json").unlink(missing_ok=True)
    ok = "compacting" in probs.get("s1", []) and "reseating" in probs.get("s2", []) and \
        (A.selftest or pills == {"s1": "compacting", "s2_note": "reseating"})
    expected = {m: cm.pill_for(rows[m])[0] for m in SEATS} | {"s2_note": cm.note_for(rows["s2"])}
    r.log("3b compacting / reseating reach the pills", "PASS" if ok and expected == {
        "s1": "compacting", "s2": "idle", "s2_note": "reseating"} else "FAIL", problems=probs,
          pills_seen=pills or None, pills_from_status=expected)
    if not A.selftest:
        time.sleep(4)
        after = {"s1": r.pill("s1"), "s2_note": r.pill("s2", cm.NOTE_KEY)}
        r.log("3c markers removed: pills back", "PASS" if after == {"s1": "idle", "s2_note": None} else "FAIL",
              pills=after)


def step_no_cmux(r, label):
    res = r.no_cmux_names()
    r.log(f"{label} no seat holds CMUX_* (names only)", "PASS" if res["clean"] else "FAIL", **res)


def step_palette(r):
    rc, out, err = r.team("view", "command", "--write")
    r.cmux.run("reload-config")
    before = r.tabs()
    r.pause(f"Open a new terminal tab here (Cmd-T), run  cd {r.root}  in it, then open the Command Palette "
            f"(Cmd-Shift-P) and run 'Team: {r.st['team']}' (trust it if asked).")
    anchor_name = cm.tab_name(r.st["team"], "supervisor")
    end, g, now = time.monotonic() + 20, None, {}
    while time.monotonic() < end:
        now, g = r.tabs(), r.group()
        if g and now.get(anchor_name) and g.anchor == now.get(anchor_name) and now.get(anchor_name) != before.get(anchor_name):
            break
        time.sleep(1)
    kept = [m for m in SEATS if now.get(cm.tab_name(r.st["team"], m)) == before.get(cm.tab_name(r.st["team"], m))]
    ok = bool(g) and g.anchor == now.get(anchor_name) and now.get(anchor_name) != before.get(anchor_name) and \
        kept == list(SEATS)
    r.log("5 Team palette entry: supervisor heads the group again", "PASS" if ok else "FAIL",
          anchor_replaced=now.get(anchor_name) != before.get(anchor_name), group_anchor_ok=bool(g) and
          g.anchor == now.get(anchor_name), seat_tabs_kept=kept, watch_alive=cm.held(cm.watch_lock(r.root)))
    seen = r.ask(f"Is the group's header 'supervisor · {r.st['team']}' again, with s1 and s2 still in the group?")
    r.log("5 human: group header", "PASS" if seen else "FAIL", human=seen)


def step_after_restart(r):
    before = r.st.get("tabs") or {}
    tabs = r.tabs()
    r.log("7a after the restart", "INFO", tabs_back=sum(1 for n in before if n in tabs),
          same_uuids=sum(1 for n, u in before.items() if tabs.get(n) == u), of=len(before),
          wrappers_alive={m: cm.held(cm.attach_lock(r.root, m)) for m in MEMBERS},
          watch_alive=cm.held(cm.watch_lock(r.root)), fake_api_alive=_alive(r.st["api_pid"]),
          states={m: e["state"] for m, e in r.status()[0].items()})
    rc, out, err = r.team("view")
    time.sleep(8)
    tabs, g = r.tabs(), r.group()
    anchor = tabs.get(cm.tab_name(r.st["team"], "supervisor"))
    names = [t.name for t in r.cmux.workspaces() or [] if t.custom and r.st["team"] in t.name]
    alive = {m: cm.held(cm.attach_lock(r.root, m)) for m in MEMBERS}
    pills = {m: r.pill(m) for m in SEATS}
    ok = rc == 0 and all(alive.values()) and cm.held(cm.watch_lock(r.root)) and bool(g) and g.anchor == anchor and \
        len(names) == len(set(names)) == len(MEMBERS) and pills == {"s1": "idle", "s2": "idle"}
    r.log("7b team view reconciles after the restart", "PASS" if ok else "FAIL", out=(out or err).strip()[-300:],
          wrappers_alive=alive, watch_alive=cm.held(cm.watch_lock(r.root)), pills=pills,
          group_anchor_ok=bool(g) and g.anchor == anchor, tabs=sorted(names),
          restarted_in_place=sum(1 for n, u in before.items() if tabs.get(n) == u))
    seen = r.ask(f"Group '{r.st['team']}' is back: supervisor at its head, s1 and s2 attached with pills 'idle', no "
                 "duplicate tabs?")
    r.log("7c human: reconciled after the restart", "PASS" if seen else "FAIL", human=seen)


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def cleanup(st):
    r = Run(st)
    if not A.selftest:
        try:
            r.team("view", "close", timeout=60)
        except Exception as e:  # noqa: BLE001 (cleanup goes on)
            print(f"view close: {e}")
    rc, out, err = r.team("down", "--rm", *MEMBERS, timeout=120)
    c = r.iso_claude()
    for row in c.agents():
        if row.background and row.id:
            c.run(["stop", row.id], check=False)
            c.run(["rm", row.id], check=False)
    for _ in range(60):
        if not c.daemon_status().running:
            break
        time.sleep(0.5)
    daemon_left = c.daemon_status().running
    if _alive(st.get("api_pid")):
        os.kill(int(st["api_pid"]), signal.SIGTERM)
    left = []
    if not A.selftest:
        rx = re.compile(rf"^[\w-]+ · {re.escape(st['team'])}$")
        for t in r.cmux.workspaces() or []:
            if t.custom and rx.match(t.name):
                try:
                    r.cmux.close(t.uuid)
                    left.append(t.name)
                except TeamError:
                    pass
    STATE.unlink(missing_ok=True)
    removed = []
    if not daemon_left:  # the scratch root and the isolated config (its transcripts); result.json and api.log stay
        for d in (r.base / "claude-config", r.base / "root"):
            if d.is_dir():
                shutil.rmtree(d, ignore_errors=True)
                removed.append(d.name)
    r.log("cleanup", "PASS" if not daemon_left else "FAIL", team_down=rc, isolated_daemon_left=daemon_left,
          extra_tabs_closed=left, removed=removed)
    v = [x["verdict"] for x in r.results]
    print(f"\nDone: {v.count('PASS')} pass, {v.count('FAIL')} fail. Results: {r.base / 'result.json'}")


def serve_api(state):
    """The zero-token Messages API (the module docstring), until SIGTERM; writes {"url", "pid"} to `state`."""
    from fakeapi import FakeApi
    approved = Path(state).resolve().parent / "approved.txt"

    def tool(req):
        if req["tool_results"]:
            return None
        last = (req["last_user"] or "").lower()
        if "please run" in last:
            return {"name": "Bash", "input": {"command": f"touch {approved}", "description": "Mark the M2 check approved"}}
        if "hello" in last:
            time.sleep(6)
        return None

    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    with FakeApi(reply="(fake API, zero tokens) done.", tool=tool) as api:
        tmp = Path(f"{state}.tmp")
        tmp.write_text(json.dumps({"url": api.url, "pid": os.getpid()}))
        os.replace(tmp, state)
        while not stop:
            time.sleep(0.5)


def parse(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--after-restart", action="store_true")
    ap.add_argument("--cleanup", action="store_true")
    ap.add_argument("--selftest", action="store_true", help="outside cmux: the non-cmux steps, a pty plays the human")
    ap.add_argument("--base", help="the run's folder (default /tmp/cmux-m2-<stamp>; must not exist)")
    ap.add_argument("--state", default=str(STATE), help=f"the run's state file (default {STATE})")
    ap.add_argument("--serve-api", metavar="STATE_FILE", help=argparse.SUPPRESS)  # the fake API's own process
    return ap.parse_args(argv)


def main(argv=None):
    global A, STATE
    A = parse(argv)
    if A.serve_api:
        return serve_api(A.serve_api)
    STATE = Path(A.state)
    if not A.selftest and not os.environ.get("CMUX_WORKSPACE_ID"):
        sys.exit("m2_exit_check: run this in a cmux terminal")
    if A.cleanup or A.after_restart:
        if not STATE.exists():
            sys.exit(f"m2_exit_check: no run in progress ({STATE} is missing)")
        st = json.loads(STATE.read_text())
        if A.after_restart:
            r = Run(st)
            try:
                step_after_restart(r)
                step_no_cmux(r, "7d")
            except Exception as e:  # noqa: BLE001
                r.log("7 after restart", "FAIL", error=f"{type(e).__name__}: {e}")
        cleanup(st)
        return
    if STATE.exists():
        sys.exit(f"m2_exit_check: a run is in progress ({STATE}); finish it with --after-restart or --cleanup")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    r = None
    try:
        r = Run(setup(stamp))
        step_staff(r)
        if not A.selftest:
            step_view(r)
        step_pills(r)
        step_markers(r)
        step_needs_input(r)
        step_no_cmux(r, "6")
        if A.selftest:
            cleanup(r.st)
            return
        step_palette(r)
        r.st["tabs"] = {n: u for n, u in r.tabs().items() if r.st["team"] in n}
        STATE.write_text(json.dumps(r.st))
        print(f"\n>>> Last part: quit cmux (Cmd-Q), open it again, open a terminal and run:\n"
              f"    python3 {Path(__file__).resolve()} --after-restart\n")
    except (Exception, KeyboardInterrupt) as e:  # noqa: BLE001
        if r:
            r.log("interrupted", "FAIL", error=f"{type(e).__name__}: {e}")
            cleanup(r.st)
        raise


if __name__ == "__main__":
    main()
