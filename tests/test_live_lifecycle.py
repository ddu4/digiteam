"""The lifecycle verbs against the real Claude Code, at zero tokens: an isolated daemon (CLAUDE_CONFIG_DIR), a fake
Messages API (the key through apiKeyHelper) and a fake core. Skipped like test_live_claude."""
import dataclasses
import io
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock

from support import REPO, TempDir, make_team_root, split_kickoff  # first: it puts lib/ and tests/ on sys.path
from fakeapi import FakeApi
from test_live_claude import BINARY
from claude_team import config, launcher, lifecycle
from claude_team.core import Core
from claude_team.errors import OK, REFUSED
from claude_team.launcher import Claude
from claude_team.runstate import RunState


@unittest.skipUnless(BINARY, "needs Claude Code >= 2.1.332 (or CLAUDE_TEAM_NO_LIVE_TESTS is set)")
class Lifecycle(unittest.TestCase):
    def setUp(self):
        self._tmp = TempDir()
        tmp = self._tmp.__enter__()
        # Behind the fake gateway auto mode would deny every action (staff refuses it), so the team names a mode.
        self.root = make_team_root(tmp / "root", core=True, claude={"permission_mode": "dontAsk"})
        self.tmp = tmp
        self.cfg = tmp / "cfg"
        self.cfg.mkdir()
        (self.cfg / ".claude.json").write_text(json.dumps({
            "hasCompletedOnboarding": True,
            "projects": {str(self.root): {"hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True}}}))
        self.api = FakeApi().__enter__()
        helper = tmp / "key-helper.sh"
        helper.write_text("#!/bin/sh\necho fake-test-key\n")
        helper.chmod(0o755)
        self.ctx = lifecycle.Ctx(
            root=self.root, team=config.load_team(self.root), core=Core(self.root),
            run=RunState(self.root / ".team" / "run"),
            claude_factory=lambda: Claude(BINARY, extra_env={"CLAUDE_CONFIG_DIR": str(self.cfg),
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

    def wait_state(self, want, timeout=30):
        end = time.monotonic() + timeout
        while self.state() != want and time.monotonic() < end:
            time.sleep(0.5)
        return self.state()

    def state(self):
        return {m["member"]: m["state"] for m in lifecycle.status_doc(self.ctx)["members"]}["core"]

    def streamed_since(self, n, timeout=30):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            got = [r for r in self.api.requests[n:] if r["stream"]]
            if got:
                return got[0]
            time.sleep(0.5)
        return None

    def test_the_m1_lifecycle(self):
        ctx = self.ctx
        first = lifecycle.staff(ctx, "core", "A-001")[0]
        self.assertEqual((first.action, first.code), ("launched", OK), first.detail)
        self.assertEqual(self.wait_state("idle"), "idle")  # the first turn may still run after the inbox binds
        # Contract A11: the first turn starts with the kickoff marker (core's, or runtime's prepend on an older core).
        self.assertTrue(any("[team prompt: kickoff A-001]\n" in r["all_user"] for r in self.api.requests if r["stream"]))
        # The card arrived inline through --append-system-prompt, and the daemon keeps that flag for respawns.
        self.assertTrue(any("a member of the team `t`" in r["system"] for r in self.api.requests if r["stream"]))
        # --agent digiteam:seat has an empty body, so Claude Code keeps its default system prompt (a non-empty body
        # would replace it) and appends the card: roles/common.md first, then the card.
        first_prompt = next(r["system"] for r in self.api.requests if r["stream"])
        self.assertGreater(len(first_prompt), 10000)
        self.assertLess(first_prompt.index("NOT delivered"), first_prompt.index("a member of the team `t`"))
        launch = ctx.run.launch("core")["argv"]
        self.assertEqual(launch[launch.index("--agent") + 1], "digiteam:seat")
        flags = json.loads((self.cfg / "jobs" / first.job_id / "state.json").read_text())["respawnFlags"]
        self.assertIn("--append-system-prompt", flags)
        self.assertNotIn("--append-system-prompt-file", flags)

        self.assertEqual(lifecycle.down(ctx, ["core"])[0].action, "stopped")
        self.assertEqual(self.state(), "down")
        held = lifecycle.wake(ctx, "core")
        self.assertEqual((held.action, held.code), ("held", REFUSED))

        self.assertEqual(lifecycle.up(ctx, ["core"])[0].action, "respawned")
        ctx.claude.stop(first.job_id)  # the idle reap
        self.assertEqual(self.state(), "stopped")
        woken = lifecycle.wake(ctx, "core")
        self.assertEqual((woken.action, woken.code, woken.job_id), ("woken", OK, first.job_id))

        # The card rides inline in respawnFlags (and the prompt is snapshotted): editing the file changes nothing.
        ctx.claude.stop(first.job_id)
        ctx.run.card_path("core").write_text("CARD-V2-MARKER")
        n = len(self.api.requests)
        ctx.claude.run(["--bg", "--resume", first.session_id, "second turn"], cwd=self.root)
        req = self.streamed_since(n)
        self.assertIsNotNone(req)
        self.assertIn("a member of the team `t`", req["system"])
        self.assertNotIn("CARD-V2-MARKER", req["system"])
        ctx.claude.wait_inbox(first.job_id, timeout=45)

        self.assertEqual(lifecycle.down(ctx, ["core"], rm=True)[0].action, "removed")
        self.assertEqual(self.state(), "down")
        refused = lifecycle.up(ctx, ["core"])[0]
        self.assertEqual((refused.action, refused.code), ("refused", REFUSED))
        revived = lifecycle.up(ctx, ["core"], revive=True)[0]
        self.assertEqual((revived.action, revived.job_id, revived.session_id),
                         ("revived", first.job_id, first.session_id), revived.detail)
        end = time.monotonic() + 30  # the revive prompt's turn, marked per contract A11
        while not any("[team prompt: revive]\n" in r["all_user"] for r in self.api.requests if r["stream"]):
            self.assertLess(time.monotonic(), end, "no request carried the revive marker")
            time.sleep(0.5)
        row = launcher.by_id(ctx.claude.agents(), first.job_id)
        self.assertEqual((row.name, row.inbox_bound), ("t:core", True))
        end = time.monotonic() + 30  # the revive prompt's turn (and its SessionStart hook) may still be running
        while self.state() == "working" and time.monotonic() < end:
            time.sleep(0.5)
        self.assertEqual(self.state(), "idle")


    def test_claude_ai_connectors_are_denied_at_launch(self):
        # claude.ai connectors load as MCP servers named claude_ai_<connector>; two user-scope fake servers stand in
        # (no claude.ai login here): one named like a connector, one control.
        calls = self.tmp / "mcp-calls.jsonl"
        doc = json.loads((self.cfg / ".claude.json").read_text())
        doc["mcpServers"] = {n: {"type": "stdio", "command": sys.executable, "args": [str(REPO / "tests" / "fake_mcp.py"), n],
                                 "env": {"FAKE_MCP_LOG": str(calls)}} for n in ("claude_ai_fake", "other_fake")}
        (self.cfg / ".claude.json").write_text(json.dumps(doc))
        # Lower scopes that try to bring it back: the user's and the project's settings allow the connector's tools
        # and turn connectors back on. The launch's --settings outranks them, and a deny wins across scopes.
        bring_back = {"disableClaudeAiConnectors": False, "permissions": {"allow": ["mcp__claude_ai_fake__*"]}}
        (self.cfg / "settings.json").write_text(json.dumps(bring_back))
        (self.root / ".claude").mkdir(exist_ok=True)
        (self.root / ".claude" / "settings.json").write_text(json.dumps(bring_back))
        r = lifecycle.staff(self.ctx, "core", "A-001")[0]
        self.assertEqual(r.action, "launched", r.detail)
        first = self.streamed_since(0, timeout=45)  # the first turn may start after the inbox binds
        self.assertIsNotNone(first)
        self.assertIn("mcp__other_fake__ping", first["mcp_tools"])  # the control server loaded
        self.assertEqual([t for t in first["mcp_tools"] if t.startswith("mcp__claude_ai_")], [])
        self.assertFalse(calls.exists())

    def test_an_installed_plugin_is_what_seats_load(self):
        # M4 packaging, offline: this checkout as a directory marketplace in the isolated config (README "Install").
        c = self.ctx.claude
        c.run(["plugin", "marketplace", "add", str(REPO)])
        c.run(["plugin", "install", "digiteam@digiteam"])
        [entry] = [p for p in c.plugins(cwd=self.root) if p["id"].startswith("digiteam@")]
        self.assertEqual((entry["id"], entry["enabled"], entry.get("readFromFolder")), ("digiteam@digiteam", True,
                                                                                        str(REPO)))
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.cfg)}):  # core's resolver reads this config
            checks = {x["check"]: x for x in lifecycle.doctor(self.ctx)}
            for name in ("plugin", "plugin install", "plugin files"):
                self.assertEqual(checks[name]["level"], "ok", checks[name])
            self.assertIn("seats load it", checks["plugin install"]["detail"])
            first = lifecycle.staff(self.ctx, "core", "A-001")[0]
        self.assertEqual(first.action, "launched", first.detail)
        flags = json.loads((self.cfg / "jobs" / first.job_id / "state.json").read_text())["respawnFlags"]
        self.assertNotIn("--plugin-dir", flags)  # Claude loads the installed copy: its agent and its hooks
        self.assertEqual(flags[flags.index("--agent") + 1], "digiteam:seat")
        self.assertEqual(self.wait_state("idle"), "idle")
        text = next(self.cfg.glob(f"projects/*/{first.session_id}.jsonl")).read_text()
        self.assertRegex(text, r'"hook_additional_context".*SessionStart.*digiteam: you are `core`')


    def test_reseat_starts_a_fresh_session_under_the_same_name(self):
        split_kickoff(self.root)  # core's card/prompt split, which `kickoff --resume` needs
        first = lifecycle.staff(self.ctx, "core", "A-001")[0]
        self.assertEqual(first.action, "launched", first.detail)
        self.assertEqual(self.wait_state("idle"), "idle")
        n = len(self.api.requests)
        r = lifecycle.reseat(self.ctx, "core", "A-002", yes=True)
        self.assertEqual((r.action, r.code, r.extra["generation"]), ("reseated", OK, 2), r.detail)
        self.assertNotEqual(r.session_id, first.session_id)
        rows = self.ctx.claude.agents()
        self.assertIsNone(launcher.by_id(rows, first.job_id))  # the old job is removed (its transcript stays)
        row = launcher.by_id(rows, r.job_id)
        self.assertEqual((row.name, row.inbox_bound), ("t:core", True))
        req = self.streamed_since(n, timeout=45)
        self.assertIsNotNone(req)
        self.assertIn("[team prompt: resume A-002]\nResume (assignment A-002)", req["all_user"])
        self.assertIn("CARD-core: you own core.", req["system"])
        flags = json.loads((self.cfg / "jobs" / r.job_id / "state.json").read_text())["respawnFlags"]
        self.assertIn("CARD-core: you own core.", flags[flags.index("--append-system-prompt") + 1])
        self.assertIsNone(self.ctx.run.down("core"))
        self.assertEqual(self.wait_state("idle"), "idle")

    def test_compact_keeps_the_job_its_ids_and_flags(self):
        # Design §12's risk row: `/compact` as the prompt of a flagless `claude --bg --resume` is undocumented.
        self.ctx.team = dataclasses.replace(self.ctx.team, autocompact="200000")
        first = lifecycle.staff(self.ctx, "core", "A-001")[0]
        self.assertEqual(first.action, "launched", first.detail)
        self.assertEqual(self.wait_state("idle"), "idle")
        state_file = self.cfg / "jobs" / first.job_id / "state.json"
        flags = json.loads(state_file.read_text())["respawnFlags"]
        self.assertEqual(flags[flags.index("--autocompact") + 1], "200000")
        self.api.compact_delay = 4
        out = {}
        t = threading.Thread(target=lambda: out.update(r=lifecycle.compact(self.ctx, "core", focus="keep A-001")))
        t.start()
        end = time.monotonic() + 30
        while "compacting" not in self.problems() and time.monotonic() < end:
            time.sleep(0.2)
        self.assertIn("compacting", self.problems())
        w = lifecycle.wake(self.ctx, "core", timeout=30)  # a send mid-compaction: waits, never respawns
        self.assertEqual(w.action, "alive", w.detail)
        t.join(60)
        r = out["r"]
        self.assertEqual((r.action, r.code, r.job_id, r.session_id), ("compacted", OK, first.job_id,
                                                                      first.session_id), r.detail)
        self.assertEqual(r.extra["compaction"]["trigger"], "manual")
        self.assertTrue(any("CRITICAL: Respond with TEXT ONLY" in q["last_user"] for q in self.api.requests))
        self.assertEqual(json.loads(state_file.read_text())["respawnFlags"], flags)
        row = launcher.by_id(self.ctx.claude.agents(), first.job_id)
        self.assertEqual((row.name, row.session_id, row.inbox_bound), ("t:core", first.session_id, True))
        transcript = lifecycle.transcript_path(self.ctx.claude.env, first.session_id)
        text = transcript.read_text()
        self.assertIn('"compact_boundary"', text)
        self.assertIn("<command-args>[team prompt: compact] keep A-001</command-args>", text)
        after = text[text.rindex('"compact_boundary"'):]  # SessionStart brings the roster back after it
        self.assertRegex(after, r'"hook_additional_context".*SessionStart.*digiteam: you are `core`')
        self.assertEqual(self.wait_state("idle"), "idle")
        self.assertNotIn("compacting", self.problems())
        self.assertEqual([x.id for x in self.ctx.claude.agents() if x.background], [first.job_id])

    def problems(self):
        return {m["member"]: m["problems"] for m in lifecycle.status_doc(self.ctx)["members"]}["core"]


if __name__ == "__main__":
    unittest.main()
