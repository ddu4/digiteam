"""cmux view and watch (design §7.6, M2) at zero tokens: a fake cmux CLI, a fake `.team/bin/team` shim that prints a
status document built with runtime's own status.build, core's real team.py, and a recording fake `claude`."""
import io
import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

from support import REPO, TempDir, make_team_root  # first: it puts lib/ and tests/ on sys.path
from claude_team import cli, cmux as cm, config, status, watch
from claude_team.errors import OK, REFUSED, USAGE, EnvironmentProblem, TeamError
from claude_team.lifecycle import Result
from claude_team.launcher import Claude, Row

TESTS = REPO / "tests"
U = "0A1B2C3D-0000-4000-8000-{:012d}".format
SECRETS = {"CMUX_SOCKET_CAPABILITY": "cap", "CMUX_WORKSPACE_ID": U(9), "CMUX_SOCKET_PATH": "/tmp/x.sock",
           "ITERM2_COOKIE": "c", "CLAUDE_TEAM_X": "1", "GH_TOKEN": "t"}
SHIM = """import json, os, sys
team = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.makedirs(os.path.join(team, "run"), exist_ok=True)
with open(os.path.join(team, "run", "shim-env.json"), "w") as f:
    json.dump({"argv": sys.argv[1:], "env": sorted(os.environ), "cwd": os.getcwd()}, f)
try:
    sys.stdout.write(open(os.path.join(team, "test-status.json")).read())
except OSError:
    sys.exit(1)
"""
FAKE_CLAUDE = """import json, os, sys
with open(os.environ["RECORD"] if "RECORD" in os.environ else sys.argv[0] + ".calls", "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "env": sorted(os.environ)}) + "\\n")
"""


def executable(path, body):
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o755)
    return path


def fake_cmux(tmp, state=None):
    st = tmp / "cmux-state.json"
    st.write_text(json.dumps(state or {}))
    b = executable(tmp / "cmux", f"import runpy, sys\nsys.argv[0] = {str(TESTS / 'fake_cmux.py')!r}\n"
                                 "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    return cm.Cmux(binary=str(b), env={**os.environ, "FAKE_CMUX_STATE": str(st)}), st


def cstate(path):
    return json.loads(Path(path).read_text())


def team_py(root, *args):
    p = subprocess.run([sys.executable, str(root / ".team" / "bin" / "team.py"), *args], cwd=root,
                       capture_output=True, text=True, check=True)
    return json.loads(p.stdout) if "--json" in args else p.stdout


JOBS = {"supervisor": "5a5a5a5a", "core": "c0c0c0c0", "api": "a1a1a1a1", "web": "b2b2b2b2"}


def sid(job):
    return f"{job}-0000-4000-8000-{job}0000"


class TeamFixture:
    """A scratch root (team acme: core, api, web active; later lazy) with core's team.py, members staffed through
    `team.py staff`, a fake shim, and status documents built by runtime's status.build."""

    def __init__(self, d):
        self.root = make_team_root(d / "root", name="acme", core=True, seats=(
            ("core", "repo", "active"), ("api", "repo", "active"), ("web", "repo", "active"), ("later", "repo", "lazy")))
        for m, job in JOBS.items():
            team_py(self.root, "staff", m, "--session", sid(job), "--job", job, "--launched-at", "2026-11-28T00:00:00Z")
        executable(self.root / ".team" / "bin" / "team", SHIM)
        self.team = config.load_team(self.root)

    def doc(self, states=None, downs=None, problems=None, staffed_later=False):
        """states: {member: (row state, status, pid)}; default: everyone live and idle."""
        recs = team_py(self.root, "member", "--json")["members"]
        rows = []
        if staffed_later:
            team_py(self.root, "staff", "later", "--session", sid("d3d3d3d3"), "--job", "d3d3d3d3",
                    "--launched-at", "2026-11-28T00:00:00Z")
            recs = team_py(self.root, "member", "--json")["members"]
        for m, rec in recs.items():
            if not rec.get("session_id"):
                continue
            state, st, pid = (states or {}).get(m, ("working", "idle", 100))
            if state is None:
                continue  # no row: absent
            rows.append(Row(kind="background", id=rec["job_id"], session_id=rec["session_id"], name=rec["name"],
                            state=state, status=st, pid=pid, started_at=1,
                            waiting_for="Approve the migration?" if st == "waiting" else None))
        doc = status.build(self.team, recs, rows, generated_at="2026-11-28T00:00:00Z", assignments=[], downs=downs)
        for m, codes in (problems or {}).items():
            next(e for e in doc["members"] if e["member"] == m)["problems"].extend(codes)
        return doc

    def publish(self, doc):
        (self.root / ".team" / "test-status.json").write_text(json.dumps(doc))
        return doc


class Pills(unittest.TestCase):
    def test_every_state_has_a_pill_and_an_unknown_state_shows_unknown(self):
        for s in status.STATES:
            self.assertEqual(cm.pill_for({"state": s}), cm.PILLS[s])
        self.assertEqual(cm.pill_for({"state": "hibernating"}), cm.PILLS["unknown"])
        self.assertEqual(cm.PILLS["stopped"][0], "asleep")

    def test_the_compacting_problem_is_a_pill_a8(self):
        self.assertEqual(cm.pill_for({"state": "stopped", "problems": ["compacting"]}), cm.PILLS["compacting"])
        self.assertEqual(cm.pill_for({"state": "unknown", "problems": ["compacting"]}), cm.PILLS["unknown"])

    def test_note_shows_codes_verbatim_without_the_quiet_ones(self):
        self.assertIsNone(cm.note_for({"problems": ["not_staffed", "compacting"]}))
        self.assertEqual(cm.note_for({"problems": ["foreground_copy", "brand_new_code"]}),
                         "foreground_copy, brand_new_code")

    def test_clean_makes_one_safe_line(self):
        self.assertEqual(cm.clean("a\x1b]52;c;x\x07b\u202e\n c"), "a ]52;c;x b c")
        self.assertEqual(len(cm.clean("é" * 300)), cm.NOTE_MAX)
        self.assertTrue(cm.clean("x" * 300).endswith("…"))


class AttachRule(unittest.TestCase):
    """The view never attaches a member that is down, removed, failed, compacting or mismatched."""

    def entry(self, state="idle", problems=(), **kw):
        e = {"member": "core", "name": "acme:core", "staffed": True, "state": state, "job_id": "c0c0c0c0",
             "pid": 1 if state in ("working", "idle", "needs_input") else None, "problems": list(problems),
             "down": {"at": "2026-11-28T10:00:00Z", "by": "supervisor"} if state == "down" else None,
             "claude": {"id": "c0c0c0c0", "kind": "background", "name": "acme:core"}}
        e.update(kw)
        return e

    def test_allowed_states(self):
        for s in ("working", "needs_input", "idle", "starting", "stopped"):
            self.assertEqual(cm.attach_decision(self.entry(s)), (True, "c0c0c0c0"), s)

    def test_refused(self):
        for e, why in ((self.entry("down"), "team up core"), (self.entry("absent", claude=None), "reseat"),
                       (self.entry("failed"), "retries"), (self.entry("unknown"), "unknown"),
                       (self.entry(staffed=False), "not staffed"),
                       (self.entry(problems=["compacting"]), "compacting"),
                       (self.entry(problems=["duplicate_name"]), "duplicate_name"),
                       (self.entry(claude={"id": "ffffffff", "kind": "background", "name": "acme:core"}), "record"),
                       (self.entry(claude={"id": "c0c0c0c0", "kind": "background", "name": "acme:core (2)"}), "record"),
                       (None, "not in")):
            ok, msg = cm.attach_decision(e)
            self.assertFalse(ok, e)
            self.assertIn(why, msg)


class Parsing(unittest.TestCase):
    def test_only_the_custom_title_names_a_team_tab(self):
        doc = {"window_id": U(1), "workspaces": [
            {"id": U(2), "title": "~/x", "custom_title": "core · acme", "has_custom_title": True},
            {"id": U(3), "title": "supervisor · acme", "custom_title": None, "has_custom_title": False}]}
        tabs = cm.tabs_from_json(doc)
        self.assertEqual([(t.uuid, t.name, t.custom) for t in tabs],
                         [(U(2), "core · acme", True), (U(3), "supervisor · acme", False)])
        self.assertIsNone(cm.find_tab(tabs, "supervisor · acme"))  # a live (OSC-settable) title never matches
        self.assertIsNone(cm.tabs_from_json({"workspaces": [{"id": U(2), "title": "core · acme"}]}))  # pre-0.65.2

    def test_surfaces_from_tree(self):
        doc = {"windows": [{"id": U(1), "workspaces": [{"id": U(2), "panes": [
            {"index": 1, "surfaces": [{"id": U(5), "index": 0}]},
            {"index": 0, "surfaces": [{"id": U(4), "index": 1}, {"id": U(3), "index": 0}]}]}]}]}
        self.assertEqual(cm.surfaces_from_tree(doc, U(2)), [[U(3), U(4)], [U(5)]])
        self.assertEqual(cm.surfaces_from_tree(doc, U(9)), [])

    def test_workspace_entries_only_never_nested_ids(self):
        doc = {"windows": [{"id": U(1), "title": "window", "workspaces": [
            {"id": U(2), "custom_title": "core · acme", "has_custom_title": True,
             "panes": [{"id": U(3), "custom_title": "pane"}]},
            {"ref": "workspace:2", "workspace_id": U(4), "custom_title": "notes", "has_custom_title": True}]}]}
        self.assertEqual(cm.tabs_from_json(doc), [cm.Tab(U(2), "core · acme"), cm.Tab(U(4), "notes")])
        self.assertIsNone(cm.tabs_from_json({"ok": True}))

    def test_groups(self):
        g = cm.groups_from_json({"groups": [{"id": U(5), "name": "acme", "anchor_workspace_id": U(2),
                                             "workspaces": [{"id": U(2)}, U(4)]}]})
        self.assertEqual((g[0].uuid, g[0].name, g[0].anchor, g[0].workspaces), (U(5), "acme", U(2), [U(2), U(4)]))

    def test_groups_in_cmux_0_65_2_shapes(self):
        g = {"id": U(5), "name": "acme", "anchor_workspace_id": U(2), "member_workspace_ids": [U(2), U(4)],
             "member_count": 2, "idempotency_key": "k"}
        for doc in ({"groups": [g], "window_id": U(1)}, {"created": False, "group": g}):
            (x,) = cm.groups_from_json(doc)
            self.assertEqual((x.uuid, x.anchor, x.workspaces, x.key), (U(5), U(2), [U(2), U(4)], "k"))

    def test_the_teams_group_is_found_by_its_root_keyed_key_never_by_name(self):
        team = mock.Mock()
        team.name = "acme"
        root = Path("/r")
        mine = cm.Group(U(1), "acme", key=cm.group_key("acme", root))
        other = cm.Group(U(2), "acme", key=cm.group_key("acme", Path("/other")))
        self.assertIs(cm.team_group([other, mine], team, root), mine)
        self.assertIsNone(cm.team_group([other], team, root, recorded=U(2)))

    def test_find_tab_prefers_a_recorded_uuid_among_exact_names(self):
        tabs = [cm.Tab(U(1), "core · acme", True), cm.Tab(U(2), "core · acme", True), cm.Tab(U(3), "core · acme2", True)]
        self.assertEqual(cm.find_tab(tabs, "core · acme", {U(2)}).uuid, U(2))
        self.assertEqual(cm.find_tab(tabs, "core · acme", {U(3)}).uuid, U(1))  # a planted handle with another name
        self.assertIsNone(cm.find_tab(tabs, "core · acme", owned={U(3)}))  # no second signal: not the team's


class CommandEntry(unittest.TestCase):
    def test_entry_recreates_the_anchor_with_the_supervisor_and_watch(self):
        root = Path("/Users/x/my team")
        e = cm.command_entry(root, "acme")
        self.assertEqual((e["name"], e["restart"], e["workspace"]["name"], e["workspace"]["cwd"]),
                         ("Team: acme", "recreate", "supervisor · acme", str(root)))
        cmds = [s["command"] for c in e["workspace"]["layout"]["children"] for s in c["pane"]["surfaces"]]
        self.assertEqual(cmds, ["exec '/Users/x/my team/.team/bin/team' view --attach supervisor",
                                "exec '/Users/x/my team/.team/bin/team' watch"])

    def test_write_merges_replaces_and_leaves_jsonc_alone(self):
        with TempDir() as d:
            path = d / ".cmux" / "cmux.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"commands": [{"name": "Build", "command": "make"},
                                                     {"name": "Team: acme", "command": "old"}], "other": 1}))
            self.assertEqual(cm.write_command_entry(d, "acme"), path)
            data = json.loads(path.read_text())
            self.assertEqual([c["name"] for c in data["commands"]], ["Build", "Team: acme"])
            self.assertEqual((data["other"], data["commands"][1]["restart"]), (1, "recreate"))
            path.write_text('{ // a comment\n "commands": [] }')
            with self.assertRaises(TeamError):
                cm.write_command_entry(d, "acme")
            self.assertIn("// a comment", path.read_text())


class View(unittest.TestCase):
    def setUp(self):
        self._tmp = TempDir()
        d = self._tmp.__enter__()
        self.t = TeamFixture(d)
        self.root = self.t.root
        self.cmux, self.state = fake_cmux(d, {"workspaces": [{"id": U(7), "title": "notes", "status": {}, "panes": []}]})
        self.t.publish(self.t.doc({"api": ("stopped", None, None), "web": ("stopped", None, None)},
                                  downs={"web": {"at": "t", "by": "supervisor"}}))

    def tearDown(self):
        self._tmp.__exit__(None, None, None)

    def open(self):
        out = io.StringIO()
        self.assertEqual(cm.view_open(self.root, cmux=self.cmux, out=out), OK)
        return out.getvalue()

    def names(self):
        return [w["title"] for w in cstate(self.state)["workspaces"]]

    def test_open_creates_the_anchor_group_and_one_tab_per_staffed_seat(self):
        out = self.open()
        st = cstate(self.state)
        self.assertEqual(self.names(), ["notes", "supervisor · acme", "core · acme", "api · acme", "web · acme"])
        anchor = st["workspaces"][1]
        cmds = [s["command"] for c in anchor["layout"]["children"] for s in c["pane"]["surfaces"]]
        shim = str(self.root / ".team" / "bin" / "team")
        self.assertEqual(cmds, [f"exec {shim} view --attach supervisor", f"exec {shim} watch"])
        for w in st["workspaces"][2:]:  # the down member gets a tab too: its wrapper refuses to attach
            self.assertEqual(w["command"], f"exec {shim} view --attach {w['title'].split(' ')[0]}")
            self.assertNotRegex(w["command"], r"[A-Z_]+=")
        g = st["groups"][0]
        self.assertEqual((g["name"], g["anchor"], g["key"]), ("acme", anchor["id"], cm.group_key("acme", self.root)))
        self.assertEqual(set(g["workspaces"]), {w["id"] for w in st["workspaces"][1:]})
        recs = team_py(self.root, "member", "--json")
        self.assertEqual(recs["members"]["core"]["cmux_workspace_id"], st["workspaces"][2]["id"])
        self.assertEqual(recs["members"]["supervisor"]["cmux_workspace_id"], anchor["id"])
        self.assertEqual(recs["cmux"]["group_id"], g["id"])
        self.assertEqual(st["selected"], anchor["id"])
        self.assertIn("opened core, api, web", out)

    def forget_opening(self):
        view = cm.read_json(cm.cmux_dir(self.root) / "view.json")
        view["opened_at"] = {}
        cm.write_json(cm.cmux_dir(self.root) / "view.json", view)

    def surfaces(self, title):
        return next(w for w in cstate(self.state)["workspaces"] if w["title"] == title)["surfaces"]

    def test_rerun_keeps_live_tabs_and_restarts_dead_ones_in_place(self):
        self.open()
        first = {w["title"]: w["id"] for w in cstate(self.state)["workspaces"]}
        self.forget_opening()
        with cm.flock(cm.watch_lock(self.root)), cm.flock(cm.attach_lock(self.root, "core")):
            out = self.open()
        now = {w["title"]: w["id"] for w in cstate(self.state)["workspaces"]}
        self.assertEqual(now, first)  # same tabs, same UUIDs: a restored tab keeps its place and group
        self.assertEqual([self.surfaces(f"{m} · acme")[0]["respawns"] for m in ("core", "api", "web")], [0, 1, 1])
        self.assertEqual(self.surfaces("api · acme")[0]["command"],
                         f"exec {self.root / '.team' / 'bin' / 'team'} view --attach api")
        self.assertIn("reopened api, web", out)
        self.assertIn("kept core", out)

    def test_a_restored_anchor_restarts_its_supervisor_and_watch_in_place(self):
        self.open()
        st = cstate(self.state)
        old = next(w["id"] for w in st["workspaces"] if w["title"] == "supervisor · acme")
        self.forget_opening()  # no watch, no wrappers: after a cmux restart
        self.open()
        st = cstate(self.state)
        self.assertEqual([w["id"] for w in st["workspaces"] if w["title"] == "supervisor · acme"], [old])
        shim = self.root / ".team" / "bin" / "team"
        self.assertEqual([(s["command"], s["respawns"]) for s in self.surfaces("supervisor · acme")],
                         [(f"exec {shim} view --attach supervisor", 1), (f"exec {shim} watch", 1)])
        self.assertEqual(st["groups"][0]["anchor"], old)

    def test_an_anchor_whose_panes_cant_be_read_is_replaced_and_regrouped(self):
        self.open()
        old = next(w["id"] for w in cstate(self.state)["workspaces"] if w["title"] == "supervisor · acme")
        self.forget_opening()
        s = cstate(self.state)
        s["fail"] = {"tree": "unsupported"}
        Path(self.state).write_text(json.dumps(s))
        self.open()
        st = cstate(self.state)
        anchors = [w["id"] for w in st["workspaces"] if w["title"] == "supervisor · acme"]
        self.assertEqual(len(anchors), 1)
        self.assertNotEqual(anchors[0], old)
        self.assertEqual(st["groups"][0]["anchor"], anchors[0])

    def test_new_tabs_are_found_although_cmux_lists_them_late_under_a_live_title(self):
        s = cstate(self.state)
        s.update(list_lag=3, live_title="zsh")  # as cmux 0.65.2 does
        Path(self.state).write_text(json.dumps(s))
        out = self.open()
        self.assertIn("opened core, api, web", out)
        self.assertEqual(len(cstate(self.state)["workspaces"]), 5)

    def test_a_recreated_anchor_is_regrouped_by_its_watch(self):
        """The Team entry's `restart: recreate` closes the anchor (cmux promotes a seat tab) and opens a new one
        outside the group (seen on 0.65.2); the new anchor's watch puts it back at the head of the group."""
        self.open()
        st = cstate(self.state)
        old = next(w for w in st["workspaces"] if w["title"] == "supervisor · acme")
        self.cmux.close(old["id"])
        self.cmux.new_workspace("supervisor · acme", "x", self.root, layout=cm.anchor_layout(self.root))
        new = next(w["id"] for w in cstate(self.state)["workspaces"] if w["title"] == "supervisor · acme")
        self.assertNotEqual(cstate(self.state)["groups"][0]["anchor"], new)
        w = watch.Watch(self.root, self.t.team, self.cmux, lambda: self.t.doc(), 2.0, out=io.StringIO())
        with mock.patch.dict(os.environ, {"CMUX_WORKSPACE_ID": new}):
            w.tick()
        g = cstate(self.state)["groups"][0]
        self.assertEqual(g["anchor"], new)
        self.assertIn(new, g["workspaces"])
        self.assertEqual(len([x for x in cstate(self.state)["workspaces"] if x["title"] == "core · acme"]), 1)

    def test_alias_notices_are_silenced_and_an_empty_error_still_says_something(self):
        s = cstate(self.state)
        s["fail"] = {"select-workspace": ""}
        Path(self.state).write_text(json.dumps(s))
        with self.assertRaises(cm.CmuxError) as e:
            self.cmux.select(U(7))
        self.assertIn("exit 1", str(e.exception))
        self.assertTrue(all("CMUX_QUIET" in c["env_names"] for c in cstate(self.state)["calls"]))

    def strangers(self, *ws):
        s = cstate(self.state)
        s["workspaces"] += [{"status": {}, "panes": [], "surfaces": [{"id": U(80 + i), "pane": 0, "command": "vim",
                                                                         "respawns": 0}], "busy": True, **w}
                            for i, w in enumerate(ws)]
        Path(self.state).write_text(json.dumps(s))

    def acted_on(self, uuid):
        return [c["argv"] for c in cstate(self.state)["calls"] if uuid in c["argv"]]

    def test_tabs_titled_like_the_team_but_not_its_own_are_left_alone(self):
        """An unnamed 0.65.2 tab whose live title matches, and a human's busy tab with a team
        title, are never respawned, closed or given pills; the team's own tab opens beside them."""
        self.strangers({"id": U(21), "title": "api · acme", "unnamed": True},
                       {"id": U(22), "title": "core · acme"})
        out = self.open()
        titles = [w["title"] for w in cstate(self.state)["workspaces"]]
        self.assertEqual(titles.count("api · acme"), 2)
        self.assertEqual(titles.count("core · acme"), 2)
        self.assertEqual((self.acted_on(U(21)), self.acted_on(U(22))), ([], []))
        self.assertIn("left alone, not the team's: core · acme", out)
        self.forget_opening()  # a later repair (all wrappers dead) still leaves them alone
        self.open()
        self.assertEqual((self.acted_on(U(21)), self.acted_on(U(22))), ([], []))
        out = io.StringIO()
        self.assertEqual(cm.view_close(self.root, cmux=self.cmux, out=out), OK)
        self.assertEqual(sorted(w["title"] for w in cstate(self.state)["workspaces"]),
                         ["api · acme", "core · acme", "notes"])
        self.assertEqual((self.acted_on(U(21)), self.acted_on(U(22))), ([], []))
        self.assertIn("left alone", out.getvalue())

    def test_a_humans_tab_with_the_anchors_title_is_not_the_anchor(self):
        self.strangers({"id": U(23), "title": "supervisor · acme"})
        self.open()
        st = cstate(self.state)
        self.assertEqual([w["title"] for w in st["workspaces"]].count("supervisor · acme"), 2)
        self.assertEqual(self.acted_on(U(23)), [])
        self.assertNotEqual(st["groups"][0]["anchor"], U(23))

    def test_unreadable_list_opens_nothing(self):
        s = cstate(self.state)
        s["fail"] = {"list-workspaces": "boom"}
        Path(self.state).write_text(json.dumps(s))
        with self.assertRaises(EnvironmentProblem):
            self.open()
        self.assertFalse([c for c in cstate(self.state)["calls"] if "new-workspace" in c["argv"]])

    def test_outside_cmux_is_an_environment_problem(self):
        s = cstate(self.state)
        s["deny"] = True
        Path(self.state).write_text(json.dumps(s))
        with self.assertRaises(EnvironmentProblem) as e:
            self.open()
        self.assertEqual(e.exception.code, 4)

    def test_close_closes_only_the_teams_tabs(self):
        self.open()
        s = cstate(self.state)
        s["workspaces"][2]["busy"] = True  # a live attach: needs --force
        Path(self.state).write_text(json.dumps(s))
        self.assertEqual(cm.view_close(self.root, cmux=self.cmux, out=io.StringIO()), OK)
        self.assertEqual(self.names(), ["notes"])
        recs = team_py(self.root, "member", "--json")
        self.assertFalse(any(r.get("cmux_workspace_id") for r in recs["members"].values()))
        self.assertFalse(recs["cmux"].get("group_id"))


class WatchRounds(unittest.TestCase):
    def setUp(self):
        self._tmp = TempDir()
        d = self._tmp.__enter__()
        self.t = TeamFixture(d)
        self.root = self.t.root
        self.cmux, self.state = fake_cmux(d)
        self.docs = []
        self.w = watch.Watch(self.root, self.t.team, self.cmux, self.next_doc, 2.0, out=io.StringIO())

    def tearDown(self):
        self._tmp.__exit__(None, None, None)

    def next_doc(self):
        d = self.docs.pop(0)
        if isinstance(d, Exception):
            raise d
        return d

    def ws(self, member):
        return next(w for w in cstate(self.state)["workspaces"] if w["title"] == f"{member} · acme")

    def test_rounds_set_pills_once_notify_on_transitions_and_write_status_json(self):
        self.docs = [self.t.doc({"supervisor": ("blocked", "waiting", 100), "core": ("working", "busy", 101)}),
                     self.t.doc({"supervisor": ("blocked", "waiting", 100), "core": ("working", "idle", 101)}),
                     self.t.doc({"api": ("stopped", None, None)}, problems={"api": ["compacting", "plugin_stale"]})]
        self.w.tick()  # the first round also opens the view's tabs (watch started by "Team: acme")
        self.assertEqual([w["title"] for w in cstate(self.state)["workspaces"]],
                         ["core · acme", "api · acme", "web · acme"])  # no anchor: it is cmux.json's workspace
        self.assertEqual(self.ws("core")["status"]["seat"]["value"], "working")
        self.w.tick()
        self.w.tick()
        st = cstate(self.state)
        self.assertEqual(self.ws("core")["status"]["seat"]["value"], "idle")
        self.assertEqual(self.ws("api")["status"]["seat"]["value"], "compacting")
        self.assertEqual(self.ws("api")["status"]["seat_note"]["value"], "plugin_stale")
        seat_sets = [c for c in st["calls"] if c["argv"][:2] == ["set-status", "seat"]
                     and self.ws("web")["id"] in c["argv"]]
        self.assertEqual(len(seat_sets), 1)  # unchanged pills are not set again
        notes = [(n["title"], n["desktop"]) for n in st["notifications"]]
        self.assertEqual(notes, [("acme: core is idle", "false")])  # the supervisor has no tab here
        sj = cm.read_json(self.root / ".team" / "run" / "status.json")
        self.assertEqual(sj["status"]["schema"], "claude-team/status")
        self.assertEqual(set(sj["watch"]), {"pid", "started_at", "updated_at", "interval_s", "status_s",
                                            "last_error", "pills"})
        self.assertEqual(sj["watch"]["pills"]["api"], "compacting")

    def test_needs_input_is_a_banner_once(self):
        doc = self.t.doc({"core": ("blocked", "waiting", 101)})
        self.docs = [doc, doc]
        self.w.tick()
        self.w.tick()
        n = cstate(self.state)["notifications"]
        self.assertEqual([(x["title"], x["body"], x["desktop"]) for x in n],
                         [("acme: core needs you", "Approve the migration?", "true")])

    def test_three_failed_rounds_make_every_pill_unknown(self):
        self.docs = [self.t.doc(), TeamError("x"), TeamError("x"), TeamError("x")]
        for _ in range(3):
            self.w.tick()
        self.assertEqual(self.ws("core")["status"]["seat"]["value"], "idle")
        self.w.tick()
        self.assertEqual(self.ws("core")["status"]["seat"]["value"], "unknown")
        self.assertEqual(cm.read_json(self.root / ".team" / "run" / "status.json")["watch"]["last_error"], "x")

    def test_a_new_staffing_gets_a_tab_on_a_later_round_and_a_closed_tab_stays_closed(self):
        self.docs = [self.t.doc()]
        self.w.tick()
        self.cmux.close(self.ws("api")["id"])  # the human closed it
        self.docs = [self.t.doc(staffed_later=True)]
        self.w.tick()
        titles = [w["title"] for w in cstate(self.state)["workspaces"]]
        self.assertIn("later · acme", titles)
        self.assertNotIn("api · acme", titles)

    def set_fail(self, fail):
        s = cstate(self.state)
        s["fail"] = fail
        Path(self.state).write_text(json.dumps(s))

    def test_a_tab_that_failed_to_open_is_retried(self):
        self.docs = [self.t.doc()]
        self.w.tick()
        self.set_fail({"new-workspace": "overloaded"})
        self.docs = [self.t.doc(staffed_later=True)]
        self.w.tick()
        self.set_fail({})
        self.docs = [self.t.doc()]
        self.w.tick()
        self.assertIn("later · acme", [w["title"] for w in cstate(self.state)["workspaces"]])

    def test_a_failed_first_round_still_repairs_the_view(self):
        self.docs = [self.t.doc()]
        self.w.tick()
        s = cstate(self.state)
        s["workspaces"] = []  # a cmux restart: the tabs are gone, view.json still knows every member
        Path(self.state).write_text(json.dumps(s))
        self.w = watch.Watch(self.root, self.t.team, self.cmux, self.next_doc, 2.0, out=io.StringIO())
        self.docs = [TeamError("cmux is slow after its restart"), self.t.doc()]
        self.w.tick()
        self.w.tick()
        self.assertEqual(len(cstate(self.state)["workspaces"]), 3)

    def test_one_watch_per_team(self):
        out = io.StringIO()
        with cm.flock(cm.watch_lock(self.root)):
            self.assertEqual(watch.run_watch(self.root, once=True, cmux=self.cmux, out=out), OK)
        self.assertIn("already running", out.getvalue())
        self.assertFalse(cstate(self.state).get("calls"))


class ChildEnv(unittest.TestCase):
    """watch holds cmux's credentials; nothing it starts does (design §4 rule 3, §7.4)."""

    def test_status_runs_through_the_shim_with_the_allow_list(self):
        with TempDir() as d:
            t = TeamFixture(d)
            t.publish(t.doc())
            with mock.patch.dict(os.environ, SECRETS):
                doc = cm.fetch_status(t.root, t.team.env_pass)
            self.assertEqual(doc["team"], "acme")
            seen = json.loads((t.root / ".team" / "run" / "shim-env.json").read_text())
            self.assertEqual((seen["argv"], seen["cwd"]), (["status", "--json"], str(t.root)))
            self.assertFalse(set(SECRETS) & set(seen["env"]))
            self.assertIn("PATH", seen["env"])

    def test_status_failure_is_a_team_error(self):
        with TempDir() as d:
            t = TeamFixture(d)  # no test-status.json: the fake shim exits 1
            with self.assertRaises(TeamError):
                cm.fetch_status(t.root)

    def test_scrub_environ(self):
        env = {"PATH": "/bin", **SECRETS}
        cm.scrub_environ(env)
        self.assertEqual(sorted(env), ["CLAUDE_TEAM_X", "GH_TOKEN", "PATH"])


class AttachLoop(unittest.TestCase):
    def setUp(self):
        self._tmp = TempDir()
        self.d = self._tmp.__enter__()
        self.calls = self.d / "claude.calls"
        b = executable(self.d / "claude", FAKE_CLAUDE)
        self.claude = Claude(str(b), base_env={"PATH": os.environ["PATH"], "HOME": str(self.d), **SECRETS},
                             extra_env={})
        self.t = TeamFixture(self.d)

    def tearDown(self):
        self._tmp.__exit__(None, None, None)

    def recorded(self):
        return [json.loads(x) for x in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def test_a_down_member_is_never_attached(self):
        doc = self.t.doc(downs={"core": {"at": "t", "by": "supervisor"}}, states={"core": ("stopped", None, None)})
        out = io.StringIO()
        rc = cm.attach_loop(self.t.root, "core", status_fn=lambda: doc, claude=self.claude, stdin=io.StringIO(""),
                            out=out)
        self.assertEqual(rc, OK)
        self.assertEqual(self.recorded(), [])
        self.assertIn("core is down", out.getvalue())

    def test_an_idle_member_is_attached_by_job_id_with_the_allow_list(self):
        doc = self.t.doc()
        cm.attach_loop(self.t.root, "core", status_fn=lambda: doc, claude=self.claude, stdin=io.StringIO(""),
                       out=io.StringIO())
        (call,) = self.recorded()
        self.assertEqual(call["argv"], ["attach", JOBS["core"]])
        self.assertFalse({"CMUX_SOCKET_CAPABILITY", "CMUX_WORKSPACE_ID", "ITERM2_COOKIE", "CLAUDE_TEAM_X",
                          "GH_TOKEN"} & set(call["env"]))

    def test_waits_while_down_then_attaches_once_the_member_is_live(self):
        r, w = os.pipe()
        docs = [self.t.doc(downs={"core": {"at": "t", "by": "supervisor"}}, states={"core": ("stopped", None, None)}),
                self.t.doc()]

        def status_fn():
            if len(docs) == 1:
                os.close(w)  # after this check the tab sees EOF (Ctrl-D)
            return docs.pop(0)
        with os.fdopen(r) as stdin:
            cm.attach_loop(self.t.root, "core", status_fn=status_fn, claude=self.claude, stdin=stdin,
                           out=io.StringIO(), poll=0.05)
        self.assertEqual([c["argv"] for c in self.recorded()], [["attach", JOBS["core"]]])

    def test_an_asleep_member_is_woken_through_team_wake_never_by_attach(self):
        docs, order = [self.t.doc({"core": ("stopped", None, None)}), self.t.doc()], []

        def wake():
            order.append(("wake", len(self.recorded())))
            return Result("core", "woken", "core woken")
        cm.attach_loop(self.t.root, "core", status_fn=lambda: docs.pop(0), claude=self.claude, wake_fn=wake,
                       stdin=io.StringIO(""), out=io.StringIO())
        self.assertEqual(order, [("wake", 0)])  # woken before any attach
        self.assertEqual([c["argv"] for c in self.recorded()], [["attach", JOBS["core"]]])

    def test_a_refused_wake_never_attaches(self):
        doc, out = self.t.doc({"core": ("stopped", None, None)}), io.StringIO()
        refused = Result("core", "refused", "NOT delivered: the claude daemon holds terminal-control names", REFUSED)
        cm.attach_loop(self.t.root, "core", status_fn=lambda: doc, claude=self.claude, wake_fn=lambda: refused,
                       stdin=io.StringIO(""), out=out)
        self.assertEqual(self.recorded(), [])
        self.assertIn("not attaching: the claude daemon holds terminal-control names", out.getvalue())

    def test_a_team_down_after_the_check_stops_the_attach(self):
        doc, out = self.t.doc(), io.StringIO()
        cm.attach_loop(self.t.root, "core", status_fn=lambda: doc, claude=self.claude, stdin=io.StringIO(""),
                       out=out, precheck=lambda entry, job: "core was taken down just now")
        self.assertEqual(self.recorded(), [])
        self.assertIn("taken down just now", out.getvalue())


class Cli(unittest.TestCase):
    def test_view_and_watch_arguments(self):
        p = cli.build_parser()
        a = p.parse_args(["view", "--attach", "core"])
        self.assertEqual((a.verb, a.action, a.attach), ("view", "open", "core"))
        self.assertEqual(p.parse_args(["view", "close"]).action, "close")
        a = p.parse_args(["watch", "--interval", "5", "--once"])
        self.assertEqual((a.interval, a.once), (5.0, True))

    def test_view_command_through_the_cli(self):
        with TempDir() as d:
            root = make_team_root(d / "r", name="acme")
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                self.assertEqual(cli.main(["--root", str(root), "view", "command", "--write"]), OK)
            self.assertIn("Team: acme", (root / ".cmux" / "cmux.json").read_text())
            with mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(cli.main(["--root", str(root), "watch", "--interval", "0.1"]), USAGE)


if __name__ == "__main__":
    unittest.main()
