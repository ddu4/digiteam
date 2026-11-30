"""Contract test between capsule-mem (optional dependency) and capsule-team: the REAL capsule CLI harvests a synthetic
thread, and its `harvest export` output is imported by a scaffolded team's `.team/bin/capsule2kn.py`.

A fake HOME holds a synthetic Copilot transcript (.copilot/session-state/<sid>/events.jsonl) and a stub
`copilot` on PATH writes harvest ops (adds with subkinds, a due date, a detail, `service:` tags, and one
obsolete op); no LLM and no network. `bash plugins/capsule-mem/scripts/capsule-cli.sh harvest --session <sid>`
starts the run in the background (nohup); the test polls `harvest status --json` until it completes, then
checks the status contract (last_run.outcome, record counts, harvested_through), `harvest estimate --json`
keys, the `export` / `export --all` record fields, the import into seats (kinds, routing, due, as_of,
supersede) with a re-run adding 0, `team.py harvest status/start/import` driving the real CLI, and a
walk-back end to end: run 1 adds a record, import, new turns, `team.py harvest start` re-runs (estimate
windows > 0), run 2 obsoletes the record for a successor, and a plain `team.py harvest import` supersedes the
old kn item. Skipped when plugins/capsule-mem/scripts/capsule-cli.sh is missing.

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_capsule_contract.py' -v
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
import teamkit as K  # noqa: E402

CLI = K.CAPSULE_SCRIPTS / "capsule-cli.sh"
SID = "e5f6a7b8-4444-4444-8444-444444444444"
SID8 = SID[:8]
ALWAYS = {"id", "kind", "statement", "status", "confidence", "citations"}
WHEN_KNOWN = {"subkind", "detail", "due", "tags", "observed_at", "obsolete_since", "obsolete_reason", "superseded_by"}
ESTIMATE_KEYS = {"session", "pending_bytes", "windows", "model", "credits_per_window", "credits_estimate", "basis"}
STATUS_KEYS = {"records_active", "records_obsolete", "records_total", "harvested_through", "running", "stale_lock",
               "last_run"}
LAST_RUN_KEYS = {"started_at", "ended_at", "outcome", "model", "windows_committed", "added", "obsoleted", "skipped",
                 "error"}
DONE = {"complete", "paused", "failed", "rejected", "interrupted"}
WB_SID = "f7a8b9c0-5555-4555-8555-555555555555"
WB_TURNS = [[("user.message", "2026-09-23T08:00:00.000Z", "Where is the bp-api health check?"),
             ("assistant.message", "2026-09-23T08:00:30.000Z", "On /healthz.")],
            [("user.message", "2026-09-24T11:00:00.000Z", "We renamed it, right?"),
             ("assistant.message", "2026-09-24T11:00:30.000Z", "Yes: /livez since the upgrade; /healthz is gone.")]]

STUB_COPILOT = r'''#!/usr/bin/env python3
import json, os, re, sys
prompt = sys.argv[sys.argv.index("-p") + 1]
out = re.search(r"^WINDOW_OUT=(.*)$", prompt, re.M).group(1)
with open(re.search(r"^DELTA=(.*)$", prompt, re.M).group(1)) as f:
    delta = f.read()
stamps = re.findall(r"\*\*\[(\d{4}-\d{2}-\d{2}T[\d:]+)\]\*\*", delta)
first, last = "turn " + stamps[0], "turn " + stamps[-1]
index_path = re.search(r"^INDEX=(.*)$", prompt, re.M).group(1)
with open(index_path) as f:
    index = f.read()
session = os.path.basename(os.path.dirname(index_path))   # the run's dir is <capsule-home>/.harvest/<sid>


def add(rid, kind, statement, cites, **kw):
    return {"op": "add", "record": {"id": rid, "kind": kind, "statement": statement, "confidence": "observed",
                                    "citations": [{"ref": c} for c in cites], **kw}}


ops = [
    add("h-wb-health", "fact", "bp-api health check is on /healthz.", [first], tags=["service:bp-api"]),
] if session.startswith("f7a8b9c0") and "h-wb-health" not in index else [
    add("h-wb-health2", "fact", "bp-api health check moved to /livez.", [last], tags=["service:bp-api"]),
    {"op": "obsolete", "id": "h-wb-health", "since": last, "by": "h-wb-health2", "reason": "endpoint renamed"},
] if session.startswith("f7a8b9c0") else [
    add("h-deploy-cmd", "procedure_candidate", "Deploy bp-api with make deploy ENV=prod-east.", [first],
        subkind="command", tags=["service:bp-api"], confidence="verified"),
    add("h-cert", "fact", "TLS cert helpbot-tls lives in vault kv-helpbot; renew before expiry.", [first],
        subkind="secret_ref", due="2026-11-30", tags=["service:helpbot-api"]),
    add("h-oncall", "fact", "Helpbot oncall alias is helpbot-oncall.", [first], subkind="contact",
        tags=["service:helpbot-api"]),
    add("h-old-port", "fact", "bp-api listens on port 8080.", [first], tags=["service:bp-api"]),
    add("h-new-port", "fact", "bp-api listens on port 9090 since the migration.", [last], tags=["service:bp-api"],
        detail="Changed during the October migration; 8080 is closed at the load balancer."),
    add("h-renewal", "decision", "Renew the shared DNS zone delegation by year end.", [last, "OPS-321"],
        due="2026-12-01"),
    {"op": "obsolete", "id": "h-old-port", "since": last, "by": "h-new-port", "reason": "port changed"},
]
with open(out, "w") as f:
    for o in ops:
        f.write(json.dumps(o) + "\n")
print(f"{len(ops)} ops")
'''


def events(msgs):
    return "".join(json.dumps({"type": t, "timestamp": ts, "data": {"content": c}}) + "\n" for t, ts, c in msgs)


def transcript():
    msgs = [("user.message", "2026-09-21T15:00:00.000Z", "How do we deploy bp-api, and where is the helpbot cert?"),
            ("assistant.message", "2026-09-21T15:00:30.000Z", "make deploy; the cert is helpbot-tls in kv-helpbot."),
            ("user.message", "2026-09-22T09:10:00.000Z", "bp-api moved to port 9090; 8080 is gone."),
            ("assistant.message", "2026-09-22T09:10:30.000Z", "Noted. Also renew the DNS delegation by year end.")]
    return "".join(json.dumps({"type": t, "timestamp": ts, "data": {"content": c}}) + "\n" for t, ts, c in msgs)


@unittest.skipUnless(CLI.is_file(), f"capsule-mem plugin not present ({CLI})")
class CapsuleContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="capsule-contract-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.home = cls.tmp / "home"
        K.write(cls.home / ".copilot" / "session-state" / SID / "events.jsonl", transcript())
        stub_bin = cls.tmp / "bin"
        stub = K.write(stub_bin / "copilot", STUB_COPILOT)
        stub.chmod(0o755)
        cls.env = K.base_env(cls.home, PATH=f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                             CAPSULE_HOST="copilot", CAPSULE_DELTA_MAX_BYTES="8192")
        cls.env.pop("CAPSULE_CLI")
        r = cls.cli_cls("harvest", "--session", SID)
        if r.returncode or "harvest started" not in r.stdout:
            raise AssertionError(f"harvest did not start: {r.stdout}{r.stderr}")
        cls.status = cls.wait_done(SID)

    @classmethod
    def cli_cls(cls, *args):
        return K.run(["bash", CLI, *args], cls.env, timeout=60)

    @classmethod
    def status_json(cls, sid):
        r = cls.cli_cls("harvest", "status", "--session", sid, "--json")
        return json.loads(r.stdout) if r.returncode == 0 else {"error": r.stderr}

    @classmethod
    def wait_done(cls, sid, through=None, timeout=60):
        """Poll `harvest status --json` until the run ended (and, if given, reached `through`)."""
        end, st = time.time() + timeout, {}
        while time.time() < end:
            st = cls.status_json(sid)
            last = st.get("last_run") or {}
            if (not st.get("running") and last.get("outcome") in DONE
                    and (through is None or (st.get("harvested_through") or "").startswith(through))):
                if last["outcome"] != "complete":
                    raise AssertionError(f"harvest ended {last['outcome']}: {st}")
                return st
            time.sleep(0.2)
        raise AssertionError(f"harvest did not finish in {timeout}s: {st}")

    def cli(self, *args):
        r = self.cli_cls(*args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def export(self, *extra):
        return [json.loads(l) for l in self.cli("harvest", "export", "--session", SID, *extra).splitlines()]

    def test_status_contract(self):
        st = self.status_json(SID)
        self.assertTrue(STATUS_KEYS <= set(st), STATUS_KEYS - set(st))
        self.assertTrue(LAST_RUN_KEYS <= set(st["last_run"]), LAST_RUN_KEYS - set(st["last_run"]))
        self.assertEqual(st["last_run"]["outcome"], "complete")
        self.assertEqual((st["records_active"], st["records_obsolete"], st["records_total"]), (5, 1, 6))
        self.assertTrue(st["harvested_through"].startswith("2026-09-22T09:10:30"), st["harvested_through"])
        self.assertEqual((st["running"], st["stale_lock"]), (False, False))
        lr = st["last_run"]
        self.assertEqual((lr["added"], lr["obsoleted"], lr["skipped"], lr["error"]), (6, 1, 0, None))
        self.assertGreaterEqual(lr["windows_committed"], 1)
        self.assertTrue(lr["started_at"] <= lr["ended_at"])

    def test_estimate_json_keys(self):
        est = json.loads(self.cli("harvest", "estimate", "--session", SID, "--json"))
        self.assertTrue(ESTIMATE_KEYS <= set(est), ESTIMATE_KEYS - set(est))
        self.assertEqual(est["session"], SID)
        self.assertEqual((est["windows"], est["pending_bytes"]), (0, 0), "everything was harvested")
        self.assertIsInstance(est["credits_per_window"], (int, float))
        self.assertIsInstance(est["basis"], str)

    def test_export_contract(self):
        active, everything = self.export(), self.export("--all")
        self.assertEqual(sorted(r["id"] for r in active),
                         ["h-cert", "h-deploy-cmd", "h-new-port", "h-oncall", "h-renewal"])
        self.assertEqual(len(everything), 6)
        for r in everything:
            with self.subTest(r["id"]):
                self.assertTrue(ALWAYS <= set(r), ALWAYS - set(r))
                self.assertTrue(set(r) <= ALWAYS | WHEN_KNOWN, set(r) - ALWAYS - WHEN_KNOWN)
                self.assertIn(r["kind"], {"fact", "decision", "constraint", "procedure_candidate", "open_question"})
                self.assertIn(r["status"], {"active", "obsolete"})
                self.assertIn(r["confidence"], {"observed", "unverified", "verified"})
                self.assertTrue(r["citations"] and all({"type", "ref"} <= set(c) for c in r["citations"]))
                self.assertTrue(r["observed_at"].endswith("Z"))
        by = {r["id"]: r for r in everything}
        self.assertEqual(by["h-deploy-cmd"]["subkind"], "command")
        self.assertEqual(by["h-cert"]["due"], "2026-11-30")
        self.assertEqual(by["h-new-port"]["detail"][:20], "Changed during the O")
        self.assertEqual(by["h-cert"]["observed_at"], "2026-09-21T15:00:00Z")
        old = by["h-old-port"]
        self.assertEqual((old["status"], old["superseded_by"], old["obsolete_reason"]),
                         ("obsolete", "h-new-port", "port changed"))
        self.assertTrue(old["obsolete_since"].startswith("2026-09-22T09:10"))
        self.assertEqual({c["type"] for c in by["h-renewal"]["citations"]}, {"turn", "ticket"})

    def scaffold_team(self, sources=()):
        tmp = K.tmpdir(self, "contract-team-")
        (tmp / "home").mkdir()
        return K.scaffold(self, tmp / "home", tmp / "ctx", profile="ops", sources=sources)

    def seat_items(self, team):
        out = {}
        for p in (team / "seats").glob("*/knowledge.jsonl"):
            for it in K.read_jsonl(p):
                h = next(t[2:] for t in it["tags"] if t.startswith("h:"))
                out[h] = (p.parent.name, it)
        return out

    def test_export_imports_into_a_team(self):
        team = self.scaffold_team()
        exp = self.cli("harvest", "export", "--session", SID, "--all")
        c2k = team / "bin" / "capsule2kn.py"
        args = ["--harvest", "-", "--thread", SID, "--seat", "blueprint", "--route", "--all"]
        r = K.py(c2k, *args, env=self.env, input=exp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("6 new item(s) -> access 2, blueprint 3, helpbot 1; 0 walk-back(s)", r.stdout)
        got = self.seat_items(team)
        want = {"h-deploy-cmd": ("blueprint", "runbook"), "h-cert": ("access", "secret_ref"),
                "h-oncall": ("helpbot", "contact"), "h-old-port": ("blueprint", "fact"),
                "h-new-port": ("blueprint", "fact"), "h-renewal": ("access", "decision")}
        self.assertEqual({h: (s, it["kind"]) for h, (s, it) in got.items()}, want)
        cert, renewal = got["h-cert"][1], got["h-renewal"][1]
        self.assertEqual((cert["due"], cert["as_of"]), ("2026-11-30", "2026-09-21"))
        self.assertEqual((renewal["due"], renewal["as_of"]), ("2026-12-01", "2026-09-22"))
        self.assertIn({"type": "jira", "ref": "OPS-321"}, renewal["citations"])
        self.assertEqual(got["h-deploy-cmd"][1]["confidence"], "observed")
        self.assertIn({"type": "turn", "ref": f"{SID8} 2026-09-21T15:00:00"}, got["h-deploy-cmd"][1]["citations"])
        old, new = got["h-old-port"][1], got["h-new-port"][1]
        self.assertEqual((old["status"], old["superseded_by"], new["supersedes"]), ("superseded", new["id"], old["id"]))
        self.assertIn({"type": "doc", "ref": f".team/out/harvest/blueprint-{SID8}.md#h-new-port"}, new["citations"])
        with open(team / "out" / "harvest" / f"blueprint-{SID8}.md") as f:
            self.assertIn("8080 is closed at the load balancer", f.read())
        r = K.py(team / "bin" / "kn.py", "due", "--within", "60", "--today", "2026-10-20", env=self.env)
        self.assertEqual(r.stdout.splitlines(), [
            f"DUE 2026-11-30 [{cert['id']}] (access) {cert['statement']}",
            f"DUE 2026-12-01 [{renewal['id']}] (access) {renewal['statement']}"])
        r = K.py(c2k, *args, env=self.env, input=exp)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("0 new item(s)", r.stdout)
        self.assertEqual(len(self.seat_items(team)), 6)
        r = K.py(team / "bin" / "kn.py", "validate", env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_team_py_drives_the_real_cli(self):
        team = self.scaffold_team(sources=(SID,))
        env = dict(self.env, CAPSULE_CLI=str(CLI))
        through = self.status_json(SID)["harvested_through"]
        r = K.py(team / "bin" / "team.py", "harvest", "status", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"{SID8} (blueprint): done · 5 active / 6 records, through {through} · last run complete", r.stdout)
        r = K.py(team / "bin" / "team.py", "harvest", "start", env=env)
        self.assertIn(f"{SID8} (blueprint): up to date, nothing new to harvest (done)", r.stdout)
        r = K.py(team / "bin" / "team.py", "harvest", "import", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("5 new item(s)", r.stdout)
        self.assertIn("'obsolete-new': 1", r.stdout)
        with open(team / "team.local.json") as f:
            hv = json.load(f)["harvest"][SID]
        self.assertEqual((hv["seat"], hv["state"], hv["items"], hv["imported_through"]),
                         ("blueprint", "imported", 5, through))

    def test_walk_back_end_to_end(self):
        log = self.home / ".copilot" / "session-state" / WB_SID / "events.jsonl"
        K.write(log, events(WB_TURNS[0]))
        team = self.scaffold_team(sources=(WB_SID,))
        env = dict(self.env, CAPSULE_CLI=str(CLI))

        def harvest(*args):
            r = K.py(team / "bin" / "team.py", "harvest", *args, env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            return r.stdout

        def items():
            return {next(t[2:] for t in it["tags"] if t.startswith("h:")): it
                    for it in K.read_jsonl(team / "seats" / "blueprint" / "knowledge.jsonl")}

        self.assertIn(f"{WB_SID[:8]} (blueprint): harvest started for {WB_SID[:8]}", harvest("start"))
        st1 = self.wait_done(WB_SID, through="2026-09-23T08:00:30")
        self.assertEqual(st1["records_total"], 1)
        self.assertIn("1 new item(s) -> blueprint 1; 0 walk-back(s)", harvest("import"))
        old = items()["h-wb-health"]
        self.assertEqual(old["status"], "active")
        self.assertIn("up to date, nothing new to harvest (imported)", harvest("start"))

        with open(log, "a") as f:
            f.write(events(WB_TURNS[1]))
        self.assertIn(f"{WB_SID[:8]} (blueprint): harvest started for {WB_SID[:8]}", harvest("start"))
        st2 = self.wait_done(WB_SID, through="2026-09-24T11:00:30")
        self.assertEqual((st2["records_active"], st2["records_obsolete"]), (1, 1))
        out = harvest("import")
        self.assertIn("1 new item(s) -> blueprint 1; 1 walk-back(s)", out)
        self.assertIn(f"{WB_SID[:8]}: 1 correction(s) from walk-backs: 1 superseded, 0 retired", out)
        got = items()
        old, new = got["h-wb-health"], got["h-wb-health2"]
        self.assertEqual((old["status"], old["superseded_by"], new["supersedes"]), ("superseded", new["id"], old["id"]))
        self.assertEqual(new["citations"][0]["ref"], f"{WB_SID[:8]} 2026-09-24T11:00:30")
        with open(team / "team.local.json") as f:
            hv = json.load(f)["harvest"][WB_SID]
        self.assertEqual((hv["state"], hv["items"], hv["imported_through"]), ("imported", 2, st2["harvested_through"]))
        self.assertIn(f"already imported through {st2['harvested_through']} (2 items)", harvest("import"))
        r = K.py(team / "bin" / "kn.py", "validate", env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout)


if __name__ == "__main__":
    unittest.main()
