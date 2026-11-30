"""Tests for toolkit/bin/metrics.py, the outcomes ledger and scorecard.

Covers: `add` validation and auto ids; `render` (team.toml [metrics].headline_types and the team name);
`usage --local --db` against a synthetic sqlite session store (team.local.json ids only, `role` set, the
supervisor share in the scorecard); human interventions counted from synthetic events.jsonl files under a
fake HOME; `run --local` with no outcomes and without `gh` on PATH.

Each test copies the toolkit into a temp `.team/bin/`; HOME is fake, so ~/.copilot is never read.

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_metrics.py' -v
"""
import json
import sqlite3
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
import teamkit as K  # noqa: E402

SUP = "c0ffee00-0000-4000-8000-000000000001"
SEAT_BP = "c0ffee00-0000-4000-8000-000000000002"
SEAT_OPS = "c0ffee00-0000-4000-8000-000000000003"
REUSE = "c0ffee00-0000-4000-8000-000000000004"
OUTSIDER = "c0ffee00-0000-4000-8000-0000000000ff"
TOML = """[team]
name = "ops-squad"
profile = "ops"
context_root = "/unused"

[metrics]
headline_types = ["request_fulfilled", "access_granted", "bug_found"]
"""
TODAY = datetime.now(timezone.utc).date()


def day(offset=0):
    return (TODAY + timedelta(days=offset)).isoformat()


def outcome(**kw):
    o = {"type": "request_fulfilled", "date": day(-1), "seats": ["access"]}
    o.update(kw)
    return o


class MetricsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = K.tmpdir(self, "metrics-")
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.team = K.toolkit_team(self.tmp / "ctx", TOML)
        K.write(self.team / "team.local.json", json.dumps(
            {"supervisor": SUP, "seats": {"blueprint": SEAT_BP, "ops": [SEAT_OPS]}, "reuse": {"helpbot": REUSE}}))
        self.env = K.base_env(self.home)

    def m(self, *args, env=None):
        return K.py(self.team / "bin" / "metrics.py", *args, env=env or self.env)

    def ok(self, *args, env=None):
        r = self.m(*args, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def add(self, **kw):
        return self.ok("add", "--json", json.dumps(outcome(**kw)))

    def ledger(self):
        return K.read_jsonl(self.team / "outcomes.jsonl")

    def scorecard(self):
        return (self.team / "scorecard.md").read_text()

    def row(self, md, label):
        line = next((l for l in md.splitlines() if l.startswith(f"| {label} |")), None)
        self.assertIsNotNone(line, f"no row '{label}' in:\n{md}")
        return [c.strip() for c in line.strip().strip("|").split("|")]


class Add(MetricsTest):
    def test_concurrent_adds_keep_every_row(self):
        procs = [subprocess.Popen([sys.executable, str(self.team / "bin" / "metrics.py"), "add", "--json",
                                   json.dumps(outcome(notes=f"n{i}"))], env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for i in range(6)]
        results = [(p.communicate(timeout=60), p.returncode) for p in procs]
        for (out, err), rc in results:
            self.assertEqual(rc, 0, out + err)
        rows = self.ledger()
        self.assertEqual(sorted(r["notes"] for r in rows), [f"n{i}" for i in range(6)])
        self.assertEqual(len({r["id"] for r in rows}), 6)
        self.assertFalse((self.team / ".lock").exists())

    def test_validation_errors_write_nothing(self):
        self.add()
        before = (self.team / "outcomes.jsonl").read_bytes()
        cases = [
            ("bad type", {"type": "vibes"}, "type not in"),
            ("bad date", {"date": "2026/10/01"}, "date must be YYYY-MM-DD"),
            ("bad env", {"env": "qa"}, "env must be one of"),
            ("verified without evidence", {"status": "verified"}, "verified outcome needs evidence[]"),
            ("bad evidence", {"status": "verified", "evidence": [{"type": "rumor", "ref": "x"}]}, "bad evidence"),
            ("bad status", {"status": "done"}, "status not in"),
            ("no seats", {"seats": []}, "seats[] required"),
            ("unknown field", {"owner": "me"}, "unknown fields ['owner']"),
            ("unknown timing", {"timings": {"lunch_at": "2026-10-01"}}, "unknown timings ['lunch_at']"),
            ("bad pr ref", {"refs": {"prs": ["#12"]}}, "pr ref '#12' must be owner/repo#n"),
            ("bad id", {"id": "X-1"}, "id must be O-nnn"),
            ("duplicate id", {"id": "O-001"}, "duplicate id"),
        ]
        for name, kw, msg in cases:
            with self.subTest(name):
                r = self.m("add", "--json", json.dumps(outcome(**kw)))
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("metrics: ", r.stderr)
                self.assertIn(msg, r.stderr)
                self.assertEqual((self.team / "outcomes.jsonl").read_bytes(), before)

    def test_ids_auto_assigned_and_defaults(self):
        self.assertIn("added O-001 (request_fulfilled, pending)", self.add().stdout)
        self.assertIn("added O-002 (access_granted, verified)",
                      self.add(type="access_granted", status="verified", env="prod",
                               evidence=[{"type": "pim", "ref": "req-77"}]).stdout)
        self.add(id="O-010")
        self.assertIn("added O-011", self.add().stdout)
        rows = self.ledger()
        self.assertEqual([o["id"] for o in rows], ["O-001", "O-002", "O-010", "O-011"])
        self.assertEqual((rows[0]["status"], rows[0]["env"]), ("pending", None))

    def test_add_from_file(self):
        p = K.write(self.tmp / "o.json", json.dumps(outcome(type="maintenance_done")))
        self.assertIn("added O-001 (maintenance_done, pending)", self.ok("add", "--json", "@" + str(p)).stdout)


class Render(MetricsTest):
    def test_headlines_from_team_toml_and_team_name(self):
        ev = [{"type": "jira", "ref": "OPS-1"}]
        self.add(status="verified", evidence=ev)
        self.add(type="access_granted", status="verified", evidence=ev)
        self.add(type="bug_found", status="verified", env="prod", evidence=ev)
        self.add(type="bug_found", status="verified", env="dev", evidence=ev)      # dev bugs are not headline bugs
        self.add(type="bug_found", status="verified", env="prod", evidence=ev, date=day(-10))
        self.add(type="feature_delivered", status="verified", evidence=ev)         # not a headline type here
        self.add(type="request_fulfilled")                                         # pending: not counted
        r = self.ok("render")
        self.assertIn("wrote .team/scorecard.md (7 outcome(s), 6 verified)", r.stdout)
        md = self.scorecard()
        self.assertTrue(md.startswith("# Team scorecard: ops-squad\n"))
        head = md.split("## Headline")[1].split("## Counter-metrics")[0]
        labels = [l.split("|")[1].strip() for l in head.splitlines() if l.startswith("| ") and "outcome" not in l]
        self.assertEqual(labels, ["Service requests fulfilled", "Access granted (PIM / JIT / approvals)",
                                  "Bugs found (staging/prod)"])
        self.assertEqual(self.row(head, "Service requests fulfilled")[1:], ["1", "1", "0", "+1"])
        self.assertEqual(self.row(head, "Bugs found (staging/prod)")[1:], ["2", "1", "1", "+0"])
        self.assertIn("Pending (not counted): 1 (O-007 request_fulfilled)", md)
        self.assertIn("| O-006 | feature_delivered | verified |", md)

    def test_defaults_without_metrics_table(self):
        K.write(self.team / "team.toml", '[team]\nname = "plain"\n')
        self.ok("render")
        md = self.scorecard()
        self.assertTrue(md.startswith("# Team scorecard: plain\n"))
        self.row(md, "Features delivered (deployed + accepted)")
        self.row(md, "PRs reviewed")
        self.assertNotIn("| Service requests fulfilled |", md)


def make_store(path, rows):
    con = sqlite3.connect(path)
    try:
        con.execute("CREATE TABLE assistant_usage_events (id INTEGER PRIMARY KEY, session_id TEXT, model TEXT, "
                    "total_nano_aiu INTEGER, created_at TEXT)")
        con.executemany("INSERT INTO assistant_usage_events (session_id, model, total_nano_aiu, created_at) "
                        "VALUES (?, 'm', ?, ?)", rows)
        con.commit()
    finally:
        con.close()


class Usage(MetricsTest):
    def test_usage_local_snapshots_team_sessions_only(self):
        db = self.tmp / "session-store.db"
        make_store(db, [(SUP, 1_500_000_000, "2026-10-01T10:00:00Z"), (SUP, 500_000_000, "2026-10-02T10:00:00Z"),
                        (SEAT_BP, 3_000_000_000, "2026-10-02T11:00:00Z"), (SEAT_OPS, 1_000_000_000, "2026-10-03"),
                        (REUSE, 2_000_000_000, "2026-10-03T09:00:00Z"), (OUTSIDER, 100_000_000_000, "2026-10-03")])
        r = self.ok("usage", "--local", "--db", db)
        self.assertRegex(r.stdout, r"snapshot \S+: 4 session\(s\), 8\.0 credits cumulative \(supervisor 2\.0\)")
        snaps = {s["session_id"]: s for s in K.read_jsonl(self.team / "metrics" / "usage-snapshots.jsonl")}
        self.assertEqual(set(snaps), {SUP, SEAT_BP, SEAT_OPS, REUSE})
        self.assertEqual({sid: (s["role"], s["credits"], s["calls"]) for sid, s in snaps.items()},
                         {SUP: ("supervisor", 2.0, 2), SEAT_BP: ("blueprint", 3.0, 1), SEAT_OPS: ("ops", 1.0, 1),
                          REUSE: ("helpbot", 2.0, 1)})
        self.assertEqual(snaps[SUP]["last_at"], "2026-10-02T10:00:00Z")
        self.ok("render")
        md = self.scorecard()
        self.assertEqual(self.row(md, "AI credits (tracked, cumulative)")[1], "8.0")
        self.assertEqual(self.row(md, "Supervisor share of credits")[1], "2.0 (25%)")
        self.assertEqual(self.row(md, "AI credits per outcome")[1], "n/a (no verified outcomes)")

    def test_usage_without_team_ids_or_store(self):
        r = self.ok("usage", "--local", "--db", self.tmp / "missing.db")
        self.assertIn("0 session(s), 0.0 credits", r.stdout)
        (self.team / "team.local.json").unlink()
        db = self.tmp / "store.db"
        make_store(db, [(SUP, 1_000_000_000, "2026-10-01")])
        self.assertIn("0 session(s)", self.ok("usage", "--local", "--db", db).stdout)

    def test_usage_input_file(self):
        p = K.write(self.tmp / "usage.json", json.dumps([{"session_id": SUP, "credits": 4, "calls": 2},
                                                         {"session_id": SEAT_BP, "credits": 6}]))
        self.assertIn("2 session(s), 10.0 credits cumulative (supervisor 4.0)", self.ok("usage", "--input", p).stdout)
        self.ok("render")
        self.assertEqual(self.row(self.scorecard(), "Supervisor share of credits")[1], "4.0 (40%)")

    def test_reused_session_counts_only_after_it_joined(self):
        loc = json.loads((self.team / "team.local.json").read_text())
        loc["reuse_since"] = {REUSE: "2026-10-03T00:00:00Z"}
        K.write(self.team / "team.local.json", json.dumps(loc))
        db = self.tmp / "session-store.db"
        make_store(db, [(REUSE, 9_000_000_000, "2026-09-20T10:00:00Z"), (REUSE, 2_000_000_000, "2026-10-03T09:00:00.500Z"),
                        (SUP, 1_000_000_000, "2026-09-20T10:00:00Z")])
        self.ok("usage", "--local", "--db", db)
        snaps = {s["session_id"]: s for s in K.read_jsonl(self.team / "metrics" / "usage-snapshots.jsonl")}
        self.assertEqual((snaps[REUSE]["credits"], snaps[REUSE]["calls"]), (2.0, 1))
        self.assertEqual(snaps[SUP]["credits"], 1.0)  # only reused sessions are cut at their join time

    def test_usage_needs_a_source(self):
        r = self.m("usage")
        self.assertNotEqual(r.returncode, 0)

    def write_events(self, sid, lines):
        d = self.tmp / "state" / sid
        d.mkdir(parents=True, exist_ok=True)
        K.write(d / "events.jsonl", "".join(json.dumps(e) + "\n" for e in lines))

    def test_usage_from_events_jsonl_first(self):
        cp = lambda ts, n: {"type": "session.usage_checkpoint", "timestamp": ts, "data": {"totalNanoAiu": n}}
        rec = lambda ts: {"type": "session.usage_record", "timestamp": ts, "data": {"usage": {"cost": 1}}}
        self.write_events(SUP, [rec("2026-10-01T10:00:00Z"), cp("2026-10-01T10:00:01Z", 1_000_000_000),
                               rec("2026-10-02T10:00:00Z"), cp("2026-10-02T10:00:01Z", 3_000_000_000)])
        loc = json.loads((self.team / "team.local.json").read_text())
        loc["reuse_since"] = {REUSE: "2026-10-03T00:00:00Z"}
        K.write(self.team / "team.local.json", json.dumps(loc))
        self.write_events(REUSE, [cp("2026-09-20T10:00:00Z", 9_000_000_000), rec("2026-10-03T09:00:00Z"),
                                 cp("2026-10-03T09:00:01Z", 11_500_000_000)])
        db = self.tmp / "store.db"
        make_store(db, [(SEAT_BP, 4_000_000_000, "2026-10-02"), (SUP, 99_000_000_000, "2026-10-02")])
        r = self.ok("usage", "--local", "--db", db, "--state-dir", self.tmp / "state")
        snaps = {s["session_id"]: s for s in K.read_jsonl(self.team / "metrics" / "usage-snapshots.jsonl")}
        self.assertEqual({sid: (s["credits"], s["calls"]) for sid, s in snaps.items()},
                         {SUP: (3.0, 2), REUSE: (2.5, 1), SEAT_BP: (4.0, 1)})
        self.assertEqual(snaps[SUP]["last_at"], "2026-10-02T10:00:00Z")
        self.assertIn("3 session(s), 9.5 credits", r.stdout)

    def test_no_usage_found_warns_and_scorecard_says_unknown(self):
        r = self.ok("usage", "--local", "--db", self.tmp / "missing.db", "--state-dir", self.tmp / "none")
        self.assertIn("no usage found", r.stderr)
        self.ok("render")
        self.assertIn("unknown (no usage snapshot", self.row(self.scorecard(), "AI credits (tracked, cumulative)")[1])

    def test_stale_snapshot_scorecard_says_unknown(self):
        K.write(self.team / "metrics" / "usage-snapshots.jsonl", json.dumps(
            {"at": "2026-01-01T00:00:00+00:00", "session_id": SUP, "credits": 5.0, "calls": 1, "role": "supervisor"}) + "\n")
        self.ok("render")
        md = self.scorecard()
        for label in ("AI credits (tracked, cumulative)", "AI credits last 7 d", "Supervisor share of credits",
                      "AI credits per outcome"):
            self.assertIn("unknown (last usage snapshot 2026-01-01", self.row(md, label)[1])


def ev(type_, **data):
    return json.dumps({"type": type_, "timestamp": "2026-10-01T10:00:00Z", "data": data}) + "\n"

    def test_usage_sums_a_claude_seat_across_its_generations(self):
        old = "e5f6a7b8-5555-4555-8555-555555555555"
        loc = json.loads((self.team / "team.local.json").read_text())
        loc["members"] = {"blueprint": {"name": "acme:blueprint", "session_id": SEAT_BP, "generation": 2,
                                        "previous_sessions": [{"session_id": old, "generation": 1,
                                                               "until": "2026-10-02T00:00:00Z"}]}}
        K.write(self.team / "team.local.json", json.dumps(loc))
        db = self.tmp / "session-store.db"
        make_store(db, [(old, 1_000_000_000, "2026-10-01T10:00:00Z"), (SEAT_BP, 3_000_000_000, "2026-10-02T11:00:00Z")])
        self.ok("usage", "--local", "--db", db)
        snaps = {s["session_id"]: s for s in K.read_jsonl(self.team / "metrics" / "usage-snapshots.jsonl")}
        self.assertEqual({sid: (s["role"], s["credits"]) for sid, s in snaps.items()},
                         {old: ("blueprint", 1.0), SEAT_BP: ("blueprint", 3.0)})


class HumanInterventions(MetricsTest):
    def write_events(self, sid, lines):
        K.write(self.home / ".copilot" / "session-state" / sid / "events.jsonl", "".join(lines))

    def test_counts_asks_plans_and_typed_messages(self):
        self.write_events(SUP, [
            ev("user.message", content="kickoff prompt"),                        # first message: kickoff
            ev("tool.execution_start", toolName="ask_user", arguments={}),       # ask 1
            ev("tool.execution_start", toolName="exit_plan_mode"),               # plan 1
            ev("tool.execution_start", toolName="bash"),
            ev("user.message", content="please also check the cert"),            # typed 1
            ev("user.message", content="agent relay", source="agent"),
            ev("user.message", content="<cross_session_message from=x>hi</cross_session_message>"),
            ev("user.message", content="", transformedContent="wrapped cross_session_message"),
            '{"type": "user.message", "data": {broken\n',                       # unparseable: skipped
            ev("assistant.message", content="ok"),
        ])
        self.write_events(SEAT_BP, [
            ev("user.message", content="seat kickoff"),
            ev("tool.execution_start", toolName="AskUserQuestion"),             # ask 2
            ev("user.message", content="yes, go ahead"),                         # typed 2
        ])
        self.write_events(OUTSIDER, [ev("user.message", content="a"), ev("user.message", content="b"),
                                     ev("tool.execution_start", toolName="ask_user")])
        self.add(status="verified", evidence=[{"type": "jira", "ref": "OPS-1"}])
        self.ok("render")
        md = self.scorecard()
        self.assertEqual(self.row(md, "Human interventions")[1:],
                         ["5", "asks 2, plan approvals 1, typed messages 2 (2 session(s) read)"])
        self.assertEqual(self.row(md, "Human interventions per outcome")[1], "5.0")

    def test_reused_session_counts_only_after_it_joined(self):
        loc = json.loads((self.team / "team.local.json").read_text())
        loc["reuse_since"] = {REUSE: "2026-10-01T12:00:00Z"}
        K.write(self.team / "team.local.json", json.dumps(loc))
        at = lambda ts, *a, **k: ev(*a, **k).replace("2026-10-01T10:00:00Z", ts)
        self.write_events(REUSE, [
            ev("user.message", content="its own first prompt"),
            ev("tool.execution_start", toolName="ask_user"),
            ev("user.message", content="earlier typing"),
            at("2026-10-01T12:00:01Z", "user.message", content="<cross_session_message>team kickoff</cross_session_message>"),
            at("2026-10-01T13:00:00Z", "tool.execution_start", toolName="ask_user"),    # ask 1
            at("2026-10-01T13:05:00Z", "user.message", content="yes"),                  # typed 1
        ])
        self.ok("render")
        self.assertEqual(self.row(self.scorecard(), "Human interventions")[1:],
                         ["2", "asks 1, plan approvals 0, typed messages 1 (1 session(s) read)"])


class PiHost(MetricsTest):
    """host = "pi": usage and human interventions come from the members' Pi session files; cost is USD."""
    FORK = "c0ffee00-0000-4000-8000-0000000000aa"   # the adopted seat's own id (the fork of REUSE)

    def setUp(self):
        super().setUp()
        K.write(self.team / "team.toml", TOML.replace("[team]\n", '[team]\nhost = "pi"\n', 1))
        self.sessions = self.tmp / "agent" / "teams" / "ops-squad-1" / "sessions"
        K.write(self.team / "team.local.json", json.dumps({
            "supervisor": SUP, "seats": {"blueprint": SEAT_BP, "ops": [SEAT_OPS], "helpbot": self.FORK},
            "reuse": {"helpbot": REUSE}, "reuse_since": {REUSE: "2026-11-20T10:03:00Z"},
            "paths": {"pi_agent_dir": str(self.tmp / "agent"), "pi_session_dir": str(self.sessions), "pi_session_roots": []}}))
        K.pi_file(self.sessions, SUP, [K.pi_mail("task"), K.pi_assistant("a", 100, 0.25), K.pi_user("typed"),
                                       K.pi_assistant("b", 100, 0.5, calls=[("ask_human", {"question": "go?"})]),
                                       K.pi_tool_result("yes", "ask_human")])
        K.pi_file(self.sessions, SEAT_BP, [K.pi_assistant("c", 100, 1.0, calls=[("lab", {})]),
                                           K.pi_tool_result("nested", total=50, cost=0.125)])
        # adopted: the fork copied the thread's own history (10:01, 10:02) before it joined at 10:03
        K.pi_file(self.sessions, self.FORK, [K.pi_user("old question"), K.pi_assistant("old", 100, 2.0),
                                             K.pi_mail("welcome"), K.pi_assistant("new", 100, 0.0625), K.pi_user("later")],
                  start="2026-11-20T10:00:00")
        K.pi_file(self.tmp / "elsewhere", REUSE, [K.pi_assistant("the original thread", 100, 9.0)])
        K.pi_file(self.sessions, OUTSIDER, [K.pi_assistant("not a member", 100, 50.0)])

    def test_usage_is_usd_from_the_member_files(self):
        r = self.ok("usage", "--local")
        self.assertRegex(r.stdout, r"snapshot \S+: 3 session\(s\), 1\.94 USD cumulative \(supervisor 0\.75\)")
        snaps = {s["session_id"]: s for s in K.read_jsonl(self.team / "metrics" / "usage-snapshots.jsonl")}
        self.assertEqual({sid: (s["role"], s["credits"], s["calls"], s["unit"]) for sid, s in snaps.items()},
                         {SUP: ("supervisor", 0.75, 2, "usd"), SEAT_BP: ("blueprint", 1.125, 1, "usd"),
                          self.FORK: ("helpbot", 0.0625, 1, "usd")})  # no OUTSIDER, no REUSE; fork from 10:03
        self.add(status="verified", evidence=[{"type": "jira", "ref": "OPS-1"}])
        self.ok("render")
        md = self.scorecard()
        self.assertEqual(self.row(md, "Cost, USD (tracked, cumulative)")[1], "1.94")
        self.assertEqual(self.row(md, "Cost, USD per outcome")[1], "1.94")
        self.assertEqual(self.row(md, "Supervisor share of cost")[1], "0.75 (39%)")
        self.assertNotIn("AI credits", md)

    def test_human_interventions_are_ask_human_and_typed_messages(self):
        self.ok("render")
        self.assertEqual(self.row(self.scorecard(), "Human interventions")[1:],
                         ["3", "ask_human answers 1, typed messages 2 (3 session(s) read)"])

    def test_copilot_usage_still_works_with_a_broken_team_toml(self):
        K.write(self.team / "team.toml", "[team\n")
        K.write(self.tmp / "usage.json", json.dumps([{"session_id": SUP, "credits": 1.5, "calls": 2}]))
        r = self.ok("usage", "--input", self.tmp / "usage.json")
        self.assertIn("1.5 credits cumulative", r.stdout)

    def test_no_session_dir_is_an_error_not_a_copilot_fallback(self):
        loc = json.loads((self.team / "team.local.json").read_text())
        loc["paths"].pop("pi_session_dir")
        K.write(self.team / "team.local.json", json.dumps(loc))
        r = self.m("usage", "--local")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("paths.pi_session_dir is not set (run /team create on Pi)", r.stderr)


class ClaudeHost(MetricsTest):
    """host = "claude": usage in tokens from the transcripts (subagents once, earlier generations included) and the
    human-input count without the team's own prompts (design §8)."""
    OLD = "c0ffee00-0000-4000-8000-000000000005"
    OLD2 = "c0ffee00-0000-4000-8000-000000000006"

    def setUp(self):
        super().setUp()
        K.write(self.team / "team.toml", TOML.replace("[team]\n", '[team]\nhost = "claude"\n', 1))
        K.write(self.team / "team.local.json", json.dumps({
            "supervisor": SUP, "seats": {"blueprint": SEAT_BP},
            "members": {"blueprint": {"name": "acme:blueprint", "session_id": SEAT_BP, "generation": 2,
                                      "previous_sessions": [{"session_id": self.OLD, "generation": 1,
                                                             "until": "2026-11-28T09:00:00Z"}]}}}))
        K.claude_file(self.home, SUP, [K.claude_user("[team prompt: kickoff A-001]\nGo"),
                                       K.claude_assistant("a", "m1", inp=100, out=50, read=0, write=1000),
                                       K.claude_user("staff them now"),
                                       K.claude_assistant("q", "m2", inp=1, out=1, read=1000, write=0,
                                                          tools=[("t1", "AskUserQuestion")])])
        K.claude_file(self.home, SEAT_BP, [K.claude_assistant("a", "m1", inp=10, out=10, read=0, write=100),
                                           K.claude_assistant("a", "m1", inp=10, out=10, read=0, write=100)],
                      sub=[K.claude_assistant("s", "ms", inp=1, out=1, read=0, write=8)])
        K.claude_file(self.home, self.OLD, [K.claude_assistant("a", "m1", inp=5, out=5, read=0, write=40)])

    def test_usage_snapshots_tokens_per_seat_across_generations(self):
        r = self.ok("usage", "--local")
        self.assertIn("3 session(s), 1332 tokens cumulative (supervisor 1152)", r.stdout)
        snaps = {s["session_id"]: s for s in K.read_jsonl(self.team / "metrics" / "usage-snapshots.jsonl")}
        self.assertEqual({sid: (s["role"], s["credits"], s["unit"]) for sid, s in snaps.items()},
                         {SUP: ("supervisor", 1152.0, "tokens"), SEAT_BP: ("blueprint", 130.0, "tokens"),
                          self.OLD: ("blueprint", 50.0, "tokens")})
        self.assertEqual(snaps[SUP]["tokens"]["cache_read"], 1000)
        self.ok("render")
        md = self.scorecard()
        self.assertEqual(self.row(md, "Tokens (tracked, cumulative)")[1], "1332")
        self.assertNotIn("AI credits", md)
        self.assertEqual(self.row(md, "blueprint"), ["blueprint", "2", "180", "0", "3", "0"])  # both generations
        self.assertEqual(self.row(md, "Human interventions")[1], "2")
        self.assertIn("AskUserQuestion answers 1, typed messages 1", self.row(md, "Human interventions")[2])

    def test_render_sums_only_the_current_hosts_unit(self):
        """After a host switch the snapshot file holds AI credits (no unit) and tokens: render never adds them up."""
        K.write(self.team / "metrics" / "usage-snapshots.jsonl", "".join(json.dumps(s) + "\n" for s in [
            {"at": "2026-11-27T10:00:00+00:00", "session_id": SUP, "credits": 4200.0, "role": "supervisor"},
            {"at": "2026-11-27T10:00:00+00:00", "session_id": SEAT_BP, "credits": 300.0, "role": "blueprint"}]))
        self.ok("usage", "--local")
        self.ok("render")
        md = self.scorecard()
        self.assertEqual(self.row(md, "Tokens (tracked, cumulative)")[1], "1332")
        self.assertIn("2 snapshot row(s) in another unit left out (a host switch)",
                      self.row(md, "Tokens (tracked, cumulative)")[2])
        self.assertEqual(self.row(md, "Supervisor share of tokens")[1], "1152 (86%)")

    def test_a_session_a_repair_replaced_counts_in_the_same_generation(self):
        loc = json.loads((self.team / "team.local.json").read_text())
        loc["members"]["supervisor"] = {"name": "acme:supervisor", "session_id": SUP, "generation": 1,
                                        "previous_sessions": [{"session_id": self.OLD2, "generation": 1,
                                                               "until": "2026-11-28T09:30:00Z", "replaced": True}]}
        K.write(self.team / "team.local.json", json.dumps(loc))
        K.claude_file(self.home, self.OLD2, [K.claude_assistant("a", "m9", inp=7, out=3, read=0, write=10)])
        self.ok("usage", "--local")
        self.ok("render")
        self.assertEqual(self.row(self.scorecard(), "supervisor")[:3], ["supervisor", "1", "1172"])  # 1152 + 20

    def test_a_reused_session_counts_from_when_it_joined(self):
        K.claude_file(self.home, SUP, [K.claude_user("old question", at="2026-11-20T10:00:00Z"),
                                       K.claude_assistant("old", "m0", at="2026-11-20T10:00:05Z", inp=1, out=1, read=0,
                                                          write=9_000),
                                       K.claude_user("[team prompt: kickoff A-001]\nGo", at="2026-11-28T10:00:00Z"),
                                       K.claude_assistant("a", "m1", at="2026-11-28T10:00:05Z", inp=100, out=50, read=0,
                                                          write=1000)])
        loc = json.loads((self.team / "team.local.json").read_text())
        loc.update(reuse={"supervisor": SUP}, reuse_since={SUP: "2026-11-28T09:00:00Z"})
        K.write(self.team / "team.local.json", json.dumps(loc))
        self.ok("usage", "--local")
        snaps = {s["session_id"]: s for s in K.read_jsonl(self.team / "metrics" / "usage-snapshots.jsonl")}
        self.assertEqual(snaps[SUP]["credits"], 1150.0)  # the 9,002 tokens before it joined are not the team's
        self.ok("render")
        self.assertIn("typed messages 0", self.row(self.scorecard(), "Human interventions")[2])


class Run(MetricsTest):
    def no_gh_env(self):
        empty = self.tmp / "empty-bin"
        empty.mkdir(exist_ok=True)
        return K.base_env(self.home, PATH=empty)

    def test_run_local_with_no_outcomes_and_no_gh(self):
        r = self.ok("run", "--local", env=self.no_gh_env())
        self.assertIn("refreshed 0 PR ref(s)", r.stdout)
        self.assertIn("0 session(s)", r.stdout)
        self.assertIn("wrote .team/scorecard.md (0 outcome(s), 0 verified)", r.stdout)
        md = self.scorecard()
        self.assertIn("# Team scorecard: ops-squad", md)
        self.assertEqual(self.row(md, "Human interventions")[1], "0")

    def test_run_with_a_pr_outcome_warns_without_gh(self):
        self.add(type="pr_reviewed", refs={"prs": ["example/blueprint#12"]})
        r = self.ok("run", "--local", env=self.no_gh_env())
        self.assertIn("warn: O-001 example/blueprint#12:", r.stderr)
        self.assertIn("refreshed 0 PR ref(s)", r.stdout)
        self.assertIn("| O-001 | pr_reviewed | pending |", self.scorecard())


if __name__ == "__main__":
    unittest.main()
