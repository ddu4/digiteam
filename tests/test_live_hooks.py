"""The plugin's hooks on the real Claude Code, at zero tokens: two seats on an isolated daemon (CLAUDE_CONFIG_DIR)
and a fake Messages API that scripts seat a's SendMessage to seat b. hooks/hooks.json runs this checkout's
`bin/team hook …` (the seats launch with --plugin-dir). Skipped like test_live_claude."""
import io
import json
import time
import unittest

from support import TempDir, make_team_root  # first: it puts lib/ and tests/ on sys.path
from fakeapi import FakeApi
from test_live_claude import BINARY
from claude_team import config, lifecycle
from claude_team.core import Core
from claude_team.errors import OK
from claude_team.launcher import Claude
from claude_team.runstate import RunState

PING = "LIVE-HOOK-PING"
AGAIN = "LIVE-SEND-AGAIN"


class ScriptedSend:
    """Seat a (its card names `t:a`) sends PING to t:b on its first turn and on a turn that says AGAIN. (The first
    request carries more than one message: the injected context comes first.)"""

    def __init__(self):
        self.sent = set()

    def __call__(self, req):
        if "is `t:a`" not in req["system"] or req["tool_results"]:
            return None
        turn = "again" if AGAIN in req["all_user"] else "first"  # the prompt may precede a SessionStart message
        if turn in self.sent:
            return None
        self.sent.add(turn)
        return {"name": "SendMessage", "input": {"to": "t:b", "message": PING, "summary": "ping b"}}


@unittest.skipUnless(BINARY, "needs Claude Code >= 2.1.332 (or CLAUDE_TEAM_NO_LIVE_TESTS is set)")
class Hooks(unittest.TestCase):
    def setUp(self):
        self._tmp = TempDir()
        tmp = self._tmp.__enter__()
        # Background sessions default to auto mode, whose safety check runs server-side: behind the fake endpoint it
        # denies SendMessage ("Auto mode is unavailable"). dontAsk runs only what the launch pre-allows: team mail and
        # the team CLI (runtime's launch settings).
        self.root = make_team_root(tmp / "root", seats=(("a", "repo", "active"), ("b", "repo", "active")), core=True,
                                   claude={"permission_mode": "dontAsk"})
        cfg = tmp / "cfg"
        cfg.mkdir()
        (cfg / ".claude.json").write_text(json.dumps({
            "hasCompletedOnboarding": True,
            "projects": {str(self.root): {"hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True}}}))
        self.api = FakeApi(tool=ScriptedSend()).__enter__()
        helper = tmp / "key-helper.sh"
        helper.write_text("#!/bin/sh\necho fake-test-key\n")
        helper.chmod(0o755)
        self.ctx = lifecycle.Ctx(
            root=self.root, team=config.load_team(self.root), core=Core(self.root),
            run=RunState(self.root / ".team" / "run"),
            claude_factory=lambda: Claude(BINARY, extra_env={"CLAUDE_CONFIG_DIR": str(cfg),
                                                             "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}),
            settings_extra={"apiKeyHelper": str(helper), "env": {"ANTHROPIC_BASE_URL": self.api.url}},
            wake_timeout=45, err=io.StringIO())

    def tearDown(self):
        c = self.ctx.claude
        try:
            for r in c.agents():
                if r.background and r.id:
                    c.run(["stop", r.id], check=False)
                    c.run(["rm", r.id], check=False)
            end = time.monotonic() + 20
            while c.daemon_status().running and time.monotonic() < end:
                time.sleep(0.5)
        finally:
            self.api.__exit__(None, None, None)
            self._tmp.__exit__(None, None, None)

    def until(self, fn, timeout=90, what="condition"):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            got = fn()
            if got:
                return got
            time.sleep(0.5)
        self.fail(f"timed out waiting for {what}; fake API saw {len(self.api.requests)} requests")

    def states(self):
        return {m["member"]: m["state"] for m in lifecycle.status_doc(self.ctx)["members"]}

    def mail(self):
        p = self.root / ".team" / "run" / "mail.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def test_wake_on_send_mail_log_roster_and_deny(self):
        ctx = self.ctx
        b = lifecycle.staff(ctx, "b", "A-001")[0]
        self.assertEqual((b.action, b.code), ("launched", OK), b.detail)
        ctx.claude.stop(b.job_id)  # the idle reap
        self.until(lambda: self.states()["b"] == "stopped", what="b stopped")

        a = lifecycle.staff(ctx, "a", "A-001")[0]
        self.assertEqual((a.action, a.code), ("launched", OK), a.detail)
        # PreToolUse woke b, the send went through, PostToolUse logged it.
        line = self.until(lambda: self.mail(), what="a mail.jsonl line")[0]
        self.assertEqual((line["from"], line["to"], line["line"]), ("a", "b", PING))
        self.assertRegex(line["msg_id"] or "", r"^[0-9a-f-]{36}$")
        self.until(lambda: any(PING in r["all_user"] for r in self.api.requests if "is `t:b`" in r["system"]),
                   what="b receiving the ping")
        self.assertIn(self.states()["b"], ("working", "idle"))
        self.assertTrue(any('"success":true' in t.replace(" ", "") for r in self.api.requests
                            for t in r["tool_results"]))
        # SessionStart gave a its roster (a fresh launch, matched by its row's name before staff recorded it).
        self.assertTrue(any("digiteam: you are `a`" in r["all_user"] and "- b: `t:b`" in r["all_user"]
                            for r in self.api.requests if "is `t:a`" in r["system"]))

        # A member taken down is refused: the send is denied "NOT delivered", nothing logged, b not woken.
        self.until(lambda: self.states()["a"] == "idle", what="a idle")
        lifecycle.down(ctx, ["b"])
        ctx.claude.stop(a.job_id)
        ctx.claude.run(["--bg", "--resume", a.session_id, AGAIN], cwd=self.root)
        denied = self.until(lambda: [t for r in self.api.requests for t in r["tool_results"]
                                     if "NOT delivered: b is down" in t], what="the denied send's tool_result")
        self.assertIn("team up b", denied[0])
        self.assertEqual(len(self.mail()), 1)
        self.assertEqual(self.states()["b"], "down")


if __name__ == "__main__":
    unittest.main()
