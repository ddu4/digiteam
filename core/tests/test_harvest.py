"""Tests for scripts/harvest.py, the builder's harvest estimate (`team_cli.py create estimate` / draft-check).

Covers: estimate() through a stub capsule CLI (`harvest estimate --session S --json`: numbers and totals,
the --model pass-through, the last output line wins); the fallback to transcript bytes from
<HOME>/.copilot/session-state/<sid>/events.jsonl only for a capsule older than 0.19 ("unknown option" /
"unknown subcommand") or no CLI at all (approximate / no-capsule basis); any other capsule error, or output
without JSON, is an `error` entry (capsule's last stderr line); a missing transcript gives an `error` entry;
totals; capsule_cli() discovery order.

The module is imported in-process; HOME and CAPSULE_CLI are set in os.environ per test and restored.

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_harvest.py' -v
"""
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
import teamkit as K  # noqa: E402

sys.path.insert(0, str(K.SCRIPTS))
import harvest as H  # noqa: E402

S1, S2, S3 = K.SID1, K.SID2, "d4e5f6a7-3333-4333-8333-333333333333"
S4, S5, S6 = "e5f6a7b8-4444-4444-8444-444444444444", "f6a7b8c9-5555-4555-8555-555555555555", "0a0b0c0d-6666-4666-8666-666666666666"
STUB = """#!/usr/bin/env bash
# Stub capsule CLI: answers `harvest estimate --session S --json [--model M]`.
echo "$*" >> "$(dirname "$0")/calls.log"
[ "$1 $2" = "harvest estimate" ] || exit 2
sid="$4"; model="${7:-default-model}"
echo "progress noise on stdout"
case "$sid" in
  a1b2c3d4-*) echo '{"session": "'$sid'", "pending_bytes": 120000, "user_turns": 9, "windows": 2, "model": "'$model'", "credits_per_window": 1.5, "credits_estimate": 3.0, "basis": "configured: harvest_window_credits_estimate"}' ;;
  b2c3d4e5-*) echo '{"session": "'$sid'", "pending_bytes": 5000, "user_turns": 1, "windows": 1, "model": "'$model'", "credits_per_window": 1.5, "credits_estimate": 1.5, "basis": "measured: mean of 3 harvest windows on this machine"}' ;;
  e5f6a7b8-*) echo "capsule: harvest: unknown option 'estimate'" >&2; exit 1 ;;   # capsule 0.18
  f6a7b8c9-*) echo "capsule: unknown subcommand 'harvest'. Use: on|off" >&2; exit 1 ;;   # older still
  0a0b0c0d-*) echo "estimate: done" ;;                                           # exit 0, no JSON
  *) echo "capsule: looking up the session" >&2; echo "capsule: no session '$sid'" >&2; exit 1 ;;
esac
"""


class HarvestEstimate(unittest.TestCase):
    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in ("HOME", "CAPSULE_CLI")}
        self.home = K.tmpdir(self, "harvest-") / "home"
        self.home.mkdir()
        os.environ["HOME"] = str(self.home)
        os.environ.pop("CAPSULE_CLI", None)
        self.addCleanup(self.restore_env)

    def restore_env(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def stub(self):
        p = K.write(self.home.parent / "stub" / "capsule", STUB)
        os.environ["CAPSULE_CLI"] = str(p)
        return p

    def transcript(self, sid, messages):
        lines = [json.dumps({"type": t, "timestamp": "2026-10-01T10:00:00Z", "data": {"content": c}}) + "\n"
                 for t, c in messages]
        lines.append(json.dumps({"type": "tool.execution_start", "data": {"toolName": "bash"}}) + "\n")
        lines.append('{"type": "user.message", broken\n')
        K.write(self.home / ".copilot" / "session-state" / sid / "events.jsonl", "".join(lines))

    def test_stub_cli_numbers_and_totals(self):
        cli = self.stub()
        r = H.estimate([S1, S2], model="gpt-cheap")
        self.assertTrue(r["capsule"])
        self.assertEqual([t["session"] for t in r["threads"]], [S1, S2])
        self.assertEqual(r["threads"][0], {"session": S1, "pending_bytes": 120000, "user_turns": 9, "windows": 2,
                                           "model": "gpt-cheap", "credits_per_window": 1.5, "credits_estimate": 3.0,
                                           "basis": "configured: harvest_window_credits_estimate"})
        self.assertEqual((r["windows"], r["credits_estimate"]), (3, 4.5))
        with open(cli.parent / "calls.log") as f:
            calls = sorted(c for c in f.read().splitlines() if c != "version")  # the liveness probe
        self.assertEqual(calls, sorted(f"harvest estimate --session {s} --json --model gpt-cheap" for s in (S1, S2)))

    def test_old_capsule_falls_back_to_the_transcript(self):
        self.stub()
        for sid in (S4, S5):
            self.transcript(sid, [("user.message", "abc"), ("assistant.message", "défg")])
        r = H.estimate([S1, S4, S5])
        for fb in r["threads"][1:]:
            with self.subTest(fb["session"]):
                self.assertEqual((fb["pending_bytes"], fb["user_turns"], fb["windows"]), (3 + 5, 1, 1))
                self.assertTrue(fb["basis"].startswith("approximate"), fb["basis"])
                self.assertIsNone(fb["credits_estimate"])
        self.assertEqual([t["session"] for t in r["threads"]], [S1, S4, S5])
        self.assertEqual(r["windows"], 4)
        self.assertIsNone(r["credits_estimate"], "one unknown thread makes the total unknown")

    def test_real_capsule_error_is_reported_not_approximated(self):
        self.stub()
        self.transcript(S3, [("user.message", "abc")])   # a transcript exists, but capsule's answer wins
        r = H.estimate([S1, S3, S6])
        self.assertEqual(r["threads"][1], {"session": S3, "error": f"capsule: no session '{S3}'"})
        self.assertEqual(r["threads"][2], {"session": S6, "error": "capsule harvest estimate printed no JSON"})
        self.assertEqual((r["windows"], r["credits_estimate"]), (2, 3.0), "errors add nothing to the totals")

    def test_no_capsule_cli_uses_transcript_bytes(self):
        big = "x" * 70000
        self.transcript(S1, [("user.message", "hello"), ("assistant.message", big), ("user.message", "ok")])
        self.transcript(S2, [])
        self.assertIsNone(H.capsule_cli())
        r = H.estimate([S1, S2])
        self.assertFalse(r["capsule"])
        t1, t2 = r["threads"]
        self.assertEqual((t1["pending_bytes"], t1["user_turns"], t1["windows"]), (5 + 70000 + 2, 2, 2))
        self.assertIn("no capsule", t1["basis"])
        self.assertIsNone(t1["credits_estimate"])
        self.assertEqual((t2["pending_bytes"], t2["windows"]), (0, 0))
        self.assertEqual(r["windows"], 2)
        self.assertIsNone(r["credits_estimate"])

    def test_missing_transcript_is_an_error_entry(self):
        self.transcript(S1, [("user.message", "hello")])
        r = H.estimate([S1, S3])
        self.assertEqual(r["threads"][1], {"session": S3, "error": "no transcript on this machine"})
        self.assertEqual(r["windows"], 1)
        self.assertIsNone(r["credits_estimate"])
        self.assertIsNone(H.estimate([S3])["credits_estimate"], "all threads unknown: no estimate, not 0")

    def test_capsule_cli_discovery_order(self):
        home_cli = K.write(self.home / ".copilot" / "capsule" / "bin" / "capsule", "#!/bin/sh\n")
        os.environ["CAPSULE_CLI"] = str(self.home / "missing")
        self.assertEqual(H.capsule_cli(), str(home_cli), "a missing CAPSULE_CLI falls through to ~/.copilot")
        env_cli = self.stub()
        self.assertEqual(H.capsule_cli(), str(env_cli))
        os.environ.pop("CAPSULE_CLI")
        home_cli.unlink()
        claude_cli = K.write(self.home / ".claude" / "capsule" / "bin" / "capsule", "#!/bin/sh\n")
        self.assertEqual(H.capsule_cli(), str(claude_cli))


if __name__ == "__main__":
    unittest.main()
