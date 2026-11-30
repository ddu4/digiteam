"""The M2 exit check (design §10) in the suite. tests/m2_exit_check.py is the guided run with the human in cmux;
here every one of its checks runs twice:

- `M2ExitReplay` (regular suite, zero tokens): the whole run against the fake cmux, a fake `.team/bin/team` shim and
  status documents built by runtime's status.build, in the order of the guided run.
- `M2ExitSelftest` (live, skipped like test_live_claude): `m2_exit_check.py --selftest`, real Claude Code background
  sessions on an isolated daemon and the zero-token fake API, with a pty playing the human; no cmux.

| guided step | replay | selftest |
|---|---|---|
| 1 scratch team staffed | the fixture's staffed members | real `team staff`, all idle |
| 2 `team view`: group, tabs, attach, watch, pills (+ the human sees it) | yes | no cmux |
| 3 pills track a turn: idle → working → idle | yes | the states, through `claude attach` on a pty |
| 3b `compacting` / `reseating` reach the pills | yes | the status problems and pill_for/note_for |
| 3c markers removed: pills back | yes | no cmux |
| 4a needs-input pill, 4b banner (+ the human sees it), 4c answered: idle | yes | the states, approved on the pty |
| 5 the Team entry recreates the anchor; it heads the group again (+ the human sees it) | yes | no cmux |
| 6, 7d no seat holds CMUX_* | the children's env (status, attach) | the seats, the attach clients, the daemon |
| 7a-c cmux restart: `team view` reconciles in place, no duplicates (+ the human sees it) | yes | no cmux |
| cleanup | `team view close` | `team down --rm`, the isolated daemon stops |

The human's own looks (2, 4b, 5, 7c: the sidebar, a macOS banner) are covered only by the guided run.
"""
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from support import REPO, TempDir  # first: it puts lib/ and tests/ on sys.path
import test_cmux as tc  # its helpers only (a module attribute, so its tests aren't collected twice)
from test_live_claude import BINARY
from claude_team import cmux as cm, envguard, watch
from claude_team.errors import OK
from claude_team.launcher import Claude

CMUX_ENV = {"CMUX_SOCKET_CAPABILITY": "cap", "CMUX_WORKSPACE_ID": tc.U(9), "CMUX_SURFACE_ID": tc.U(8),
            "CMUX_SOCKET_PATH": "/tmp/x.sock"}


class M2ExitReplay(unittest.TestCase):
    def setUp(self):
        self._tmp = TempDir()
        d = self._tmp.__enter__()
        self.t = tc.TeamFixture(d)  # acme: supervisor, core, api, web staffed and idle
        self.root = self.t.root
        self.cmux, self.state = tc.fake_cmux(d)
        self.seats = ("core", "api", "web")

    def tearDown(self):
        self._tmp.__exit__(None, None, None)

    def st(self):
        return tc.cstate(self.state)

    def tab(self, member):
        tabs = [w for w in self.st()["workspaces"] if w["title"] == cm.tab_name("acme", member)]
        self.assertEqual(len(tabs), 1, f"one tab for {member}")
        return tabs[0]

    def pill(self, member, key=cm.STATUS_KEY):
        return (self.tab(member)["status"].get(key) or {}).get("value")

    def view(self):
        out = io.StringIO()
        self.assertEqual(cm.view_open(self.root, cmux=self.cmux, out=out), OK)
        return out.getvalue()

    def round(self, watcher, doc):
        watcher.fetch = lambda: doc
        with mock.patch.dict(os.environ, {"CMUX_WORKSPACE_ID": self.tab("supervisor")["id"]}):
            watcher.tick()

    def test_the_guided_run_at_zero_tokens(self):
        t, shim = self.t, self.root / ".team" / "bin" / "team"
        t.publish(t.doc())
        # 2: the group, its anchor (the supervisor's attach and team watch), a wrapper tab per seat
        self.view()
        st = self.st()
        anchor = self.tab("supervisor")
        g = st["groups"][0]
        self.assertEqual((g["anchor"], g["key"]), (anchor["id"], cm.group_key("acme", self.root)))
        self.assertEqual(set(g["workspaces"]), {self.tab(m)["id"] for m in ("supervisor", *self.seats)})
        self.assertEqual([s["command"] for s in anchor["surfaces"]],
                         [f"exec {shim} view --attach supervisor", f"exec {shim} watch"])
        for m in self.seats:
            self.assertEqual(self.tab(m)["command"], f"exec {shim} view --attach {m}")
        w = watch.Watch(self.root, t.team, self.cmux, None, 2.0, out=io.StringIO())
        self.round(w, t.doc())
        self.assertEqual({m: self.pill(m) for m in self.seats}, dict.fromkeys(self.seats, "idle"))

        # 3: a turn: idle → working → idle, a quiet notice when it ends
        self.round(w, t.doc({"core": ("working", "busy", 101)}))
        self.assertEqual(self.pill("core"), "working")
        self.round(w, t.doc())
        self.assertEqual(self.pill("core"), "idle")
        self.assertEqual([(n["title"], n["desktop"]) for n in self.st()["notifications"]],
                         [("acme: core is idle", "false")])

        # 3b, 3c: runtime's compact and reseat markers reach the pills, and go away with them
        self.round(w, t.doc(problems={"core": ["compacting"], "api": ["reseating"]}))
        self.assertEqual((self.pill("core"), self.pill("api"), self.pill("api", cm.NOTE_KEY)),
                         ("compacting", "idle", "reseating"))
        self.round(w, t.doc())
        self.assertEqual((self.pill("core"), self.pill("api"), self.pill("api", cm.NOTE_KEY)), ("idle", "idle", None))

        # 4a-c: needs input: the pill and one banner; answered: idle again, no more notices
        before = len(self.st()["notifications"])
        waiting = t.doc({"web": ("blocked", "waiting", 103)})
        self.round(w, waiting)
        self.round(w, waiting)
        self.assertEqual(self.pill("web"), "needs input")
        self.assertEqual([(n["title"], n["body"], n["desktop"], n["workspace"]) for n in self.st()["notifications"][before:]],
                         [("acme: web needs you", "Approve the migration?", "true", self.tab("web")["id"])])
        self.round(w, t.doc())
        self.assertEqual(self.pill("web"), "idle")
        self.assertEqual(len(self.st()["notifications"]), before + 1)

        # 6: watch's status child and the attach get the allow-list, never CMUX_* (the seats inherit from them)
        with mock.patch.dict(os.environ, CMUX_ENV):
            cm.fetch_status(self.root)
            argv_env = Claude(binary="/bin/true", base_env=dict(os.environ)).env
        child = json.loads((self.root / ".team" / "run" / "shim-env.json").read_text())["env"]
        self.assertFalse([n for n in (*child, *argv_env) if n.startswith("CMUX_") or envguard.is_terminal_control(n)])

        # 5: the Team entry (restart: recreate) replaces the anchor; cmux promotes a seat tab; the new watch regroups
        seat_ids = {m: self.tab(m)["id"] for m in self.seats}
        self.cmux.close(anchor["id"])
        self.assertNotEqual(self.st()["groups"][0]["anchor"], None)
        entry = cm.command_entry(self.root, "acme")
        self.cmux.new_workspace(entry["workspace"]["name"], entry["description"], self.root,
                                layout=entry["workspace"]["layout"])
        w = watch.Watch(self.root, t.team, self.cmux, None, 2.0, out=io.StringIO())
        self.round(w, t.doc())
        g, new_anchor = self.st()["groups"][0], self.tab("supervisor")["id"]
        self.assertEqual(g["anchor"], new_anchor)
        self.assertEqual({m: self.tab(m)["id"] for m in self.seats}, seat_ids)

        # 7a-c: cmux quits and comes back: same UUIDs and group, fresh shells, no wrapper or watch alive.
        # `team view` restarts every tab in place: no tab opened or closed, no duplicate, pills again.
        ids = {w["title"]: w["id"] for w in self.st()["workspaces"]}
        view = cm.read_json(cm.cmux_dir(self.root) / "view.json")
        view["opened_at"] = {}
        cm.write_json(cm.cmux_dir(self.root) / "view.json", view)
        out = self.view()
        self.assertEqual({w["title"]: w["id"] for w in self.st()["workspaces"]}, ids)
        self.assertIn("reopened core, api, web", out)
        self.assertTrue(all(s["respawns"] >= 1 for s in self.tab("supervisor")["surfaces"]))
        self.assertEqual(self.st()["groups"][0]["anchor"], new_anchor)
        w = watch.Watch(self.root, t.team, self.cmux, None, 2.0, out=io.StringIO())
        self.round(w, t.doc())
        self.assertEqual({m: self.pill(m) for m in self.seats}, dict.fromkeys(self.seats, "idle"))

        # cleanup: `team view close` closes the team's tabs and forgets their ids; the members keep running
        out = io.StringIO()
        self.assertEqual(cm.view_close(self.root, cmux=self.cmux, out=out), OK)
        self.assertEqual(self.st()["workspaces"], [])
        recs = tc.team_py(self.root, "member", "--json")
        self.assertFalse([m for m, r in recs["members"].items() if r.get("cmux_workspace_id")])
        self.assertIn("the members keep running", out.getvalue())


@unittest.skipUnless(BINARY, "needs Claude Code >= 2.1.332 (or CLAUDE_TEAM_NO_LIVE_TESTS is set)")
class M2ExitSelftest(unittest.TestCase):
    """The guided script's own non-cmux steps, end to end (a few minutes, zero tokens)."""

    def test_selftest_passes(self):
        with TempDir() as d:
            env = {k: v for k, v in os.environ.items() if not envguard.is_terminal_control(k)}
            script, state = str(REPO / "tests" / "m2_exit_check.py"), str(d / "state.json")
            try:
                p = subprocess.run([sys.executable, script, "--selftest", "--base", str(d / "run"), "--state", state],
                                   capture_output=True, text=True, timeout=900, env=env, stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:  # stop its fake API and isolated daemon before TempDir removes them
                subprocess.run([sys.executable, script, "--cleanup", "--selftest", "--state", state],
                               capture_output=True, timeout=300, env=env, stdin=subprocess.DEVNULL)
                raise
            res = d / "run" / "result.json"
            self.assertTrue(res.exists(), p.stdout[-2000:] + p.stderr[-2000:])
            results = json.loads(res.read_text())["results"]
            verdicts = {r["step"]: r["verdict"] for r in results}
            self.assertEqual(p.returncode, 0, p.stdout[-2000:] + p.stderr[-2000:])
            self.assertEqual([s for s, v in verdicts.items() if v != "PASS"], [], json.dumps(results, indent=1)[-3000:])
            self.assertEqual(sorted(verdicts), sorted([
                "1 scratch team staffed", "3 states track a turn (selftest)", "3b compacting / reseating reach the pills",
                "4 needs input, then approved (selftest)", "6 no seat holds CMUX_* (names only)", "cleanup"]))


if __name__ == "__main__":
    unittest.main()
