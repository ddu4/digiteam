import unittest

from support import TempDir, fake_claude, read_state
from claude_team import launcher
from claude_team.errors import EnvironmentProblem, TeamError, TimedOut
from claude_team.launcher import Claude, LaunchSpec, Row

LEAKY_ENV = {"HOME": "/h", "PATH": "/usr/bin:/bin", "GH_TOKEN": "x", "CMUX_SOCKET_CAPABILITY": "x",
             "CLAUDE_TEAM_HOME": "/r", "LANG": "en_US.UTF-8"}


def adapter(d, state=None, **kw):
    binary, sp = fake_claude(d, state)
    return Claude(binary, base_env=LEAKY_ENV, extra_env={"FAKE_CLAUDE_STATE": str(sp)}, **kw), sp


class Adapter(unittest.TestCase):
    def test_every_call_runs_with_the_guarded_env(self):
        with TempDir() as d:
            c, sp = adapter(d)
            c.agents()
            names = set(read_state(sp)["calls"][0]["env_names"])
            self.assertFalse(names & {"GH_TOKEN", "CMUX_SOCKET_CAPABILITY", "CLAUDE_TEAM_HOME"})
            self.assertTrue({"HOME", "PATH", "LANG"} <= names)

    def test_version_gate(self):
        with TempDir() as d:
            self.assertEqual(adapter(d)[0].require_version(), (2, 1, 332))
        with TempDir() as d:
            with self.assertRaises(EnvironmentProblem):
                adapter(d, {"version": "2.1.300", "rows": []})[0].require_version()

    def test_launch_parses_the_job_and_reports_a_collision(self):
        with TempDir() as d:
            c, sp = adapter(d)
            spec = LaunchSpec(name="t:core", prompt="hello", agent="plug:seat", model="haiku",
                              settings={"crossSessionInbound": "accept"}, plugin_dir="/p")
            first = c.launch(spec, cwd=d)
            self.assertEqual(first.name, "t:core")
            argv = read_state(sp)["calls"][-1]["argv"]
            self.assertEqual(argv[:3], ["--bg", "--name", "t:core"])
            self.assertEqual(argv[-1], "hello")
            self.assertNotIn("--bare", argv)
            self.assertIn('{"crossSessionInbound":"accept"}', argv)
            second = c.launch(spec, cwd=d)
            self.assertEqual(second.name, "t:core (2)")
            self.assertEqual(launcher.collision_base(second.name), "t:core")

    def test_agents_always_reads_all_rows(self):
        # Without --all a stopped seat is missing.
        with TempDir() as d:
            c, sp = adapter(d)
            job = c.launch(LaunchSpec(name="t:core", prompt="hi"), cwd=d).job_id
            c.stop(job)
            rows = c.agents()
            self.assertEqual([(r.id, r.live) for r in rows], [(job, False)])
            self.assertIn("--all", read_state(sp)["calls"][-1]["argv"])

    def test_stop_respawn_rm_take_job_ids_only(self):
        with TempDir() as d:
            c, _ = adapter(d)
            for verb in (c.stop, c.respawn, c.rm, c.attach_argv):
                with self.assertRaises(ValueError):
                    verb("t:core")

    def test_wait_inbox(self):
        with TempDir() as d:
            c, _ = adapter(d)
            job = c.launch(LaunchSpec(name="t:core", prompt="hi"), cwd=d).job_id
            self.assertTrue(c.wait_inbox(job, timeout=5).inbox_bound)
            c.stop(job)
            with self.assertRaises(TimedOut):
                c.wait_inbox(job, timeout=0.6, poll=0.2)

    def test_unreadable_session_list_is_an_environment_error(self):
        with TempDir() as d:
            with self.assertRaises(EnvironmentProblem):
                adapter(d, {"rows": [], "agents_fail": True})[0].agents()

    def test_a_failed_call_raises(self):
        with TempDir() as d:
            with self.assertRaises(TeamError):
                adapter(d)[0].respawn("0123abcd")

    def test_revive_repeats_the_flags_with_resume(self):
        with TempDir() as d:
            c, sp = adapter(d)
            sid = "0123abcd-0000-4000-8000-000000000000"
            spec = LaunchSpec(name="t:core", prompt="unused", model="haiku")
            got = c.revive(sid, spec, "resume from your knowledge", cwd=d)
            self.assertEqual(got.job_id, "0123abcd")
            argv = read_state(sp)["calls"][-1]["argv"]
            self.assertEqual(argv[:3], ["--bg", "--resume", sid])
            self.assertEqual(argv[3:5], ["--name", "t:core"])

    def test_daemon_status(self):
        with TempDir() as d:
            self.assertFalse(adapter(d)[0].daemon_status().running)
        with TempDir() as d:
            st = adapter(d, {"rows": [], "daemon_pid": 4242})[0].daemon_status()
            self.assertEqual((st.running, st.pid), (True, 4242))


class Selection(unittest.TestCase):
    ROWS = [Row(kind="background", id="aaaaaaaa", session_id="s-a", name="t:core", pid=1, status="idle", started_at=2),
            Row(kind="background", id="bbbbbbbb", session_id="s-b", name="t:core (2)", started_at=3),
            Row(kind="background", id="cccccccc", session_id="s-c", name="t:corex", started_at=4),
            Row(kind="interactive", session_id="s-a", pid=9)]

    def test_action_row_needs_name_and_session(self):
        self.assertEqual(launcher.action_row(self.ROWS, "t:core", "s-a").id, "aaaaaaaa")
        self.assertIsNone(launcher.action_row(self.ROWS, "t:core", "s-b"))

    def test_related_names_include_collisions_not_prefixes(self):
        self.assertEqual({r.id for r in launcher.related(self.ROWS, "t:core")}, {"aaaaaaaa", "bbbbbbbb"})

    def test_lookup_by_session_kind(self):
        self.assertEqual(launcher.by_session(self.ROWS, "s-a").id, "aaaaaaaa")
        self.assertEqual(launcher.by_session(self.ROWS, "s-a", kind="interactive").pid, 9)


class LaunchSpecs(unittest.TestCase):
    def test_settings_env_refuses_secrets_and_non_provider_names(self):
        # --settings is stored in clear in the job's state.json (spikes row 4).
        for env in ({"ANTHROPIC_AUTH_TOKEN": "x"}, {"GH_TOKEN": "x"}, {"SSH_AUTH_SOCK": "/s"}):
            with self.assertRaises(ValueError):
                LaunchSpec(name="t:core", prompt="hi", settings={"env": env}).argv()
        argv = LaunchSpec(name="t:core", prompt="hi", settings={"env": {"ANTHROPIC_BASE_URL": "u"}}).argv()
        self.assertIn('{"env":{"ANTHROPIC_BASE_URL":"u"}}', argv)

    def test_prompt_and_name_rules(self):
        with self.assertRaises(ValueError):
            LaunchSpec(name="t:core", prompt="--help").argv()
        with self.assertRaises(ValueError):
            LaunchSpec(name="bad\nname", prompt="hi").argv()


class FindClaude(unittest.TestCase):
    def test_skips_a_cmux_wrapper_on_path(self):
        with TempDir() as d:
            wrap, real = d / "cmuxbin", d / "realbin"
            wrap.mkdir()
            real.mkdir()
            (wrap / "claude").write_text("#!/usr/bin/env bash\n# cmux claude wrapper\n")
            (real / "claude").write_text("#!/bin/sh\nexit 0\n")
            for p in (wrap / "claude", real / "claude"):
                p.chmod(0o755)
            got = launcher.find_claude(home=d / "nohome", path_env=f"{wrap}:{real}")
            self.assertEqual(got, str((real / "claude").resolve()))


if __name__ == "__main__":
    unittest.main()
