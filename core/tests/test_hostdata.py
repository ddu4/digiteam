"""Tests for toolkit/bin/hostdata.py: the team's host and the Pi path resolution (flag > TEAM_PI_* env >
team.local.json paths.pi_* > Pi's default; an empty value counts as unset at every source).

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_hostdata.py' -v
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

TOOLKIT = Path(__file__).resolve().parents[1] / "toolkit" / "bin"
sys.path.insert(0, str(TOOLKIT))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
import hostdata as HD  # noqa: E402
import teamkit as K  # noqa: E402

HOME = "/home/u"
BASE_ENV = {"HOME": HOME}


def resolve(flags=None, paths=None, env=None, cwd="/work"):
    return HD.pi_paths(flags, {"paths": paths} if paths is not None else {}, {**BASE_ENV, **(env or {})}, cwd)


class Host(unittest.TestCase):
    def test_host_defaults_to_copilot(self):
        for cfg in (None, {}, {"team": {}}, {"team": {"host": None}}, {"team": {"host": ""}}):
            with self.subTest(cfg=cfg):
                self.assertEqual(HD.host(cfg), "copilot")
                self.assertIsNone(HD.host_error(cfg))

    def test_known_and_unknown_hosts(self):
        self.assertEqual(HD.host({"team": {"host": "pi"}}), "pi")
        self.assertIsNone(HD.host_error({"team": {"host": "copilot"}}))
        for bad in ("Pi", "vscode", 3):
            with self.subTest(bad=bad):
                self.assertNotEqual(HD.host({"team": {"host": bad}}), "pi")  # never treated as Pi
                self.assertIn("[team].host must be one of copilot, pi", HD.host_error({"team": {"host": bad}}))


class PiPaths(unittest.TestCase):
    """Contract ext--core §1.2, one row per source, each value on its own."""

    def check(self, key, expect, source, **kw):
        p = resolve(**kw)
        self.assertEqual(p[key], expect)
        self.assertEqual(p["source"][{"agent_dir": "pi_agent_dir", "session_dir": "pi_session_dir",
                                      "session_roots": "pi_session_roots"}[key]], source)

    def test_agent_dir_precedence(self):
        everything = dict(flags={"pi_agent_dir": "/f"}, env={"TEAM_PI_AGENT_DIR": "/e", "PI_CODING_AGENT_DIR": "/pi"},
                          paths={"pi_agent_dir": "/p"})
        self.check("agent_dir", "/f", "flag", **everything)
        self.check("agent_dir", "/e", "env", env=everything["env"], paths=everything["paths"])
        self.check("agent_dir", "/p", "paths", env={"PI_CODING_AGENT_DIR": "/pi"}, paths=everything["paths"])
        self.check("agent_dir", "/pi", "default", env={"PI_CODING_AGENT_DIR": "/pi"})
        self.check("agent_dir", f"{HOME}/.pi/agent", "default")

    def test_agent_dir_empty_values_fall_through(self):
        self.check("agent_dir", "/p", "paths", flags={"pi_agent_dir": ""}, env={"TEAM_PI_AGENT_DIR": ""},
                   paths={"pi_agent_dir": "/p"})
        self.check("agent_dir", f"{HOME}/.pi/agent", "default", flags={"pi_agent_dir": ""},
                   env={"TEAM_PI_AGENT_DIR": "", "PI_CODING_AGENT_DIR": ""}, paths={"pi_agent_dir": ""})

    def test_agent_dir_tilde_only_in_pis_own_variable(self):
        self.check("agent_dir", HOME, "default", env={"PI_CODING_AGENT_DIR": "~"})
        self.check("agent_dir", f"{HOME}/pi-agent", "default", env={"PI_CODING_AGENT_DIR": "~/pi-agent"})
        self.check("agent_dir", "~/rec", "paths", paths={"pi_agent_dir": "~/rec"})  # recorded paths are absolute

    def test_session_dir_precedence_and_no_default(self):
        self.check("session_dir", "/f", "flag", flags={"pi_session_dir": "/f"}, env={"TEAM_PI_SESSION_DIR": "/e"},
                   paths={"pi_session_dir": "/p"})
        self.check("session_dir", "/e", "env", env={"TEAM_PI_SESSION_DIR": "/e"}, paths={"pi_session_dir": "/p"})
        self.check("session_dir", "/p", "paths", paths={"pi_session_dir": "/p"})
        self.check("session_dir", None, "unset", env={"PI_CODING_AGENT_DIR": "/pi"})  # never derived
        self.check("session_dir", None, "unset", flags={"pi_session_dir": ""}, env={"TEAM_PI_SESSION_DIR": ""},
                   paths={"pi_session_dir": ""})

    def test_session_roots_precedence(self):
        env = {"TEAM_PI_SESSION_ROOTS": os.pathsep.join(["/e1", "", "/e2"]), "PI_CODING_AGENT_SESSION_DIR": "/pi"}
        self.check("session_roots", ["/f1", "/f2"], "flag", flags={"pi_session_roots": ["/f1", "", "/f2"]}, env=env,
                   paths={"pi_session_roots": ["/p"]})
        self.check("session_roots", ["/e1", "/e2"], "env", env=env, paths={"pi_session_roots": ["/p"]})
        self.check("session_roots", ["/p"], "paths", env={"PI_CODING_AGENT_SESSION_DIR": "/pi"},
                   paths={"pi_session_roots": ["/p"]})
        self.check("session_roots", ["/pi"], "default", env={"PI_CODING_AGENT_SESSION_DIR": "/pi"})
        self.check("session_roots", [], "default")

    def test_session_roots_empty_values_and_a_recorded_empty_list(self):
        self.check("session_roots", ["/pi"], "default", flags={"pi_session_roots": [""]},
                   env={"TEAM_PI_SESSION_ROOTS": "", "PI_CODING_AGENT_SESSION_DIR": "/pi"})
        self.check("session_roots", ["/pi"], "default", env={"TEAM_PI_SESSION_ROOTS": os.pathsep,
                                                             "PI_CODING_AGENT_SESSION_DIR": "/pi"})
        # [] is a recorded value (no extra roots), not "unset": Pi's variable doesn't override it
        self.check("session_roots", [], "paths", env={"PI_CODING_AGENT_SESSION_DIR": "/pi"},
                   paths={"pi_session_roots": []})
        self.check("session_roots", [], "default", env={"PI_CODING_AGENT_SESSION_DIR": ""})
        self.check("session_roots", [], "default", paths={"pi_session_roots": "/not-a-list"})

    def test_relative_and_tilde_pi_session_dir(self):
        self.check("session_roots", ["/work/sess"], "default", env={"PI_CODING_AGENT_SESSION_DIR": "sess"})
        self.check("session_roots", [f"{HOME}/s"], "default", env={"PI_CODING_AGENT_SESSION_DIR": "~/s"})

    def test_reads_os_environ_by_default(self):
        old = {k: os.environ.get(k) for k in ("TEAM_PI_SESSION_DIR",)}
        os.environ["TEAM_PI_SESSION_DIR"] = "/from-environ"
        try:
            self.assertEqual(HD.pi_paths()["session_dir"], "/from-environ")
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


class Record(unittest.TestCase):
    def test_to_record_realpaths_and_omits_an_unset_session_dir(self):
        with tempfile.TemporaryDirectory() as d:
            real = os.path.realpath(d)
            os.makedirs(os.path.join(real, "agent"))
            os.symlink(os.path.join(real, "agent"), os.path.join(real, "link"))
            rec = HD.to_record({"agent_dir": os.path.join(real, "link"), "session_dir": os.path.join(real, "link", "s"),
                                "session_roots": [os.path.join(real, "link")]})
            self.assertEqual(rec, {"pi_agent_dir": os.path.join(real, "agent"),
                                   "pi_session_dir": os.path.join(real, "agent", "s"),
                                   "pi_session_roots": [os.path.join(real, "agent")]})
            self.assertNotIn("pi_session_dir", HD.to_record({"agent_dir": real, "session_dir": None,
                                                             "session_roots": []}))

    def test_cli_flags(self):
        ap = argparse.ArgumentParser()
        HD.add_pi_args(ap)
        a = ap.parse_args(["--pi-agent-dir", "/a", "--pi-session-dir", "/s", "--pi-session-root", "/r1",
                           "--pi-session-root", "/r2"])
        self.assertEqual(HD.pi_flags(a), {"pi_agent_dir": "/a", "pi_session_dir": "/s", "pi_session_roots": ["/r1", "/r2"]})
        none = HD.pi_flags(ap.parse_args([]))
        self.assertEqual(none, {"pi_agent_dir": None, "pi_session_dir": None, "pi_session_roots": None})
        self.assertFalse(HD.any_pi_flag(none))
        self.assertFalse(HD.any_pi_flag(HD.pi_flags(ap.parse_args(["--pi-session-root", ""]))))
        self.assertTrue(HD.any_pi_flag(HD.pi_flags(a)))


class MissingSessionDir(unittest.TestCase):
    def test_require_session_dir_exits_1_with_the_contract_message(self):
        r = subprocess.run([sys.executable, "-c", "import hostdata; hostdata.require_session_dir({'session_dir': None})"],
                           cwd=TOOLKIT, capture_output=True, text=True,
                           env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.strip(), "team: paths.pi_session_dir is not set (run /team create on Pi)")
        self.assertEqual(HD.require_session_dir({"session_dir": "/s"}), "/s")


GOLDEN = sorted(K.PI_FIXTURES.glob("*.jsonl"))


def facts(path):
    header, entries = HD.pi_read(path)
    u = HD.pi_usage(entries)
    return {"id": header["id"], "cwd": header["cwd"],
            "name": HD.pi_name(entries),
            "teamIds": [e["details"]["teamId"] for e in entries if e.get("customType") == HD.TEAM_MAIL],
            "transcript": [[t["role"], t["text"]] for t in HD.pi_turns(entries)],
            "tokens": u["tokens"], "cost": u["cost"],
            "counts": [u["user_messages"], u["calls"], u["tool_calls"], u["tool_results"], u["messages"]],
            "context": HD.pi_context(entries)["tokens"], "human": HD.pi_human_input(entries)}


class PiGolden(unittest.TestCase):
    """Real Pi 1.6.0 files (fixtures/pi/README.md). Pi's own numbers (get_session_stats) are the authority."""

    def test_every_file_matches_what_pi_reported(self):
        self.assertEqual([f.name for f in GOLDEN], ["1-interventions.jsonl", "2-usage.jsonl", "3-torn.jsonl",
                                                    "4-adopted.jsonl", "6-trailing.jsonl", "7-compacted.jsonl"])
        for f in GOLDEN:
            exp = json.loads(f.with_name(f.name.replace(".jsonl", ".expect.json")).read_text())
            ps = exp["piSessionStats"]
            with self.subTest(f.name):
                before = (f.read_bytes(), f.stat().st_mtime_ns)
                got = facts(f)
                self.assertEqual((got["id"], got["cwd"], got["name"]), (exp["sessionId"], exp["header"]["cwd"], exp.get("name")))
                self.assertEqual(got["teamIds"], exp["teamIds"])
                self.assertEqual(got["transcript"], exp["transcript"])
                self.assertEqual(got["tokens"], ps["tokens"])
                self.assertEqual(got["cost"], ps["cost"])
                self.assertEqual(got["counts"], [ps[k] for k in ("userMessages", "assistantMessages", "toolCalls",
                                                                  "toolResults", "totalMessages")])
                self.assertEqual(got["context"], exp["context"]["usageOnly"])
                self.assertEqual([got["human"]["typed"], got["human"]["asks"]],
                                 [exp["humanInput"]["userMessages"], exp["humanInput"]["askHumanCalls"]])
                self.assertEqual((f.read_bytes(), f.stat().st_mtime_ns), before)  # read-only, nothing repaired

    def test_context_is_usage_only(self):
        trailing = json.loads((K.PI_FIXTURES / "6-trailing.expect.json").read_text())["context"]
        self.assertLess(facts(K.PI_FIXTURES / "6-trailing.jsonl")["context"], trailing["piWithTrailingEstimate"])
        self.assertIsNone(facts(K.PI_FIXTURES / "7-compacted.jsonl")["context"])  # a compaction nobody answered

    def test_torn_last_line_is_skipped(self):
        torn, whole = facts(K.PI_FIXTURES / "3-torn.jsonl"), facts(K.PI_FIXTURES / "1-interventions.jsonl")
        self.assertFalse((K.PI_FIXTURES / "3-torn.jsonl").read_bytes().endswith(b"\n"))
        self.assertEqual({k: v for k, v in torn.items() if k != "id"}, {k: v for k, v in whole.items() if k != "id"})

    def test_list_threads_over_every_kind_of_dir(self):
        exp = json.loads((K.PI_FIXTURES / "5-roots.expect.json").read_text())
        root = K.PI_FIXTURES / "5-roots"
        rows = HD.pi_list_threads({"agent_dir": str(root / "agent"), "session_roots": [str(root / "custom")],
                                   "session_dir": None})
        got = sorted((r["id"], r["cwd"], r["name"] if r["name_source"] == "pi" else None, r["summary"],
                      os.path.relpath(r["file"], root)) for r in rows)
        self.assertEqual(got, sorted((t["id"], t["cwd"], t["name"], t["firstUserText"], t["file"]) for t in exp["threads"]))
        self.assertEqual(rows, sorted(rows, key=lambda r: r["last_activity"], reverse=True))
        team = next(r for r in rows if r["name_source"] == "pi")
        self.assertEqual((team["turns"], team["format"], team["capsule"]), (1, 3, None))


class PiSynthetic(unittest.TestCase):
    def setUp(self):
        self.dir = K.tmpdir(self, "pi-files-")

    def test_abandoned_branch_compaction_and_nested_usage(self):
        f = K.pi_file(self.dir, "s1", [
            K.pi_user("q1"), K.pi_assistant("a1", 100, 0.01, calls=[("lab", {"x": 1})]),
            K.pi_tool_result("nested", total=500, cost=0.02),                                   # 3: nested model work
            K.pi_user("q2 abandoned"), K.pi_assistant("a2 abandoned", 200),                       # 4, 5
            {"type": "branch_summary", "summary": "explored", "usage": K.pi_usage(50), "parent": 2},
            K.pi_user("q3"), K.pi_assistant("a3", 300, 0.04),
            {"type": "compaction", "summary": "compacted", "usage": K.pi_usage(40)}, K.pi_user("q4")])
        _, es = HD.pi_read(f)
        self.assertEqual([t["role"] for t in HD.pi_turns(es)],
                         ["user", "assistant", "toolResult", "branch_summary", "user", "assistant", "compaction", "user"])
        self.assertEqual(HD.pi_turns(es)[1]["text"], 'a1\n→ lab({"x":1})')
        self.assertIn("q2 abandoned", [t["text"] for t in HD.pi_turns(es, all_branches=True)])
        u = HD.pi_usage(es)  # every branch, like Pi's getSessionStats
        self.assertEqual(u["tokens"]["total"], 100 + 500 + 200 + 50 + 300 + 40)
        self.assertEqual((u["calls"], u["tool_calls"], u["tool_results"], u["user_messages"]), (3, 1, 1, 4))
        self.assertAlmostEqual(u["cost"], 0.07)
        self.assertIsNone(HD.pi_context(es)["tokens"])  # compacted, nobody answered yet
        f = K.pi_file(self.dir, "s2", [K.pi_user("q"), K.pi_assistant("a", 300),
                                       {"type": "compaction", "summary": "c", "usage": K.pi_usage(10)},
                                       K.pi_user("q"), K.pi_assistant("b", 700), K.pi_assistant("stopped", 900, stop="aborted"),
                                       K.pi_assistant("failed", 950, stop="error")])
        ctx = HD.pi_context(HD.pi_read(f)[1])
        self.assertEqual((ctx["tokens"], ctx["model"]), (700, "faux-1"))  # aborted and error answers don't count

    def test_context_without_total_tokens_sums_the_parts(self):
        a = K.pi_assistant("a")
        a["message"]["usage"] = {"input": 1, "output": 2, "cacheRead": 30, "cacheWrite": 400}
        self.assertEqual(HD.pi_context(HD.pi_read(K.pi_file(self.dir, "s", [a]))[1])["tokens"], 433)

    def test_torn_malformed_and_foreign_lines_are_skipped_and_nothing_is_written(self):
        f = K.pi_file(self.dir, "s", [K.pi_user("q"), K.pi_assistant("a", 100)], tail='{"type":"message","mess')
        lines = f.read_text().split("\n")
        lines.insert(2, "{not json")
        lines.insert(2, "[1, 2]")
        f.write_text("\n".join(lines))
        before = (f.read_bytes(), f.stat().st_mtime_ns)
        header, es = HD.pi_read(f)
        self.assertEqual(header["id"], "s")
        self.assertEqual([t["text"] for t in HD.pi_turns(es)], ["q", "a"])
        self.assertEqual((f.read_bytes(), f.stat().st_mtime_ns), before)
        f.write_text('{"type":"message"}\n')  # no header on line 1
        self.assertIsNone(HD.pi_read(f)[0])

    def test_old_linear_file_without_ids_is_one_branch(self):
        f = K.pi_file(self.dir, "old", [K.pi_user("q"), K.pi_assistant("a", 100), K.pi_user("q2")], ids=False)
        self.assertEqual([t["text"] for t in HD.pi_turns(HD.pi_read(f)[1])], ["q", "a", "q2"])

    def test_name_is_the_latest_session_info_and_an_empty_one_clears_it(self):
        info = lambda n: {"type": "session_info", "name": n}
        for names, want in ((["old", "new"], "new"), (["old", ""], None), (["old", "  "], None), ([" spaced  "], "spaced"),
                            (["old", None], None), ([], None)):
            with self.subTest(names=names):
                es = HD.pi_read(K.pi_file(self.dir, "s", [info(n) for n in names] + [K.pi_user("q")]))[1]
                self.assertEqual(HD.pi_name(es), want)
                row = HD.pi_list_threads({"agent_dir": str(self.dir / "none"), "session_roots": [str(self.dir)],
                                          "session_dir": None})[0]
                self.assertEqual((row["name"], row["name_source"]), (want, "pi") if want else ("q", "first_message"))
                for f in self.dir.glob("*.jsonl"):
                    f.unlink()

    def test_odd_values_count_as_nothing(self):
        a = K.pi_assistant("a")
        a["message"]["usage"] = {"totalTokens": "100", "input": True, "output": "2", "cacheRead": 7, "cacheWrite": None,
                                 "cost": {"total": "0.5"}}
        b = {"type": "message", "message": {"role": "assistant", "content": 3, "usage": {"totalTokens": 9}}}
        es = HD.pi_read(K.pi_file(self.dir, "s", [a, b, {"type": "message", "message": {"role": "user", "content": None}}]))[1]
        self.assertEqual(HD.pi_usage(es)["tokens"], {"input": 0, "output": 0, "cacheRead": 7, "cacheWrite": 0, "total": 7})
        self.assertEqual(HD.pi_usage(es)["cost"], 0)
        self.assertEqual(HD.pi_context(es)["tokens"], 9)
        self.assertEqual(HD.pi_context(es[:1])["tokens"], 7)  # a string totalTokens counts as none: the parts
        self.assertEqual(HD.pi_human_input(es), {"asks": 0, "typed": 1})
        self.assertEqual([t["text"] for t in HD.pi_turns(es)], ["a", "", ""])

    def test_a_context_edit_invalidates_earlier_usage_like_a_compaction(self):
        es = HD.pi_read(K.pi_file(self.dir, "s", [K.pi_user("q"), K.pi_assistant("a", 500), {"type": "context_edit"}]))[1]
        self.assertIsNone(HD.pi_context(es)["tokens"])
        es = HD.pi_read(K.pi_file(self.dir, "t", [K.pi_user("q"), K.pi_assistant("a", 500), {"type": "context_edit"},
                                                  K.pi_assistant("b", 600)]))[1]
        self.assertEqual(HD.pi_context(es)["tokens"], 600)

    def test_last_activity_is_utc_and_a_bom_is_ignored(self):
        f = K.pi_file(self.dir, "s", [K.pi_user("q")])
        lines = f.read_text().splitlines()
        e = json.loads(lines[1])
        e["timestamp"] = "2026-11-20T12:30:00+02:00"
        f.write_text("\ufeff" + lines[0] + "\n" + json.dumps(e) + "\n")
        row = HD.pi_list_threads({"agent_dir": str(self.dir / "none"), "session_roots": [str(self.dir)], "session_dir": None})[0]
        self.assertEqual((row["id"], row["last_activity"]), ("s", "2026-11-20T10:30:00Z"))

    def test_since_leaves_out_earlier_history(self):
        es = HD.pi_read(K.pi_file(self.dir, "s", [K.pi_user("before"), K.pi_assistant("a", 100, 0.5),
                                                  K.pi_user("after"), K.pi_assistant("b", 200, 0.25, calls=[("ask_human", {})])],
                                  start="2026-11-20T10:00:00"))[1]
        since = datetime(2026, 11, 20, 10, 3, tzinfo=timezone.utc)  # entries are a minute apart from 10:01
        self.assertEqual((HD.pi_usage(es, since)["calls"], HD.pi_usage(es, since)["cost"]), (1, 0.25))
        self.assertEqual(HD.pi_human_input(es, since), {"asks": 1, "typed": 1})
        self.assertEqual(HD.pi_human_input(es), {"asks": 1, "typed": 2})


class PiFiles(unittest.TestCase):
    def setUp(self):
        self.dir = K.tmpdir(self, "pi-dirs-")
        self.agent = self.dir / "agent"
        self.team = self.agent / "teams" / "demo-1" / "sessions"
        self.paths = {"agent_dir": str(self.agent), "session_dir": str(self.team), "session_roots": [str(self.dir / "custom")]}

    def test_member_file_is_the_newest_match_in_the_team_dir(self):
        old = K.pi_file(self.team, "m1", [K.pi_user("old")], start="2026-11-20T09:00:00")
        new = K.pi_file(self.team, "m1", [K.pi_user("new")], start="2026-11-20T08:00:00")  # named older, written later
        os.utime(old, (1_000_000, 1_000_000))
        self.assertEqual(HD.pi_member_file(self.paths, "m1"), str(new))
        self.assertIsNone(HD.pi_member_file(self.paths, "nobody"))
        K.pi_file(self.agent / "sessions" / "--work--", "m2", [K.pi_user("elsewhere")])
        self.assertIsNone(HD.pi_member_file(self.paths, "m2"))  # members live in the team dir only
        with self.assertRaises(SystemExit) as cm:
            HD.pi_member_file({**self.paths, "session_dir": None}, "m1")
        self.assertEqual(cm.exception.code, f"team: {HD.MISSING_SESSION_DIR}")

    def test_find_file_scans_every_dir_once(self):
        a = K.pi_file(self.agent / "sessions" / "--work--", "t1", [K.pi_user("per cwd")])
        b = K.pi_file(self.dir / "custom", "t2", [K.pi_user("custom root")], cwd="/elsewhere")
        c = K.pi_file(self.agent / "teams" / "other-2" / "sessions", "t3", [K.pi_user("another team")])
        d = K.pi_file(self.team, "t4", [K.pi_user("this team")], name="demo: api")
        os.symlink(self.agent / "sessions" / "--work--", self.dir / "link")
        paths = {**self.paths, "session_roots": [str(self.dir / "custom"), str(self.dir / "link")]}
        self.assertEqual(sorted(HD.pi_files(paths)), sorted(map(str, (a, b, c, d))))  # the link adds nothing
        self.assertEqual([HD.pi_find_file(paths, s) for s in ("t1", "t2", "t3", "t4", "t5")],
                         [str(a), str(b), str(c), str(d), None])
        rows = {r["id"]: r for r in HD.pi_list_threads(paths, exclude={"t3"})}
        self.assertEqual(sorted(rows), ["t1", "t2", "t4"])
        self.assertEqual((rows["t4"]["name"], rows["t4"]["name_source"]), ("demo: api", "pi"))
        self.assertEqual((rows["t2"]["name"], rows["t2"]["name_source"], rows["t2"]["cwd"]),
                         ("custom root", "first_message", "/elsewhere"))

    def test_members_and_join_times_follow_adoption(self):
        loc = {"supervisor": "sup", "seats": {"api": "fork", "ops": ["o1"]}, "reuse": {"api": "orig"},
               "reuse_since": {"orig": "2026-11-20T10:03:00Z"}}
        self.assertEqual(HD.pi_members(loc), {"sup": "supervisor", "fork": "api", "o1": "ops"})
        self.assertEqual(HD.pi_joined(loc), {"fork": datetime(2026, 11, 20, 10, 3, tzinfo=timezone.utc)})


def plugin_dir(path, cli=True):
    """A directory that looks like a team plugin checkout (bin/team present unless cli=False)."""
    path = Path(path)
    (path / "bin").mkdir(parents=True, exist_ok=True)
    if cli:
        K.write(path / "bin" / "team", "#!/usr/bin/env python3\n")
    return str(path)


P = HD.CLAUDE_PLUGIN  # the plugin's name in Claude Code


class ClaudePlugin(unittest.TestCase):
    """hostdata.claude_team_plugin(): env > paths.claude_team_plugin > the installed copy (design §7.1;
    a directory marketplace gives its source dir, where Claude Code runs the plugin's hooks from)."""

    def setUp(self):
        self.tmp = K.tmpdir(self, "claude-plugin-")
        self.home = self.tmp / "home"
        self.cfg = self.home / ".claude"
        self.root = self.tmp / "ctx"
        self.root.mkdir(parents=True)
        self.env = {"HOME": str(self.home)}

    def install(self, entries, known=None, settings=None):
        K.write(self.cfg / "plugins" / "installed_plugins.json", json.dumps({"version": 2, "plugins": entries}))
        K.write(self.cfg / "plugins" / "known_marketplaces.json", json.dumps(known or {}))
        if settings is not None:
            K.write(self.cfg / "settings.json", json.dumps(settings))

    def resolve(self, local=None, **env):
        return HD.claude_team_plugin(local=local or {}, env={**self.env, **env}, root=str(self.root))

    def test_env_then_paths_then_nothing(self):
        dev, env_dir = plugin_dir(self.tmp / "dev"), plugin_dir(self.tmp / "envdir")
        local = {"paths": {"claude_team_plugin": dev}}
        self.assertEqual(self.resolve(local, CLAUDE_TEAM_PLUGIN_ROOT=env_dir),
                         {"root": env_dir, "source": "env", "enabled": None})
        self.assertEqual(self.resolve(local, CLAUDE_TEAM_PLUGIN_ROOT=""), {"root": dev, "source": "paths", "enabled": None})
        no_cli = plugin_dir(self.tmp / "half", cli=False)  # a candidate without bin/team is skipped
        self.assertEqual(self.resolve(local, CLAUDE_TEAM_PLUGIN_ROOT=no_cli)["source"], "paths")
        self.assertEqual(self.resolve(), {"root": None, "source": "none", "enabled": None})

    def test_installed_copy_prefers_this_projects_entry_and_reports_enabled(self):
        user, proj = plugin_dir(self.tmp / "cache/u/1.0"), plugin_dir(self.tmp / "cache/p/1.1")
        other = plugin_dir(self.tmp / "cache/o/1.2")
        self.install({f"{P}@mkt": [{"scope": "user", "installPath": user},
                                          {"scope": "project", "projectPath": str(self.tmp / "elsewhere"), "installPath": other},
                                          {"scope": "project", "projectPath": str(self.tmp), "installPath": proj}],
                      f"{P}work@mkt": [{"scope": "user", "installPath": other}]},
                     settings={"enabledPlugins": {f"{P}@mkt": True}})
        self.assertEqual(self.resolve(), {"root": proj, "source": "installed", "enabled": True})
        K.write(self.root / ".claude" / "settings.json", json.dumps({"enabledPlugins": {f"{P}@mkt": False}}))
        self.assertFalse(self.resolve()["enabled"])  # the project's settings override the user's
        K.write(self.root / ".claude" / "settings.local.json", json.dumps({"enabledPlugins": {f"{P}@mkt": True}}))
        self.assertTrue(self.resolve()["enabled"])
        Path(proj, "bin", "team").unlink()  # the project's copy is gone: the user's is next
        self.assertEqual(self.resolve()["root"], user)

    def test_this_projects_install_wins_across_marketplaces(self):
        user, proj = plugin_dir(self.tmp / "cache/a/1"), plugin_dir(self.tmp / "cache/b/1")
        self.install({f"{P}@a": [{"scope": "user", "installPath": user}],
                      f"{P}@b": [{"scope": "project", "projectPath": str(self.root), "installPath": proj}]})
        self.assertEqual(self.resolve()["root"], proj)
        here = plugin_dir(self.tmp / "cache/c/1")  # `claude plugin install --scope local`: this checkout only
        elsewhere = plugin_dir(self.tmp / "cache/d/1")
        self.install({f"{P}@a": [{"scope": "user", "installPath": user}],
                      f"{P}@b": [{"scope": "project", "projectPath": str(self.root), "installPath": proj}],
                      f"{P}@c": [{"scope": "local", "projectPath": str(self.root), "installPath": here}],
                      f"{P}@d": [{"scope": "local", "projectPath": str(self.tmp / "other"), "installPath": elsewhere}]})
        self.assertEqual(self.resolve()["root"], here)

    def test_a_directory_marketplace_resolves_to_its_source_dir(self):
        mkt = self.tmp / "mkt"
        src = plugin_dir(mkt / "claude-team")
        cache = plugin_dir(self.tmp / "cache/mkt/claude-team/0.1.0")
        K.write(mkt / ".claude-plugin" / "marketplace.json",
                json.dumps({"name": "mkt", "plugins": [{"name": P, "source": "./claude-team"}]}))
        known = {"mkt": {"source": {"source": "directory", "path": str(mkt)}}}
        self.install({f"{P}@mkt": [{"scope": "user", "installPath": cache}]}, known)
        self.assertEqual(self.resolve(), {"root": src, "source": "marketplace-dir", "enabled": None})
        for source in ({"source": "github", "repo": "ddu4/claude-team"}, "/abs/claude-team", "https://x/claude-team"):
            with self.subTest(source=source):  # only a relative path in the marketplace maps to its dir
                K.write(mkt / ".claude-plugin" / "marketplace.json",
                        json.dumps({"name": "mkt", "plugins": [{"name": P, "source": source}]}))
                self.assertEqual(self.resolve()["source"], "installed")
                self.assertEqual(self.resolve()["root"], cache)
        known = {"mkt": {"source": {"source": "github", "repo": "ddu4/x"}}}
        self.install({f"{P}@mkt": [{"scope": "user", "installPath": cache}]}, known)
        self.assertEqual(self.resolve()["source"], "installed")

    def test_claude_config_dir_moves_the_registry(self):
        alt = self.tmp / "alt-config"
        cache = plugin_dir(self.tmp / "cache/x/1")
        K.write(alt / "plugins" / "installed_plugins.json",
                json.dumps({"plugins": {f"{P}@x": [{"scope": "user", "installPath": cache}]}}))
        self.assertEqual(self.resolve()["source"], "none")
        self.assertEqual(self.resolve(CLAUDE_CONFIG_DIR=str(alt))["root"], cache)

    def test_member_name(self):
        self.assertEqual(HD.claude_member_name("acme", "blueprint"), "acme:blueprint")


SHIM = TOOLKIT.parent / "claude" / "team"
FAKE_CLI = """#!/usr/bin/env python3
import json, os, sys
print(json.dumps({"argv": sys.argv[1:], "env": sorted(os.environ), "py": list(sys.version_info[:2])}))
"""


class ClaudeShim(unittest.TestCase):
    """.team/bin/team on a claude team: 3.9-parseable, live home only, runs <plugin>/bin/team --root <root> with no
    env of its own; exit 4 otherwise (design §7.1, §7.4)."""

    def setUp(self):
        self.tmp = K.tmpdir(self, "claude-shim-")
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.root = self.tmp / "ctx"
        self.bin = self.root / ".team" / "bin"
        self.bin.mkdir(parents=True)
        for f in (SHIM, TOOLKIT / "hostdata.py"):
            K.write(self.bin / f.name, f.read_text())
        self.plugin = Path(plugin_dir(self.tmp / "plugin"))
        K.write(self.plugin / "bin" / "team", FAKE_CLI)
        self.env = K.base_env(self.home)

    def live(self, plugin=True):
        K.write(self.root / ".team" / "team.local.json",
                json.dumps({"paths": {"claude_team_plugin": str(self.plugin)}} if plugin else {}))

    def shim(self, *args, py=sys.executable, env=None):
        return K.run([py, self.bin / "team", *args], env or self.env)

    def test_parses_on_python_3_9(self):
        import ast
        for f in (SHIM, TOOLKIT / "hostdata.py"):
            with self.subTest(f=f.name):
                ast.parse(f.read_text(), filename=str(f), feature_version=(3, 9))

    def test_runs_the_plugin_cli_with_the_root_and_no_env_of_its_own(self):
        self.live()
        r = self.shim("status", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["argv"], ["--root", str(self.root), "status", "--json"])
        self.assertEqual([k for k in set(out["env"]) - set(self.env) if "TEAM" in k or k.startswith("CLAUDE")], [])
        r = self.shim("status", env=dict(self.env, TEAM_PYTHON=str(self.tmp / "no-such-python")))
        self.assertEqual(r.returncode, 0, r.stderr)  # falls back to this 3.11+ Python, and says why
        self.assertIn("has no tomllib (needs 3.11+); looking for another Python", r.stderr)

    def test_exit_4_outside_the_live_home_or_without_a_plugin(self):
        r = self.shim("status")
        self.assertEqual(r.returncode, 4)
        self.assertIn("is not the live team home (no team.local.json)", r.stderr)
        for loc in ({}, {"paths": "x"}, {"paths": {"claude_team_plugin": 3}}):
            with self.subTest(loc=loc):
                K.write(self.root / ".team" / "team.local.json", json.dumps(loc))
                r = self.shim("status")
                self.assertEqual(r.returncode, 4, r.stderr)
                self.assertIn(f"the {P} plugin was not found", r.stderr)

    def test_an_old_python_finds_a_3_11_one(self):
        old = "/usr/bin/python3"
        probe = subprocess.run([old, "-c", "import sys; print(sys.version_info >= (3, 11))"], capture_output=True,
                               text=True) if os.path.exists(old) else None
        if not probe or probe.returncode or probe.stdout.strip() != "False":
            self.skipTest("no Python older than 3.11 at /usr/bin/python3")
        self.live()
        env = dict(self.env, PATH=os.pathsep.join([str(Path(sys.executable).parent), self.env.get("PATH", "")]))
        r = self.shim("doctor", py=old, env=dict(env, TEAM_PYTHON=sys.executable))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["py"], list(sys.version_info[:2]))
        r = self.shim("doctor", py=old, env=env)  # no TEAM_PYTHON: core's candidate list
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertGreaterEqual(tuple(json.loads(r.stdout)["py"]), (3, 11))


SESSION = "c1a0de5e-0000-4000-8000-000000000042"


class ClaudeReaders(unittest.TestCase):
    """Claude Code transcript readers (design §7.5, §8)."""

    def setUp(self):
        self.home = K.tmpdir(self, "claude-readers-")
        self.env = {"HOME": str(self.home)}

    def write(self, entries, sid=SESSION, **kw):
        return K.claude_file(self.home, sid, entries, **kw)

    def test_usage_counts_each_message_once_with_subagents_and_compactions(self):
        entries = [K.claude_user("[team prompt: kickoff A-002]\nOnboarding"),
                   K.claude_assistant("part 1", "msg_a", at="2026-11-28T10:00:05Z"),
                   K.claude_assistant("part 2", "msg_a", at="2026-11-28T10:00:06Z"),  # the same message, another block
                   K.claude_assistant("next", "msg_b", at="2026-11-28T10:00:20Z", inp=5, out=7, read=2000, write=0),
                   *K.claude_compact(50_000, 9_000, at="2026-11-28T10:02:00Z"),  # 100 s after the last answer: warm
                   K.claude_assistant("after", "msg_c", at="2026-11-28T11:00:00Z"),
                   *K.claude_compact(40_000, 8_000, at="2026-11-28T11:30:00Z")]  # 30 min later: cold
        sub = [K.claude_assistant("sub", "msg_s", inp=1, out=2, read=3, write=4),
               K.claude_assistant("sub", "msg_s", inp=1, out=2, read=3, write=4)]
        f = self.write(entries, sub=sub)
        u = HD.claude_usage(HD.claude_read(f), [HD.claude_read(x) for x in HD.claude_subagent_files(f)])
        self.assertEqual(u["tokens"], {"input": 10 + 5 + 10 + 1, "output": 20 + 7 + 20 + 2,
                                       "cache_read": 1000 + 2000 + 1000 + 3 + 50_000,
                                       "cache_write": 200 + 0 + 200 + 4 + 40_000,
                                       "total": (10 + 5 + 10 + 1) + (200 + 200 + 4 + 40_000) + (20 + 7 + 20 + 2)})
        self.assertEqual((u["calls"], u["compactions"], u["last_at"]), (4, 2, "2026-11-28T11:00:00Z"))

    def test_cache_window_follows_the_latest_cache_write_tier(self):
        """The warm window comes from the latest write's tier (1 h cache: 55 min, since the lifetime runs from the
        request's start; 5 min: 4 min); no cache_creation anywhere: the old 300 s."""
        a = K.claude_assistant
        self.assertEqual(HD.claude_cache_window_s([a("x", "m1", ttl="1h")]), 3300)
        self.assertEqual(HD.claude_cache_window_s([a("x", "m1", ttl="5m")]), 240)
        self.assertEqual(HD.claude_cache_window_s([a("x", "m1")]), 300)  # an older Claude Code: no tier recorded
        self.assertEqual(HD.claude_cache_window_s([]), 300)
        self.assertEqual(HD.claude_cache_window_s([a("x", "m1", ttl="1h"), a("y", "m2", ttl="5m")]), 240)  # latest wins
        self.assertEqual(HD.claude_cache_window_s([a("x", "m1", ttl="1h"), a("y", "m2", write=0, ttl="5m")]), 3300)  # reads only
        both = a("z", "m3", write=500)  # one write in both tiers: the 1 h part stays warm longest
        both["message"]["usage"]["cache_creation"] = {"ephemeral_1h_input_tokens": 300, "ephemeral_5m_input_tokens": 200}
        self.assertEqual(HD.claude_cache_window_s([a("x", "m1", ttl="5m"), both]), 3300)

    def test_a_compaction_within_the_one_hour_window_counts_as_a_cache_read(self):
        entries = [K.claude_assistant("a", "m1", at="2026-11-28T10:00:00Z", ttl="1h"),
                   *K.claude_compact(50_000, 9_000, at="2026-11-28T10:30:00Z")]  # 30 min later, 1 h cache: warm
        u = HD.claude_usage(entries)
        self.assertEqual((u["tokens"]["cache_read"], u["tokens"]["cache_write"]), (1000 + 50_000, 200))
        late = entries[:1] + K.claude_compact(50_000, 9_000, at="2026-11-28T11:00:00Z")  # 60 min: past 55
        self.assertEqual(HD.claude_usage(late)["tokens"]["cache_write"], 200 + 50_000)

    def test_context_is_the_last_answer_or_the_newer_compaction(self):
        entries = [K.claude_user("hi"), K.claude_assistant("a", "m1", inp=3, read=100_000, write=2_000)]
        ctx = HD.claude_context(entries)
        self.assertEqual((ctx["tokens"], ctx["model"], ctx["compactions"]), (102_003, "claude-haiku-5-5", 0))
        entries += K.claude_compact(102_003, 9_500)
        ctx = HD.claude_context(entries)
        self.assertEqual((ctx["tokens"], ctx["at"], ctx["compactions"]), (9_500, "2026-11-28T10:01:00Z", 1))
        self.assertIsNone(HD.claude_context([K.claude_user("hi")])["tokens"])

    def test_human_input_leaves_out_what_the_team_injected(self):
        entries = [K.claude_user("[team prompt: kickoff A-002]\nOnboarding"),  # --bg prompts are origin human
                   K.claude_user("[team prompt: resume A-009]\nResume"), K.claude_user("[team prompt: revive]\nBack"),
                   K.claude_user("please also check the README"),  # the human typed this
                   K.claude_user("[assignment: A-3] envelope", kind="peer"),
                   K.claude_tool_result(), K.claude_user("caveat", isMeta=True), *K.claude_compact(10, 5),
                   K.claude_command("/compact", "[team prompt: compact] keep the decisions"),  # the plugin's
                   K.claude_command("/compact", "focus on the PR"),  # the human's
                   K.claude_command("/review", "[team prompt: compact] x"),  # the marker, but not a /compact
                   K.claude_assistant("q", "m1", tools=[("toolu_9", "AskUserQuestion")]),
                   K.claude_assistant("q", "m1", tools=[("toolu_9", "AskUserQuestion")])]  # the same call, again
        self.assertEqual(HD.claude_human_input(entries), {"asks": 1, "typed": 3})
        since = datetime(2026, 11, 28, 10, 0, 20, tzinfo=timezone.utc)
        self.assertEqual(HD.claude_human_input(entries, since)["typed"], 2)  # the /compact and /review at 10:00:30

    def test_api_errors_queued_messages_and_odd_lines(self):
        entries = [K.claude_assistant("a", "m1", inp=4, read=50_000, write=1_000, at="2026-11-28T10:00:05Z"),
                   K.claude_synthetic(at="2026-11-28T10:05:00Z"),  # an API error: no answer, no context change
                   K.claude_queued("stop and look at the failing test"), K.claude_queued("[team prompt: revive]\nx"),
                   K.claude_queued("/compact [team prompt: compact] keep the decisions"),  # the plugin's, queued
                   K.claude_queued("from the queue, no origin", kind=None),
                   {"type": "system", "subtype": "compact_boundary", "compactMetadata": "oops"}]
        ctx = HD.claude_context(entries[:2])
        self.assertEqual((ctx["tokens"], ctx["at"]), (51_004, "2026-11-28T10:00:05Z"))
        u = HD.claude_usage(entries)
        self.assertEqual((u["calls"], u["last_at"], u["compactions"]), (1, "2026-11-28T10:00:05Z", 0))
        self.assertEqual(HD.claude_human_input(entries), {"asks": 0, "typed": 1})
        self.assertEqual([t["text"] for t in HD.claude_turns(entries) if t["role"] == "user"],
                         ["stop and look at the failing test"])
        self.assertIsNone(HD.claude_context(entries)["tokens"])  # a compaction without sizes: unknown, no crash

    def test_history_copied_from_another_session_is_not_counted_again(self):
        """A resume with flags (or a fork, or runtime's adopt) copies the history into a new file; the copies keep the
        source's sessionId, and only this session's own entries count."""
        old = "1a2b3c4d-0000-4000-8000-000000000002"
        copied = [{**e, "sessionId": old} for e in (K.claude_user("typed long ago"),
                                                     K.claude_assistant("a", "m_old", inp=1, out=1, read=0, write=9_000),
                                                     *K.claude_compact(9_000, 100),
                                                     K.claude_assistant("q", "m_ask", tools=[("t0", "AskUserQuestion")]))]
        f = self.write([*copied, K.claude_user("[team prompt: resume A-009]\nResume"),
                        K.claude_assistant("b", "m_new", inp=2, out=3, read=0, write=40), K.claude_user("and now?")],
                       sub=[K.claude_assistant("s", "m_sub", inp=1, out=1, read=0, write=8)])
        entries, subs = HD.claude_read(f), [HD.claude_read(x) for x in HD.claude_subagent_files(f)]
        subs = [[{**e, "sessionId": SESSION} for e in s] for s in subs]  # subagent entries carry the parent's id
        u = HD.claude_usage(entries, subs, sid=SESSION)
        self.assertEqual((u["tokens"]["total"], u["calls"], u["compactions"]), (2 + 40 + 3 + 1 + 8 + 1, 2, 0))
        self.assertEqual(HD.claude_human_input(entries, sid=SESSION), {"asks": 0, "typed": 1})
        self.assertEqual(HD.claude_usage(entries)["calls"], 3)  # no sid: every entry (e.g. tests, a bare file)

    def test_turns_mark_peers_team_prompts_and_summaries(self):
        entries = [K.claude_user("[team prompt: kickoff A-002]\nOnboarding"), K.claude_user("hello"),
                   K.claude_user("envelope", kind="peer", peer="acme:supervisor"), K.claude_tool_result(),
                   K.claude_assistant("thinking aloud", "m1", tools=[("t1", "Bash")]), *K.claude_compact(10, 5)]
        self.assertEqual([t["role"] for t in HD.claude_turns(entries)],
                         ["team", "user", "peer:acme:supervisor", "assistant", "compaction"])
        self.assertIn("→ Bash({})", HD.claude_turns(entries)[3]["text"])

    def test_list_threads_names_and_reads_a_torn_last_line(self):
        other = "1a2b3c4d-0000-4000-8000-000000000001"
        self.write([K.claude_user("first question"), K.claude_assistant("a", "m1"),
                    {"type": "agent-name", "agentName": "acme:api"}, {"type": "custom-title", "customTitle": "API work"}],
                   tail='{"type": "user", "message": {"con')
        self.write([K.claude_user("[team prompt: kickoff A-001]\nx"), K.claude_user("why is CI red?",
                    at="2026-11-29T10:00:00Z")], sid=other, cwd="/work/other")
        rows = HD.claude_list_threads(self.env)
        self.assertEqual([(r["id"], r["name"], r["name_source"], r["turns"], r["cwd"]) for r in rows],
                         [(other, "why is CI red?", "first_message", 1, "/work/other"),
                          (SESSION, "API work", "claude", 1, "/work/acme")])
        self.assertEqual([r["id"] for r in HD.claude_list_threads(self.env, exclude={other})], [SESSION])
        self.assertEqual(HD.claude_find_file(SESSION, self.env), rows[1]["file"])

    def test_create_sessions_lists_claude_threads(self):
        self.write([K.claude_user("first question")])
        r = K.py(K.TEAM_CLI, "create", "sessions", "--host", "claude", "--json", env=K.base_env(self.home))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([x["id"] for x in json.loads(r.stdout)["items"]], [SESSION])


if __name__ == "__main__":
    unittest.main()
