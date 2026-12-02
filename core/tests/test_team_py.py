"""Tests for toolkit/bin/team.py, the supervisor's bookkeeping tool.

Covers: assign/close (board rows, sequential A ids), decision, retro, risk add/update, open
incident/request/maintenance (from TEMPLATE.md, plus the "Open work files" row), kickoff rendering for
every seat role and the supervisor, staff (team.local.json), check (protocol line cap and target,
team.toml schema, board table shape, kickoff rendering, session ids), outcome (wraps metrics.py), status,
context-project (and `team_cli.py create record`), the lock (live/no-pid timeout, dead-pid reclaim, parallel
writers), and harvest start/status/import through a STUB capsule CLI ($CAPSULE_CLI) that replays capsule 0.20
`harvest status --json` / `estimate --json` / `export --all` answers: state mapping, estimate-gated restarts,
re-import after the harvest moved on (new items + walk-back corrections), multi-seat links, and a write-back
that keeps concurrent team.local.json changes.

Real teams are scaffolded once per module with the builder (`team_cli.py create draft-write` + `create
apply`, dev and ops profiles) in a fake HOME, then copied for each test.

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_team_py.py' -v
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
import teamkit as K  # noqa: E402

SID1, SID2 = K.SID1, K.SID2
SUP = "d4e5f6a7-4444-4444-8444-444444444444"  # the supervisor's session; SID1 is a linked thread in the fixture
TEMPLATES = {}


class _Scaffolder(unittest.TestCase):
    def runTest(self):
        pass


def setUpModule():
    base = Path(tempfile.mkdtemp(prefix="team-py-templates-")).resolve()
    unittest.addModuleCleanup(shutil.rmtree, base, True)
    home = base / "home"
    home.mkdir()
    for profile in ("dev", "ops"):
        TEMPLATES[profile] = K.scaffold(_Scaffolder(), home, base / profile, profile).parent


def table(path, heading):
    """Data rows (cells) of the markdown table under `## heading`."""
    lines = Path(path).read_text().splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith("## ") and l[3:].strip().startswith(heading))
    rows = []
    for l in lines[start + 1:]:
        if l.startswith("## "):
            break
        if l.startswith("|"):
            rows.append([c.strip() for c in re.split(r"(?<!\\)\|", l.strip().strip("|"))])
    return rows[2:]


class TeamTest(unittest.TestCase):
    PROFILE = "dev"

    def setUp(self):
        tmp = K.tmpdir(self, "team-py-")
        self.home = tmp / "home"
        self.home.mkdir()
        self.root = tmp / "ctx"
        shutil.copytree(TEMPLATES[self.PROFILE], self.root, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        self.team = self.root / ".team"
        self.env = K.base_env(self.home)
        self.today = date.today().isoformat()

    def tp(self, *args, env=None, real=False):
        """Run the team's own .team/bin/team.py: in-process by default, as a program with real=True."""
        if real:
            return K.py(self.team / "bin" / "team.py", *args, env=env or self.env)
        if not hasattr(self, "_tool"):
            self._tool = K.load_tool(self.team / "bin" / "team.py")
        return K.run_main(self._tool, args, env or self.env)

    def ok(self, *args, env=None, real=False):
        r = self.tp(*args, env=env, real=real)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def fails(self, msg, *args, env=None, real=False):
        r = self.tp(*args, env=env, real=real)
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn(msg, r.stdout + r.stderr)
        return r

    def local(self):
        return json.loads((self.team / "team.local.json").read_text())

    def set_local(self, **kw):
        loc = self.local()
        loc.update(kw)
        K.write(self.team / "team.local.json", json.dumps(loc, indent=1))

    def board(self, heading):
        return table(self.team / "board.md", heading)

    def load_team_module(self):
        """The team's own .team/bin/team.py, imported in-process (TEAM resolves to this test's .team/)."""
        return K.load_tool(self.team / "bin" / "team.py")

    def set_host(self, host):
        """team.toml [team] host (the builder writes it only for "pi")."""
        toml = (self.team / "team.toml").read_text()
        self.assertIn("[team]\n", toml)
        K.write(self.team / "team.toml", toml.replace("[team]\n", f'[team]\nhost = "{host}"\n', 1))


class Board(TeamTest):
    def test_assign_gives_sequential_ids(self):
        self.assertEqual(self.board("Assignments")[0][:3], ["A-001", "task", "supervisor"])  # builder's onboarding row
        self.assertEqual(self.ok("assign", "--type", "task", "--seat", "blueprint", "--summary", "Fix login").stdout, "A-002\n")
        self.assertEqual(self.ok("assign", "--type", "consult", "--seat", "supervisor", "--summary", "Ask | why",
                                 "--links", "https://x/1").stdout, "A-003\n")
        rows = self.board("Assignments")
        self.assertEqual(rows[1], ["A-002", "task", "blueprint", "Fix login", "open", ""])
        self.assertEqual(rows[2], ["A-003", "consult", "supervisor", "Ask \\| why", "open", "https://x/1"])
        self.fails("unknown seat 'nope' (team.toml)", "assign", "--type", "task", "--seat", "nope", "--summary", "x")
        self.fails("invalid choice", "assign", "--type", "chore", "--seat", "blueprint", "--summary", "x")
        self.assertFalse((self.team / ".lock").exists(), "lock released")
        self.ok("check")

    def test_close_updates_status_cell(self):
        self.ok("assign", "--type", "task", "--seat", "helpbot", "--summary", "Rotate cert")
        K.write(self.team / "seats" / "helpbot" / "knowledge.jsonl", '{"id":"x"}\n')  # the seat recorded something
        r = self.ok("close", "A-002", "--status", "done: merged #5", "--links", "pr#5")
        self.assertEqual(r.stdout, "A-002: done: merged #5\n")
        self.assertEqual(self.board("Assignments")[1], ["A-002", "task", "helpbot", "Rotate cert", "done: merged #5", "pr#5"])
        self.assertNotIn("A-002", self.local().get("kn_at", {}))
        self.ok("close", "A-001", "--status", "cancelled")
        self.assertEqual(self.board("Assignments")[0][4:], ["cancelled", ""])
        self.fails("no row 'A-999' in '## Assignments'", "close", "A-999", "--status", "done")

    def test_close_needs_knowledge_change_or_reason(self):
        kj = self.team / "seats" / "helpbot" / "knowledge.jsonl"
        K.write(kj, '{"id":"a"}\n')
        aid = self.ok("assign", "--type", "consult", "--seat", "helpbot", "--summary", "Which vault?").stdout.strip()
        self.assertIn(aid, self.local()["kn_at"])
        self.fails("knowledge has not changed", "close", aid, "--status", "done: answered")
        self.assertEqual(self.board("Assignments")[-1][4], "open")
        self.ok("close", aid, "--status", "blocked: waiting on human")  # not done: no gate
        self.ok("close", aid, "--status", "done: answered", "--knowledge", "unchanged: one-off lookup")
        self.assertEqual(self.board("Assignments")[-1][4:], ["done: answered", "kn: unchanged: one-off lookup"])
        aid = self.ok("assign", "--type", "task", "--seat", "helpbot", "--summary", "Fix").stdout.strip()
        K.write(kj, '{"id":"a"}\n{"id":"b"}\n')
        self.ok("close", aid, "--status", "done: fixed")
        self.ok("close", "A-001", "--status", "done")  # assigned before the gate existed: no baseline, no check
        aid = self.ok("assign", "--type", "task", "--seat", "helpbot", "--summary", "Dropped").stdout.strip()
        self.ok("close", aid, "--status", "cancelled: not needed")
        self.assertNotIn(aid, self.local().get("kn_at", {}))
        aid = self.ok("assign", "--type", "task", "--seat", "helpbot", "--summary", "Paused").stdout.strip()
        self.ok("close", aid, "--status", "blocked: waiting")
        self.assertIn(aid, self.local()["kn_at"])

    def test_reviewer_close_is_gated_like_other_seats(self):
        K.write(self.team / "team.toml", (self.team / "team.toml").read_text()
                + '\n[[seat]]\nname = "rev"\nrole = "reviewer"\nstaffing = "lazy"\n')
        K.write(self.team / "seats" / "rev" / ".keep", "")
        aid = self.ok("assign", "--type", "review", "--seat", "rev", "--summary", "Review #5").stdout.strip()
        self.assertEqual(self.local()["kn_at"][aid], "none")
        self.fails("knowledge has not changed", "close", aid, "--status", "done: pass")
        self.ok("close", aid, "--status", "done: pass", "--knowledge", "unchanged: added a pattern to review/patterns.md")

    def test_md_only_seat_is_flagged(self):
        K.write(self.team / "seats" / "helpbot" / "knowledge.md", "# notes\n- a fact\n")
        r = self.ok("assign", "--type", "task", "--seat", "helpbot", "--summary", "X")
        self.assertIn("import-md --seat helpbot", r.stderr)
        aid = r.stdout.strip()
        self.fails("import-md --seat helpbot", "close", aid, "--status", "done")
        self.assertIn("seat helpbot keeps a hand-written knowledge.md", self.tp("check").stdout)
        # an assignment opened before the toolkit upgrade (no baseline) is not blocked
        loc = self.local()
        loc["kn_at"].pop(aid)
        K.write(self.team / "team.local.json", json.dumps(loc))
        self.ok("close", aid, "--status", "done")

    def test_check_points_reviewer_at_old_review_knowledge(self):
        K.write(self.team / "team.toml", (self.team / "team.toml").read_text()
                + '\n[[seat]]\nname = "rev"\nrole = "reviewer"\nstaffing = "lazy"\n')
        K.write(self.team / "review" / "knowledge.md", "# Review knowledge\n- an invariant\n")
        out = self.tp("check").stdout
        self.assertIn("import-md --seat rev --source .team/review/knowledge.md", out)
        K.write(self.team / "seats" / "rev" / "knowledge.jsonl", '{"id":"x"}\n')
        self.assertNotIn("--seat rev --source", self.tp("check").stdout)

    def test_decision_and_retro_rows(self):
        n = len(self.board("Decisions"))
        self.ok("decision", "--text", "Pin gradle 8", "--why", "reproducible builds")
        self.ok("decision", "--text", "Escalate sev2", "--why", "SLA", "--by", "human")
        rows = self.board("Decisions")
        self.assertEqual(len(rows), n + 2)
        self.assertEqual(rows[-2:], [[self.today, "Pin gradle 8", "reproducible builds", "supervisor"],
                                     [self.today, "Escalate sev2", "SLA", "human"]])
        self.ok("retro", "--after", "A-002", "--slowed", "waiting on review", "--wrong", "none",
                "--change", "ping reviewer earlier")
        self.ok("retro", "--after", "A-003", "--slowed", "-", "--wrong", "-", "--change", "-", "--status", "adopted")
        self.assertEqual(self.board("Retros"), [["A-002", "waiting on review", "none", "ping reviewer earlier", "proposed"],
                                                ["A-003", "-", "-", "-", "adopted"]])
        self.ok("check")

    def test_risk_add_and_update(self):
        self.assertEqual(self.ok("risk", "add", "--risk", "Cert may expire", "--area", "helpbot", "--owner", "access",
                                 "--trigger", "any cert change").stdout, "R-001\n")
        self.assertEqual(self.ok("risk", "add", "--risk", "Flaky test", "--owner", "blueprint", "--trigger", "CI red",
                                 "--source", "PR #9", "--status", "watch").stdout, "R-002\n")
        self.ok("risk", "update", "R-001", "--status", "mitigated")
        rows = table(self.team / "risks.md", "Risks")
        self.assertEqual(rows, [["R-001", "Cert may expire", "helpbot", self.today, "access", "mitigated", "any cert change"],
                                ["R-002", "Flaky test", "", "PR #9", "blueprint", "watch", "CI red"]])
        self.fails("risk add needs --risk, --owner and --trigger", "risk", "add", "--risk", "x", "--trigger", "y")
        self.fails("risk update needs R-<nnn> and --status", "risk", "update", "--status", "closed")
        self.fails("no row 'R-404' in '## Risks'", "risk", "update", "R-404", "--status", "closed")

    def test_open_incident(self):
        r = self.ok("open", "incident", "--seat", "ops", "--title", "Login 500s")
        self.assertEqual(r.stdout, "I-001 -> .team/incidents/I-001.md\n")
        tpl = (self.team / "incidents" / "TEMPLATE.md").read_text().splitlines()
        body = (self.team / "incidents" / "I-001.md").read_text().splitlines()
        self.assertEqual(body[0], "# I-001: Login 500s")
        self.assertEqual(body[1:], tpl[1:])
        self.assertEqual(self.board("Open work files"), [["I-001", "incident", "ops", "Login 500s", "open", self.today]])
        self.assertIn("I-002", self.ok("open", "incident", "--seat", "helpbot", "--title", "Slow chat").stdout)
        self.assertTrue((self.team / "incidents" / "I-002.md").exists())
        self.fails("unknown seat 'nope'", "open", "incident", "--seat", "nope", "--title", "x")

    def test_open_request_fails_on_dev_team(self):
        before = (self.team / "board.md").read_text()
        self.fails("no .team/requests/TEMPLATE.md (the dev profile has no requests)",
                   "open", "request", "--seat", "access", "--title", "Grant reader role")
        self.fails("the dev profile has no maintenances", "open", "maintenance", "--seat", "access", "--title", "x")
        self.assertFalse((self.team / "requests").exists())
        self.assertEqual((self.team / "board.md").read_text(), before)


class Worktree(TeamTest):
    def test_worktree_creates_task_branch_without_touching_the_checkout(self):
        g = lambda cwd, *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd,
                                           capture_output=True, text=True, check=True).stdout.strip()
        base = self.root.parent
        g(base, "init", "-q", "-b", "main", "seed")
        K.write(base / "seed" / "f.txt", "x\n")
        g(base / "seed", "add", ".")
        g(base / "seed", "commit", "-qm", "init")
        g(base, "clone", "-q", "--bare", "seed", "origin.git")
        g(base, "clone", "-q", "origin.git", "svc")
        self.set_local(paths={"repo_paths": {"helpbot": {"svc": str(base / "svc")}}, "worktree_root": str(base / "wt")})
        aid = self.ok("assign", "--type", "task", "--seat", "helpbot", "--summary", "Fix").stdout.strip()
        r = self.ok("worktree", aid)
        path = r.stdout.strip()
        self.assertEqual(path, str(base / "wt" / "helpbot" / f"svc-{aid}"))
        self.assertEqual(g(path, "rev-parse", "--abbrev-ref", "HEAD"), f"team/{aid}")
        self.assertEqual(g(base / "svc", "rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertIn("never check", r.stderr)
        self.assertNotIn("fetch", r.stderr)
        self.assertEqual(self.ok("worktree", aid).stdout.strip(), path)  # again: same folder
        self.fails("no checkout of 'other'", "worktree", aid, "--repo", "other")
        self.fails("not in team.toml", "worktree", aid, "--seat", "nobody")
        g(base / "svc", "remote", "set-url", "origin", str(base / "gone.git"))
        aid2 = self.ok("assign", "--type", "task", "--seat", "helpbot", "--summary", "Offline").stdout.strip()
        r = self.ok("worktree", aid2)
        self.assertIn("git fetch in", r.stderr)
        self.assertEqual(g(r.stdout.strip(), "rev-parse", "--abbrev-ref", "HEAD"), f"team/{aid2}")
        other_root = base / "other-team-wt"
        self.set_local(paths={"repo_paths": {"helpbot": {"svc": str(base / "svc")}},
                              "worktree_root": str(other_root)})
        self.fails("already exists outside the expected worktree", "worktree", aid)
        g(base / "svc", "worktree", "remove", path)
        self.fails("already exists outside the expected worktree", "worktree", aid)
        self.assertFalse((other_root / "helpbot" / f"svc-{aid}").exists())


class Context(TeamTest):
    NOW = "2026-11-07T12:00:00Z"

    def setUp(self):
        super().setUp()
        self.state = self.home / "state"
        self.env = dict(self.env, TEAM_SESSION_STATE=str(self.state), TEAM_NOW=self.NOW)
        self.ok("staff", "supervisor", "--session", SUP)
        self.ok("staff", "blueprint", "--session", SID2)

    def calls(self, sid, *calls, filler=0):
        """calls: (input tokens, time of the call, cache expiry or None)."""
        d = self.state / sid
        d.mkdir(parents=True, exist_ok=True)
        lines = []
        for tokens, at, exp in calls:
            u = {"inputTokens": tokens, "outputTokens": 10, "copilotUsage": {"tokenDetails": [
                {"tokenType": "cache_write", "batchSize": 1000000, "costPerBatch": 500000000000, "tokenCount": 1}]}}
            if exp:
                u["cacheExpiresAt"] = exp
            lines.append(json.dumps({"type": "session.usage_record", "timestamp": at, "data": {"usage": u}}))
            lines += [json.dumps({"type": "assistant.message", "data": {"content": "x" * 200}})] * filler
        K.write(d / "events.jsonl", "\n".join(lines) + "\n")

    def test_context_shows_size_idle_and_cold_cost(self):
        # supervisor: 260k, last call 2 minutes ago, cache valid until 12:03 -> warm
        self.calls(SUP, (50_000, "2026-11-07T09:00:00Z", None), (260_000, "2026-11-07T11:58:00Z", "2026-11-07T12:03:00Z"))
        # seat: 480k then compacted to 120k; last call 2 h ago, no expiry field -> cold by the 5 min fallback
        self.calls(SID2, (480_000, "2026-11-07T09:00:00Z", None), (120_000, "2026-11-07T10:00:00Z", None), filler=8000)
        out = self.ok("context").stdout
        sup = next(l for l in out.splitlines() if "supervisor" in l)
        self.assertIn("260k", sup)
        self.assertIn("warm", sup)
        bp = next(l for l in out.splitlines() if l.strip().startswith("blueprint"))
        self.assertIn("120k", bp)
        self.assertIn("idle 120m", bp)
        self.assertIn("cold, next call ~60 credits", bp)
        self.assertNotIn("ROTATE", out)
        data = {r["name"]: r for r in json.loads(self.ok("context", "--json").stdout)["sessions"]}
        self.assertEqual((data["supervisor"]["warm"], data["blueprint"]["warm"]), (True, False))
        self.assertNotIn("is cold", self.tp("check").stdout)  # monitoring only: no warnings
        self.assertEqual(self.ok("assign", "--type", "task", "--seat", "blueprint", "--summary", "Fix").stderr, "")
        self.fails("invalid choice", "rotate", "blueprint", "--session", SID2)

    def test_model_resolution_and_context_note(self):
        self.assertEqual(self.ok("model", "blueprint").stdout, "\n")  # nothing configured: the app default
        toml = (self.team / "team.toml").read_text()
        self.assertIn("\n[models]\n", toml)  # scaffolded empty, with guidance comments
        K.write(self.team / "team.toml", toml.replace("\n[models]\n", '\n[models]\ndefault = "claude-sonnet-5.5"\nsupervisor = "claude-opus-5.5"\n', 1))
        self.assertEqual(self.ok("model", "blueprint").stdout.strip(), "claude-sonnet-5.5")
        self.assertEqual(self.ok("model", "supervisor").stdout.strip(), "claude-opus-5.5")
        txt = (self.team / "team.toml").read_text().replace('name = "blueprint"\n', 'name = "blueprint"\nmodel = "gpt-5.6-luna"\n', 1)
        K.write(self.team / "team.toml", txt)
        self.assertEqual(self.ok("model", "blueprint").stdout.strip(), "gpt-5.6-luna")
        self.fails("unknown seat", "model", "nobody")
        self.calls(SID2, (150_000, "2026-11-07T10:00:00Z", None))
        line = json.loads((self.state / SID2 / "events.jsonl").read_text().splitlines()[0])
        line["data"]["usage"]["model"] = "claude-opus-5.5"
        K.write(self.state / SID2 / "events.jsonl", json.dumps(line) + "\n")
        bp = next(l for l in self.ok("context").stdout.splitlines() if l.strip().startswith("blueprint"))
        self.assertIn("claude-opus-5.5", bp)
        self.assertIn("gpt-5.6-luna", self.ok("status").stdout)
        K.write(self.team / "team.toml", txt.replace("[models]\n", '[models]\nwhatever = "x"\n', 1))
        self.assertIn("[models].whatever: unknown key", self.tp("check").stdout)

    def test_cold_cost_uses_model_rate_without_token_details(self):
        d = self.state / SID2
        d.mkdir(parents=True, exist_ok=True)
        K.write(d / "events.jsonl", json.dumps({"type": "session.usage_record", "timestamp": "2026-11-07T10:00:00Z",
                "data": {"usage": {"inputTokens": 200_000, "model": "claude-sonnet-5.5"}}}) + "\n")
        bp = next(l for l in self.ok("context").stdout.splitlines() if l.strip().startswith("blueprint"))
        self.assertIn("next call ~50 credits", bp)  # 200k x 250 per 1M, not the opus 500

    def test_scan_stops_after_8mb_without_usage_record(self):
        d = self.state / SID2
        d.mkdir(parents=True, exist_ok=True)
        rec = json.dumps({"type": "session.usage_record", "timestamp": "2026-11-07T10:00:00Z",
                          "data": {"usage": {"inputTokens": 1000}}})
        filler = (json.dumps({"type": "assistant.message", "data": {"content": "x" * 1000}}) + "\n") * 10000  # ~10 MB
        K.write(d / "events.jsonl", rec + "\n" + filler)
        tool = self.load_team_module()
        self.assertIsNone(tool.session_context(SID2, state_dir=self.state))
        part = filler[:filler.index("\n", 3 << 20) + 1]  # ~3 MB of whole lines
        K.write(d / "events.jsonl", part + rec + "\n" + part)
        self.assertEqual(tool.session_context(SID2, state_dir=self.state)["tokens"], 1000)

    def test_unknown_context(self):
        self.assertIn("unknown", self.ok("context").stdout)

    def test_context_handles_naive_timestamps_and_unknown_rates(self):
        self.calls(SID2, (200_000, "2026-11-07T10:00:00", None))
        p = self.state / SID2 / "events.jsonl"
        line = json.loads(p.read_text().splitlines()[0])
        del line["data"]["usage"]["copilotUsage"]
        line["data"]["usage"]["model"] = "unlisted-model"
        K.write(p, json.dumps(line) + "\n")
        bp = next(l for l in self.ok("context").stdout.splitlines() if l.strip().startswith("blueprint"))
        self.assertIn("idle 120m", bp)
        self.assertIn("cold, next call unknown cost", bp)
        del line["timestamp"]
        K.write(p, json.dumps(line) + "\n")
        data = {r["name"]: r for r in json.loads(self.ok("context", "--json").stdout)["sessions"]}
        self.assertIsNone(data["blueprint"]["warm"])
        self.assertIsNone(data["blueprint"]["cold_call_credits"])

    def test_context_accepts_free_rates_and_incomplete_price_details(self):
        self.calls(SID2, (200_000, "2026-11-07T10:00:00Z", None))
        p = self.state / SID2 / "events.jsonl"
        line = json.loads(p.read_text().splitlines()[0])
        details = line["data"]["usage"]["copilotUsage"]["tokenDetails"]
        details[0]["costPerBatch"] = 0
        details.insert(0, {"tokenType": "cache_write", "batchSize": 1000})
        K.write(p, json.dumps(line) + "\n")
        data = {r["name"]: r for r in json.loads(self.ok("context", "--json").stdout)["sessions"]}
        self.assertEqual(data["blueprint"]["cold_call_credits"], 0)

class OpsBoard(TeamTest):
    PROFILE = "ops"

    def test_open_request_and_maintenance(self):
        self.assertIn("Q-001 -> .team/requests/Q-001.md", self.ok("open", "request", "--seat", "access",
                                                                  "--title", "Grant reader role").stdout)
        self.assertIn("M-001 -> .team/maintenance/M-001.md", self.ok("open", "maintenance", "--seat", "access",
                                                                     "--title", "Rotate helpbot-tls").stdout)
        self.assertEqual((self.team / "requests" / "Q-001.md").read_text().splitlines()[0], "# Q-001: Grant reader role")
        self.assertEqual([r[:3] for r in self.board("Open work files")],
                         [["Q-001", "request", "access"], ["M-001", "maintenance", "access"]])
        self.ok("check")


class Kickoff(TeamTest):
    EXPECT = {
        "blueprint": ["You are the **blueprint** seat", "`blueprint-runtime`", "`a1b2c3d4`"],
        "helpbot": ["You are the **helpbot** seat", "(Helpbot chat API)"],
        "reviewer": ["You are the **reviewer** seat", "`blueprint-runtime`, `legacy-svc`"],
        "ops": ["You are the **ops** seat"],
        "access": ["You are the **access** seat"],
        "legacy": ["You are the **legacy** seat", "`legacy-svc`"],
        "supervisor": ["You are the **supervisor** of the `acme", "blueprint (repo, active)", "legacy (repo, dormant)"],
    }

    def test_every_role_renders(self):
        for name, wants in self.EXPECT.items():
            with self.subTest(name):
                out = self.ok("kickoff", name, "--assignment", "A-007").stdout
                self.assertNotIn("{{", out)
                self.assertIn("A-007", out)
                for w in wants:
                    self.assertIn(w, out)

    def test_pi_team_points_linked_threads_at_transcript(self):
        copilot = self.ok("kickoff", "blueprint").stdout
        self.assertIn("no capsule harvest of them was imported", copilot)
        self.set_host("pi")
        pi = self.ok("kickoff", "blueprint").stdout
        self.assertIn("capsule harvest is Copilot-only in v1", pi)
        self.assertIn("`python3 .team/bin/team.py transcript <id>`", pi)
        self.assertNotIn("capsule is not installed", pi)
        self.assertIn(f"`{SID1[:8]}`", copilot)
        self.assertNotIn(f"`{SID1[:8]}`", pi)  # Pi ids are UUIDv7: 8 characters name a minute, not a thread
        self.assertIn(f"threads `{SID1}` are linked to you", pi)
        self.assertIn(f"Offline harvest (read-only, no waking): `{SID1}`", pi)

    def test_pi_kickoff_tells_apart_threads_from_the_same_minute(self):
        a, b = "019aa8f2-3b1c-7d4e-8f00-000000000001", "019aa8f2-9c2d-7e5f-9a00-000000000002"  # UUIDv7, one minute
        self.set_host("pi")
        self.set_local(sources={"blueprint": [a, b]})
        out = self.ok("kickoff", "blueprint").stdout
        self.assertIn(f"`{a}`, `{b}`", out)

    def test_staffed_supervisor_id_is_rendered(self):
        self.assertIn("(not recorded yet)", self.ok("kickoff", "blueprint").stdout)
        self.ok("staff", "supervisor", "--session", SID2)
        out = self.ok("kickoff", "blueprint").stdout
        self.assertIn(SID2, out)
        self.assertIn("A-<nnn>", out, "no --assignment: placeholder id")

    def test_unknown_placeholder_fails(self):
        with open(self.team / "kickoff" / "seat.md", "a") as f:
            f.write("\nAlso see {{bogus_key}}.\n")
        self.fails("seat.md: unknown placeholder(s) ['bogus_key']", "kickoff", "blueprint")
        r = self.fails("kickoff for blueprint", "check")
        self.assertIn("kickoff for helpbot", r.stdout)
        self.assertNotIn("kickoff for legacy", r.stdout, "dormant seats are not rendered by check")
        self.ok("kickoff", "access")

    def test_unknown_seat_and_missing_template(self):
        self.fails("unknown seat 'nope'", "kickoff", "nope")
        (self.team / "kickoff" / "reviewer.md").unlink()
        self.fails("no kickoff template .team/kickoff/reviewer.md", "kickoff", "reviewer")


class OpsKickoff(Kickoff):
    PROFILE = "ops"
    EXPECT = {**Kickoff.EXPECT, "supervisor": ["You are the **supervisor** of the `acme-ops`", "(ops profile)"]}


class Staff(TeamTest):
    def test_staff_records_ids(self):
        self.assertEqual(self.ok("staff", "blueprint", "--session", SID2).stdout, f"blueprint -> {SID2}\n")
        self.ok("staff", "supervisor", "--session", SUP)
        loc = self.local()
        self.assertEqual((loc["seats"], loc["supervisor"]), ({"blueprint": SID2}, SUP))
        self.assertEqual(loc["sources"], {"blueprint": [SID1]}, "other keys kept")
        self.ok("check")

    def test_rejects_bad_ids_and_seats(self):
        for bad in ("abc", SID1[:8], SID1.upper(), SID1 + "0"):
            with self.subTest(bad):
                self.fails("--session must be a full session id", "staff", "blueprint", "--session", bad)
        self.fails("unknown seat 'nope'", "staff", "nope", "--session", SUP)
        self.assertEqual(self.local()["seats"], {})

    def test_check_flags_a_bad_id_in_team_local(self):
        self.set_local(supervisor="not-an-id", seats={"blueprint": SID1})
        r = self.fails("team.local.json supervisor: 'not-an-id' is not a session id", "check")
        self.assertIn("check: 1 error(s)", r.stdout)


class Link(TeamTest):
    SID3 = "c3d4e5f6-3333-4333-8333-333333333333"

    def test_link_and_unlink_threads_after_creation(self):
        r = self.ok("link", "helpbot", "--session", self.SID3, "--session", SID2)
        self.assertIn("helpbot: linked 2 thread(s)", r.stdout)
        self.assertEqual(self.local()["sources"], {"blueprint": [SID1], "helpbot": [self.SID3, SID2]})
        self.assertIn("none new", self.ok("link", "helpbot", "--session", SID2).stdout)  # idempotent
        self.ok("unlink", "helpbot", "--session", SID2)
        self.ok("link", "helpbot", "--session", SID2, "--session", SID2)  # a repeated id is linked once
        self.assertEqual(self.local()["sources"]["helpbot"], [self.SID3, SID2])
        self.ok("unlink", "helpbot", "--session", SID2)
        self.ok("unlink", "helpbot", "--session", self.SID3)
        self.assertEqual(self.local()["sources"], {"blueprint": [SID1]})
        self.fails("is not linked to helpbot", "unlink", "helpbot", "--session", SID2)

    def test_link_refuses_bad_ids_other_seats_threads_and_team_sessions(self):
        self.fails("'abc' is not a full session id", "link", "helpbot", "--session", "abc")
        self.fails("unknown seat 'nope'", "link", "nope", "--session", self.SID3)
        self.fails(f"{SID1[:8]} is already linked to blueprint", "link", "helpbot", "--session", SID1)
        self.ok("staff", "helpbot", "--session", self.SID3)
        self.fails("is a team session", "link", "blueprint", "--session", self.SID3)
        self.assertEqual(self.local()["sources"], {"blueprint": [SID1]})

    def test_staff_refuses_a_linked_thread(self):
        self.fails("is linked to blueprint as a thread to harvest", "staff", "helpbot", "--session", SID1)
        self.fails("is linked to blueprint", "staff", "supervisor", "--session", SID1)
        self.assertEqual(self.local()["seats"], {})


class Check(TeamTest):
    def toml(self):
        return (self.team / "team.toml").read_text()

    def test_fresh_team_passes(self):
        r = self.ok("check", real=True)   # also a smoke test of team.py run as a program
        self.assertIn("check: 0 error(s), 0 warning(s)", r.stdout)
        self.assertRegex(r.stdout, r"protocol\.md: \d+ lines \(target 50, cap 60\)")

    def pad_protocol(self, n):
        p = self.team / "protocol.md"
        lines = p.read_text().splitlines()
        K.write(p, "\n".join(lines + ["- padding"] * (n - len(lines))) + "\n")

    def test_protocol_over_target_warns(self):
        self.pad_protocol(55)
        r = self.ok("check")
        self.assertIn("warn: protocol.md is 55 lines (target 50)", r.stdout)
        self.assertIn("check: 0 error(s), 1 warning(s)", r.stdout)

    def test_protocol_over_cap_fails(self):
        self.pad_protocol(61)
        r = self.fails("protocol.md is 61 lines, over the cap of 60", "check")
        self.assertIn("move detail to protocol-ref.md", r.stdout)

    def test_cap_comes_from_team_toml(self):
        K.write(self.team / "team.toml", self.toml().replace("core_max_lines = 60", "core_max_lines = 20")
                .replace("core_target_lines = 50", "core_target_lines = 10"))
        self.fails("over the cap of 20", "check")

    def test_missing_protocol(self):
        (self.team / "protocol.md").unlink()
        self.fails("error: no protocol.md", "check")

    def test_team_toml_errors(self):
        orig = self.toml()
        cases = [
            ("duplicate prefix", ('prefix = "HLP"', 'prefix = "BLU"'), "seat helpbot: duplicate prefix 'BLU'"),
            ("bad prefix", ('prefix = "HLP"', 'prefix = "lam1"'), "seat helpbot: prefix 'lam1' must be 2-5 capital letters"),
            ("bad role", ('role = "ops"', 'role = "janitor"'), "seat ops: role must be one of"),
            ("bad staffing", ('staffing = "dormant"', 'staffing = "asleep"'), "seat legacy: staffing must be one of"),
            ("id-looking value", ('name = "blueprint"', f'name = "blueprint"\nproject = "{SID2}"'),
             "seat blueprint: project looks like an id; ids belong in team.local.json"),
            ("routed_to unknown", ('routed_to = "helpbot"', 'routed_to = "ghost"'), "routed_to 'ghost' is not a seat"),
            ("routing kind target", ('secret_ref = "access"', 'secret_ref = "vault"'),
             "[routing].kinds.secret_ref -> 'vault' is not a seat"),
            ("routing due target", ('kinds = { secret_ref = "access" }', 'kinds = { secret_ref = "access" }\ndue = "acess"'), "[routing].due -> 'acess' is not a seat"),
            ("bad profile", ('profile = "dev"', 'profile = "qa"'), "[team].profile must be one of"),
            ("bad seat name", ('name = "legacy"', 'name = "Legacy_Svc"'), "seat name 'Legacy_Svc' must be lowercase kebab-case"),
            ("shared with machine paths", ('sharing = "personal"', 'sharing = "shared"'),
             "[team].context_root: a shared team.toml holds no machine paths"),
            ("not toml", ("[team]", "[team"), "team: team.toml:"),
        ]
        for name, (old, new), msg in cases:
            with self.subTest(name):
                self.assertIn(old, orig)
                K.write(self.team / "team.toml", orig.replace(old, new, 1))
                self.fails(msg, "check")
        K.write(self.team / "team.toml", orig)
        self.ok("check")

    def test_host_and_pi_table(self):
        orig = self.toml()
        good = [("pi host", '[team]\nhost = "pi"\n'), ("copilot host", '[team]\nhost = "copilot"\n'),
                ("pi thresholds and other keys", '[pi]\nstall_minutes = 10\nhung_minutes = 20\nnote = "ext"\n\n[team]\n')]
        for name, head in good:
            with self.subTest(name):
                K.write(self.team / "team.toml", orig.replace("[team]\n", head, 1))
                self.ok("check")
        bad = [("unknown host", '[team]\nhost = "vscode"\n', "[team].host must be one of copilot, pi, claude (got 'vscode')"),
               ("zero", "[pi]\nstall_minutes = 0\n\n[team]\n", "[pi].stall_minutes must be a positive whole number"),
               ("negative", "[pi]\nhung_minutes = -5\n\n[team]\n", "[pi].hung_minutes must be a positive whole number"),
               ("string", '[pi]\nstall_minutes = "10"\n\n[team]\n', "(got '10')"),
               ("bool", "[pi]\nhung_minutes = true\n\n[team]\n", "(got True)"),
               ("float", "[pi]\nstall_minutes = 1.5\n\n[team]\n", "(got 1.5)"),
               ("not a table", "pi = 3\n\n[team]\n", "[pi] must be a table")]
        for name, head, msg in bad:
            with self.subTest(name):
                K.write(self.team / "team.toml", orig.replace("[team]\n", head, 1))
                self.fails(msg, "check")
        K.write(self.team / "team.toml", orig)
        self.ok("check")

    def test_board_table_shape(self):
        board = self.team / "board.md"
        orig = board.read_text()
        K.write(board, orig.replace("|---|---|---|---|---|---|\n", "|---|---|---|---|---|---|\n| A-009 | task | x |\n", 1))
        self.fails("board.md '## Assignments' line", "check")
        r = self.tp("check")
        self.assertIn("3 cells, header has 6", r.stdout)
        K.write(board, orig.replace("## Retros", "## Lessons"))
        self.fails("no '## Retros' section", "check")
        K.write(board, orig)
        (self.team / "risks.md").unlink()
        self.fails("error: no risks.md", "check")


class PiPaths(TeamTest):
    def test_copilot_team_prints_no_pi_paths(self):
        out = json.loads(self.ok("paths", "--json").stdout)
        self.assertFalse([k for k in out if k.startswith("pi_")])
        self.assertNotIn("pi ", self.ok("paths").stdout)

    def test_pi_team_prints_resolved_pi_paths(self):
        self.set_host("pi")
        self.set_local(paths={"pi_agent_dir": "/rec/agent", "pi_session_dir": "/rec/agent/teams/acme-1/sessions",
                              "pi_session_roots": ["/rec/custom"]})
        out = json.loads(self.ok("paths", "--json").stdout)
        self.assertEqual((out["pi_agent_dir"], out["pi_session_dir"], out["pi_session_roots"]),
                         ("/rec/agent", "/rec/agent/teams/acme-1/sessions", ["/rec/custom"]))
        self.assertIn("context_root", out)  # the machine paths are still there
        env = K.base_env(self.home, TEAM_PI_SESSION_DIR="/override", TEAM_PI_AGENT_DIR="")  # empty = unset
        out = json.loads(self.ok("paths", "--json", env=env).stdout)
        self.assertEqual((out["pi_agent_dir"], out["pi_session_dir"]), ("/rec/agent", "/override"))

    def test_pi_team_without_a_session_dir_says_so(self):
        self.set_host("pi")
        out = json.loads(self.ok("paths", "--json").stdout)
        self.assertIsNone(out["pi_session_dir"])
        self.assertEqual(out["pi_agent_dir"], str(self.home / ".pi" / "agent"))
        self.assertIn("pi sessions:   (not set: paths.pi_session_dir is not set (run /team create on Pi))",
                      self.ok("paths").stdout)

    def test_partial_toolkit_without_hostdata_still_works_for_copilot(self):
        (self.team / "bin" / "hostdata.py").unlink()  # an older or partial .team/bin
        self.ok("check", real=True)
        self.assertIn("no capsule harvest of them was imported", self.ok("kickoff", "blueprint", real=True).stdout)
        self.assertIn("capsule is not installed", self.ok("harvest", "status", real=True).stdout)
        self.assertFalse([k for k in json.loads(self.ok("paths", "--json", real=True).stdout) if k.startswith("pi_")])
        self.set_host("pi")
        msg = "bin/hostdata.py is missing: copy the toolkit into .team/bin/ again"
        self.fails(msg, "check", real=True)
        self.fails(msg, "paths", real=True)

    def test_staff_and_link_keep_the_pi_paths(self):
        self.set_host("pi")
        rec = {"pi_agent_dir": "/a", "pi_session_dir": "/a/teams/t/sessions", "pi_session_roots": []}
        self.set_local(paths=dict(rec))
        self.ok("staff", "supervisor", "--session", SUP)
        self.ok("link", "helpbot", "--session", SID2)
        self.assertEqual(self.local()["paths"], rec)


class StaffingAndTrust(TeamTest):
    """What the Pi extension's create and team_staff call: assign --key, the staff guards, trust, the lock rule."""

    SID3 = "c3d4e5f6-3333-4333-8333-333333333333"
    ORIG = "e5f6a7b8-5555-4555-8555-555555555555"

    def setUp(self):
        super().setUp()
        self.set_local(paths={"context_root": str(self.root)})  # this copy's root (team.toml names the original)

    def assign(self, seat, key=None, real=False):
        return self.tp("assign", "--type", "task", "--seat", seat, "--summary", "Onboarding",
                       *(["--key", key] if key else []), real=real)

    def onboarding_rows(self):
        return [r for r in table(self.team / "board.md", "Assignments") if r[3] == "Onboarding"]

    def test_assign_key_returns_the_first_row_and_refuses_another_seat(self):
        first = self.assign("blueprint", "staff-blueprint-01JD").stdout.strip()
        self.assertEqual(self.assign("blueprint", "staff-blueprint-01JD").stdout.strip(), first)
        self.assertEqual([r[0] for r in self.onboarding_rows()], [first])
        self.assertEqual(self.local()["assign_keys"], {"staff-blueprint-01JD": first})
        self.fails(f"--key staff-blueprint-01JD is {first}, an assignment for blueprint, not helpbot",
                   "assign", "--type", "task", "--seat", "helpbot", "--summary", "Onboarding", "--key", "staff-blueprint-01JD")
        for bad in ("a b", "", "x" * 81, "k;rm", "staff-blueprint-01JD\n"):
            self.fails("--key must be 1-80 of", "assign", "--type", "task", "--seat", "blueprint", "--summary", "x", "--key", bad)
        board = self.team / "board.md"  # the human removed the row: the key adds it again
        board.write_text("\n".join(l for l in board.read_text().splitlines() if not l.startswith(f"| {first} ")) + "\n")
        self.assertEqual(self.onboarding_rows(), [])
        again = self.assign("blueprint", "staff-blueprint-01JD").stdout.strip()
        self.assertEqual([r[0] for r in self.onboarding_rows()], [again])
        self.assertEqual(self.local()["assign_keys"]["staff-blueprint-01JD"], again)
        a, b = (self.assign("blueprint").stdout.strip() for _ in range(2))  # no key: a row per call, as before
        self.assertNotEqual(a, b)

    def test_assign_key_survives_a_crash_between_the_key_and_the_row(self):
        self.ok("trust", "--json")  # loads the team's team.py in this process
        with mock.patch.object(self._tool, "append_row", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.assign("blueprint", "staff-blueprint-crash")
        self.assertEqual(self.onboarding_rows(), [])
        aid = self.assign("blueprint", "staff-blueprint-crash").stdout.strip()
        self.assertEqual([r[0] for r in self.onboarding_rows()], [aid])
        self.assertEqual(self.assign("blueprint", "staff-blueprint-crash").stdout.strip(), aid)
        real = self._tool.append_row

        def append_then_crash(*args):  # the row is written, then the process dies
            real(*args)
            raise OSError("killed")
        with mock.patch.object(self._tool, "append_row", side_effect=append_then_crash):
            with self.assertRaises(OSError):
                self.assign("blueprint", "staff-blueprint-crash-2")
        again = self.assign("blueprint", "staff-blueprint-crash-2").stdout.strip()
        self.assertEqual([r[0] for r in self.onboarding_rows()], [aid, again])  # one row per key, not two

    def test_a_key_keeps_its_id_while_its_row_is_missing(self):
        """A-043 P7: a crash leaves a key without a row; another assignment must not take that id meanwhile, or the
        retry would hand it back as the keyed row."""
        self.ok("trust", "--json")  # loads the team's team.py in this process
        with mock.patch.object(self._tool, "append_row", side_effect=OSError("killed")):
            with self.assertRaises(OSError):
                self.assign("blueprint", "staff-blueprint-p7")
        reserved = self.local()["assign_keys"]["staff-blueprint-p7"]
        other = self.ok("assign", "--type", "task", "--seat", "blueprint", "--summary", "Fix login").stdout.strip()
        self.assertNotEqual(other, reserved)
        self.assertEqual(self.assign("blueprint", "staff-blueprint-p7").stdout.strip(), reserved)
        rows = {r[0]: r[3] for r in table(self.team / "board.md", "Assignments")}
        self.assertEqual((rows[reserved], rows[other]), ("Onboarding", "Fix login"))

    def test_staff_on_pi_never_swaps_or_shares_a_session(self):
        self.set_host("pi")
        out = json.loads(self.ok("staff", "blueprint", "--session", SID2, "--json").stdout)
        self.assertEqual(out, {"member": "blueprint", "session": SID2, "previous": None, "changed": True})
        out = json.loads(self.ok("staff", "blueprint", "--session", SID2, "--json").stdout)
        self.assertEqual((out["previous"], out["changed"]), (SID2, False))
        self.fails(f"blueprint already has session '{SID2}'; pass --replace", "staff", "blueprint", "--session", self.SID3)
        out = json.loads(self.ok("staff", "blueprint", "--session", self.SID3, "--replace", "--json").stdout)
        self.assertEqual((out["previous"], out["changed"]), (SID2, True))
        for args in (("supervisor", "--session", self.SID3), ("supervisor", "--session", self.SID3, "--replace")):
            self.fails(f"{self.SID3} is already the session of 'blueprint'", "staff", *args)
        self.ok("staff", "supervisor", "--session", SUP)
        self.fails(f"{SUP} is already the session of 'supervisor'", "staff", "helpbot", "--session", SUP, "--replace")
        self.fails("--session must be a full session id", "staff", "helpbot", "--session", SUP + "\n", "--replace")
        self.assertEqual((self.local()["supervisor"], self.local()["seats"]), (SUP, {"blueprint": self.SID3}))
        self.set_local(reuse={"helpbot": self.ORIG})  # the human's own thread, which the seat forks
        for seat in ("helpbot", "blueprint"):
            self.fails(f"{self.ORIG} is the original thread 'helpbot' reuses", "staff", seat, "--session", self.ORIG, "--replace")

    def test_staff_on_copilot_is_unchanged(self):
        self.set_local(reuse={"helpbot": self.ORIG})
        self.ok("staff", "helpbot", "--session", self.ORIG)  # Copilot reuses the thread itself as the seat
        self.ok("staff", "blueprint", "--session", SID2)
        self.assertEqual(self.ok("staff", "blueprint", "--session", self.SID3).stdout.strip(), f"blueprint -> {self.SID3}")
        self.ok("staff", "supervisor", "--session", self.SID3)

    def trust_case(self, case, cases):
        v = json.loads(json.dumps(case.get("replace", cases["valid"])))
        if isinstance(v, dict):
            v.update(case.get("set", {}))
            for k in case.get("unset", []):
                v.pop(k)
        root, parent = str(self.root), str(self.root.parent)
        text = json.dumps(v).replace("<root>", root).replace("<parent>", parent)
        home = case.get("home", str(self.home)).replace("<parent>", parent)
        return text, K.base_env(home)

    def test_trust_cases(self):
        cases = json.loads((K.PI_FIXTURES / "trust-cases.json").read_text())
        self.fails('trust --set is for a team with host = "pi"', "trust", "--set", self.trust_case({}, cases)[0])
        self.assertEqual(self.ok("trust", "--json").stdout.strip(), "null")
        self.set_host("pi")
        self.assertIn("not answered", self.ok("trust").stdout)
        for case in cases["also_valid"] + [{"why": "valid"}]:
            with self.subTest(case["why"]):
                text, env = self.trust_case(case, cases)
                self.ok("trust", "--set", text, env=env)
                self.assertEqual(json.loads(self.ok("trust", "--json", env=env).stdout), json.loads(text))
        self.assertIn(f"pi_trust: approved at 2026-11-22T17:00:00Z for {self.root}", self.ok("trust").stdout)
        self.ok("check")
        kept = self.local()["pi_trust"]
        for case in cases["invalid"]:
            with self.subTest(case["why"]):
                text, env = self.trust_case(case, cases)
                r = self.fails(case["error"], "trust", "--set", text, env=env)
                self.assertNotIn("\x1b", r.stderr)  # untrusted text is quoted, never echoed raw
                self.assertEqual(self.local()["pi_trust"], kept)
        self.fails("not valid JSON", "trust", "--set", "{")
        dup = self.trust_case({}, cases)[0].replace('{"approve": true,', '{"approve": false, "approve": true,')
        self.fails("duplicate key(s) ['approve']", "trust", "--set", dup)

    def test_check_and_trust_report_a_hand_edited_answer(self):
        self.set_host("pi")
        self.set_local(pi_trust={"approve": True, "root": str(self.root)})
        r = self.fails("team.local.json pi_trust: missing key 'resources'", "check")
        self.assertIn("error:", r.stdout)
        self.fails("pi_trust: missing key 'digest'", "trust")
        r = self.tp("trust", "--json")
        self.assertEqual((r.returncode, json.loads(r.stdout)["approve"]), (1, True))  # raw, and exit 1

    def test_other_writes_keep_the_trust_answer_and_staffing(self):
        self.set_host("pi")
        cases = json.loads((K.PI_FIXTURES / "trust-cases.json").read_text())
        self.ok("trust", "--set", self.trust_case({}, cases)[0])
        self.ok("staff", "supervisor", "--session", SUP)
        self.ok("assign", "--type", "task", "--seat", "blueprint", "--summary", "x", "--key", "k1")
        loc = self.local()
        self.ok("link", "helpbot", "--session", SID2)  # another team.py write keeps them
        self.assertEqual({k: self.local()[k] for k in ("pi_trust", "supervisor", "assign_keys")},
                         {k: loc[k] for k in ("pi_trust", "supervisor", "assign_keys")})

    def test_team_py_refuses_to_wait_on_a_lock_its_caller_holds(self):
        lock = self.team / ".lock"
        lock.mkdir()
        (lock / "pid").write_text(str(os.getpid()))  # this process runs team.py below and holds the lock
        self.addCleanup(shutil.rmtree, lock, True)
        t = time.monotonic()
        self.fails("is held by the process that started this one", "staff", "supervisor", "--session", SUP, real=True)
        self.assertLess(time.monotonic() - t, 10)  # after a short grace, not the 15 s wait

    def test_team_py_waits_out_a_short_hold_by_its_caller(self):
        lock = self.team / ".lock"
        lock.mkdir()
        (lock / "pid").write_text(str(os.getpid()))
        self.addCleanup(shutil.rmtree, lock, True)
        p = subprocess.Popen([sys.executable, str(self.team / "bin" / "team.py"), "staff", "supervisor", "--session", SUP],
                             env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(0.5)  # e.g. the caller's own short locked section while this runs
        shutil.rmtree(lock)
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0, err)
        self.assertEqual(self.local()["supervisor"], SUP)


class PiReaders(TeamTest):
    """host = "pi": team.py context and transcript read the members' Pi session files."""

    def setUp(self):
        super().setUp()
        self.set_host("pi")
        self.agent = self.root.parent / "agent"
        self.sessions = self.agent / "teams" / "acme-1" / "sessions"
        self.set_local(supervisor=SUP, seats={"blueprint": SID2},
                       paths={"pi_agent_dir": str(self.agent), "pi_session_dir": str(self.sessions), "pi_session_roots": []})

    def test_context_is_size_only(self):
        K.pi_file(self.sessions, SUP, [K.pi_mail("task"), K.pi_assistant("ok", 41_000)])
        K.pi_file(self.sessions, SID2, [K.pi_user("q"), K.pi_assistant("a", 9000),
                                        {"type": "compaction", "summary": "c", "usage": K.pi_usage(10)}])
        out = self.ok("context").stdout
        self.assertRegex(out, r"supervisor\s+d4e5f6a7\s+41k\s+idle \d+m\s+faux-1")
        self.assertIn("blueprint", out)
        self.assertIn("unknown (no answer yet, or none since a compaction or context edit)", out)
        self.assertIn("size only, cache n/a", out)
        self.assertNotIn("cold", out)
        rows = {r["name"]: r for r in json.loads(self.ok("context", "--json").stdout)["sessions"]}
        self.assertEqual((rows["supervisor"]["tokens"], rows["supervisor"]["warm"], rows["supervisor"]["cold_call_credits"]),
                         (41_000, None, None))
        self.assertIsNone(rows["blueprint"]["tokens"])

    def test_context_without_a_session_dir_or_a_file(self):
        self.assertIn("unknown (no session file yet)", self.ok("context").stdout)
        self.set_local(paths={})
        self.fails("paths.pi_session_dir is not set (run /team create on Pi)", "context")

    def test_transcript_by_id_by_file_and_as_json(self):
        f = K.pi_file(self.sessions, SID2, [K.pi_mail("do it"), K.pi_user("abandon me"), K.pi_assistant("old", 1),
                                            {**K.pi_user("redo"), "parent": 1}, K.pi_assistant("done", 1, calls=[("ask_human", {"q": "ok?"})])],
                      name="acme: blueprint", cwd="/ctx")
        out = self.ok("transcript", SID2).stdout
        self.assertIn(f"# {SID2} · acme: blueprint · cwd /ctx · {f}", out)
        self.assertIn("] custom:team.message\n  do it", out)
        self.assertIn('] assistant\n  done\n  → ask_human({"q":"ok?"})', out)
        self.assertNotIn("abandon me", out)
        self.assertIn("abandon me", self.ok("transcript", SID2, "--all-branches").stdout)
        j = json.loads(self.ok("transcript", str(f), "--json").stdout)
        self.assertEqual((j["host"], j["name"], [t["role"] for t in j["turns"]]),
                         ("pi", "acme: blueprint", ["custom:team.message", "user", "assistant"]))
        golden = json.loads(self.ok("transcript", str(K.PI_FIXTURES / "2-usage.jsonl"), "--json").stdout)
        exp = json.loads((K.PI_FIXTURES / "2-usage.expect.json").read_text())["transcript"]
        self.assertEqual([[t["role"], t["text"]] for t in golden["turns"]], exp)
        other = K.pi_file(self.agent / "sessions" / "--elsewhere--", SID1, [K.pi_user("a linked thread")])
        self.assertIn(str(other), self.ok("transcript", SID1).stdout)  # any thread on the machine, by id

    def test_transcript_errors(self):
        self.fails("is neither a file nor a session id", "transcript", "no-such-thing")
        self.fails(f"no Pi session {SID1} on this machine", "transcript", SID1)
        half = self.root.parent / "half.jsonl"  # Pi writes a new file line by line: the header line is still open
        K.write(half, json.dumps({"type": "session", "version": 3, "id": SID1, "cwd": "/x"}))
        self.fails(f"transcript: {half} has no complete Pi session header yet", "transcript", str(half))
        K.write(half, "\ufeff" + json.dumps({"type": "session", "version": 3, "id": SID1, "cwd": "/x"}) + "\n")
        self.assertIn(f"# {SID1} · cwd /x", self.ok("transcript", str(half)).stdout)  # a BOM is ignored
        if os.geteuid() != 0:
            half.chmod(0)
            self.addCleanup(half.chmod, 0o644)
            self.fails("transcript: [Errno 13]", "transcript", str(half))

    def test_copilot_transcript_reads_events_jsonl(self):
        toml = (self.team / "team.toml").read_text()
        K.write(self.team / "team.toml", toml.replace('host = "pi"\n', "", 1))
        state = self.root.parent / "state"
        ev = [{"type": "user.message", "timestamp": "2026-11-20T10:00:00Z", "data": {"content": "kickoff", "source": "agent-x"}},
              {"type": "user.message", "timestamp": "2026-11-20T10:01:00Z", "data": {"content": "typed by the human"}},
              {"type": "tool.execution_start", "data": {"toolName": "bash"}},
              {"type": "assistant.message", "timestamp": "2026-11-20T10:02:00Z", "data": {"content": "answer"}}]
        K.write(state / SID1 / "events.jsonl", "".join(json.dumps(e) + "\n" for e in ev))
        env = K.base_env(self.home, TEAM_SESSION_STATE=state)
        j = json.loads(self.ok("transcript", SID1, "--json", env=env).stdout)
        self.assertEqual([(t["role"], t["text"]) for t in j["turns"]],
                         [("team", "kickoff"), ("user", "typed by the human"), ("assistant", "answer")])
        self.fails(f"no {state / SID2 / 'events.jsonl'}", "transcript", SID2, env=env)
        copy = K.write(self.root.parent / "events-copy.jsonl", (state / SID1 / "events.jsonl").read_text())
        self.assertEqual(json.loads(self.ok("transcript", str(copy), "--json", env=env).stdout)["host"], "copilot")


class OutcomeStatus(TeamTest):
    def test_outcome_wraps_metrics(self):
        r = self.ok("outcome", "--json", json.dumps({"type": "pr_reviewed", "date": "2026-10-20", "seats": ["reviewer"]}))
        self.assertIn("added O-001 (pr_reviewed, pending)", r.stdout)
        rows = K.read_jsonl(self.team / "outcomes.jsonl")
        self.assertEqual([(o["id"], o["type"], o["seats"]) for o in rows], [("O-001", "pr_reviewed", ["reviewer"])])
        r = self.tp("outcome", "--json", json.dumps({"type": "vibes", "date": "2026-10-20", "seats": ["x"]}))
        self.assertEqual(r.returncode, 1)
        self.assertIn("metrics: type not in", r.stderr)
        self.assertEqual(len(K.read_jsonl(self.team / "outcomes.jsonl")), 1)

    def test_status_prints_seats_and_open_work(self):
        self.ok("assign", "--type", "task", "--seat", "blueprint", "--summary", "Fix the login redirect")
        self.ok("close", "A-001", "--status", "done")
        self.ok("staff", "blueprint", "--session", SID2)
        self.ok("staff", "supervisor", "--session", SUP)
        self.set_local(harvest={SID1: {"seat": "blueprint", "state": "running"}})
        out = self.ok("status", real=True).stdout
        self.assertIn(f"team acme (dev) at {self.root}", out)
        self.assertIn(f"supervisor: {SUP}", out)
        self.assertRegex(out, r"\n  blueprint +repo +active +b2c3d4e5 +\(app default\)\n")
        self.assertRegex(out, r"\n  helpbot +service +active +- +\(app default\)\n")
        self.assertRegex(out, r"\n  legacy +repo +dormant +- +\(app default\)\n")
        for seat in ("reviewer", "ops", "access"):
            self.assertRegex(out, rf"\n  {seat} +{seat} +active +- +\(app default\)\n")
        self.assertIn("open assignments: 1\n  A-002 blueprint: Fix the login redirect [open]", out)
        self.assertNotIn("A-001", out)
        self.assertIn("harvest: a1b2c3d4 running", out)


class LockTest(TeamTest):
    def test_stale_lock_times_out_with_a_clear_message(self):
        mod = self.load_team_module()
        self.assertEqual(mod.TEAM, self.team)
        (self.team / ".lock").mkdir()
        before = (self.team / "board.md").read_text()
        ns = argparse.Namespace(type="task", seat="blueprint", summary="blocked", links=None)
        with mock.patch.object(mod.Lock.__init__, "__defaults__", (0.15,)):
            with self.assertRaises(SystemExit) as cm:
                mod.cmd_assign(ns)
        msg = str(cm.exception.code)
        self.assertIn("team: locked by another writer", msg)
        self.assertIn(str(self.team / ".lock"), msg)
        self.assertIn("remove it if no team.py is running", msg)
        self.assertEqual((self.team / "board.md").read_text(), before)
        self.assertTrue((self.team / ".lock").is_dir(), "a waiting writer never removes someone else's lock")
        (self.team / ".lock").rmdir()
        self.assertEqual(self.ok("assign", "--type", "task", "--seat", "blueprint", "--summary", "x").stdout, "A-002\n")

    def test_live_lock_times_out(self):
        mod = self.load_team_module()
        self.assertEqual(mod.Lock().timeout, 15)
        lock = self.team / ".lock"
        for name, pid in (("no pid file yet", None), ("live pid", str(os.getpid()))):
            with self.subTest(name):
                lock.mkdir(exist_ok=True)
                if pid:
                    (lock / "pid").write_text(pid)
                with self.assertRaises(SystemExit) as cm:
                    mod.Lock(timeout=0.1).__enter__()
                self.assertIn("locked by another writer", str(cm.exception.code))
                self.assertTrue(lock.is_dir())

    def test_dead_pid_lock_is_reclaimed(self):
        (self.team / ".lock").mkdir()
        (self.team / ".lock" / "pid").write_text(str(K.dead_pid()))
        self.assertEqual(self.ok("assign", "--type", "task", "--seat", "blueprint", "--summary", "x").stdout, "A-002\n")
        self.assertFalse((self.team / ".lock").exists())

    def test_parallel_writers_lose_nothing(self):
        cmds = [[sys.executable, self.team / "bin" / "team.py", "assign", "--type", "task", "--seat", "blueprint",
                 "--summary", f"parallel {n}"] for n in range(10)]
        rs = K.run_parallel(cmds, self.env)
        self.assertEqual([r.returncode for r in rs], [0] * 10, [r.stderr for r in rs])
        self.assertEqual(sorted(r.stdout.strip() for r in rs), [f"A-{n:03d}" for n in range(2, 12)])
        rows = self.board("Assignments")
        self.assertEqual([r[0] for r in rows], [f"A-{n:03d}" for n in range(1, 12)])
        self.assertEqual(sorted(r[3] for r in rows[1:]), sorted(f"parallel {n}" for n in range(10)))
        self.assertEqual(K.tmp_files(self.team), [])
        self.assertFalse((self.team / ".lock").exists())

    def test_stale_lock_reclaim_is_exclusive(self):
        mod = self.load_team_module()
        (self.team / ".lock").mkdir()
        (self.team / ".lock" / "pid").write_text(str(K.dead_pid()))
        first, second = mod.Lock(timeout=0.1), mod.Lock(timeout=0.1)
        real_stale, held = mod.Lock._stale, []

        def racing_stale(lock):
            stale = real_stale(lock)
            if lock is second and stale and not held:
                held.append(first.__enter__())   # the other waiter reclaims the dead lock in between
            return stale

        with mock.patch.object(mod.Lock, "_stale", racing_stale):
            with self.assertRaises(SystemExit):   # the second waiter must now wait for the first one
                second.__enter__()


class ContextProject(TeamTest):
    def test_context_project_is_recorded(self):
        self.ok("staff", "supervisor", "--session", SUP)
        self.assertEqual(self.ok("context-project", "proj-123").stdout, "context project -> proj-123\n")
        loc = self.local()
        self.assertEqual((loc["context_project_id"], loc["supervisor"], loc["sources"]),
                         ("proj-123", SUP, {"blueprint": [SID1]}))
        self.assertEqual(K.tmp_files(self.team), [])

    def test_create_record_goes_through_team_py(self):
        r = K.py(K.TEAM_CLI, "create", "record", "--folder", self.root, "--supervisor", SID2,
                 "--context-project", "proj-9", env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("context project -> proj-9", r.stdout)
        loc = self.local()
        self.assertEqual((loc["supervisor"], loc["context_project_id"]), (SID2, "proj-9"))


# Stub capsule CLI (`bash $CAPSULE_CLI harvest ...`): logs each call to $STUB_DIR/calls.log and replays the canned
# answer the test wrote to $STUB_DIR/<sid>/<action>.{out,err,rc,hook} for `harvest [run] --session S [--model M]`,
# `harvest status --session S --json`, `harvest estimate --session S --json [--model M]` and
# `harvest export --session S [--all]` (export-active without --all). A .hook runs first (a concurrent writer).
STUB = r"""#!/usr/bin/env bash
d="${STUB_DIR:?}"
echo "$*" >> "$d/calls.log"
[ "${1:-}" = harvest ] || { echo "stub: unsupported: $*" >&2; exit 2; }
shift
action=run
case "${1:-}" in run|status|export|estimate) action="$1"; shift ;; esac
sid=""; all=""
while [ $# -gt 0 ]; do
  case "$1" in --session) sid="$2"; shift 2 ;; --all) all=1; shift ;; *) shift ;; esac
done
[ "$action" = export ] && [ -z "$all" ] && action=export-active
f="$d/$sid/$action"
[ -e "$f.hook" ] && bash "$f.hook"
[ -e "$f.err" ] && cat "$f.err" >&2
[ -e "$f.out" ] && cat "$f.out"
exit "$(cat "$f.rc" 2>/dev/null || echo 0)"
"""

T1, T2 = "2026-10-01T10:00:00.000Z", "2026-10-03T08:00:00.000Z"


def status(outcome="complete", through=T1, active=4, total=5, running=False, stale=False, error=None):
    """A capsule 0.20 `harvest status --json` answer."""
    last = None if outcome is None else {
        "started_at": "2026-10-01T10:00:00Z", "ended_at": None if outcome in ("running", "interrupted") else "2026-10-01T10:01:00Z",
        "outcome": outcome, "model": None, "windows_committed": 1, "added": total, "obsoleted": total - active,
        "skipped": 0, "error": error}
    return {"records_active": active, "records_obsolete": total - active, "records_total": total,
            "harvested_through": through, "running": running, "stale_lock": stale, "last_run": last}


TURN = [{"type": "turn", "ref": "turn 2026-10-01T10:00:00"}]
ACTIVE = [
    {"id": "h-cert", "kind": "fact", "subkind": "secret_ref", "statement": "Cert helpbot-tls is in kv-helpbot.",
     "status": "active", "confidence": "observed", "citations": TURN, "observed_at": "2026-10-01T10:00:00Z"},
    {"id": "h-oncall", "kind": "fact", "subkind": "contact", "statement": "Oncall alias is helpbot-oncall.",
     "status": "active", "confidence": "observed", "citations": TURN, "tags": ["service:helpbot-api"]},
    {"id": "h-port", "kind": "fact", "statement": "bp-api listens on 9090.", "status": "active",
     "confidence": "verified", "citations": TURN},
    {"id": "h-plain", "kind": "decision", "statement": "Weekly deploys on Tuesday.", "status": "active",
     "confidence": "observed", "citations": TURN},
]
OBSOLETE = {"id": "h-oldport", "kind": "fact", "statement": "bp-api listens on 8080.", "status": "obsolete",
            "confidence": "observed", "citations": TURN, "superseded_by": "h-port", "obsolete_reason": "moved"}


def walked_back(records, hid, **kw):
    """`records` with `hid` turned obsolete (a later window walked it back)."""
    return [dict(r, status="obsolete", obsolete_since="2026-10-02T09:00:00", **kw) if r["id"] == hid else r
            for r in records]


class Harvest(TeamTest):
    def setUp(self):
        super().setUp()
        self.stub_dir = self.root.parent / "stub"
        self.cli = K.write(self.stub_dir / "capsule", STUB)
        self.env = K.base_env(self.home, CAPSULE_CLI=self.cli, STUB_DIR=self.stub_dir)
        self.sc = {}
        self.scenario(SID1)
        self.scenario(SID2)

    def scenario(self, sid=SID1, **kw):
        """Canned capsule answers for one thread: status (dict) or status_text, windows (estimate), run
        ("start" | "nothing"), records (export), and <action>_fail (stderr text, exit 1)."""
        sc = self.sc.setdefault(sid, {"status": status(), "windows": 0, "run": "start", "records": ACTIVE + [OBSOLETE]})
        sc.update(kw)
        w = sc["windows"]
        answers = {
            "status": sc.get("status_text") or json.dumps(sc["status"]),
            "estimate": json.dumps({"session": sid, "harvested_through": sc["status"]["harvested_through"],
                                    "running": False, "pending_bytes": 4000 * w, "user_turns": 2 * w, "windows": w,
                                    "model": "default-model", "credits_per_window": 1.6, "credits_estimate": 1.6 * w,
                                    "basis": "configured: harvest_window_credits_estimate"}),
            "run": "nothing new to harvest" if sc["run"] == "nothing" else
                   f"harvest started for {sid[:8]}: {4000 * w} B, {w} window(s), ~{1.6 * w:.1f} credits (configured).",
            "export": "".join(json.dumps(r) + "\n" for r in sc["records"]),
            "export-active": "".join(json.dumps(r) + "\n" for r in sc["records"] if r.get("status") == "active"),
        }
        d = self.stub_dir / sid
        for f in d.glob("*.out"):
            f.unlink()
        for f in list(d.glob("*.err")) + list(d.glob("*.rc")):
            f.unlink()
        for action, text in answers.items():
            fail = sc.get(action.split("-")[0] + "_fail")
            if fail:
                K.write(d / f"{action}.err", fail + "\n")
                K.write(d / f"{action}.rc", "1")
            elif text:
                K.write(d / f"{action}.out", text.rstrip("\n") + "\n")

    def calls(self, prefix="harvest"):
        p = self.stub_dir / "calls.log"
        lines = p.read_text().splitlines() if p.exists() else []
        return [l for l in lines if l.startswith(prefix)]

    def runs(self):
        return [c for c in self.calls() if c.startswith("harvest --session")]

    def hv(self, sid=SID1):
        return (self.local().get("harvest") or {}).get(sid)

    def set_hv(self, sid=SID1, **kw):
        self.set_local(harvest={sid: {"seat": "blueprint", **kw}})

    def seat_items(self, seat):
        return K.read_jsonl(self.team / "seats" / seat / "knowledge.jsonl")

    def by_h(self, seat):
        return {next(t[2:] for t in it["tags"] if t.startswith("h:")): it for it in self.seat_items(seat)}

    # ---------- no capsule / no threads ----------
    def test_no_capsule_cli_gives_a_clear_message(self):
        env = K.base_env(self.home)
        msg = "capsule is not installed: linked threads are not harvested by capsule"
        self.assertIn(msg, self.ok("harvest", "status", env=env).stdout)  # a normal state, not an error
        for action in ("start", "import"):
            with self.subTest(action):
                self.fails(msg, "harvest", action, env=env)

    def test_pi_host_takes_the_no_capsule_path_without_running_capsule(self):
        self.set_host("pi")  # capsule is installed (the stub), but harvest is Copilot-only in v1
        msg = "capsule harvest is Copilot-only in v1"
        r = self.ok("harvest", "status")
        self.assertIn(msg, r.stdout)
        self.assertIn("`team.py transcript <id>`", r.stdout)
        for action in ("start", "import"):
            with self.subTest(action):
                self.fails(msg, "harvest", action)
        self.assertEqual(self.calls(""), [])  # capsule was never run, not even `version`
        self.assertIsNone(self.hv())

    def test_no_linked_threads(self):
        self.set_local(sources={})
        self.assertIn("no linked source threads in team.local.json", self.ok("harvest", "start").stdout)
        self.assertEqual(self.calls(), [])

    def test_thread_linked_to_several_seats_is_handled_once(self):
        self.set_local(sources={"blueprint": [SID1], "helpbot": [SID1, SID2]})
        r = self.ok("harvest", "status")
        self.assertIn(f"{SID1[:8]}: also linked to helpbot; imported once, into blueprint (routing covers helpbot)",
                      r.stdout)
        self.assertIn(f"{SID1[:8]} (blueprint): done · ", r.stdout)
        self.assertIn(f"{SID2[:8]} (helpbot): done · ", r.stdout)
        self.assertEqual(self.calls(), [f"harvest status --session {SID1} --json", f"harvest status --session {SID2} --json"])
        self.assertEqual(self.hv(SID1), {"seat": "blueprint", "state": "done"})
        r = self.ok("harvest", "import", "--session", SID1[:8])
        self.assertIn("4 new item(s)", r.stdout)
        self.assertEqual(self.calls("harvest export"), [f"harvest export --session {SID1} --all"])

    def test_writeback_keeps_concurrent_changes(self):
        self.set_local(sources={"blueprint": [SID1], "helpbot": [SID2]}, harvest={SID2: {"seat": "helpbot", "state": "done"}})
        concurrent = dict(self.local(), harvest={SID2: {"seat": "helpbot", "state": "imported", "items": 3}},
                          seats={"ops": SID2}, context_project_id="proj-9")
        src = K.write(self.stub_dir / "concurrent.json", json.dumps(concurrent))
        # another writer rewrites team.local.json while team.py waits on capsule
        K.write(self.stub_dir / SID1 / "status.hook", f'cp "{src}" "{self.team / "team.local.json"}"\n')
        self.ok("harvest", "status", "--session", SID1[:8])
        loc = self.local()
        self.assertEqual(loc["harvest"][SID2], {"seat": "helpbot", "state": "imported", "items": 3}, "not reverted")
        self.assertEqual((loc["seats"], loc["context_project_id"]), ({"ops": SID2}, "proj-9"))
        self.assertEqual(loc["harvest"][SID1], {"seat": "blueprint", "state": "done"})

    # ---------- status ----------
    def test_status_maps_capsule_json(self):
        cases = [
            ("running", status("running", running=True), "running"),
            ("stale lock", status("interrupted", stale=True), "failed"),
            ("stale lock wins over complete", status("complete", stale=True), "failed"),
            ("interrupted", status("interrupted"), "failed"),
            ("failed", status("failed", error="delta: boom"), "failed"),
            ("rejected", status("rejected", error="possible secret"), "failed"),
            ("paused", status("paused"), "paused"),
            ("complete", status("complete"), "done"),
            ("never run", status(None, through=None, active=0, total=0), "pending"),
            ("records but no run record", status(None), "done"),
        ]
        mod, calls = self.load_team_module(), []

        def answer(rc, out, err=""):
            def fake(*args, stdout=None):
                calls.append(args)
                return subprocess.CompletedProcess(["bash", "capsule", *args], rc, stdout=out, stderr=err)
            return fake

        for name, st, want in cases:
            with self.subTest(name), mock.patch.object(mod, "capsule", answer(0, "noise\n" + json.dumps(st) + "\n")):
                self.assertEqual(mod.harvest_status(SID1), (want, st))
        self.assertEqual(set(calls), {("harvest", "status", "--session", SID1, "--json")})
        for name, fake, err in (("exit 1", answer(1, "", "capsule: no session 'zz'\n"), "capsule: no session 'zz'"),
                                ("capsule 0.19 text", answer(0, "harvest:    4 active / 5 records\n"), "harvest:    4 active / 5 records"),
                                ("silent failure", answer(1, ""), "harvest status failed")):
            with self.subTest(name), mock.patch.object(mod, "capsule", fake):
                self.assertEqual(mod.harvest_status(SID1), ("failed", {"error": err}))

    def test_status_line(self):
        self.scenario(status=status("failed", through=None, active=0, total=0, error="delta: no transcript"))
        self.assertEqual(self.ok("harvest", "status").stdout,
                         f"{SID1[:8]} (blueprint): failed · 0 active / 0 records, through none · last run failed: delta: no transcript\n")
        self.scenario(status=status("complete"))
        self.assertEqual(self.ok("harvest", "status").stdout,
                         f"{SID1[:8]} (blueprint): done · 4 active / 5 records, through {T1} · last run complete\n")

    def test_status_failure_or_text_output_is_failed(self):
        self.scenario(status_fail="capsule: no session 'a1b2c3d4'")
        r = self.ok("harvest", "status")
        self.assertIn(f"{SID1[:8]} (blueprint): failed · ? active / ? records, through none · capsule: no session", r.stdout)
        self.assertEqual(self.hv()["state"], "failed")
        # capsule 0.19 ignores --json on status and prints text: not a status, so failed (needs capsule 0.20)
        self.scenario(status_fail=None, status_text="harvest:    4 active / 5 records\nlast:       [t] harvest complete")
        r = self.ok("harvest", "status")
        self.assertIn(f"{SID1[:8]} (blueprint): failed · ", r.stdout)
        self.assertIn("harvest complete", r.stdout)

    def test_status_keeps_imported_until_the_harvest_moves_on(self):
        self.set_hv(state="imported", imported_through=T1, items=4)
        self.assertIn(f"{SID1[:8]} (blueprint): imported · ", self.ok("harvest", "status").stdout)
        self.scenario(status=status(through=T2))
        self.assertIn(f"{SID1[:8]} (blueprint): done · ", self.ok("harvest", "status").stdout)
        self.assertEqual(self.hv()["state"], "done")

    # ---------- start ----------
    def test_start_runs_only_when_estimate_has_windows(self):
        self.set_local(sources={"blueprint": [SID1], "helpbot": [SID2]})
        self.scenario(SID1, status=status(None, through=None, active=0, total=0), windows=2)
        self.scenario(SID2, windows=0)
        r = self.ok("harvest", "start", "--model", "gpt-cheap")
        self.assertIn(f"{SID1[:8]} (blueprint): harvest started for {SID1[:8]}", r.stdout)
        self.assertIn(f"{SID2[:8]} (helpbot): up to date, nothing new to harvest (done)", r.stdout)
        self.assertEqual(self.hv(SID1), {"seat": "blueprint", "state": "running"})
        self.assertEqual(self.hv(SID2), {"seat": "helpbot", "state": "done"})
        self.assertEqual(self.calls(), [
            f"harvest status --session {SID1} --json", f"harvest estimate --session {SID1} --json --model gpt-cheap",
            f"harvest --session {SID1} --model gpt-cheap",
            f"harvest status --session {SID2} --json", f"harvest estimate --session {SID2} --json --model gpt-cheap"])
        self.assertEqual(self.local()["sources"], {"blueprint": [SID1], "helpbot": [SID2]})

    def test_running_thread_is_not_restarted(self):
        self.scenario(status=status("running", running=True), windows=3)
        r = self.ok("harvest", "start")
        self.assertIn(f"{SID1[:8]} (blueprint): running, not restarted", r.stdout)
        self.assertEqual(self.calls(), [f"harvest status --session {SID1} --json"], "no estimate, no run")
        self.assertEqual(self.hv()["state"], "running")

    def test_new_turns_rerun_a_done_or_imported_thread(self):
        self.set_hv(state="imported", imported_through=T1, items=4)
        r = self.ok("harvest", "start")
        self.assertIn(f"{SID1[:8]} (blueprint): up to date, nothing new to harvest (imported)", r.stdout)
        self.assertEqual(self.hv()["state"], "imported")
        self.assertEqual(self.runs(), [])
        self.scenario(windows=1)
        r = self.ok("harvest", "start")
        self.assertIn(f"{SID1[:8]} (blueprint): harvest started for {SID1[:8]}", r.stdout)
        self.assertEqual(self.runs(), [f"harvest --session {SID1}"])
        self.assertEqual(self.hv()["state"], "running")
        self.assertEqual(self.hv()["imported_through"], T1, "import bookkeeping kept")

    def test_start_failures(self):
        self.set_local(sources={"blueprint": [SID1], "helpbot": [SID2]})
        self.scenario(SID1, estimate_fail="capsule: harvest: unknown option 'estimate'")
        self.scenario(SID2, windows=1, run_fail="capsule: could not read the thread's transcript")
        r = self.ok("harvest", "start")
        self.assertIn(f"{SID1[:8]} (blueprint): cannot estimate (no transcript here, or capsule < 0.19)", r.stdout)
        self.assertIn(f"{SID2[:8]} (helpbot): capsule: could not read the thread's transcript", r.stdout)
        self.assertEqual((self.hv(SID1)["state"], self.hv(SID2)["state"]), ("failed", "failed"))
        self.assertEqual(self.runs(), [f"harvest --session {SID2}"])
        self.scenario(SID2, run="nothing", run_fail=None)
        r = self.ok("harvest", "start", "--session", SID2[:4])
        self.assertIn(f"{SID2[:8]} (helpbot): nothing new to harvest", r.stdout)
        self.assertNotIn(SID1[:8], r.stdout, "--session prefix filters threads")
        self.assertEqual(self.hv(SID2)["state"], "done")

    # ---------- import ----------
    def test_import_routes_items_and_marks_imported(self):
        r = self.ok("harvest", "import")
        self.assertIn("4 new item(s) -> access 1, blueprint 2, helpbot 1; 0 walk-back(s)", r.stdout)
        self.assertIn("'obsolete-new': 1", r.stdout, "export is always --all; a never-imported obsolete record is dropped")
        self.assertEqual(self.hv(), {"seat": "blueprint", "state": "imported", "items": 4, "imported_through": T1,
                                     "imported_at": self.today})
        self.assertEqual([it["kind"] for it in self.seat_items("access")], ["secret_ref"])
        self.assertEqual([it["kind"] for it in self.seat_items("helpbot")], ["contact"])
        self.assertEqual(sorted(it["kind"] for it in self.seat_items("blueprint")), ["decision", "fact"])
        self.assertEqual(self.calls("harvest export"), [f"harvest export --session {SID1} --all"])
        before = {s: self.seat_items(s) for s in ("access", "blueprint", "helpbot")}
        r = self.ok("harvest", "import")
        self.assertIn(f"{SID1[:8]} (blueprint): already imported through {T1} (4 items); --force to re-run", r.stdout)
        self.assertEqual(len(self.calls("harvest export")), 1)
        r = self.ok("harvest", "import", "--force")
        self.assertIn("0 new item(s)", r.stdout)
        self.assertEqual({s: self.seat_items(s) for s in before}, before)
        self.assertEqual((self.hv()["state"], self.hv()["items"]), ("imported", 4))
        self.assertIn(f"{SID1[:8]} (blueprint): imported · ", self.ok("harvest", "status").stdout)

    def test_reimport_after_the_harvest_moved_on_adds_new_items_and_walk_backs(self):
        self.ok("harvest", "import")
        port = self.by_h("blueprint")["h-port"]
        later = walked_back(walked_back(ACTIVE, "h-port", superseded_by="h-port2", obsolete_reason="moved again"),
                            "h-plain", obsolete_reason="deploy day changed")
        later.append({"id": "h-port2", "kind": "fact", "statement": "bp-api listens on 9443.", "status": "active",
                      "confidence": "observed", "citations": TURN})
        self.scenario(status=status(through=T2, active=3, total=6), records=later + [OBSOLETE])
        r = self.ok("harvest", "import")
        self.assertIn("1 new item(s) -> blueprint 1; 2 walk-back(s)", r.stdout)
        self.assertIn(f"{SID1[:8]}: 2 correction(s) from walk-backs: 1 superseded, 1 retired", r.stdout)
        bp = self.by_h("blueprint")
        self.assertEqual((bp["h-port"]["status"], bp["h-port"]["superseded_by"]), ("superseded", bp["h-port2"]["id"]))
        self.assertEqual(bp["h-port"]["id"], port["id"])
        self.assertEqual(bp["h-port2"]["supersedes"], port["id"])
        plain = bp["h-plain"]
        self.assertEqual((plain["status"], plain["retire_reason"], plain["retired_at"]),
                         ("retired", "deploy day changed [harvest h-plain, obsolete since 2026-10-02]", "2026-10-02"))
        self.assertEqual((self.hv()["items"], self.hv()["imported_through"]), (5, T2))
        self.assertIn(f"already imported through {T2} (5 items)", self.ok("harvest", "import").stdout)
        self.assertEqual(len(self.calls("harvest export")), 2)

    def test_import_all_keeps_never_imported_obsolete_records(self):
        r = self.ok("harvest", "import", "--all")
        self.assertIn("5 new item(s)", r.stdout)
        self.assertEqual(self.calls("harvest export"), [f"harvest export --session {SID1} --all"])
        bp = self.by_h("blueprint")
        self.assertEqual((bp["h-oldport"]["status"], bp["h-oldport"]["superseded_by"]), ("superseded", bp["h-port"]["id"]))
        self.assertEqual(self.hv()["items"], 5)

    def test_import_refuses_running_unless_forced(self):
        self.scenario(status=status("running", running=True, through=T1))
        r = self.ok("harvest", "import")
        self.assertIn(f"{SID1[:8]} (blueprint): harvest running; import after it finishes (or --force", r.stdout)
        self.assertEqual(self.hv()["state"], "running")
        self.assertEqual(self.calls("harvest export"), [])
        self.assertFalse((self.team / "seats" / "blueprint" / "knowledge.jsonl").exists())
        r = self.ok("harvest", "import", "--force")
        self.assertIn("4 new item(s)", r.stdout)
        self.assertEqual((self.hv()["state"], self.hv()["imported_through"]), ("imported", T1))

    def test_import_refuses_other_unfinished_states_unless_forced(self):
        for name, st in (("paused", status("paused")), ("failed", status("interrupted")),
                         ("pending", status(None, through=None, active=0, total=0))):
            with self.subTest(name):
                self.scenario(status=st)
                r = self.ok("harvest", "import")
                self.assertIn(f"harvest {name}; import after it finishes (or --force", r.stdout)
                self.assertEqual(self.hv()["state"], name)
        self.assertEqual(self.calls("harvest export"), [])
        self.scenario(status=status("paused"))
        self.assertIn("4 new item(s)", self.ok("harvest", "import", "--force").stdout)
        self.assertEqual(self.hv()["state"], "imported")

    def test_export_failure_marks_failed(self):
        self.scenario(export_fail="capsule: no session 'a1b2c3d4'")
        r = self.ok("harvest", "import")
        self.assertIn(f"{SID1[:8]} (blueprint): export failed: capsule: no session", r.stdout)
        self.assertEqual(self.hv()["state"], "failed")

    def test_conversion_failure_marks_failed(self):
        bad = dict(ACTIVE[3], detail="token ghp_" + "Zx9q" * 10)
        self.scenario(records=ACTIVE[:3] + [bad])
        r = self.ok("harvest", "import")
        self.assertIn("POSSIBLE SECRET", r.stderr)
        self.assertEqual(self.hv()["state"], "failed")
        self.assertEqual([self.seat_items(s) for s in ("access", "blueprint", "helpbot")], [[], [], []])


class ClaudeMembers(TeamTest):
    """host = "claude": team.local.json members.<m>, the writer verbs and readers (design §5, §7.1)."""

    SID3 = "c3d4e5f6-3333-4333-8333-333333333333"
    WS = "6F9B1C2D-3E4F-4A5B-8C6D-7E8F9A0B1C2D"  # cmux prints uppercase UUIDs
    T1, T2 = "2026-11-27T21:40:00Z", "2026-11-28T09:15:00Z"

    def setUp(self):
        super().setUp()
        self.set_host("claude")
        self.set_local(paths={"context_root": str(self.root)})

    def staff(self, member, sid, *extra):
        return json.loads(self.ok("staff", member, "--session", sid, *extra, "--json").stdout)

    def member(self, *args):
        return json.loads(self.ok("member", *args, "--json").stdout)

    def test_first_staff_records_the_member_beside_its_mirror(self):
        out = self.staff("blueprint", SID2, "--job", "a1b2c3d4", "--launched-at", self.T1)
        rec = {"name": "acme:blueprint", "session_id": SID2, "job_id": "a1b2c3d4", "launched_at": self.T1,
               "generation": 1, "previous_sessions": [], "cmux_workspace_id": None, "in_team": True}
        self.assertEqual(out, {"member": "blueprint", "session": SID2, "previous": None, "changed": True, "record": rec})
        loc = self.local()
        self.assertEqual(loc["seats"], {"blueprint": SID2})  # the mirror every older reader uses
        self.assertEqual(loc["members"]["blueprint"], {k: v for k, v in rec.items()
                                                       if k not in ("previous_sessions", "cmux_workspace_id", "in_team")})
        out = self.staff("blueprint", SID2, "--job", "b2c3d4e5", "--launched-at", self.T2)  # a retry: same session
        self.assertEqual((out["changed"], out["record"]["job_id"], out["record"]["generation"]), (False, "b2c3d4e5", 1))
        self.staff("supervisor", SUP, "--job", "c3d4e5f6", "--launched-at", self.T1)
        self.assertEqual((self.local()["supervisor"], self.member("supervisor")["name"]), (SUP, "acme:supervisor"))
        self.assertIn("generation 1", self.ok("staff", "supervisor", "--session", SUP).stdout)

    def test_reseat_starts_a_generation_and_keeps_the_old_session(self):
        self.staff("blueprint", SID2, "--job", "a1b2c3d4", "--launched-at", self.T1)
        self.fails("blueprint already has session", "staff", "blueprint", "--session", self.SID3)
        self.fails("--reseat needs --job and --launched-at", "staff", "blueprint", "--session", self.SID3, "--reseat")
        env = dict(self.env, TEAM_NOW="2026-11-28T09:00:00Z")
        r = self.ok("staff", "blueprint", "--session", self.SID3, "--job", "d4e5f6a7", "--launched-at", self.T2,
                    "--reseat", "--json", env=env)
        rec = json.loads(r.stdout)["record"]
        self.assertEqual((rec["session_id"], rec["job_id"], rec["launched_at"], rec["generation"]),
                         (self.SID3, "d4e5f6a7", self.T2, 2))
        self.assertEqual(rec["previous_sessions"], [{"session_id": SID2, "generation": 1, "until": "2026-11-28T09:00:00Z"}])
        self.assertEqual(self.local()["seats"]["blueprint"], self.SID3)
        self.fails("is an earlier generation of 'blueprint'", "staff", "blueprint", "--session", SID2, "--job",
                   "a1b2c3d4", "--launched-at", self.T1, "--reseat")
        self.fails("is already a session of 'blueprint'", "staff", "helpbot", "--session", SID2)  # an old one too
        self.fails("has no session to reseat", "staff", "helpbot", "--session", SUP, "--job", "e5f6a7b8",
                   "--launched-at", self.T1, "--reseat")

    def test_replace_repairs_without_a_new_generation(self):
        self.staff("blueprint", SID2, "--job", "a1b2c3d4", "--launched-at", self.T1)
        rec = self.staff("blueprint", self.SID3, "--replace")["record"]
        # the replaced session did the member's work: it stays listed (same generation) so metrics still count it
        prev = rec["previous_sessions"]
        self.assertRegex(prev[0].pop("until"), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual((rec["session_id"], rec["generation"], rec["job_id"], rec["launched_at"], prev),
                         (self.SID3, 1, None, None, [{"session_id": SID2, "generation": 1, "replaced": True}]))
        self.ok("check")
        self.fails("not both", "staff", "blueprint", "--session", SID2, "--replace", "--reseat", "--job", "a1b2c3d4",
                   "--launched-at", self.T1)
        back = self.staff("blueprint", SID2, "--replace")["record"]  # the first repair adopted the wrong copy
        self.assertEqual((back["session_id"], back["generation"]), (SID2, 1))
        self.assertEqual([(p["session_id"], p["generation"], p.get("replaced")) for p in back["previous_sessions"]],
                         [(self.SID3, 1, True)])
        self.ok("check")

    def test_no_two_members_share_a_session_or_a_job(self):
        self.staff("blueprint", SID2, "--job", "a1b2c3d4", "--launched-at", self.T1)
        self.fails("is already a session of 'blueprint'", "staff", "helpbot", "--session", SID2)
        self.fails("job a1b2c3d4 is already the job of 'blueprint'", "staff", "helpbot", "--session", self.SID3,
                   "--job", "a1b2c3d4", "--launched-at", self.T1)
        self.assertNotIn("helpbot", self.local()["seats"])

    def test_bad_values_are_refused_and_nothing_is_written(self):
        before = (self.team / "team.local.json").read_text()
        for args, msg in ((("--job", "A1B2C3D4"), "--job must be the 8 hex digits"),
                          (("--job", "a1b2c3d4\n"), "--job must be the 8 hex digits"),
                          (("--launched-at", "2026-11-27 21:40"), "--launched-at must be a UTC time"),
                          (("--launched-at", "2026-13-40T99:00:00Z"), "--launched-at must be a UTC time")):
            with self.subTest(args=args):
                self.fails(msg, "staff", "blueprint", "--session", SID2, *args)
        self.assertEqual((self.team / "team.local.json").read_text(), before)

    def test_claude_verbs_are_refused_on_other_hosts(self):
        for host in ("copilot", "pi"):
            with self.subTest(host=host):
                toml = (self.team / "team.toml").read_text()
                K.write(self.team / "team.toml", re.sub(r'host = "\w+"', f'host = "{host}"', toml, count=1))
                self.fails('--job, --launched-at and --reseat are for a team with host = "claude"',
                           "staff", "blueprint", "--session", SID2, "--job", "a1b2c3d4")
                self.fails('member is for a team with host = "claude"', "member", "--json")
                self.fails('claude_team_plugin is for a team with host = "claude"', "paths", "--set",
                           f"claude_team_plugin={self.root}")
        self.assertNotIn("members", self.local())

    def test_member_reads_a_mirror_only_team_and_cmux_sets_only_its_fields(self):
        self.set_local(seats={"blueprint": SID2})  # recorded before members existed
        view = self.member("blueprint")
        self.assertEqual({k: view[k] for k in ("name", "session_id", "job_id", "generation", "in_team")},
                         {"name": "acme:blueprint", "session_id": SID2, "job_id": None, "generation": 1, "in_team": True})
        self.assertIn("members.blueprint is missing", self.ok("check").stdout)
        unstaffed = self.member("helpbot")
        self.assertEqual((unstaffed["name"], unstaffed["session_id"], unstaffed["generation"]), ("acme:helpbot", None, None))
        self.member("blueprint", "--set", f"cmux_workspace_id={self.WS}")
        self.assertEqual(self.local()["members"]["blueprint"],
                         {"name": "acme:blueprint", "session_id": SID2, "generation": 1, "cmux_workspace_id": self.WS})
        self.fails("session_id is written by team.py staff --session", "member", "blueprint", "--set", f"session_id={SID2}")
        self.fails("sets only cmux_workspace_id", "member", "blueprint", "--set", "colour=teal")
        self.fails("cmux_workspace_id must be a UUID", "member", "blueprint", "--set", "cmux_workspace_id=workspace:2")
        self.fails("unknown member 'nope'", "member", "nope", "--set", f"cmux_workspace_id={self.WS}")
        self.fails("sets only group_id", "member", "--team", "--set", f"cmux_workspace_id={self.WS}")
        self.assertEqual(self.member("--team", "--set", f"group_id={self.WS}"), {"cmux": {"group_id": self.WS}})
        self.member("blueprint", "--unset", "cmux_workspace_id")
        self.assertNotIn("cmux_workspace_id", self.local()["members"]["blueprint"])
        loc = self.local()
        loc["members"]["retired-seat"] = {"name": "acme:retired-seat", "session_id": self.SID3, "generation": 1}
        K.write(self.team / "team.local.json", json.dumps(loc))
        every = self.member()
        self.assertEqual(every["version"], 1)
        self.assertEqual(every["cmux"], {"group_id": self.WS})
        self.assertEqual(list(every["members"])[:2], ["supervisor", "blueprint"])
        self.assertFalse(every["members"]["retired-seat"]["in_team"])  # its jobs still match runtime's orphan rule
        self.assertTrue(every["members"]["helpbot"]["in_team"])

    def test_check_reports_member_problems(self):
        self.staff("blueprint", SID2, "--job", "a1b2c3d4", "--launched-at", self.T1)
        self.assertIn("check: 0 error(s)", self.ok("check").stdout)
        loc = self.local()
        loc["seats"]["blueprint"] = self.SID3  # the mirror drifted from the record
        loc["seats"]["helpbot"] = [SUP]  # a Pi-style list
        loc["members"]["blueprint"]["job_id"] = "nothex!!"
        loc["members"]["blueprint"]["colour"] = "teal"
        K.write(self.team / "team.local.json", json.dumps(loc))
        out = self.fails("check:", "check").stdout
        for want in (f"members.blueprint.session_id '{SID2}' doesn't match the mirror '{self.SID3}'",
                     "seats.helpbot: a claude member has one session id, not a list",
                     "members.blueprint.job_id: 'nothex!!' is not valid",
                     "members.blueprint: unknown key(s) ['colour']"):
            self.assertIn(want, out)

    def test_paths_set_records_a_dev_plugin_and_paths_json_reports_it(self):
        plugin = self.root.parent / "claude-team-dev"
        K.write(plugin / "bin" / "team", "#!/usr/bin/env python3\n")
        self.assertEqual(json.loads(self.ok("paths", "--json").stdout)["claude_team_plugin"],
                         {"root": None, "source": "none", "enabled": None})
        self.fails("has no bin/team", "paths", "--set", f"claude_team_plugin={self.root}")
        self.fails("paths --set/--unset takes claude_team_plugin", "paths", "--set", "worktree_root=/tmp")
        m = json.loads(self.ok("paths", "--set", f"claude_team_plugin={plugin}", "--json").stdout)
        self.assertEqual(m["claude_team_plugin"], {"root": str(plugin.resolve()), "source": "paths", "enabled": None})
        self.assertEqual(self.local()["paths"]["claude_team_plugin"], str(plugin.resolve()))
        self.assertIn("(paths, enabled n/a)", self.ok("paths").stdout)
        self.ok("paths", "--unset", "claude_team_plugin")
        self.assertNotIn("claude_team_plugin", self.local()["paths"])

    def test_a_mirror_only_seat_holds_its_session(self):
        self.set_local(seats={"blueprint": SID2})  # staffed before members existed
        self.fails("is already a session of 'blueprint'", "staff", "helpbot", "--session", SID2)
        self.fails("group_id must be a UUID", "member", "--team", "--set", "group_id=workspace_group:1")

    def test_malformed_members_stop_cleanly(self):
        for members, msg in (("oops", "team.local.json members must be an object"),
                             ({"blueprint": "oops"}, "team.local.json members.blueprint must be an object"),
                             ({"blueprint": {"session_id": SID2, "previous_sessions": {"x": 1}}},
                              "members.blueprint.previous_sessions must be a list")):
            with self.subTest(members=members):
                self.set_local(members=members)
                for args in (("staff", "helpbot", "--session", self.SID3), ("member", "--json"),
                             ("member", "blueprint", "--set", f"cmux_workspace_id={self.WS}")):
                    r = self.fails(msg, *args)
                    self.assertNotIn("Traceback", r.stderr)

    def test_check_finds_sessions_shared_through_earlier_generations(self):
        self.staff("blueprint", SID2, "--job", "a1b2c3d4", "--launched-at", self.T1)
        self.staff("helpbot", self.SID3, "--job", "b2c3d4e5", "--launched-at", self.T1)
        loc = self.local()
        loc["members"]["helpbot"]["previous_sessions"] = [{"session_id": SID2, "generation": 1, "until": self.T1}]
        loc["members"]["blueprint"]["previous_sessions"] = [{"session_id": "nope"}]
        loc["cmux"] = {"group_id": "workspace_group:1"}
        K.write(self.team / "team.local.json", json.dumps(loc))
        out = self.fails("check:", "check").stdout
        for want in (f"members 'blueprint' and 'helpbot' share session {SID2}",
                     "members.blueprint.previous_sessions must be a list of {session_id, generation, until[, replaced]}",
                     "cmux.group_id: 'workspace_group:1' is not a UUID"):
            self.assertIn(want, out)

    def test_claude_table_is_checked(self):
        toml = (self.team / "team.toml").read_text()
        K.write(self.team / "team.toml", toml + '\n[claude]\nprovider_check = "bedrock"\nenv_pass = ["AWS_PROFILE", "HTTPS_PROXY"]\n'
                'permission_mode = "acceptEdits"\nfuture_key = 1\n')
        self.assertIn("check: 0 error(s)", self.ok("check").stdout)
        K.write(self.team / "team.toml", toml + '\n[claude]\nprovider_check = "openai"\nenv_pass = ["AWS PROFILE"]\n')
        out = self.fails("check:", "check").stdout
        self.assertIn("[claude].provider_check must be firstParty, bedrock or any", out)
        self.assertIn("[claude].env_pass must be a list of environment variable names", out)


class StatusJson(TeamTest):
    def test_status_json_gives_the_open_board_rows(self):
        self.ok("assign", "--type", "task", "--seat", "blueprint", "--summary", "Fix login", "--links", "PR #9")
        self.ok("assign", "--type", "consult", "--seat", "helpbot", "--summary", "Rate limits")
        self.ok("close", "A-003", "--status", "done: answered", "--knowledge", "unchanged: a quick query")
        out = json.loads(self.ok("status", "--json").stdout)
        self.assertEqual((out["version"], out["team"]), (1, "acme"))
        self.assertEqual([(r["id"], r["seat"], r["summary"], r["links"]) for r in out["assignments"]],
                         [("A-001", "supervisor", "Onboarding: import harvests, staff active seats, check", ""),
                          ("A-002", "blueprint", "Fix login", "PR #9")])
        self.assertEqual(set(out["assignments"][0]), {"id", "type", "seat", "summary", "status", "links"})
        every = json.loads(self.ok("status", "--json", "--all").stdout)["assignments"]
        self.assertEqual([r["id"] for r in every], ["A-001", "A-002", "A-003"])
        self.assertEqual(every[2]["status"], "done: answered")
        (self.team / "board.md").unlink()
        self.assertEqual(json.loads(self.ok("status", "--json").stdout)["assignments"], [])


class ClaudeTranscriptContext(TeamTest):
    """team.py transcript and context on a claude team (design §8)."""

    def setUp(self):
        super().setUp()
        self.set_host("claude")
        self.set_local(paths={"context_root": str(self.root)})
        K.claude_file(self.home, SID2, [K.claude_user("[team prompt: kickoff A-002]\nOnboarding"),
                                        K.claude_user("envelope", kind="peer", peer="acme:supervisor"),
                                        K.claude_assistant("on it", "m1", at="2026-11-28T10:00:05Z", inp=4,
                                                           read=120_000, write=3_000),
                                        {"type": "custom-title", "customTitle": "acme:blueprint"}])
        self.ok("staff", "blueprint", "--session", SID2)

    def test_transcript_reads_a_claude_session_by_id(self):
        out = json.loads(self.ok("transcript", SID2, "--json").stdout)
        self.assertEqual((out["host"], out["name"], out["cwd"]), ("claude", "acme:blueprint", "/work/acme"))
        self.assertEqual([t["role"] for t in out["turns"]], ["team", "peer:acme:supervisor", "assistant"])
        self.fails("no Claude Code session", "transcript", SID1)

    def test_context_shows_size_cache_and_compactions(self):
        env = dict(self.env, TEAM_NOW="2026-11-28T10:03:00Z")
        rows = {r["name"]: r for r in json.loads(self.ok("context", "--json", env=env).stdout)["sessions"]}
        bp = rows["blueprint"]
        self.assertEqual((bp["tokens"], bp["warm"], bp["idle_min"], bp["compactions"], bp["cold_call_tokens"]),
                         (123_004, True, 3, 0, None))
        env = dict(self.env, TEAM_NOW="2026-11-28T10:30:00Z")
        bp = {r["name"]: r for r in json.loads(self.ok("context", "--json", env=env).stdout)["sessions"]}["blueprint"]
        self.assertEqual((bp["warm"], bp["cold_call_tokens"]), (False, 123_004))
        self.assertIn("cold, next call writes ~123k tokens", self.ok("context", env=env).stdout)
        self.assertEqual(bp["ttl_s"], 300)  # no cache tier recorded: the old 5-minute default

    def test_one_hour_cache_seat_idle_20_minutes_is_warm(self):
        K.claude_file(self.home, SID2, [K.claude_user("work"),
                                        K.claude_assistant("done", "m1", at="2026-11-28T10:00:05Z", inp=4,
                                                           read=120_000, write=3_000, ttl="1h")])
        rows = lambda now: {r["name"]: r for r in json.loads(self.ok(
            "context", "--json", env=dict(self.env, TEAM_NOW=now)).stdout)["sessions"]}
        bp = rows("2026-11-28T10:20:05Z")["blueprint"]
        self.assertEqual((bp["idle_min"], bp["warm"], bp["ttl_s"], bp["cold_call_tokens"]), (20, True, 3300, None))
        bp = rows("2026-11-28T10:56:05Z")["blueprint"]  # past 55 minutes: cold
        self.assertEqual((bp["warm"], bp["cold_call_tokens"]), (False, 123_004))
        out = self.ok("context", env=dict(self.env, TEAM_NOW="2026-11-28T10:20:05Z")).stdout
        self.assertIn("idle 20m  warm", out)

    def test_contract_a16_vectors(self):
        """runtime--core A16, the same vectors as runtime's lifecycle: 1h 20 min warm / 56 min cold; 5m 3 min warm /
        5 min cold; both tiers in one entry = 1h; no tiered entry = 300 s. Timed from the last answer: a read-only
        turn after the write refreshes the cache."""
        def warm(entry, idle_s, extra=()):
            K.claude_file(self.home, SID2, [K.claude_user("work"), entry, *extra])
            last = datetime.fromisoformat((extra[-1] if extra else entry)["timestamp"].replace("Z", "+00:00"))
            now = (last + timedelta(seconds=idle_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
            bp = {r["name"]: r for r in json.loads(self.ok("context", "--json", env=dict(self.env, TEAM_NOW=now)).stdout)[
                "sessions"]}["blueprint"]
            return bp["warm"], bp["ttl_s"]
        a = lambda ttl=None, **kw: K.claude_assistant("x", "m1", at="2026-11-28T10:00:00Z", ttl=ttl, **kw)
        self.assertEqual(warm(a("1h"), 20 * 60), (True, 3300))
        self.assertEqual(warm(a("1h"), 56 * 60), (False, 3300))
        self.assertEqual(warm(a("5m"), 3 * 60), (True, 240))
        self.assertEqual(warm(a("5m"), 5 * 60), (False, 240))
        both = a(write=500)
        both["message"]["usage"]["cache_creation"] = {"ephemeral_1h_input_tokens": 300, "ephemeral_5m_input_tokens": 200}
        self.assertEqual(warm(both, 20 * 60), (True, 3300))
        self.assertEqual(warm(a(), 4 * 60), (True, 300))
        self.assertEqual(warm(a(), 6 * 60), (False, 300))
        reads = [K.claude_assistant("y", "m2", at="2026-11-28T10:40:00Z", write=0)]  # 40 min later, reads only
        self.assertEqual(warm(a("1h"), 20 * 60, reads), (True, 3300))  # 60 min after the write, 20 after the answer
        synthetic = [K.claude_assistant("No response requested.", "m3", at="2026-11-28T10:50:00Z", inp=0, out=0,
                                        read=0, write=0, model="<synthetic>")]  # no API call: neither tier nor timing
        K.claude_file(self.home, SID2, [K.claude_user("work"), a("1h"), *synthetic])
        bp = {r["name"]: r for r in json.loads(self.ok("context", "--json", env=dict(
            self.env, TEAM_NOW="2026-11-28T11:00:00Z")).stdout)["sessions"]}["blueprint"]
        self.assertEqual((bp["warm"], bp["ttl_s"], bp["at"]), (False, 3300, "2026-11-28T10:00:00Z"))


class KickoffSplit(TeamTest):
    """kickoff --split/--resume and the marker line (design §6, §7.5)."""

    def setUp(self):
        super().setUp()
        kick = self.team / "kickoff" / "seat.md"
        text = kick.read_text()
        i = text.index("{{#full}}") if "{{#full}}" in text else text.index("Onboarding")
        K.write(kick, text[:i] + "{{prompt_split}}\n" + text[i:])  # where a claude template splits
        self.seat_text = kick.read_text()

    def split(self, *args):
        return json.loads(self.ok("kickoff", "blueprint", "--assignment", "A-009", "--split", "--json", *args).stdout)

    def test_claude_split_puts_identity_and_footer_in_the_card_and_marks_the_prompt(self):
        self.set_host("claude")
        out = self.split()
        self.assertEqual(out["marker"], "[team prompt: kickoff A-009]")
        self.assertTrue(out["prompt"].startswith("[team prompt: kickoff A-009]\n"))
        self.assertIn("blueprint", out["card"])
        self.assertIn("(Team home: `", out["card"])  # the footer names the team home: identity, not onboarding
        self.assertNotIn("(Team home: `", out["prompt"])
        self.assertNotIn("\x00", out["card"] + out["prompt"])
        plain = self.ok("kickoff", "blueprint", "--assignment", "A-009").stdout
        self.assertTrue(plain.startswith("[team prompt: kickoff A-009]\n"))  # runtime's fallback still carries it
        self.assertNotIn("\x00", plain)

    def test_standing_rules_after_the_onboarding_go_back_into_the_card(self):
        self.set_host("claude")
        kick = self.team / "kickoff" / "supervisor.md"
        text = kick.read_text()
        i = text.index("Onboarding (")
        j = text.index("\nStanding rules:\n") + 1
        K.write(kick, text[:i] + "{{prompt_split}}\n" + text[i:j] + "{{prompt_end}}\n" + text[j:])
        out = json.loads(self.ok("kickoff", "supervisor", "--assignment", "A-001", "--split", "--json").stdout)
        self.assertIn("Standing rules:\n- Cost:", out["card"])
        self.assertNotIn("Standing rules:", out["prompt"])
        self.assertTrue(out["prompt"].startswith("[team prompt: kickoff A-001]\nOnboarding ("))
        plain = self.ok("kickoff", "supervisor", "--assignment", "A-001").stdout
        self.assertNotIn("\x00", plain)
        self.assertIn("Standing rules:", plain)

    def test_claude_kickoffs_name_linked_threads_by_full_id_for_transcript(self):
        self.set_host("claude")
        self.assertIn(f"`{SID1}`", self.ok("kickoff", "blueprint", "--assignment", "A-009").stdout)

    def test_resume_replaces_onboarding_with_the_reseat_steps(self):
        self.set_host("claude")
        out = self.split("--resume")
        self.assertTrue(out["prompt"].startswith("[team prompt: resume A-009]\nResume (assignment A-009)"))
        self.assertIn("the hand-off `.team/out/A-009-handoff-blueprint.md`", out["prompt"])
        self.assertIn("if they exist, your card", out["prompt"])
        self.assertEqual(out["card"], self.split()["card"])

    def test_other_hosts_are_unchanged(self):
        plain = self.ok("kickoff", "blueprint", "--assignment", "A-009").stdout
        self.assertFalse(plain.startswith("[team prompt:"))
        self.assertNotIn("\x00", plain)
        before = self.seat_text.replace("{{prompt_split}}\n", "")
        K.write(self.team / "kickoff" / "seat.md", before)
        self.assertEqual(self.ok("kickoff", "blueprint", "--assignment", "A-009").stdout, plain)
        out = self.split()
        self.assertEqual((out["card"], out["marker"]), ("", None))  # no split in a Copilot template: all prompt
        self.assertEqual(out["prompt"], plain)
        self.fails("kickoff --resume needs a kickoff template with a card/prompt split", "kickoff", "blueprint",
                   "--assignment", "A-009", "--resume")  # it would hand over the whole onboarding again

    def test_resume_is_for_seats_and_json_needs_split(self):
        self.set_host("claude")
        self.fails("kickoff --resume is for a seat", "kickoff", "supervisor", "--assignment", "A-009", "--resume")
        self.fails("kickoff --json needs --split", "kickoff", "blueprint", "--assignment", "A-009", "--json")
        kick = self.team / "kickoff" / "seat.md"  # a second split mark: no NUL ever reaches runtime's argv
        K.write(kick, kick.read_text() + "{{prompt_split}}\n")
        out = self.split()
        self.assertNotIn("\x00", out["card"] + out["prompt"])


class Owns(TeamTest):
    """`owns` globs, repo-root-relative: `*` stays in one directory, `**` spans any depth, a trailing `/` means the
    whole folder, and `!pattern` takes a path back out. The last pattern that matches a path decides (gitignore)."""

    def set_owns(self, **owns):
        blocks = (self.team / "team.toml").read_text().split("[[seat]]\n")
        for seat, pats in owns.items():
            i = next(i for i, b in enumerate(blocks) if f'name = "{seat}"\n' in b)
            lines = [l for l in blocks[i].splitlines() if not l.startswith("owns = ")]
            blocks[i] = "\n".join([*lines, "owns = " + json.dumps(pats)]) + "\n"
        K.write(self.team / "team.toml", "[[seat]]\n".join(blocks))

    def test_last_match_wins(self):
        m = self.load_team_module().owns_match
        pats = ["lib/**", "!lib/cmux.py", "!lib/vendor/", "lib/vendor/keep.py"]
        for path, want in (("lib/a.py", True), ("lib/x/y.py", True), ("lib/cmux.py", False),
                           ("lib/vendor/x.py", False), ("lib/vendor/keep.py", True), ("other/lib/a.py", False),
                           ("./lib/a.py", True)):
            with self.subTest(path=path):
                self.assertEqual(m(path, pats), want)
        self.assertTrue(m("a/b.py", ["a/*"]))
        self.assertFalse(m("a/b/c.py", ["a/*"]))  # `*` never crosses a `/`
        self.assertTrue(m("x/y/test_z.py", ["**/test_*.py"]))
        self.assertTrue(m("test_z.py", ["**/test_*.py"]))
        self.assertFalse(m("README.md", ["!README.md"]))  # an exclusion alone owns nothing
        self.assertTrue(m("README.md", ["./*"]))  # seatmap's root area
        self.assertFalse(m("lib/a.py", ["./*"]))
        self.assertTrue(m("lib/x.py", ["./lib/**"]))
        self.assertTrue(m("lib/x/y.py", ["lib"]))  # a glob-free path covers what is under it
        self.assertTrue(m("lib", ["lib"]))
        self.assertFalse(m("library.py", ["lib"]))
        self.assertFalse(m("lib/x/y.py", ["lib/*"]))  # `dir/*` stays the folder's own files
        self.assertFalse(m("docs/a.md", ["*.md"]))  # root-anchored, unlike .gitignore
        self.assertTrue(m("a.py", ["lib/**", 3, "a.py"]))  # a non-string entry is skipped (check reports it)

    def test_owner_verb_and_seat_check(self):
        names = list(self.load_team_module().seats())
        a, b = names[0], names[1]
        self.set_owns(**{a: ["lib/**", "!lib/cmux.py"], b: ["lib/cmux.py", "docs/"]})
        out = self.ok("owner", "lib/core.py", "lib/cmux.py", "docs/x.md", "nobody.txt").stdout
        self.assertIn(f"lib/core.py\t{a}", out)
        self.assertIn(f"lib/cmux.py\t{b}", out)
        self.assertIn(f"docs/x.md\t{b}", out)
        self.assertIn("nobody.txt\t-", out)
        self.ok("owner", "--seat", a, "lib/core.py")
        r = self.fails("outside", "owner", "--seat", a, "lib/core.py", "lib/cmux.py")
        self.assertIn("lib/cmux.py", r.stdout + r.stderr)
        self.assertNotIn("lib/core.py", (r.stdout + r.stderr).split("outside", 1)[1])
        j = json.loads(self.ok("owner", "--json", "lib/cmux.py").stdout)
        self.assertEqual(j, {"lib/cmux.py": [b]})
        r = self.tp("owner", "--seat", a, "--json", "lib/core.py", "lib/cmux.py")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout), {"seat": a, "owners": {"lib/core.py": [a], "lib/cmux.py": [b]},
                                                "outside": ["lib/cmux.py"]})
        r = self.tp("owner", "--seat", "nope", "x")
        self.assertEqual(r.returncode, 2)  # a usage error, not "outside"
        self.assertIn("unknown seat 'nope'", r.stderr)

    def test_check_flags_exclusions_that_exclude_nothing(self):
        a = list(self.load_team_module().seats())[0]
        self.set_owns(**{a: ["!lib/cmux.py", "lib/**", "!"]})
        K.write(self.team / "team.toml", (self.team / "team.toml").read_text().replace('"!"]', '"!", 3]'))
        out = self.tp("check").stdout
        self.assertIn(f"seat {a}: owns entry 3 must be a string (a glob)", out)
        self.assertIn(f"seat {a}: owns '!lib/cmux.py' comes before any pattern it could narrow", out)
        self.assertIn(f"seat {a}: owns '!' is empty", out)


if __name__ == "__main__":
    unittest.main()
