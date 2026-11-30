"""The adapter against the real Claude Code, at zero tokens (spike 6): an isolated daemon (CLAUDE_CONFIG_DIR)
and a fake Messages API. Skipped when claude is missing or older than the minimum, or with
CLAUDE_TEAM_NO_LIVE_TESTS=1. Never touches the user's own daemon or ~/.claude."""
import json
import os
import time
import unittest

from support import TempDir  # first: it puts lib/ and tests/ on sys.path
from fakeapi import FakeApi
from claude_team import envguard, launcher
from claude_team.errors import TeamError
from claude_team.launcher import Claude, LaunchSpec


def real_claude():
    if os.environ.get("CLAUDE_TEAM_NO_LIVE_TESTS"):
        return None
    try:
        c = Claude(timeout=60)
        c.require_version()
        return c.binary
    except TeamError:
        return None


BINARY = real_claude()


@unittest.skipUnless(BINARY, "needs Claude Code >= 2.1.332 (or CLAUDE_TEAM_NO_LIVE_TESTS is set)")
class IsolatedDaemon(unittest.TestCase):
    def setUp(self):
        self._tmp = TempDir()
        self.tmp = self._tmp.__enter__()
        self.root = self.tmp / "root"
        self.root.mkdir()
        cfg = self.tmp / "cfg"
        cfg.mkdir()
        (cfg / ".claude.json").write_text(json.dumps({
            "hasCompletedOnboarding": True, "theme": "dark",
            "projects": {str(self.root): {"hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True}}}))
        self.api = FakeApi().__enter__()
        # The gateway rides in the launch's --settings: a gateway only in the launching client's env isn't kept for
        # a respawn ("No LLM gateway: session stopped"), while --settings is stored per job (spike 4). The key goes
        # through apiKeyHelper (a helper path), never into --settings env, which is stored in clear.
        helper = self.tmp / "key-helper.sh"
        helper.write_text("#!/bin/sh\necho fake-test-key\n")
        helper.chmod(0o755)
        self.gateway = {"apiKeyHelper": str(helper), "env": {"ANTHROPIC_BASE_URL": self.api.url}}
        self.claude = Claude(BINARY, extra_env={"CLAUDE_CONFIG_DIR": str(cfg),
                                                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})

    def tearDown(self):
        try:
            for r in self.claude.agents():
                if r.background and r.id:
                    self.claude.run(["stop", r.id], check=False)
                    self.claude.run(["rm", r.id], check=False)
            end = time.monotonic() + 20
            while self.claude.daemon_status().running and time.monotonic() < end:
                time.sleep(0.5)
        finally:
            self.api.__exit__(None, None, None)
            self._tmp.__exit__(None, None, None)

    def test_lifecycle_on_an_isolated_daemon(self):
        c = self.claude
        spec = LaunchSpec(name="ct-test:alpha", prompt="hello", model="haiku",
                          settings={"crossSessionInbound": "accept", "worktree": {"bgIsolation": "none"},
                                    **self.gateway})
        job = c.launch(spec, cwd=self.root)
        self.assertEqual(job.name, "ct-test:alpha")
        row = c.wait_inbox(job.job_id, timeout=45)
        self.assertEqual((row.name, row.kind), ("ct-test:alpha", "background"))
        self.assertTrue(row.session_id.startswith(job.job_id))
        self.assertTrue(any(r["stream"] and r["auth"] == "bearer" for r in self.api.requests))

        # The daemon this test started holds no terminal-control or team names (contract A-E1).
        daemon = c.daemon_status()
        self.assertTrue(daemon.running)
        names = launcher.process_env_names(daemon.pid) or []
        self.assertEqual(envguard.daemon_env_findings(names)["refuse"], [])
        self.assertFalse({"GH_TOKEN", "CLAUDE_TEAM_HOME"} & set(names))

        # A second `--bg --name` on a taken name is NOT renamed on 2.1.332: both jobs carry the exact name, so
        # the address splits. Launching must look the name up first (runtime--core §2.2 staff).
        dup = c.launch(spec, cwd=self.root)
        self.assertEqual(dup.name, "ct-test:alpha")
        c.wait_inbox(dup.job_id, timeout=45)
        self.assertEqual(len(launcher.named(c.agents(), "ct-test:alpha")), 2)
        c.stop(dup.job_id)
        c.rm(dup.job_id)

        # stop → listed without a process (only with --all), respawn → same ids, inbox bound again.
        c.stop(job.job_id)
        stopped = launcher.by_id(c.agents(), job.job_id)
        self.assertFalse(stopped.live)
        c.respawn(job.job_id)
        back = c.wait_inbox(job.job_id, timeout=45)
        self.assertEqual((back.session_id, back.name), (row.session_id, "ct-test:alpha"))


if __name__ == "__main__":
    unittest.main()
