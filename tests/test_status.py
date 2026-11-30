import json
import unittest
from pathlib import Path

from support import REPO, TempDir, make_team_root
from claude_team import config, status
from claude_team.launcher import Row

FIXTURES = REPO / "tests" / "fixtures" / "status" / "v1"


def bg(id, name, sid=None, pid=None, status_=None, state="done", waiting=None, started=1):
    return Row(kind="background", id=id, session_id=sid or f"{id}-0000-4000-8000-000000000000", name=name, pid=pid,
               status=status_, state=state, waiting_for=waiting, started_at=started)


class StateTable(unittest.TestCase):
    """runtime--cmux §1.3, row by row."""

    def test_live_rows_map_by_status(self):
        for st, want in (("busy", "working"), ("waiting", "needs_input"), ("idle", "idle"), (None, "starting")):
            self.assertEqual(status.member_state(bg("a", "t:c", pid=1, status_=st), None), want)

    def test_rows_without_a_process(self):
        self.assertEqual(status.member_state(bg("a", "t:c", state="working"), None), "starting")
        self.assertEqual(status.member_state(bg("a", "t:c", state="failed"), None), "failed")
        for st in ("done", "stopped", "blocked"):
            self.assertEqual(status.member_state(bg("a", "t:c", state=st), None), "stopped")

    def test_down_absent_unknown(self):
        down = {"at": "2026-11-28T00:00:00Z", "by": "human"}
        self.assertEqual(status.member_state(bg("a", "t:c"), down), "down")
        self.assertEqual(status.member_state(None, down), "down")
        self.assertEqual(status.member_state(None, None), "absent")
        self.assertEqual(status.member_state(bg("a", "t:c", pid=1, status_="idle"), None, source_ok=False), "unknown")

    def test_a_live_process_outranks_a_down_record(self):
        e = status.member_entry("core", "repo", "active", {"name": "t:core", "session_id": "s", "job_id": "a"},
                                [bg("a", "t:core", sid="s", pid=1, status_="busy")], down={"at": "x", "by": "y"})
        self.assertEqual((e["state"], e["problems"]), ("working", ["down_record_but_running"]))


class Problems(unittest.TestCase):
    REC = {"name": "t:core", "session_id": "s-core", "job_id": "aaaaaaaa"}

    def entry(self, rows, rec=None, **kw):
        return status.member_entry("core", "repo", "active", rec if rec is not None else self.REC, rows, **kw)

    def test_name_mismatch_ids_mismatch_duplicate(self):
        self.assertIn("name_mismatch", self.entry([bg("aaaaaaaa", "t:core (2)", sid="s-core")])["problems"])
        e = self.entry([bg("bbbbbbbb", "t:core", sid="s-other")], rec={"name": "t:core", "session_id": "s-core"})
        self.assertIn("ids_mismatch", e["problems"])
        e = self.entry([bg("aaaaaaaa", "t:core", sid="s-core"), bg("cccccccc", "t:core", started=9)])
        self.assertIn("duplicate_name", e["problems"])

    def test_foreground_copy_and_plugin_stale(self):
        rows = [bg("aaaaaaaa", "t:core", sid="s-core"), Row(kind="interactive", session_id="s-core", pid=7)]
        e = self.entry(rows, launch={"plugin_version": "0.0.9"}, plugin_version="0.1.0")
        self.assertEqual(sorted(e["problems"]), ["foreground_copy", "plugin_stale"])

    def test_waiting_for_only_when_needs_input(self):
        e = self.entry([bg("aaaaaaaa", "t:core", sid="s-core", pid=1, status_="waiting", waiting="input needed")])
        self.assertEqual((e["state"], e["waiting_for"]), ("needs_input", "input needed"))
        self.assertEqual(self.entry([], rec={"name": "t:core"})["problems"], ["not_staffed"])


class Orphans(unittest.TestCase):
    def test_reasons(self):
        recs = {"core": {"name": "t:core", "previous_sessions": [{"session_id": "s-old"}]},
                "gone": {"name": "t:gone", "in_team": False}}
        rows = [bg("aaaaaaaa", "t:core"), bg("bbbbbbbb", "t:core"), bg("cccccccc", "t:gone (2)"),
                bg("dddddddd", "elsewhere", sid="s-old", pid=3, status_="idle"), bg("eeeeeeee", "t:corex")]
        got = {o["id"]: (o["member"], o["reason"]) for o in status.orphans(recs, rows, {"aaaaaaaa"})}
        self.assertEqual(got, {"bbbbbbbb": ("core", "duplicate"), "cccccccc": ("gone", "collision"),
                               "dddddddd": ("core", "previous_generation")})


class Document(unittest.TestCase):
    def test_build_validates_and_renders(self):
        with TempDir() as d:
            team = config.load_team(make_team_root(d, seats=(("core", "repo", "active"), ("cmux", "repo", "lazy"))))
            recs = {"supervisor": {"name": "t:supervisor", "session_id": "s-sup", "job_id": "11111111"},
                    "core": {"name": "t:core", "session_id": "s-core", "job_id": "22222222"}, "cmux": {"name": "t:cmux"}}
            rows = [bg("11111111", "t:supervisor", sid="s-sup", pid=1, status_="busy"),
                    bg("22222222", "t:core", sid="s-core")]
            doc = status.build(team, recs, rows, generated_at="2026-11-28T00:00:00Z", assignments=[],
                               downs={"core": {"at": "x", "by": "supervisor"}})
            self.assertEqual(status.validate(doc), [])
            self.assertEqual([m["state"] for m in doc["members"]], ["working", "down", "absent"])
            self.assertIn("core", status.render_text(doc))

    def test_validate_flags_a_wrong_version_and_unknown_state(self):
        self.assertTrue(status.validate({"schema": "claude-team/status", "version": 2}))
        doc = json.loads((FIXTURES / "all-states.json").read_text())
        doc["members"][0]["state"] = "sleeping"
        self.assertTrue(status.validate(doc))


class Fixtures(unittest.TestCase):
    """The cmux stub (runtime--cmux §1.6): every shipped fixture is a valid v1 document."""

    def test_fixtures_are_valid(self):
        files = sorted(FIXTURES.glob("*.json"))
        self.assertGreaterEqual(len(files), 3)
        states = set()
        for f in files:
            doc = json.loads(f.read_text())
            self.assertEqual(status.validate(doc), [], f.name)
            states |= {m["state"] for m in doc["members"]}
        self.assertEqual(states, set(status.STATES))


if __name__ == "__main__":
    unittest.main()
