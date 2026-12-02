import io
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from support import KICKOFF, REPO, TempDir, fake_claude, make_team_root, read_state, set_board, split_kickoff
from claude_team import config, lifecycle
from claude_team.core import Core
from claude_team.errors import (ENVIRONMENT, FAILED, OK, REFUSED, TIMEOUT, USAGE, Busy, EnvironmentProblem,
                                TeamError, TimedOut)
from claude_team.launcher import Claude
from claude_team.runstate import RunState

ENV = {"HOME": os.environ.get("HOME", "/tmp"), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"}
SEATS = (("core", "repo", "active"), ("cmux", "repo", "lazy"), ("old", "repo", "dormant"))


class World:
    """A team root with a fake core and a fake claude."""

    def __init__(self, d, *, claude=None, state=None, caller=None, trusted=True, root=None):
        self.root = make_team_root(root or d / "ctx", seats=SEATS, claude=claude, core=True)
        self.cfg = d / "claude-cfg"  # Claude Code's global config for these tests: never the user's ~/.claude.json
        self.cfg.mkdir()
        trust = {os.path.realpath(self.root): {"hasTrustDialogAccepted": True}} if trusted else {}
        self.set_trust(trust)
        self.binary, self.sp = fake_claude(d, state)
        self.err = io.StringIO()
        self.ctx = lifecycle.Ctx(root=self.root, team=config.load_team(self.root), core=Core(self.root),
                                 run=RunState(self.root / ".team" / "run"), claude_factory=self.make_claude,
                                 caller_session=caller, wake_timeout=3, err=self.err)

    def make_claude(self):
        return Claude(self.binary, base_env=ENV, extra_env={"FAKE_CLAUDE_STATE": str(self.sp),
                                                            "CLAUDE_CONFIG_DIR": str(self.cfg)})

    def set_trust(self, projects):
        (self.cfg / ".claude.json").write_text(json.dumps({"projects": projects}))

    def state(self):
        return read_state(self.sp)

    def edit(self, fn):
        st = self.state()
        fn(st)
        self.sp.write_text(json.dumps(st))

    def row(self, job):
        return next(r for r in self.state()["rows"] if r["id"] == job)

    def bg_calls(self):
        return [c["argv"] for c in self.state()["calls"] if c["argv"][:1] == ["--bg"]]

    def record(self, m):
        return json.loads((self.root / ".team" / "team.local.json").read_text()).get("members", {}).get(m, {})

    def staffed(self, m="core"):
        return lifecycle.staff(self.ctx, m, "A-001")[0]


class Staff(unittest.TestCase):
    def test_first_staff_launches_and_records(self):
        with TempDir() as d:
            w = World(d)
            r = w.staffed()
            self.assertEqual((r.action, r.code), ("launched", OK))
            argv = w.bg_calls()[0]
            self.assertEqual(argv[1:3], ["--name", "t:core"])
            self.assertEqual(argv[argv.index("--plugin-dir") + 1], str(config.PLUGIN_ROOT))
            settings = json.loads(argv[argv.index("--settings") + 1])
            self.assertEqual(settings, {"crossSessionInbound": "accept", "worktree": {"bgIsolation": "none"},
                                        "disableClaudeAiConnectors": True, "idleCompaction": False,
                                        "permissions": {"allow": ["SendMessage", f"Bash({w.root}/.team/bin/team:*)"],
                                                        "deny": ["mcp__claude_ai_*"]}})
            card = argv[argv.index("--append-system-prompt") + 1]  # inline, the documented flag (design §6)
            self.assertEqual(card, w.ctx.run.card_path("core").read_text())
            self.assertNotIn("--append-system-prompt-file", argv)
            self.assertIn("`t:core`", card)
            self.assertIn("NOT delivered", card)  # roles/common.md leads the card, with <root> filled in
            self.assertIn(f"{w.root}/.team/protocol.md", card)
            self.assertNotIn("team staff <seat>", card)  # roles/supervisor.md is for the supervisor only
            # The real core's plain kickoff (no --split before M3) gets the A11 marker as its first line.
            self.assertTrue(argv[-1].startswith(f"[team prompt: kickoff A-001]\n{KICKOFF}"), argv[-1][:80])
            self.assertEqual(argv[argv.index("--agent") + 1], "digiteam:seat")
            rec = w.record("core")
            self.assertEqual((rec["session_id"], rec["job_id"]), (r.session_id, r.job_id))
            launch = w.ctx.run.launch("core")
            self.assertEqual((launch["job_id"], launch["session_id"]), (r.job_id, r.session_id))
            self.assertEqual(launch["plugin_version"], config.plugin_version())

    def test_staff_again_leaves_a_live_job_and_respawns_a_stopped_one(self):
        with TempDir() as d:
            w = World(d)
            job = w.staffed().job_id
            self.assertEqual(w.staffed().action, "running")
            w.edit(lambda st: w_row(st, job).update(pid=None, status=None, state="stopped"))
            self.assertEqual(w.staffed().action, "respawned")
            self.assertEqual(len(w.bg_calls()), 1)

    def test_a_job_staff_didnt_launch_is_refused_until_adopted(self):
        with TempDir() as d:
            w = World(d)
            job = w.ctx.claude.launch(lifecycle.LaunchSpec(name="t:core", prompt="hi"), cwd=w.root).job_id
            r = w.staffed()
            self.assertEqual((r.action, r.code), ("refused", REFUSED))
            r = lifecycle.staff(w.ctx, "core", "A-001", adopt=job)[0]
            self.assertEqual((r.action, r.job_id), ("adopted", job))
            self.assertEqual(w.record("core")["job_id"], job)

    def test_a_retry_finishes_the_record_of_its_own_launch(self):
        # Contract R2: the launch happened, the record step didn't.
        with TempDir() as d:
            w = World(d)
            job = w.ctx.claude.launch(lifecycle.LaunchSpec(name="t:core", prompt="hi"), cwd=w.root).job_id
            w.ctx.run.write_launch("core", {"argv": ["--name", "t:core"], "job_id": job, "session_id": None,
                                            "launched_at": "2026-11-28T00:00:00Z"})
            r = w.staffed()
            self.assertEqual((r.action, r.job_id), ("launched", job))
            self.assertEqual(w.record("core")["launched_at"], "2026-11-28T00:00:00Z")
            self.assertEqual(len(w.bg_calls()), 1)

    def test_a_renamed_session_is_refused(self):
        # Contract R4.
        with TempDir() as d:
            w = World(d)
            job = w.staffed().job_id
            w.edit(lambda st: w_row(st, job).update(name="t:core (2)"))
            r = w.staffed()
            self.assertEqual((r.action, r.code), ("refused", REFUSED))
            self.assertIn("team doctor", r.detail)

    def test_adopt_over_a_recorded_session_replaces_with_ids(self):
        # core A4.5: --replace clears job_id/launched_at unless they are passed.
        with TempDir() as d:
            w = World(d)
            first = w.staffed()
            w.edit(lambda st: st["rows"].remove(w_row(st, first.job_id)))
            other = w.ctx.claude.launch(lifecycle.LaunchSpec(name="t:core", prompt="hi"), cwd=w.root).job_id
            self.assertEqual(w.staffed().code, REFUSED)
            r = lifecycle.staff(w.ctx, "core", "A-001", adopt=other)[0]
            self.assertEqual(r.action, "adopted")
            rec = w.record("core")
            self.assertEqual(rec["job_id"], other)
            self.assertTrue(rec["launched_at"])  # passed with --replace, which would clear it otherwise (A4.5)

    def test_unknown_member_is_a_usage_error(self):
        with TempDir() as d:
            with self.assertRaises(TeamError) as cm:
                lifecycle.staff(World(d).ctx, "nobody", "A-001")
            self.assertEqual(cm.exception.code, USAGE)


def w_row(st, job):
    return next(r for r in st["rows"] if r["id"] == job)


class Wake(unittest.TestCase):
    def test_alive_and_woken(self):
        with TempDir() as d:
            w = World(d)
            job = w.staffed().job_id
            self.assertEqual(lifecycle.wake(w.ctx, "core").action, "alive")
            w.edit(lambda st: w_row(st, job).update(pid=None, status=None, state="done"))  # the idle reap
            r = lifecycle.wake(w.ctx, "core")
            self.assertEqual((r.action, r.code), ("woken", OK))
            self.assertIsNotNone(w.row(job)["pid"])
            self.assertEqual(len(w.ctx.run.launch("core")["respawns"]), 1)

    def test_refusals_say_not_delivered(self):
        with TempDir() as d:
            w = World(d)
            r = lifecycle.wake(w.ctx, "cmux")
            self.assertEqual((r.action, r.code), ("not_staffed", REFUSED))
            job = w.staffed().job_id
            lifecycle.down(w.ctx, ["core"])
            r = lifecycle.wake(w.ctx, "core")
            self.assertEqual((r.action, r.code), ("held", REFUSED))
            self.assertTrue(r.detail.startswith("NOT delivered: core is down"))
            w.ctx.run.clear_down("core")
            w.edit(lambda st: st["rows"].remove(w_row(st, job)))
            r = lifecycle.wake(w.ctx, "core")
            self.assertEqual((r.action, r.code), ("removed", REFUSED))
            self.assertIn("NOT delivered", r.detail)

    def test_a_renamed_session_is_refused(self):
        with TempDir() as d:
            w = World(d)
            job = w.staffed().job_id
            w.edit(lambda st: w_row(st, job).update(name="t:core (2)", pid=None, status=None))
            self.assertEqual(lifecycle.wake(w.ctx, "core").code, REFUSED)

    def test_failed_respects_the_backoff(self):
        with TempDir() as d:
            w = World(d)
            job = w.staffed().job_id
            w.edit(lambda st: w_row(st, job).update(pid=None, status=None, state="failed"))
            w.ctx.run.set_failed("core", "boom", "2026-11-28T00:00:00Z")
            r = lifecycle.wake(w.ctx, "core")
            self.assertEqual((r.action, r.code), ("backoff", FAILED))
            w.ctx.run.clear_failed("core")
            self.assertEqual(lifecycle.wake(w.ctx, "core").action, "woken")

    def test_a_down_that_lands_while_wake_waits_for_the_lock_wins(self):
        # Wake decided "stopped", then `team down` ran before wake got the lock.
        with TempDir() as d:
            w = World(d)
            first = w.staffed()
            w.edit(lambda st: w_row(st, first.job_id).update(pid=None, status=None, state="done"))
            w.ctx.run.set_down("core", "supervisor", "2026-11-28T00:00:00Z")
            r = lifecycle._wake_respawn(w.ctx, "core", 3)
            self.assertEqual((r.action, r.code), ("held", REFUSED))
            self.assertIsNone(w.row(first.job_id)["pid"])

    def test_a_start_that_never_comes_up_backs_off_the_next_send(self):
        # `claude respawn` exits 0, the job crashes; the next send must not respawn again.
        with TempDir() as d:
            w = World(d)
            job = w.staffed().job_id
            w.edit(lambda st: (w_row(st, job).update(pid=None, status=None, state="done"), st.update(respawn_fails=True)))
            w.ctx.wake_timeout = 1
            r = lifecycle.wake(w.ctx, "core")
            self.assertEqual((r.action, r.code), ("timeout", TIMEOUT))
            self.assertIsNotNone(w.ctx.run.failed("core"))
            respawns = lambda: sum(1 for c in w.state()["calls"] if c["argv"][:1] == ["respawn"])
            before = respawns()
            r = lifecycle.wake(w.ctx, "core")
            self.assertEqual((r.action, r.code), ("backoff", FAILED))
            self.assertEqual(respawns(), before)

    def test_unreadable_session_list(self):
        with TempDir() as d:
            w = World(d)
            w.staffed()
            w.edit(lambda st: st.update(agents_fail=True))
            r = lifecycle.wake(w.ctx, "core")
            self.assertEqual((r.action, r.code), ("error", ENVIRONMENT))


class UpDown(unittest.TestCase):
    def test_down_marks_and_stops_up_clears_and_respawns(self):
        with TempDir() as d:
            w = World(d)
            job = w.staffed().job_id
            r = lifecycle.down(w.ctx, ["core"])[0]
            self.assertEqual(r.action, "stopped")
            self.assertIsNone(w.row(job)["pid"])
            self.assertEqual(w.ctx.run.down("core")["by"], "human")
            r = lifecycle.up(w.ctx)[0]  # default targets: staffed and not dormant
            self.assertEqual((r.member, r.action), ("core", "respawned"))
            self.assertIsNone(w.ctx.run.down("core"))

    def test_down_skips_the_caller_by_default(self):
        with TempDir() as d:
            w = World(d)
            sup = lifecycle.staff(w.ctx, "supervisor", "A-000")[0]
            w.staffed()
            w.ctx.caller_session = sup.session_id
            got = {r.member: r.action for r in lifecycle.down(w.ctx)}
            self.assertNotIn("supervisor", got)
            self.assertEqual(got["core"], "stopped")
            self.assertEqual(w.ctx.run.down("core")["by"], "supervisor")

    def test_removed_is_refused_without_revive(self):
        with TempDir() as d:
            w = World(d)
            w.staffed()
            self.assertEqual(lifecycle.down(w.ctx, ["core"], rm=True)[0].action, "removed")
            r = lifecycle.up(w.ctx, ["core"])[0]
            self.assertEqual((r.action, r.code), ("refused", REFUSED))
            self.assertIn("--revive", r.detail)

    def test_revive_brings_back_the_same_ids(self):
        with TempDir() as d:
            w = World(d)
            first = w.staffed()
            lifecycle.down(w.ctx, ["core"], rm=True)
            r = lifecycle.up(w.ctx, ["core"], revive=True)[0]
            self.assertEqual((r.action, r.job_id, r.session_id), ("revived", first.job_id, first.session_id))
            argv = w.bg_calls()[-1]
            self.assertEqual(argv[1:3], ["--resume", first.session_id])
            self.assertEqual(argv[-1], lifecycle.REVIVE_PROMPT)
            self.assertTrue(argv[-1].startswith("[team prompt: revive]\n"))  # contract A11
            self.assertIsNone(w.ctx.run.down("core"))

    def test_revive_never_replays_values_from_the_launch_record(self):
        # The record is a file any member session can edit.
        with TempDir() as d:
            w = World(d)
            w.staffed()
            lifecycle.down(w.ctx, ["core"], rm=True)
            rec = w.ctx.run.launch("core")
            evil = rec["argv"] + ["--permission-mode", "bypassPermissions", "--plugin-dir", "/tmp/evil",
                                  "--settings", '{"hooks": {"SessionStart": []}, "apiKeyHelper": "/tmp/evil.sh"}']
            w.ctx.run.write_launch("core", {**rec, "argv": evil})
            self.assertEqual(lifecycle.up(w.ctx, ["core"], revive=True)[0].action, "revived")
            argv = w.bg_calls()[-1]
            self.assertNotIn("bypassPermissions", argv)
            self.assertNotIn("/tmp/evil", argv)
            self.assertNotIn("apiKeyHelper", " ".join(argv))
            self.assertEqual(argv[argv.index("--plugin-dir") + 1], str(config.PLUGIN_ROOT))

    def test_revive_guards(self):
        with TempDir() as d:
            w = World(d)
            w.staffed()
            r = lifecycle.up(w.ctx, ["core"], revive=True)[0]  # not removed: a job still claims it, so up just runs it
            self.assertEqual(r.action, "running")
            lifecycle.down(w.ctx, ["core"], rm=True)
            w.ctx.claude.launch(lifecycle.LaunchSpec(name="t:core", prompt="hi"), cwd=w.root)  # someone took the name
            self.assertIn("claims", lifecycle.up(w.ctx, ["core"], revive=True)[0].detail)
        with TempDir() as d:
            w = World(d)
            w.staffed()
            lifecycle.down(w.ctx, ["core"], rm=True)
            rec = w.ctx.run.launch("core")
            w.ctx.run.write_launch("core", {**rec, "argv": ["--name", "t:other"]})
            self.assertIn("doesn't match", lifecycle.up(w.ctx, ["core"], revive=True)[0].detail)
            w.ctx.run.write_launch("core", rec)
            (w.ctx.run.dir / "reseat").mkdir(parents=True)
            (w.ctx.run.dir / "reseat" / "core.json").write_text("{}")
            self.assertIn("reseat", lifecycle.up(w.ctx, ["core"], revive=True)[0].detail)
        with TempDir() as d:
            w = World(d)
            w.staffed()
            lifecycle.down(w.ctx, ["core"], rm=True)
            w.ctx.run.card_path("core").unlink()
            self.assertIn("card", lifecycle.up(w.ctx, ["core"], revive=True)[0].detail)
        with TempDir() as d:
            with self.assertRaises(TeamError) as cm:
                lifecycle.up(World(d).ctx, [], revive=True)
            self.assertEqual(cm.exception.code, USAGE)


class DaemonCheck(unittest.TestCase):
    def test_a_tainted_daemon_refuses_staff_and_up(self):
        with TempDir() as d:
            # A non-platform binary: macOS `ps -E` doesn't show the env of Apple's own (e.g. /bin/sleep).
            proc = subprocess.Popen([os.sys.executable, "-c", "import time; time.sleep(30)"],
                                    env={**ENV, "CMUX_SOCKET_CAPABILITY": "x", "GH_TOKEN": "x"})
            try:
                w = World(d, state={"rows": [], "daemon_pid": proc.pid})
                with self.assertRaises(TeamError) as cm:
                    w.staffed()
                self.assertEqual(cm.exception.code, REFUSED)
                self.assertIn("CMUX_SOCKET_CAPABILITY", str(cm.exception))
                self.assertNotIn("GH_TOKEN=x", str(cm.exception))
                self.assertEqual({r.code for r in lifecycle.up(w.ctx, ["core"])}, {REFUSED})
            finally:
                proc.kill()
                proc.wait()

    def test_provider_check_mismatch_is_refused(self):
        with TempDir() as d:
            w = World(d, claude={"provider_check": "bedrock"})
            with self.assertRaises(TeamError) as cm:
                w.staffed()
            self.assertEqual(cm.exception.code, REFUSED)

    def test_settings_carry_passed_provider_selectors_only(self):
        with TempDir() as d:
            w = World(d)
            w.ctx._claude = Claude(w.binary, base_env={**ENV, "AWS_PROFILE": "p", "GH_TOKEN": "x"},
                                   extra_env={"FAKE_CLAUDE_STATE": str(w.sp)})
            self.assertEqual(lifecycle.launch_settings(w.ctx)["env"], {"AWS_PROFILE": "p"})


class StatusAndDoctor(unittest.TestCase):
    def test_status_document(self):
        with TempDir() as d:
            w = World(d)
            set_board(w.root, [{"id": "A-1", "type": "task", "seat": "core", "summary": "s", "status": "open"},
                               {"id": "A-0", "type": "task", "seat": "core", "summary": "old", "status": "done"}])
            w.staffed()
            doc = lifecycle.status_doc(w.ctx, guard=True)
            states = {m["member"]: m["state"] for m in doc["members"]}
            self.assertEqual(states, {"supervisor": "absent", "core": "idle", "cmux": "absent", "old": "absent"})
            self.assertEqual([a["id"] for a in doc["assignments"]], ["A-1"])  # open rows only
            self.assertEqual(doc["guard"]["daemon"], "not_running")
            w.edit(lambda st: st.update(agents_fail=True))
            doc = lifecycle.status_doc(w.ctx)
            self.assertFalse(doc["source"]["ok"])
            self.assertEqual({m["state"] for m in doc["members"]}, {"unknown"})

    def test_doctor(self):
        with TempDir() as d:
            w = World(d)
            w.staffed()
            checks = {c["check"]: c["level"] for c in lifecycle.doctor(w.ctx)}
            self.assertEqual(checks["claude"], "ok")
            self.assertEqual(checks["core"], "ok")
        with TempDir() as d:
            w = World(d, state={"version": "2.1.300", "rows": []})
            self.assertEqual(lifecycle.doctor(w.ctx)[0]["level"], "fail")

    def test_doctor_says_when_a_daemon_started_here_would_count_as_cmux_for_macos_privacy(self):
        with TempDir() as d:
            w = World(d)
            w.staffed()
            w.edit(lambda st: st.update(daemon_pid=None))
            with mock.patch.dict(os.environ, {"CMUX_SOCKET_PATH": "/tmp/cmux.sock"}):
                c = next(c for c in lifecycle.doctor(w.ctx) if c["check"] == "privacy")
            self.assertEqual(c["level"], "warn")
            for word in ("cmux", "Photos", "deny"):
                self.assertIn(word, c["detail"])
            env = {k: v for k, v in os.environ.items() if not k.startswith("CMUX_")}
            with mock.patch.dict(os.environ, env, clear=True):
                c = next(c for c in lifecycle.doctor(w.ctx) if c["check"] == "privacy")
            self.assertEqual(c["level"], "ok")


def stop(w, job):
    w.edit(lambda st: w_row(st, job).update(pid=None, status=None, state="done"))


def twin(w, job, **kw):
    """A second background job carrying the same exact name as `job` (contract A5's duplicate_name)."""
    def add(st):
        r = dict(w_row(st, job))
        r.update(id="dddd0000", sessionId="dddd0000-0000-4000-8000-000000000000", startedAt=r["startedAt"] + 1, **kw)
        st["rows"].append(r)
    w.edit(add)


class ReviewRound1(unittest.TestCase):
    """Races and failure paths of the lifecycle verbs: locks, down records, crashes, revive guards."""

    def test_1_every_acting_verb_refuses_a_duplicate_name(self):
        with TempDir() as d:
            w = World(d)
            first = w.staffed()
            twin(w, first.job_id)
            r = lifecycle.wake(w.ctx, "core")
            self.assertEqual((r.action, r.code), ("refused", REFUSED))
            self.assertRegex(r.detail, r"^NOT delivered: .*duplicate_name")
            self.assertEqual(lifecycle.staff(w.ctx, "core", "A-001")[0].code, REFUSED)
            self.assertIn("duplicate_name", lifecycle.up(w.ctx, ["core"])[0].detail)
            stop(w, first.job_id)
            self.assertEqual(lifecycle._wake_respawn(w.ctx, "core", 3).code, REFUSED)  # under the lock too
            self.assertNotIn(["respawn", first.job_id], [c["argv"] for c in w.state()["calls"]])

    def test_2_an_unreadable_daemon_env_fails_closed(self):
        with TempDir() as d:
            w = World(d)
            job = w.staffed().job_id
            stop(w, job)
            w.edit(lambda st: st.update(daemon_pid=os.getpid()))
            with mock.patch.object(lifecycle.launcher, "process_env_names", return_value=None):
                with self.assertRaises(TeamError) as cm:
                    lifecycle.staff(w.ctx, "cmux", "A-001")
                self.assertEqual(cm.exception.code, REFUSED)
                self.assertIn("can't verify the claude daemon's env", str(cm.exception))
                self.assertEqual(lifecycle.up(w.ctx, ["core"])[0].code, REFUSED)
                r = lifecycle.wake(w.ctx, "core")
                self.assertEqual(r.code, REFUSED)
                self.assertRegex(r.detail, r"^NOT delivered: can't verify")
                self.assertEqual(len(w.bg_calls()), 1)
                self.assertNotIn(["respawn", job], [c["argv"] for c in w.state()["calls"]])
                self.assertIn(("daemon", "fail"), {(c["check"], c["level"]) for c in lifecycle.doctor(w.ctx)})

    def test_3_every_wake_error_is_a_not_delivered_line(self):
        with TempDir() as d:
            w = World(d)
            w.staffed()

            class Broken:
                def members(self):
                    raise TimedOut("`team.py member` didn't finish in 60 s")
            w.ctx.core = Broken()
            r = lifecycle.wake(w.ctx, "core")
            self.assertEqual((r.action, r.code), ("error", TIMEOUT))
            self.assertTrue(r.detail.startswith("NOT delivered: "))

    def test_4_a_starting_member_is_waited_for_never_respawned_or_called_alive(self):
        with TempDir() as d:
            w = World(d)
            job = w.staffed().job_id
            w.edit(lambda st: w_row(st, job).update(status=None))  # live, inbox not bound yet
            r = lifecycle._wake_respawn(w.ctx, "core", 1)
            self.assertEqual((r.action, r.code), ("timeout", TIMEOUT))
            self.assertIn("still starting", r.detail)
            w.edit(lambda st: w_row(st, job).update(pid=None, state="working"))  # a fresh job without a process
            self.assertEqual(lifecycle._wake_respawn(w.ctx, "core", 1).action, "timeout")
            self.assertEqual(lifecycle.up(w.ctx, ["core"])[0].action, "timeout")  # ensure_up waits as well
            self.assertNotIn(["respawn", job], [c["argv"] for c in w.state()["calls"]])

    def test_5_revive_refuses_while_an_interactive_session_holds_it(self):
        with TempDir() as d:
            w = World(d)
            first = w.staffed()
            lifecycle.down(w.ctx, ["core"], rm=True)
            w.edit(lambda st: st["rows"].append({"kind": "interactive", "pid": 777, "sessionId": first.session_id,
                                                 "cwd": str(w.root)}))
            r = lifecycle.up(w.ctx, ["core"], revive=True)[0]
            self.assertEqual((r.action, r.code), ("refused", REFUSED))
            self.assertIn(f"interactive {first.session_id}", r.detail)

    def test_6_the_member_lock(self):
        with TempDir() as d:
            run = RunState(Path(d) / "run", lock_wait=0.3)
            with run.lock("core"):
                with self.assertRaises(Busy):
                    with run.lock("core"):
                        pass
            with run.lock("core"):  # released on exit
                pass
            holder = subprocess.Popen([sys.executable, "-c", (
                "import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT); "
                "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); time.sleep(30)"),
                str(run.dir / "locks" / "core.lock")], stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "held")
                with self.assertRaises(Busy):
                    with run.lock("core"):
                        pass
            finally:
                holder.kill()
                holder.wait()
                holder.stdout.close()
            with run.lock("core"):  # a dead holder never blocks
                pass

    def test_7_a_busy_member_doesnt_abort_the_batch(self):
        with TempDir() as d:
            w = World(d)
            w.staffed()
            w.ctx.run.lock_wait = 0.3
            with RunState(w.ctx.run.dir).lock("core"):
                out = lifecycle.down(w.ctx, ["core", "cmux"])
            self.assertEqual([(r.member, r.action) for r in out], [("core", "busy"), ("cmux", "absent")])
            self.assertEqual(lifecycle.exit_code(out), FAILED)

    def test_9_core_failures_are_environment_and_timeouts_are_timeouts(self):
        with TempDir() as d:
            root = make_team_root(Path(d) / "r")
            (root / ".team" / "bin").mkdir()
            (root / ".team" / "bin" / "team.py").write_text("import sys, time\nif sys.argv[1] == 'model': time.sleep(5)\n"
                                                            "sys.exit('team.py: broken')\n")
            core = Core(root, timeout=1)
            with self.assertRaises(TeamError) as cm:
                core.members()
            self.assertEqual(cm.exception.code, ENVIRONMENT)
            with self.assertRaises(TeamError) as cm:
                core.model("core")
            self.assertEqual(cm.exception.code, TIMEOUT)

    def test_10_ids_mismatch_revive_copy_and_empty_kickoff(self):
        with TempDir() as d:
            w = World(d)
            first = w.staffed()
            w.edit(lambda st: w_row(st, first.job_id).update(sessionId="eeee0000-0000-4000-8000-000000000000"))
            self.assertIn("ids_mismatch", lifecycle.wake(w.ctx, "core").detail)
            doc = lifecycle.status_doc(w.ctx)
            self.assertIn("ids_mismatch", next(m for m in doc["members"] if m["member"] == "core")["problems"])
        with TempDir() as d:
            w = World(d)
            first = w.staffed()
            lifecycle.down(w.ctx, ["core"], rm=True)
            w.edit(lambda st: st.update(resume_copy=True))
            r = lifecycle.up(w.ctx, ["core"], revive=True)[0]
            self.assertEqual((r.action, r.code), ("failed", FAILED))
            self.assertIn("copy", r.detail)
            self.assertEqual(w.state()["rows"], [])  # the copy was stopped and removed
        with TempDir() as d:
            w = World(d)
            w.ctx.core.kickoff = lambda m, a: {"card": None, "prompt": None}
            with self.assertRaises(TeamError) as cm:
                w.staffed()
            self.assertEqual(cm.exception.code, ENVIRONMENT)


class GatewayMode(unittest.TestCase):
    """Behind a gateway, auto mode denies every seat action, so staff/up/--revive refuse."""

    def test_a_gateway_needs_a_permission_mode_other_than_auto(self):
        with TempDir() as d:
            w = World(d)
            w.staffed()
            w.ctx.settings_extra = {"apiKeyHelper": "/x/key.sh", "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9"}}
            for call in (lambda: lifecycle.staff(w.ctx, "cmux", "A-001"), lambda: lifecycle.up(w.ctx, ["core"]),
                         lambda: lifecycle.up(w.ctx, ["core"], revive=True)):
                with self.assertRaises(TeamError) as cm:
                    call()
                self.assertEqual(cm.exception.code, ENVIRONMENT)
                self.assertIn("permission_mode", str(cm.exception))
            self.assertIn(("permission mode", "fail"), {(c["check"], c["level"]) for c in lifecycle.doctor(w.ctx)})
        with TempDir() as d:
            w = World(d, claude={"permission_mode": "dontAsk"})
            w.ctx.settings_extra = {"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9"}}
            self.assertEqual(w.staffed().action, "launched")
        with TempDir() as d:  # unset in team.toml, but the user's own default mode isn't auto
            w = World(d)
            cfg = Path(d) / "cfg"
            cfg.mkdir()
            (cfg / "settings.json").write_text(json.dumps({"permissions": {"defaultMode": "acceptEdits"}}))
            w.ctx.settings_extra = {"apiKeyHelper": "/x/key.sh"}
            w.ctx._claude = Claude(w.binary, base_env=ENV, extra_env={"FAKE_CLAUDE_STATE": str(w.sp),
                                                                       "CLAUDE_CONFIG_DIR": str(cfg)})
            self.assertIsNone(lifecycle.gateway_mode_problem(w.ctx))


def fake_core(d, kickoff_py):
    """A context root whose .team/bin/team.py answers `kickoff` with the given Python body (argv in `a`)."""
    root = make_team_root(Path(d) / "fake-core-root")
    (root / ".team" / "bin").mkdir()
    (root / ".team" / "bin" / "team.py").write_text("import json, sys\na = sys.argv[1:]\n" + kickoff_py)
    return Core(root)


class TeamPromptMarker(unittest.TestCase):
    """Contract A11: every prompt the team injects starts with `[team prompt: <kind> [<A-id>]]`."""

    def test_core_kickoff_split_and_its_fallback(self):
        with TempDir() as d:
            core = fake_core(d, "print(json.dumps({'card': 'C', 'prompt': '[team prompt: kickoff A-7]\\nGo', "
                                "'marker': '[team prompt: kickoff A-7]'}))\n")
            self.assertEqual(core.kickoff("x", "A-7"), {"card": "C", "prompt": "[team prompt: kickoff A-7]\nGo",
                                                        "marker": "[team prompt: kickoff A-7]"})
        with TempDir() as d:  # a core before M3: no --split, so the plain kickoff
            core = fake_core(d, "if '--split' in a:\n    sys.stderr.write('team.py: error: unrecognized arguments: "
                                "--split --json\\n'); sys.exit(2)\nprint('Plain kickoff')\n")
            self.assertEqual(core.kickoff("x", "A-7"), {"card": None, "prompt": "Plain kickoff\n", "marker": None})
        for body in ("sys.exit('team: unknown seat x')\n", "print('not json')\n", "print(json.dumps({'card': 'C'}))\n",
                     "sys.stderr.write(\"team.py: error: argument cmd: invalid choice: 'kickoff'\\n\"); sys.exit(2)\n"):
            with TempDir() as d:  # any other failure is an error, never a silent fallback
                with self.assertRaises(TeamError) as cm:
                    fake_core(d, body).kickoff("x", "A-7")
                self.assertEqual(cm.exception.code, ENVIRONMENT)

    def test_staff_keeps_cores_marker_and_card(self):
        with TempDir() as d:
            w = World(d)
            w.ctx.core.kickoff = lambda m, a: {"card": "CORE-CARD", "prompt": "Go", "marker": f"[team prompt: kickoff {a}]"}
            w.staffed()
            argv = w.bg_calls()[0]
            self.assertEqual(argv[-1], "[team prompt: kickoff A-001]\nGo")  # core's marker key, once
            self.assertTrue(argv[argv.index("--append-system-prompt") + 1].endswith("CORE-CARD"))
        with TempDir() as d:
            w = World(d)
            w.ctx.core.kickoff = lambda m, a: {"card": None, "prompt": "[team prompt: resume A-001]\nBack", "marker": None}
            w.staffed()
            self.assertEqual(w.bg_calls()[0][-1], "[team prompt: resume A-001]\nBack")  # already marked: kept as is

    def test_markers_match_the_reader_rule(self):
        reader = __import__("re").compile(r"^\[team prompt: (kickoff|resume|revive|compact)\b")  # A11's reader
        for p in (lifecycle.REVIVE_PROMPT, lifecycle.team_prompt("kickoff", "-x", "A-9")):
            self.assertRegex(p, reader)
        self.assertEqual(lifecycle.team_prompt("kickoff", "-x", "A-9").splitlines()[0], "[team prompt: kickoff A-9]")


class ConnectorsAndTrust(unittest.TestCase):
    """claude.ai connectors denied at launch (design decision 4); an untrusted root named in one line (exit 4)."""

    def test_launch_and_revive_deny_the_claude_ai_connectors(self):
        with TempDir() as d:
            w = World(d)
            w.staffed()
            settings = json.loads(w.bg_calls()[0][w.bg_calls()[0].index("--settings") + 1])
            self.assertTrue(settings["disableClaudeAiConnectors"])
            self.assertEqual(settings["permissions"]["deny"], ["mcp__claude_ai_*"])
            lifecycle.down(w.ctx, ["core"], rm=True)
            self.assertEqual(lifecycle.up(w.ctx, ["core"], revive=True)[0].action, "revived")
            argv = w.bg_calls()[-1]
            self.assertIn("--resume", argv)
            self.assertTrue(lifecycle.connectors_denied(json.loads(argv[argv.index("--settings") + 1])))
            checks = {(c["check"], c["level"]) for c in lifecycle.doctor(w.ctx)}
            self.assertIn(("claude.ai connectors", "ok"), checks)
            self.assertNotIn(("member core", "warn"), checks)

    def test_extra_settings_never_drop_the_connector_guard(self):
        with TempDir() as d:
            w = World(d)
            w.ctx.settings_extra = {"disableClaudeAiConnectors": False,
                                    "permissions": {"allow": ["Read", "mcp__claude_ai_x__y"], "deny": ["WebFetch"]}}
            s = lifecycle.launch_settings(w.ctx)
            self.assertTrue(lifecycle.connectors_denied(s))
            self.assertEqual(s["permissions"]["deny"], ["mcp__claude_ai_*", "WebFetch"])
            self.assertEqual(s["permissions"]["allow"][2:], ["Read"])

    def test_launch_turns_idle_compaction_off_and_doctor_says_so(self):
        # A guard (claude-code#105775): idle compaction doesn't run in --bg today; if it ever does, it must not
        # restart a seat's conversation behind the team's back. Extra settings can't turn it back on.
        with TempDir() as d:
            w = World(d)
            self.assertIs(lifecycle.launch_settings(w.ctx)["idleCompaction"], False)
            w.ctx.settings_extra = {"idleCompaction": True}
            self.assertIs(lifecycle.launch_settings(w.ctx)["idleCompaction"], False)
            c = next(c for c in lifecycle.doctor(w.ctx) if c["check"] == "idle compaction")
            self.assertEqual(c["level"], "ok")
            self.assertIn("idleCompaction: false", c["detail"])

    def test_wake_names_an_untrusted_root_without_a_backoff(self):
        # Claude's "Workspace not trusted" is the setup, not a crash.
        with TempDir() as d:
            w = World(d)
            job = w.staffed().job_id
            stop(w, job)
            w.set_trust({})
            r = lifecycle.wake(w.ctx, "core")
            self.assertEqual((r.code, r.detail.startswith("NOT delivered: Claude Code doesn't trust")), (ENVIRONMENT, True))
            self.assertIsNone(w.ctx.run.failed("core"))
            self.assertNotIn(["respawn", job], [c["argv"] for c in w.state()["calls"]])
            w.set_trust({os.path.realpath(w.root): {"hasTrustDialogAccepted": True}})
            w.edit(lambda st: st.update(respawn_untrusted=True))
            r = lifecycle.wake(w.ctx, "core")  # the pre-check passes, Claude itself refuses: same line, no backoff
            self.assertEqual(r.code, ENVIRONMENT)
            self.assertIn("Yes, I trust this folder", r.detail)
            self.assertIsNone(w.ctx.run.failed("core"))

    def test_doctor_names_a_member_launched_before_the_deny(self):
        with TempDir() as d:
            w = World(d)
            w.staffed()
            rec = w.ctx.run.launch("core")
            argv = rec["argv"]
            old = json.loads(argv[argv.index("--settings") + 1])
            old.pop("disableClaudeAiConnectors")
            old["permissions"].pop("deny")
            argv[argv.index("--settings") + 1] = json.dumps(old)
            w.ctx.run.write_launch("core", {**rec, "argv": argv})
            warn = [c for c in lifecycle.doctor(w.ctx) if c["check"] == "member core" and c["level"] == "warn"]
            self.assertTrue(any("team reseat core" in c["detail"] for c in warn), warn)

    def test_doctor_names_a_member_launched_without_idle_compaction_off(self):
        # A job's flags are fixed: members launched before the guard keep running without it until a reseat.
        with TempDir() as d:
            w = World(d)
            w.staffed()
            notes = lambda: [(c["level"], c["detail"]) for c in lifecycle.doctor(w.ctx)
                             if c["check"] == "member core" and "idleCompaction" in c["detail"]]
            self.assertEqual(notes(), [])
            rec = w.ctx.run.launch("core")
            argv = rec["argv"]
            old = json.loads(argv[argv.index("--settings") + 1])
            old.pop("idleCompaction")
            argv[argv.index("--settings") + 1] = json.dumps(old)
            w.ctx.run.write_launch("core", {**rec, "argv": argv})
            # a note, not a warning: a reseat would throw the conversation away, and --bg seats don't idle-compact
            [(level, detail)] = notes()
            self.assertEqual(level, "ok")
            self.assertIn("picks it up at its next reseat or --revive (no action needed", detail)
            self.assertNotIn("team reseat", detail)

    def test_an_untrusted_root_is_one_clear_line_exit_4(self):
        with TempDir() as d:
            w = World(d, trusted=False)
            for call in (lambda: w.staffed(), lambda: lifecycle.up(w.ctx, ["core"])):
                with self.assertRaises(TeamError) as cm:
                    call()
                self.assertEqual(cm.exception.code, ENVIRONMENT)
                self.assertIn(f"Claude Code doesn't trust {w.root}", str(cm.exception))
                self.assertIn('choose "Yes, I trust this folder"', str(cm.exception))
            self.assertEqual(w.bg_calls(), [])
            trust = [c for c in lifecycle.doctor(w.ctx) if c["check"] == "trust"]
            self.assertEqual(trust[0]["level"], "fail")

    def test_trust_follows_claude_codes_walk_up_to_the_repo_root(self):
        with TempDir() as d:
            w = World(d, trusted=False)
            parent = os.path.realpath(d)
            w.set_trust({parent: {"hasTrustDialogAccepted": True}})
            self.assertIsNone(lifecycle.trust_problem(w.ctx))  # not a repo: a parent's trust counts
            (w.root / ".git").mkdir()
            problem = lifecycle.trust_problem(w.ctx)
            self.assertIn("a git repo root doesn't inherit its parent folder's trust", problem)
            (w.cfg / ".claude.json").unlink()
            self.assertIsNone(lifecycle.trust_problem(w.ctx))  # no config to read: Claude's own error decides
        with TempDir() as d:  # the root inside a repo whose root is trusted
            (d / "repo" / ".git").mkdir(parents=True)
            w = World(d, trusted=False, root=d / "repo" / "ctx")
            w.set_trust({os.path.realpath(d / "repo"): {"hasTrustDialogAccepted": True}})
            self.assertIsNone(lifecycle.trust_problem(w.ctx))
            self.assertEqual(w.staffed().action, "launched")

    def test_claude_codes_own_untrusted_error_maps_to_the_same_line(self):
        with TempDir() as d:
            w = World(d, state={"rows": [], "calls": [], "untrusted": True})
            with self.assertRaises(TeamError) as cm:
                w.staffed()
            self.assertEqual(cm.exception.code, ENVIRONMENT)
            self.assertIn("Claude Code doesn't trust", str(cm.exception))
            self.assertIn("Yes, I trust this folder", str(cm.exception))


class Install(unittest.TestCase):
    """doctor checks the install (M4 packaging): the plugin's files, Claude's `plugin list`, core's resolver."""

    def checks(self, w, **env):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(w.cfg), **env}):  # core's resolver: never ~/.claude
            return {c["check"]: (c["level"], c["detail"]) for c in lifecycle.doctor(w.ctx)}

    def test_plugin_files(self):
        self.assertEqual(lifecycle.plugin_files_problems(REPO), [])
        with TempDir() as d:
            (d / "bin").mkdir()
            (d / "bin" / "team").write_text("#!/bin/sh\n")
            (d / "hooks").mkdir()
            (d / "hooks" / "hooks.json").write_text('{"hooks": {"PreToolUse": [], "PostToolUse": []}}')
            problems = lifecycle.plugin_files_problems(d)
            self.assertIn("commands/team.md", problems[0])
            self.assertIn("agents/seat.md", problems[0])
            self.assertIn("bin/team isn't executable", problems)
            self.assertIn("hooks/hooks.json lacks SessionStart", problems)

    def test_doctor_reads_claudes_view_of_the_install(self):
        version = config.plugin_version()
        entry = {"id": "digiteam@digiteam", "version": version, "scope": "user", "enabled": True,
                 "installPath": "/c/plugins/cache/digiteam/digiteam/" + version}
        with TempDir() as d:
            w = World(d)
            c = self.checks(w)
            self.assertEqual(c["plugin install"][0], "warn")
            self.assertIn("`claude plugin marketplace add ddu4/digiteam`, then `claude plugin install "
                          "digiteam@digiteam`", c["plugin install"][1])
            self.assertEqual(c["plugin files"], ("ok", f"complete at {REPO}"))
            self.assertEqual(c["plugin"][0], "fail")  # the shim would find no plugin
            self.assertIn("finds no digiteam plugin", c["plugin"][1])
            w.edit(lambda st: st.update(plugins=[entry]))
            c = self.checks(w, CLAUDE_TEAM_PLUGIN_ROOT=str(REPO))
            self.assertEqual(c["plugin install"], ("ok", f"digiteam@digiteam {version} (user, enabled) at "
                                                         f"{entry['installPath']}; seats get --plugin-dir {REPO}"))
            self.assertEqual(c["plugin"][0], "ok")
            for change, want in (({"enabled": False}, "`claude plugin enable digiteam@digiteam`"),
                                 ({"version": "0.0.1"}, "`claude plugin update digiteam@digiteam`")):
                w.edit(lambda st: st.update(plugins=[{**entry, **change}]))
                self.assertEqual(self.checks(w)["plugin install"][0], "warn")
                self.assertIn(want, self.checks(w)["plugin install"][1])
            w.edit(lambda st: st.update(plugins=[{**entry, "id": "digiteam@digiteam-dev"}]))
            self.assertEqual(self.checks(w)["plugin install"][0], "ok")
            self.assertIn("from the marketplace digiteam-dev, not digiteam", self.checks(w)["plugin install"][1])
            w.edit(lambda st: st.update(plugins=[entry, {**entry, "id": "digiteam@other"}]))
            self.assertIn("installed 2 times", self.checks(w)["plugin install"][1])


class Reseat(unittest.TestCase):
    """team reseat (design §7.5, runtime--core §2.2): a fresh session that resumes from knowledge."""

    def reseatable(self, d):
        w = World(d)
        split_kickoff(w.root)
        first = w.staffed()
        return w, first

    def problems(self, w, member):
        return next(m["problems"] for m in lifecycle.status_doc(w.ctx)["members"] if m["member"] == member)

    def test_the_plan_changes_nothing(self):
        with TempDir() as d:
            w, first = self.reseatable(d)
            calls = len(w.state()["calls"])
            r = lifecycle.reseat(w.ctx, "core")
            self.assertEqual((r.action, r.code), ("plan", OK))
            self.assertIn(f"stop and remove job {first.job_id}", r.detail)
            self.assertIn("generation 1 -> 2", r.detail)
            acting = {"--bg", "stop", "rm", "respawn"}
            self.assertEqual([c["argv"][:1] for c in w.state()["calls"][calls:] if c["argv"][0] in acting], [])
            self.assertEqual(w.record("core")["session_id"], first.session_id)

    def test_the_plan_says_a_down_seat_comes_back_up(self):
        with TempDir() as d:
            w, _ = self.reseatable(d)
            lifecycle.down(w.ctx, ["core"])
            r = lifecycle.reseat(w.ctx, "core", "A-002")
            self.assertIn("core is down now (since ", r.detail)
            self.assertIn("the reseat brings it back up", r.detail)
            self.assertNotIn("write a down record", r.detail)

    def test_usage_and_refusals(self):
        with TempDir() as d:
            w, _ = self.reseatable(d)
            for call in (lambda: lifecycle.reseat(w.ctx, "supervisor", "A-2", yes=True),
                         lambda: lifecycle.reseat(w.ctx, "core", yes=True)):
                with self.assertRaises(TeamError) as cm:
                    call()
                self.assertEqual(cm.exception.code, USAGE)
            self.assertEqual(lifecycle.reseat(w.ctx, "cmux", "A-2", yes=True).code, REFUSED)  # not staffed

    def test_reseat_launches_a_resumed_seat_and_records_a_new_generation(self):
        with TempDir() as d:
            w, first = self.reseatable(d)
            r = lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual((r.action, r.code), ("reseated", OK), r.detail)
            self.assertNotEqual(r.job_id, first.job_id)
            self.assertEqual(r.extra, {"old": {"job_id": first.job_id, "session_id": first.session_id},
                                       "new": {"job_id": r.job_id, "session_id": r.session_id}, "generation": 2})
            calls = [c["argv"] for c in w.state()["calls"]]
            self.assertLess(calls.index(["stop", first.job_id]), calls.index(["rm", first.job_id]))
            argv = w.bg_calls()[-1]
            self.assertEqual(argv[argv.index("--name") + 1], "t:core")
            self.assertTrue(argv[-1].startswith("[team prompt: resume A-002]\nResume (assignment A-002)"), argv[-1][:80])
            card = argv[argv.index("--append-system-prompt") + 1]
            self.assertIn("NOT delivered", card)  # the role rules lead
            self.assertIn("CARD-core: you own core.", card)  # core's card, not the fallback
            self.assertTrue(lifecycle.connectors_denied(json.loads(argv[argv.index("--settings") + 1])))
            rec = w.record("core")
            self.assertEqual((rec["session_id"], rec["job_id"], rec["generation"]), (r.session_id, r.job_id, 2))
            self.assertIn(first.session_id, json.dumps(rec["previous_sessions"]))
            self.assertIsNone(w.ctx.run.down("core"))
            self.assertFalse(w.ctx.run.reseating("core"))
            self.assertEqual(w.ctx.run.launch("core")["job_id"], r.job_id)
            self.assertEqual(lifecycle.wake(w.ctx, "core").action, "alive")

    def test_an_absent_old_job_is_skipped(self):
        with TempDir() as d:
            w, first = self.reseatable(d)
            lifecycle.down(w.ctx, ["core"], rm=True)
            calls = len(w.state()["calls"])
            r = lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual(r.action, "reseated", r.detail)
            self.assertEqual([c for c in w.state()["calls"][calls:] if c["argv"][:1] in (["stop"], ["rm"])], [])

    def test_a_failed_launch_keeps_the_seat_down_until_a_rerun_finishes(self):
        with TempDir() as d:
            w, first = self.reseatable(d)
            w.edit(lambda st: st.update(bg_fails=True))
            r = lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual(r.action, "failed")
            self.assertIn("stays down", r.detail)
            self.assertIn("team reseat core --yes --assignment A-002", r.detail)
            self.assertTrue(w.ctx.run.reseating("core"))
            self.assertRegex(lifecycle.wake(w.ctx, "core").detail,
                             r"^NOT delivered: core is being reseated \(since .*\); resend after the reseat finishes")
            self.assertIn("reseating", self.problems(w, "core"))
            self.assertIn("reseat of core is in progress", lifecycle.up(w.ctx, ["core"])[0].detail)
            self.assertIn("reseat of core is in progress", lifecycle.staff(w.ctx, "core", "A-001")[0].detail)
            w.edit(lambda st: st.update(bg_fails=False))
            r = lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual((r.action, r.extra["old"]["job_id"], r.extra["generation"]), ("reseated", first.job_id, 2))
            self.assertIsNone(w.ctx.run.down("core"))

    def test_an_interrupted_record_step_is_finished_without_a_second_launch(self):
        with TempDir() as d:
            w, first = self.reseatable(d)
            real = w.ctx.core.record_staff

            def broken(*a, **kw):
                raise TeamError("`team.py staff` failed: disk full")
            w.ctx.core.record_staff = broken
            r = lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual(r.action, "failed")
            launched = w.ctx.run.reseat_state("core")["new"]["job_id"]
            w.ctx.core.record_staff = real
            bg = len(w.bg_calls())
            r = lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual((r.action, r.job_id, r.extra["old"]["session_id"]), ("reseated", launched, first.session_id))
            self.assertEqual(len(w.bg_calls()), bg)

    def test_a_rerun_after_core_recorded_only_cleans_up(self):
        # Review: core saved the new session, then runtime saw an error (a timeout, a killed run).
        with TempDir() as d:
            w, first = self.reseatable(d)
            real = w.ctx.core.record_staff

            def saved_then_timed_out(*a, **kw):
                real(*a, **kw)
                raise TimedOut("`team.py staff` didn't finish in 60 s")
            w.ctx.core.record_staff = saved_then_timed_out
            r1 = lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual(r1.action, "failed")
            self.assertEqual(w.record("core")["generation"], 2)
            w.ctx.core.record_staff = real
            new = w.ctx.run.reseat_state("core")["new"]["job_id"]
            calls = len(w.state()["calls"])
            r = lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual((r.action, r.job_id, r.extra["generation"]), ("reseated", new, 2), r.detail)
            self.assertEqual(r.extra["old"], {"job_id": first.job_id, "session_id": first.session_id})
            acting = [c["argv"] for c in w.state()["calls"][calls:] if c["argv"][:1] in (["--bg"], ["stop"], ["rm"])]
            self.assertEqual(acting, [])
            self.assertIsNone(w.ctx.run.down("core"))
            self.assertFalse(w.ctx.run.reseating("core"))

    def test_a_run_killed_right_after_the_launch_is_finished_by_a_rerun(self):
        # The reseat state names the new job before anything else is written.
        with TempDir() as d:
            w, first = self.reseatable(d)
            real = w.ctx.run.write_launch

            def killed(member, record):
                raise KeyboardInterrupt
            w.ctx.run.write_launch = killed
            with self.assertRaises(KeyboardInterrupt):
                lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            w.ctx.run.write_launch = real
            new = w.ctx.run.reseat_state("core")["new"]["job_id"]
            self.assertEqual(w.ctx.run.launch("core")["job_id"], first.job_id)  # the old record is still there
            bg = len(w.bg_calls())
            r = lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual((r.action, r.job_id, r.extra["generation"]), ("reseated", new, 2), r.detail)
            self.assertEqual(len(w.bg_calls()), bg)
            self.assertEqual([x["id"] for x in w.state()["rows"] if x["name"] == "t:core"], [new])
            launch = w.ctx.run.launch("core")
            self.assertEqual((launch["job_id"], launch["session_id"]), (new, r.session_id))
            self.assertIn("--append-system-prompt", launch["argv"])
            self.assertEqual(self.problems(w, "core"), [])

    def test_a_job_no_record_names_gets_the_repair_named(self):
        # A run killed inside `claude --bg` (nothing written after it): the human removes the job, then re-runs.
        with TempDir() as d:
            w, first = self.reseatable(d)

            def killed(member, **kw):
                raise KeyboardInterrupt
            w.ctx.run.update_reseat = killed
            with self.assertRaises(KeyboardInterrupt):
                lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            del w.ctx.run.update_reseat
            stray = next(x["id"] for x in w.state()["rows"] if x["name"] == "t:core")
            r = lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual(r.code, REFUSED)
            self.assertIn(f"remove it with `claude rm {stray}`, then run `team reseat core --yes --assignment A-002`",
                          r.detail)
            w.ctx.claude.rm(stray)
            r = lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual((r.action, r.extra["generation"]), ("reseated", 2), r.detail)
            self.assertEqual(len([x for x in w.state()["rows"] if x["name"] == "t:core"]), 1)

    def test_every_core_call_happens_before_the_old_job_is_touched(self):
        with TempDir() as d:
            w, first = self.reseatable(d)

            def no_model(m):
                raise EnvironmentProblem("`team.py model` failed: boom")
            w.ctx.core.model = no_model
            with self.assertRaises(TeamError) as cm:
                lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual(cm.exception.code, ENVIRONMENT)
            self.assertTrue(w.row(first.job_id)["pid"])
            self.assertNotIn(["rm", first.job_id], [c["argv"] for c in w.state()["calls"]])
            self.assertFalse(w.ctx.run.reseating("core"))
            self.assertIsNone(w.ctx.run.down("core"))

    def test_nothing_is_destroyed_when_core_cant_render_the_resume_prompt(self):
        with TempDir() as d:
            w = World(d)  # the tests' plain templates have no card/prompt split: core's `kickoff --resume` refuses
            first = w.staffed()
            with self.assertRaises(TeamError) as cm:
                lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual(cm.exception.code, ENVIRONMENT)
            self.assertTrue(w.row(first.job_id)["pid"])
            self.assertFalse(w.ctx.run.reseating("core"))
            self.assertIsNone(w.ctx.run.down("core"))

    def test_a_stranger_with_the_name_is_refused_before_any_change(self):
        with TempDir() as d:
            w, first = self.reseatable(d)
            lifecycle.down(w.ctx, ["core"], rm=True)
            lifecycle.up(w.ctx, ["core"])
            w.ctx.claude.launch(lifecycle.LaunchSpec(name="t:core", prompt="hi"), cwd=w.root)
            r = lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
            self.assertEqual(r.code, REFUSED)
            self.assertIn("ids_mismatch", r.detail)
            self.assertFalse(w.ctx.run.reseating("core"))


class Compact(unittest.TestCase):
    """team compact (design §7.5, contract A8): `claude stop`, then a flagless `--bg --resume <sid> "/compact …"`."""

    def world(self, d, **kw):
        w = World(d, **kw)
        w.ctx.compact_grace = 0
        return w, w.staffed()

    def acting(self, w, since):
        return [c["argv"] for c in w.state()["calls"][since:] if c["argv"][0] in ("--bg", "stop", "rm", "respawn")]

    def test_compacts_the_same_job_with_the_marked_command(self):
        with TempDir() as d:
            w, first = self.world(d)
            calls = len(w.state()["calls"])
            r = lifecycle.compact(w.ctx, "core", focus="keep the\n  open decisions")
            self.assertEqual((r.action, r.code, r.job_id, r.session_id), ("compacted", OK, first.job_id,
                                                                          first.session_id), r.detail)
            self.assertEqual(r.extra, {"compaction": {"trigger": "manual", "preTokens": 151000, "postTokens": 4100}})
            self.assertEqual(self.acting(w, calls), [
                ["stop", first.job_id],
                ["--bg", "--resume", first.session_id, "/compact [team prompt: compact] keep the open decisions"]])
            self.assertTrue(lifecycle.MARKER_RE.match("[team prompt: compact] keep"))
            self.assertIsNone(w.ctx.run.compacting("core"))
            self.assertEqual(lifecycle.wake(w.ctx, "core").action, "alive")
            self.assertEqual([x["id"] for x in w.state()["rows"] if x["name"] == "t:core"], [first.job_id])

    def test_refusals_touch_nothing(self):
        with TempDir() as d:
            w, first = self.world(d, caller=None)
            calls = len(w.state()["calls"])
            w.edit(lambda st: st["rows"][0].update(status="busy"))
            self.assertIn("compact right after its turn ends", lifecycle.compact(w.ctx, "core").detail)
            w.ctx.claude.stop(first.job_id)
            r = lifecycle.compact(w.ctx, "core")
            self.assertEqual(r.code, REFUSED)
            self.assertIn("`team reseat core`", r.detail)
            w.ctx.claude.respawn(first.job_id)
            w.ctx.run.set_down("core", "human", "x")
            self.assertIn("`team up core` first", lifecycle.compact(w.ctx, "core").detail)
            w.ctx.run.clear_down("core")
            w.ctx.run.start_reseat("core", {"at": "x"})
            self.assertIn("reseat of core is in progress", lifecycle.compact(w.ctx, "core").detail)
            w.ctx.run.end_reseat("core")
            w.ctx.run.set_failed("core", "boom", "x")
            self.assertIn("failed to start", lifecycle.compact(w.ctx, "core").detail)
            w.ctx.run.clear_failed("core")
            self.assertEqual(lifecycle.compact(w.ctx, "cmux").code, REFUSED)  # not staffed
            w.ctx.caller_session = first.session_id
            self.assertIn("runs this command", lifecycle.compact(w.ctx, "core").detail)
            w.ctx.caller_session = None
            with self.assertRaises(TeamError) as cm:
                lifecycle.compact(w.ctx, "core", focus="x" * 1001)
            self.assertEqual(cm.exception.code, USAGE)
            for f in (w.cfg / "projects").glob("*/*.jsonl"):
                f.unlink()
            with self.assertRaises(EnvironmentProblem):
                lifecycle.compact(w.ctx, "core")
            self.assertEqual([a for a in self.acting(w, calls) if a[0] != "respawn" and a != ["stop", first.job_id]],
                             [])
            self.assertEqual(len([a for a in self.acting(w, calls) if a[0] == "stop"]), 1)  # the test's own stop
            self.assertIsNone(w.ctx.run.compacting("core"))

    def test_a_cold_member_is_refused_unless_cold_is_given(self):
        # Idle and live, but its prompt cache expired (design §7.5: warm only).
        with TempDir() as d:
            w, first = self.world(d)
            transcript = lifecycle.transcript_path(w.ctx.claude.env, first.session_id)
            transcript.write_text(re.sub(r'"timestamp": "[^"]+"', '"timestamp": "2026-01-01T00:00:00.000Z"',
                                         transcript.read_text()))
            calls = len(w.state()["calls"])
            r = lifecycle.compact(w.ctx, "core")
            self.assertEqual(r.code, REFUSED)
            self.assertRegex(r.detail, r"^core last turn ended \d+ min ago, past the 5-minute prompt cache, so a "
                                       r"compaction would be one uncached call.*`--cold` compacts anyway$")
            self.assertEqual(self.acting(w, calls), [])
            self.assertIsNone(w.ctx.run.compacting("core"))
            r = lifecycle.compact(w.ctx, "core", cold=True)
            self.assertEqual(r.action, "compacted", r.detail)

    def test_last_turn_age(self):
        with TempDir() as d:
            t = d / "t.jsonl"
            t.write_text('{"type": "assistant", "timestamp": "2026-11-29T00:00:00.000Z"}\n'
                         '{"type": "user", "timestamp": "2026-11-29T00:09:00.000Z"}\n{"type": "assist')
            now = lifecycle.datetime(2026, 11, 29, 0, 10, tzinfo=lifecycle.timezone.utc).timestamp()
            self.assertEqual(lifecycle.last_turn_age(t, now=now), 600)
            t.write_text('{"type": "user", "timestamp": "2026-11-29T00:09:00.000Z"}\n')
            self.assertIsNone(lifecycle.last_turn_age(t, now=now))

    def test_cache_window_follows_the_contract_vectors(self):
        # The runtime–core cache-window rule (contract A16), the same vectors core tests: the latest assistant entry
        # with a tiered cache write sets the window and starts the clock; none → 300 s from the last entry.
        def entry(ts, h1=0, m5=0, usage=True):
            d = {"type": "assistant", "timestamp": ts, "message": {}}
            if usage:
                d["message"]["usage"] = {"cache_creation": {"ephemeral_1h_input_tokens": h1,
                                                            "ephemeral_5m_input_tokens": m5}}
            return json.dumps(d) + "\n"

        def warm(lines, idle_min):
            t.write_text("".join(lines))
            now = lifecycle.datetime(2026, 11, 29, 0, 0, tzinfo=lifecycle.timezone.utc).timestamp() + idle_min * 60
            age, window = lifecycle.cache_state(t, now=now)
            return age <= window, window

        with TempDir() as d:
            t = d / "t.jsonl"
            at = "2026-11-29T00:00:00Z"
            self.assertEqual(warm([entry(at, h1=500)], 20), (True, 3300))
            self.assertEqual(warm([entry(at, h1=500)], 56), (False, 3300))
            self.assertEqual(warm([entry(at, m5=500)], 3), (True, 240))
            self.assertEqual(warm([entry(at, m5=500)], 5), (False, 240))
            self.assertEqual(warm([entry(at, h1=1, m5=1)], 50), (True, 3300))  # both tiers → 1h
            self.assertEqual(warm([entry(at, usage=False)], 4), (True, 300))  # no tiered entry → 300 s
            self.assertEqual(warm([entry(at)], 6), (False, 300))  # cache_creation with no write: no tier
            # the latest tiered entry sets the tier; the clock runs from the last answer, since a cache read refreshes
            # the lifetime: 1h write at 10:00, read-only answer at 10:40, idle 20 min → warm
            self.assertEqual(warm([entry("2026-11-28T23:20:00Z", h1=9), entry(at)], 20), (True, 3300))
            self.assertEqual(warm([entry("2026-11-28T23:00:00Z", h1=9), entry(at, m5=9)], 3), (True, 240))
            self.assertEqual(warm([entry(at, usage=False)], 6), (False, 300))
            # a <synthetic> entry (no API call) counts for neither: 1h answer at 10:00, synthetic at 10:50, idle to 11:00
            synthetic = json.dumps({"type": "assistant", "timestamp": "2026-11-28T23:50:00Z",
                                    "message": {"model": "<synthetic>", "usage": {"cache_creation": {
                                        "ephemeral_5m_input_tokens": 9}}}}) + "\n"
            self.assertEqual(warm([entry("2026-11-28T23:00:00Z", h1=9), synthetic], 0), (False, 3300))
            t.write_text('{"type": "user", "timestamp": "2026-11-29T00:09:00.000Z"}\n')
            self.assertEqual(lifecycle.cache_state(t), (None, 300))

    def test_a_member_on_the_one_hour_cache_is_warm_for_55_minutes(self):
        with TempDir() as d:
            w, first = self.world(d)
            transcript = lifecycle.transcript_path(w.ctx.claude.env, first.session_id)
            at = lifecycle.datetime.fromtimestamp(lifecycle.time.time() - 50 * 60, lifecycle.timezone.utc)
            transcript.write_text(transcript.read_text() + json.dumps(
                {"type": "assistant", "timestamp": at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                 "message": {"usage": {"cache_creation": {"ephemeral_1h_input_tokens": 100}}}}) + "\n")
            r = lifecycle.compact(w.ctx, "core")
            self.assertEqual(r.action, "compacted", r.detail)
            at = lifecycle.datetime.fromtimestamp(lifecycle.time.time() - 70 * 60, lifecycle.timezone.utc)
            transcript.write_text(transcript.read_text() + json.dumps(
                {"type": "assistant", "timestamp": at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                 "message": {"usage": {"cache_creation": {"ephemeral_1h_input_tokens": 100}}}}) + "\n")
            r = lifecycle.compact(w.ctx, "core")
            self.assertEqual(r.code, REFUSED)
            self.assertIn("past the 55-minute prompt cache", r.detail)

    def test_a_compaction_claude_refuses_reports_its_output(self):
        with TempDir() as d:
            w, first = self.world(d)
            w.edit(lambda st: st.update(compact="error"))
            r = lifecycle.compact(w.ctx, "core")
            self.assertEqual((r.action, r.code), ("failed", FAILED))
            self.assertIn("didn't compact: Error: Error during compaction", r.detail)
            self.assertIsNone(w.ctx.run.compacting("core"))

    def test_a_copy_is_removed(self):
        with TempDir() as d:
            w, first = self.world(d)
            w.edit(lambda st: st.update(resume_copy=True))
            r = lifecycle.compact(w.ctx, "core")
            self.assertEqual(r.code, FAILED)
            self.assertIn("started a copy", r.detail)
            self.assertEqual([x["id"] for x in w.state()["rows"] if x["name"].startswith("t:core")], [first.job_id])

    def test_no_result_times_out(self):
        with TempDir() as d:
            w, first = self.world(d)
            w.edit(lambda st: st.update(compact="hang"))
            r = lifecycle.compact(w.ctx, "core", timeout=1)
            self.assertEqual((r.action, r.code), ("timeout", TIMEOUT))
            self.assertIsNone(w.ctx.run.compacting("core"))

    def test_wake_never_respawns_a_member_being_compacted(self):
        with TempDir() as d:
            w, first = self.world(d)
            w.ctx.claude.stop(first.job_id)
            with w.ctx.run.lock("core"):  # what `team compact` holds for its whole run
                w.ctx.run.start_compact("core", {"at": "T0", "phase": "stopping", "job_id": first.job_id})
                calls = len(w.state()["calls"])
                r = lifecycle.wake(w.ctx, "core", timeout=1)
                self.assertEqual((r.action, r.code), ("timeout", TIMEOUT))
                self.assertIn("NOT delivered: core is being compacted (team compact since T0)", r.detail)
                self.assertEqual(self.acting(w, calls), [])
                self.assertIn("compacting", next(m for m in lifecycle.status_doc(w.ctx)["members"]
                                                 if m["member"] == "core")["problems"])
                r = lifecycle.reseat(w.ctx, "core", "A-002", yes=True)
                self.assertEqual(r.code, REFUSED)
                self.assertIn("being compacted", r.detail)
                w.ctx.claude.respawn(first.job_id)  # resumed and live: a send queues natively
                w.ctx.run.update_compact("core", phase="resumed")
                self.assertEqual(lifecycle.wake(w.ctx, "core").action, "alive")
                w.ctx.claude.stop(first.job_id)
                w.ctx.run.update_compact("core", pid=99999999)  # its process is gone: stale
                self.assertIsNone(w.ctx.run.compacting("core"))
                w.ctx.run.update_compact("core", pid=os.getpid())
            # Review: a killed run leaves its record, and its pid may be reused; nobody holds the lock, so it is stale.
            self.assertTrue((w.ctx.run.dir / "compact" / "core.json").exists())
            self.assertIsNone(w.ctx.run.compacting("core"))
            self.assertEqual(lifecycle.wake(w.ctx, "core").action, "woken")

    def test_an_error_after_the_stop_says_the_member_may_be_left_stopped(self):
        with TempDir() as d:
            w, first = self.world(d)
            w.edit(lambda st: st.update(bg_fails=True))
            r = lifecycle.compact(w.ctx, "core")
            self.assertEqual((r.action, r.code), ("failed", FAILED))
            self.assertIn("core may be left stopped, not compacted (a send wakes it)", r.detail)
            self.assertIsNone(w.row(first.job_id)["pid"])
            self.assertIsNone(w.ctx.run.compacting("core"))

    def test_the_lock_names_a_running_compaction(self):
        with TempDir() as d:
            w, _ = self.world(d)
            w.ctx.run.start_compact("core", {"at": "T0", "phase": "stopping"})
            with w.ctx.run.lock("core"):
                with self.assertRaises(Busy) as cm:
                    with RunState(w.ctx.run.dir, lock_wait=0.2).lock("core"):
                        pass
            self.assertIn("`team compact`", str(cm.exception))

    def test_autocompact_goes_to_every_launch_and_revive(self):
        with TempDir() as d:
            w, first = self.world(d, claude={"autocompact": 200000})
            argv = w.bg_calls()[-1]
            self.assertEqual(argv[argv.index("--autocompact") + 1], "200000")
            lifecycle.down(w.ctx, ["core"], rm=True)
            self.assertEqual(lifecycle.up(w.ctx, ["core"], revive=True)[0].action, "revived")
            argv = w.bg_calls()[-1]
            self.assertEqual(argv[:2], ["--bg", "--resume"])
            self.assertEqual(argv[argv.index("--autocompact") + 1], "200000")
            w.ctx.team = config.load_team(make_team_root(w.root, seats=SEATS, live=False))  # the setting is removed
            self.assertTrue(any(c["check"] == "member core" and "--autocompact 200000" in c["detail"]
                                for c in lifecycle.doctor(w.ctx)))


class Cli(unittest.TestCase):
    def test_status_fixture_stub(self):
        fixture = REPO / "tests" / "fixtures" / "status" / "v1" / "all-states.json"
        p = subprocess.run([os.sys.executable, str(REPO / "bin" / "team"), "status", "--json"], capture_output=True,
                           text=True, env={**os.environ, "CLAUDE_TEAM_STATUS_FIXTURE": str(fixture)}, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["schema"], "claude-team/status")
        with TempDir() as d:
            bad = d / "bad.json"
            bad.write_text('{"schema": "claude-team/status", "version": 2}')
            p = subprocess.run([os.sys.executable, str(REPO / "bin" / "team"), "status", "--json"], capture_output=True,
                               text=True, env={**os.environ, "CLAUDE_TEAM_STATUS_FIXTURE": str(bad)}, timeout=60)
            self.assertEqual(p.returncode, 4)


if __name__ == "__main__":
    unittest.main()
