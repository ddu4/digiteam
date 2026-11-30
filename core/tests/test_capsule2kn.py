"""Tests for toolkit/bin/capsule2kn.py, which imports thread knowledge (capsule harvest export JSONL, or a
thread's capsule.json) into the seat knowledge stores through kn.py.

Covers harvest mode (subkind -> kind, confidence, observed_at -> as_of, due, tags, citation mapping: turn
"<sid8> <ts>", checkpoints with slug/span, bare `#123` via the seat's repo, tickets, thread-scoped files),
truncation to the out/harvest file (appended only after `kn.py add` succeeds), idempotent re-runs, never-
imported obsolete records (skipped, or superseded history with `--all`), walk-backs of imported items
(superseded by a same-seat successor, else retired with the thread's reason and date), `--route` (by kind,
by due, by entity tag/word, ties, dormant seats with routed_to), secrets, and capsule mode (`--session`,
`active_task`, `--skip-tasks`) with a fake CAPSULE_HOME.

Each test copies the toolkit into a temp `.team/bin/` with its own team.toml; HOME is fake.

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_capsule2kn.py' -v
"""
import json
import os
import re
import sys
import time
import unittest
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
import teamkit as K  # noqa: E402

SID = K.SID1
SID8 = SID[:8]
TOML = """[team]
name = "route-test"
profile = "ops"
context_root = "/unused"

[routing]
kinds = { secret_ref = "access" }
due = "access"

[[seat]]
name = "general"
role = "service"
prefix = "GEN"

[[seat]]
name = "blueprint"
role = "repo"
prefix = "BLU"
repos = ["blueprint-runtime"]
entities = ["bp-api"]

[[seat]]
name = "helpbot"
role = "service"
prefix = "HLP"
entities = ["helpbot-api"]

[[seat]]
name = "access"
role = "access"
prefix = "ACC"

[[seat]]
name = "legacy"
role = "repo"
prefix = "LEG"
staffing = "dormant"
routed_to = "helpbot"
entities = ["oldsvc"]
"""
SEATS = ("general", "blueprint", "helpbot", "access")   # legacy is dormant: no store
TURN = {"type": "turn", "ref": "turn 2026-10-01T10:00:00"}


def rec(hid, statement, kind="fact", **kw):
    r = {"id": hid, "kind": kind, "statement": statement, "status": "active", "confidence": "observed",
         "citations": [TURN], "observed_at": "2026-10-01T10:00:00Z"}
    r.update(kw)
    return r


def jsonl(records):
    return "".join(json.dumps(r) + "\n" for r in records)


class C2KTest(unittest.TestCase):
    def setUp(self):
        root = K.tmpdir(self, "c2k-")
        self.home = root / "home"
        self.home.mkdir()
        self.root = root / "ctx"
        self.team = K.toolkit_team(self.root, TOML, SEATS)
        self.env = K.base_env(self.home)

    def c2k(self, *args, records=None, env=None, real=False):
        """Run the copy's capsule2kn.py (in-process by default; the kn.py it spawns runs as a program)."""
        stdin = None if records is None else jsonl(records)
        if real:
            return K.py(self.team / "bin" / "capsule2kn.py", *args, env=env or self.env, input=stdin)
        if not hasattr(self, "_tool"):
            self._tool = K.load_tool(self.team / "bin" / "capsule2kn.py")
        return K.run_main(self._tool, args, env or self.env, input=stdin)

    def harvest(self, records, *extra, seat="general"):
        r = self.c2k("--seat", seat, "--harvest", "-", "--thread", SID, *extra, records=records)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def items(self, seat):
        return K.read_jsonl(self.team / "seats" / seat / "knowledge.jsonl")

    def by_h(self):
        """{harvest id: (seat, item)} over every seat store."""
        out = {}
        for seat in SEATS + ("legacy",):
            for it in self.items(seat):
                h = next((t[2:] for t in it.get("tags", []) if t.startswith("h:")), None)
                if h:
                    out[h] = (seat, it)
        return out

    def out_file(self, seat):
        return self.team / "out" / "harvest" / f"{seat}-{SID8}.md"

    def kn_validate(self):
        r = K.run_main(K.load_tool(self.team / "bin" / "kn.py"), ["validate"], self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class HarvestMapping(C2KTest):
    def test_kinds_confidence_dates_tags(self):
        records = [
            rec("h-deploy", "Deploy with make deploy.", "procedure_candidate", subkind="command",
                confidence="verified", tags=["service:bp-api"]),
            rec("h-runbook", "Failover runbook is in the wiki.", "procedure_candidate", subkind="runbook"),
            rec("h-rg", "Resource group rg-helpbot-prod in eastus.", subkind="resource"),
            rec("h-poc", "POC for helpbot is the helpbot oncall alias.", subkind="contact"),
            rec("h-gotcha", "Restarting drops in-flight jobs.", subkind="gotcha", confidence="unverified"),
            rec("h-cert", "TLS cert helpbot-tls lives in kv-helpbot.", subkind="secret_ref", due="2026-11-30"),
            rec("h-dec", "We pin gradle 8.", "decision"),
            rec("h-q", "Who owns the batch cluster?", "open_question", observed_at=None),
            rec("h-con", "Never deploy on Fridays.", "constraint"),
            rec("h-odd", "Unknown kind falls back to fact.", "musing"),
        ]
        r = self.c2k("--seat", "general", "--harvest", "-", "--thread", SID, records=records, real=True)  # smoke: as a program
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"{SID8} '{SID8}': 10 new item(s) -> general 10; 0 walk-back(s); skipped", r.stdout)
        got = self.by_h()
        kinds = {h: it["kind"] for h, (_, it) in got.items()}
        self.assertEqual(kinds, {"h-deploy": "runbook", "h-runbook": "runbook", "h-rg": "resource",
                                 "h-poc": "contact", "h-gotcha": "gotcha", "h-cert": "secret_ref",
                                 "h-dec": "decision", "h-q": "open_question", "h-con": "constraint",
                                 "h-odd": "fact"})
        self.assertTrue(all(seat == "general" for seat, _ in got.values()), "no --route: all on --seat")
        dep = got["h-deploy"][1]
        self.assertEqual(dep["id"], "GEN-RBK-001")
        self.assertEqual(dep["confidence"], "observed", "verified -> observed (kn verified needs a sha)")
        self.assertEqual(dep["as_of"], "2026-10-01")
        self.assertEqual(dep["tags"], ["service:bp-api", "harvest", f"thread:{SID8}", "h:h-deploy"])
        self.assertEqual(dep["citations"], [{"type": "turn", "ref": f"{SID8} 2026-10-01T10:00:00"}])
        self.assertEqual(got["h-gotcha"][1]["confidence"], "unverified")
        self.assertEqual(got["h-cert"][1]["due"], "2026-11-30")
        self.assertNotIn("as_of", got["h-q"][1])
        self.assertEqual({it["tier"] for _, it in got.values()}, {"core"})
        self.assertIn("## h-deploy", self.out_file("general").read_text())
        self.kn_validate()

    def test_citation_mapping(self):
        S2 = K.SID2
        K.write(self.home / ".copilot" / "session-state" / SID / "checkpoints" / "005-deploy-notes.md", "# notes\n")
        cases = {
            "h-turn": ({"type": "turn", "ref": "turn 2026-09-21T15:00:30"}, {"type": "turn", "ref": f"{SID8} 2026-09-21T15:00:30"}),
            "h-turn-min": ({"type": "turn", "ref": "turn 2026-09-30 04:29"}, {"type": "turn", "ref": f"{SID8} 2026-09-30T04:29"}),
            "h-turn-thread": ({"type": "turn", "ref": "turn 2026-09-21T15:00:30", "thread": S2},
                              {"type": "turn", "ref": f"{S2[:8]} 2026-09-21T15:00:30"}),
            "h-cp": ({"type": "checkpoint", "ref": "checkpoint 003"}, {"type": "doc", "ref": f"session:{SID8}/checkpoints/003"}),
            "h-cp-file": ({"type": "checkpoint", "ref": "checkpoint 5"},
                          {"type": "doc", "ref": f"session:{SID8}/checkpoints/005-deploy-notes.md"}),
            "h-cp-span": ({"type": "checkpoint", "ref": "checkpoint 007", "span": "Plan"},
                          {"type": "doc", "ref": f"session:{SID8}/checkpoints/007", "span": "Plan"}),
            "h-cp-thread": ({"type": "checkpoint", "ref": "checkpoint 005", "thread": S2},
                            {"type": "doc", "ref": f"session:{S2[:8]}/checkpoints/005"}),
            "h-pr": ({"type": "url", "ref": "https://github.com/example/blueprint/pull/42"},
                     {"type": "pr", "ref": "example/blueprint#42"}),
            "h-hash": ({"type": "ticket", "ref": "#2453"}, {"type": "human", "ref": "PR or issue #2453 (repo unknown)"}),
            "h-jira-url": ({"type": "url", "ref": "https://jira.corp.example.com/browse/ABC-123"},
                           {"type": "jira", "ref": "ABC-123"}),
            "h-ticket": ({"type": "ticket", "ref": "OPS-77"}, {"type": "jira", "ref": "OPS-77"}),
            "h-ticket-other": ({"type": "ticket", "ref": "INC0012345"}, {"type": "human", "ref": "ticket INC0012345"}),
            "h-note": ({"type": "note", "ref": "the human said so"}, {"type": "human", "ref": "the human said so"}),
            "h-file": ({"type": "file", "ref": "src/app/config.py"}, {"type": "doc", "ref": "src/app/config.py"}),
            "h-file-thread": ({"type": "file", "ref": "files/plan.md", "thread": S2},
                              {"type": "doc", "ref": f"session:{S2[:8]}/files/plan.md"}),
            "h-url": ({"type": "url", "ref": "https://wiki.example.com/page"},
                      {"type": "doc", "ref": "https://wiki.example.com/page"}),
        }
        self.harvest([rec(h, f"Statement for {h}.", citations=[src]) for h, (src, _) in cases.items()])
        got = self.by_h()
        for h, (_, want) in cases.items():
            with self.subTest(h):
                self.assertEqual(got[h][1]["citations"], [want])
        self.kn_validate()

    def test_bare_pr_number_uses_the_seats_only_repo(self):
        self.harvest([rec("h-pr", "Fixed in the PR.", citations=[{"type": "ticket", "ref": "#2453"}])], seat="blueprint")
        self.assertEqual(self.by_h()["h-pr"][1]["citations"], [{"type": "pr", "ref": "blueprint-runtime#2453"}])
        K.write(self.team / "team.toml",
                TOML.replace('repos = ["blueprint-runtime"]', 'repos = ["blueprint-runtime", "blueprint-ui"]'))
        self.harvest([rec("h-pr2", "Two repos.", citations=[{"type": "ticket", "ref": "#7"}])], seat="blueprint")
        self.assertEqual(self.by_h()["h-pr2"][1]["citations"], [{"type": "human", "ref": "PR or issue #7 (repo unknown)"}])

    def test_record_without_citations_cites_the_out_file(self):
        self.harvest([rec("h-bare", "No citation on this one.", citations=[])])
        it = self.by_h()["h-bare"][1]
        self.assertEqual(it["citations"], [{"type": "doc", "ref": f".team/out/harvest/general-{SID8}.md#h-bare"}])

    def test_long_statement_truncated_with_out_file(self):
        long_stmt = " ".join(f"word{n:03d}" for n in range(40))          # 319 chars
        self.assertGreater(len(long_stmt), 200)
        records = [rec("h-long", long_stmt),
                   rec("h-detail", "Short statement with detail.", detail="Step 1: drain. Step 2: restart."),
                   rec("h-plain", "Plain short statement.")]
        r = self.harvest(records, "--label", "Helpbot rotation")
        self.assertIn("'Helpbot rotation': 3 new item(s)", r.stdout)
        got = self.by_h()
        cite = lambda h: {"type": "doc", "ref": f".team/out/harvest/general-{SID8}.md#{h}"}
        long_it = got["h-long"][1]
        self.assertLessEqual(len(long_it["statement"]), 200)
        self.assertTrue(long_it["statement"].endswith(" …"), long_it["statement"])
        self.assertTrue(long_stmt.startswith(long_it["statement"][:-2]))
        self.assertIn("harvest-truncated", long_it["tags"])
        self.assertIn(cite("h-long"), long_it["citations"])
        det = got["h-detail"][1]
        self.assertIn(cite("h-detail"), det["citations"])
        self.assertNotIn("harvest-truncated", det["tags"])
        self.assertNotIn(cite("h-plain"), got["h-plain"][1]["citations"])
        md = self.out_file("general").read_text()
        self.assertTrue(md.startswith("# Harvest: Helpbot rotation"))
        self.assertIn(long_stmt, md)
        self.assertIn("Step 1: drain. Step 2: restart.", md)
        for h in ("h-long", "h-detail", "h-plain"):
            self.assertIn(f"## {h}", md)
        self.kn_validate()

    def test_rerun_adds_nothing(self):
        records = [rec("h-a", "Fact A."), rec("h-b", "Fact B.", subkind="gotcha")]
        self.harvest(records)
        before = (self.team / "seats" / "general" / "knowledge.jsonl").read_bytes()
        r = self.harvest(records)
        self.assertIn("0 new item(s) -> none", r.stdout)
        self.assertIn("'dup': 2", r.stdout)
        self.assertEqual((self.team / "seats" / "general" / "knowledge.jsonl").read_bytes(), before)
        r = self.harvest(records + [rec("h-c", "Fact C.")])
        self.assertIn("1 new item(s) -> general 1", r.stdout)

    def test_dry_run_writes_nothing(self):
        r = self.harvest([rec("h-a", "Fact A.")], "--dry-run")
        self.assertIn("1 new item(s)", r.stdout)
        self.assertEqual(self.items("general"), [])
        self.assertFalse(self.out_file("general").exists())

    def test_argument_errors(self):
        r = self.c2k("--seat", "general", "--harvest", "-", records=[rec("h-a", "x")])
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--harvest needs --thread", r.stderr)
        r = self.c2k("--seat", "general", "--harvest", "-", "--session", SID, records=[])
        self.assertIn("give exactly one of --harvest FILE or --session SID", r.stderr)
        r = self.c2k("--seat", "nope", "--harvest", "-", "--thread", SID, records=[])
        self.assertIn("unknown seat 'nope'", r.stderr)
        r = K.py(self.team / "bin" / "capsule2kn.py", "--seat", "general", "--harvest", "-", "--thread", SID,
                 env=self.env, input="not json\n")
        self.assertIn("not JSON", r.stderr)

    def test_harvest_file_argument(self):
        p = K.write(self.root / "export.jsonl", jsonl([rec("h-a", "From a file.")]))
        r = self.c2k("--seat", "general", "--harvest", str(p), "--thread", SID)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([it["statement"] for it in self.items("general")], ["From a file."])


class OutFile(C2KTest):
    def test_out_file_is_appended_across_imports(self):
        self.harvest([rec("h-a", "Fact A.", detail="Detail A.")], "--label", "First")
        self.harvest([rec("h-b", "Fact B.", detail="Detail B.")], "--label", "Second")
        md = self.out_file("general").read_text()
        self.assertEqual(md.count("# Harvest: "), 1, "header written once")
        self.assertTrue(md.startswith("# Harvest: First\n"))
        self.assertEqual(len(re.findall(r"^<!-- import \d{4}-\d{2}-\d{2}: 1 record\(s\) -->$", md, re.M)), 2)
        self.assertLess(md.index("## h-a"), md.index("## h-b"))
        self.assertIn("Detail A.", md)
        self.assertIn("Detail B.", md)

    def test_failed_add_appends_nothing(self):
        bad = [rec("h-b", "Fact B.", detail="Detail B."), rec("h-bad", "Bad date.", due="Oct 1")]
        r = self.c2k("--seat", "general", "--harvest", "-", "--thread", SID, records=bad)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("kn.py add failed for general", r.stderr)
        self.assertIn("due must be YYYY-MM-DD", r.stderr)
        self.assertFalse(self.out_file("general").exists())
        self.assertEqual(self.items("general"), [])
        self.harvest([rec("h-a", "Fact A.", detail="Detail A.")])
        before = self.out_file("general").read_bytes()
        r = self.c2k("--seat", "general", "--harvest", "-", "--thread", SID, records=bad)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.out_file("general").read_bytes(), before)
        self.assertEqual(len(self.items("general")), 1)


class Obsolete(C2KTest):
    RECORDS = [
        rec("h-old", "bp-api listens on 8080.", status="obsolete", obsolete_since="2026-10-02T09:00:00",
            obsolete_reason="port changed", superseded_by="h-new"),
        rec("h-new", "bp-api listens on 9090."),
        rec("h-orphan", "Old cron runs at 2am.", status="obsolete", superseded_by="h-gone"),
    ]

    def test_all_imports_obsolete_as_superseded(self):
        r = self.harvest(self.RECORDS, "--all")
        self.assertIn("2 new item(s) -> general 2", r.stdout)
        self.assertIn("'obsolete-unpaired': 1", r.stdout)
        got = self.by_h()
        self.assertNotIn("h-orphan", got)
        old, new = got["h-old"][1], got["h-new"][1]
        self.assertEqual((old["status"], old["superseded_by"]), ("superseded", new["id"]))
        self.assertEqual(new["supersedes"], old["id"])
        self.assertIn("harvest-obsolete", old["tags"])
        self.assertEqual(new["status"], "active")
        self.kn_validate()

    def test_without_all_obsolete_records_are_ignored(self):
        r = self.harvest(self.RECORDS)
        self.assertIn("1 new item(s) -> general 1; 0 walk-back(s); skipped {'dup': 0, 'obsolete-unpaired': 0, "
                      "'obsolete-new': 2}", r.stdout)
        self.assertEqual(sorted(self.by_h()), ["h-new"])

    def test_successor_routed_to_another_seat_skips_the_obsolete_record(self):
        records = [rec("h-old", "helpbot-api timeout is 10s.", status="obsolete", superseded_by="h-new",
                       tags=["service:helpbot-api"]),
                   rec("h-new", "Timeout is now 30s.")]
        r = self.harvest(records, "--all", "--route")
        self.assertIn("'obsolete-unpaired': 1", r.stdout)
        self.assertEqual({h: s for h, (s, _) in self.by_h().items()}, {"h-new": "general"})


def obsolete(r, since="2026-10-02T09:00:00", **kw):
    """`r` walked back by a later window, as capsule exports it with --all."""
    return dict(r, status="obsolete", **({"obsolete_since": since} if since else {}), **kw)


class WalkBacks(C2KTest):
    A = rec("h-a", "bp-api listens on 8080.")
    B = rec("h-b", "Deploys run on Tuesday.")
    A2 = rec("h-a2", "bp-api listens on 9090.")

    def test_successor_in_the_same_seat_supersedes(self):
        self.harvest([self.A, self.B])
        r = self.harvest([obsolete(self.A, superseded_by="h-a2", obsolete_reason="port changed"), self.A2, self.B])
        self.assertIn("1 new item(s) -> general 1; 1 walk-back(s); skipped {'dup': 1,", r.stdout)
        self.assertIn("  correction general:GEN-FCT-001 (h-a): superseded by GEN-FCT-003", r.stdout)
        self.assertIn(f"{SID8}: 1 correction(s) from walk-backs: 1 superseded, 0 retired", r.stdout)
        got = self.by_h()
        a, a2 = got["h-a"][1], got["h-a2"][1]
        self.assertEqual((a["id"], a["status"], a["superseded_by"]), ("GEN-FCT-001", "superseded", "GEN-FCT-003"))
        self.assertEqual(a2["supersedes"], "GEN-FCT-001")
        self.assertEqual(got["h-b"][1]["status"], "active")
        md = (self.team / "seats" / "general" / "knowledge.md").read_text()
        self.assertNotIn("8080", md, "re-rendered after the correction")
        self.assertIn("9090", md)
        self.kn_validate()
        before = (self.team / "seats" / "general" / "knowledge.jsonl").read_bytes()
        r = self.harvest([obsolete(self.A, superseded_by="h-a2"), self.A2, self.B])
        self.assertIn("0 new item(s) -> none; 0 walk-back(s); skipped {'dup': 3,", r.stdout)
        self.assertNotIn("correction", r.stdout)
        self.assertEqual((self.team / "seats" / "general" / "knowledge.jsonl").read_bytes(), before)

    def test_successor_imported_earlier_and_all_flag(self):
        self.harvest([self.A, self.A2])
        r = self.harvest([obsolete(self.A, superseded_by="h-a2"), self.A2], "--all")
        self.assertIn("0 new item(s) -> none; 1 walk-back(s)", r.stdout)
        self.assertIn("1 superseded, 0 retired", r.stdout)
        got = self.by_h()
        self.assertEqual(got["h-a"][1]["superseded_by"], got["h-a2"][1]["id"])

    def test_no_successor_retires_with_reason_and_date(self):
        C = rec("h-c", "The cron runs at 2am.")
        self.harvest([self.A, self.B, C])
        r = self.harvest([obsolete(self.A, since="2026-10-05T12:00:00", obsolete_reason="was a guess"),
                          obsolete(self.B, superseded_by="h-gone", obsolete_reason="moved to Wednesday"),
                          obsolete(C, since=None)])
        self.assertIn("3 walk-back(s)", r.stdout)
        self.assertIn(f"{SID8}: 3 correction(s) from walk-backs: 0 superseded, 3 retired", r.stdout)
        got = {h: it for h, (_, it) in self.by_h().items()}
        self.assertEqual({h: it["status"] for h, it in got.items()}, {"h-a": "retired", "h-b": "retired", "h-c": "retired"})
        self.assertEqual((got["h-a"]["retire_reason"], got["h-a"]["retired_at"]),
                         ("was a guess [harvest h-a, obsolete since 2026-10-05]", "2026-10-05"))
        self.assertEqual(got["h-b"]["retire_reason"], "moved to Wednesday [harvest h-b, obsolete since 2026-10-02]")
        self.assertEqual((got["h-c"]["retire_reason"], got["h-c"]["retired_at"]),
                         ("walked back later in the thread [harvest h-c, obsolete since ?]", date.today().isoformat()))
        self.kn_validate()

    def test_successor_in_another_seat_retires_with_a_pointer(self):
        old = rec("h-t", "Request timeout is 10s.")
        new = rec("h-t2", "helpbot-api timeout is now 30s.", tags=["service:helpbot-api"])
        self.harvest([old], "--route")
        r = self.harvest([obsolete(old, superseded_by="h-t2", obsolete_reason="timeout raised"), new], "--route")
        self.assertIn("1 new item(s) -> helpbot 1; 1 walk-back(s)", r.stdout)
        got = self.by_h()
        self.assertEqual(got["h-t2"][0], "helpbot")
        t = got["h-t"][1]
        self.assertEqual((t["status"], t["retire_reason"]),
                         ("retired", f"timeout raised; replaced by helpbot:{got['h-t2'][1]['id']} "
                                     "[harvest h-t, obsolete since 2026-10-02]"))

    def test_items_already_retired_by_hand_are_left_alone(self):
        self.harvest([self.A])
        r = K.py(self.team / "bin" / "kn.py", "retire", "--seat", "general", "--id", "GEN-FCT-001", "--reason", "by hand",
                 env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.harvest([obsolete(self.A, obsolete_reason="later")])
        self.assertIn("0 walk-back(s); skipped {'dup': 1,", r.stdout)
        self.assertEqual(self.by_h()["h-a"][1]["retire_reason"], "by hand")

    def test_dry_run_reports_walk_backs_and_writes_nothing(self):
        self.harvest([self.A, self.B])
        before = (self.team / "seats" / "general" / "knowledge.jsonl").read_bytes(), self.out_file("general").read_bytes()
        r = self.harvest([obsolete(self.A, superseded_by="h-a2"), self.A2, obsolete(self.B)], "--dry-run")
        self.assertIn("1 new item(s) -> general 1; 2 walk-back(s)", r.stdout)
        self.assertIn("2 correction(s) from walk-backs", r.stdout)
        self.assertEqual(((self.team / "seats" / "general" / "knowledge.jsonl").read_bytes(),
                          self.out_file("general").read_bytes()), before)

    def test_dry_run_preview_matches_the_real_run(self):
        self.harvest([self.A])
        export = [obsolete(self.A, superseded_by="h-a2"), self.A2]
        dry = self.harvest(export, "--dry-run")
        self.assertIn("1 correction(s) from walk-backs: 1 superseded, 0 retired", dry.stdout)


class Routing(C2KTest):
    RECORDS = [
        rec("h-secret", "Cert name helpbot-tls in kv-helpbot.", subkind="secret_ref", tags=["service:helpbot-api"]),
        rec("h-due", "Renew the bp-api DNS entry.", due="2026-11-15"),
        rec("h-tag", "Pods restart nightly.", tags=["service:helpbot-api"]),
        rec("h-repo", "The blueprint-runtime build needs JDK 17."),
        rec("h-name", "Blueprint ingest is flaky on Mondays."),
        rec("h-tie", "bp-api calls helpbot-api on startup."),
        rec("h-weight", "Calls bp-api for profile data.", tags=["service:helpbot-api"]),
        rec("h-dormant", "oldsvc keeps a nightly cron."),
        rec("h-plain", "Nothing specific here."),
    ]
    WANT = {"h-secret": "access", "h-due": "access", "h-tag": "helpbot", "h-repo": "blueprint",
            "h-name": "blueprint", "h-tie": "general", "h-weight": "helpbot", "h-dormant": "helpbot",
            "h-plain": "general"}

    def test_route(self):
        r = self.harvest(self.RECORDS, "--route", "-v")
        self.assertIn("9 new item(s) -> access 2, blueprint 2, general 2, helpbot 3", r.stdout)
        self.assertEqual({h: s for h, (s, _) in self.by_h().items()}, self.WANT)
        why = {l.split()[2]: l.split()[1] for l in r.stdout.splitlines() if l.startswith("  ")}
        self.assertEqual(why["h-secret"], "kind:secret_ref")
        self.assertEqual(why["h-due"], "due")
        self.assertEqual(why["h-tag"], "entity:helpbot")
        self.assertEqual(why["h-dormant"], "entity:legacy")
        self.assertEqual(why["h-tie"], "linked")
        self.assertFalse((self.team / "seats" / "legacy").exists(), "dormant seat gets no store")
        for seat in ("access", "blueprint", "general", "helpbot"):
            self.assertTrue(self.out_file(seat).exists(), seat)
        self.kn_validate()

    def test_without_route_everything_stays_on_seat(self):
        r = self.harvest(self.RECORDS)
        self.assertIn("9 new item(s) -> general 9", r.stdout)
        self.assertEqual({s for s, _ in self.by_h().values()}, {"general"})

    def test_route_target_without_store_falls_back_to_seat(self):
        toml = TOML.replace('kinds = { secret_ref = "access" }', 'kinds = { secret_ref = "vault" }')
        K.write(self.team / "team.toml", toml)
        self.harvest([rec("h-secret", "Cert name only.", subkind="secret_ref")], "--route")
        self.assertEqual(self.by_h()["h-secret"][0], "general")


class Secrets(C2KTest):
    TOKEN = "ghp_" + "Zx9q" * 10

    def assert_nothing_written(self):
        for seat in SEATS:
            self.assertEqual(self.items(seat), [], seat)
        self.assertEqual(list((self.team / "out" / "harvest").glob("*.md")), [])

    def test_secret_in_detail_aborts(self):
        records = [rec("h-a", "Clean fact."), rec("h-b", "Token rotated.", detail=f"new value {self.TOKEN}")]
        r = self.c2k("--seat", "general", "--harvest", "-", "--thread", SID, records=records)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("POSSIBLE SECRET", r.stderr)
        self.assertIn("nothing written", r.stderr)
        self.assert_nothing_written()

    def test_secret_in_statement_aborts(self):
        r = self.c2k("--seat", "general", "--harvest", "-", "--thread", SID,
                     records=[rec("h-a", f"Use {self.TOKEN} for CI.")])
        self.assertNotEqual(r.returncode, 0)
        self.assert_nothing_written()

    # Regression: every routed seat is scanned before any seat is written.
    def test_secret_in_one_routed_seat_writes_no_seat(self):
        records = [rec("h-cert", "Cert name helpbot-tls.", subkind="secret_ref"),
                   rec("h-b", "Token rotated.", detail=f"new value {self.TOKEN}")]
        r = self.c2k("--seat", "general", "--harvest", "-", "--thread", SID, "--route", records=records)
        self.assertNotEqual(r.returncode, 0)
        self.assert_nothing_written()


class CapsuleMode(C2KTest):
    def setUp(self):
        super().setUp()
        self.caps = self.root.parent / "capsule-home"
        self.env = K.base_env(self.home, CAPSULE_HOME=self.caps)

    def write_capsule(self, sid, label="Helpbot cert thread"):
        items = [
            {"id": "c1", "kind": "fact", "statement": "helpbot-api runs 3 replicas.", "status": "active",
             "confidence": "verified", "citations": [{"type": "turn", "ref": "turn 2026-09-14T08:00:00"}],
             "observed_at": "2026-09-14T08:00:00Z"},
            {"id": "c2", "kind": "fact", "statement": "Retired item.", "status": "retired",
             "citations": [{"type": "note", "ref": "x"}]},
            {"id": "c3", "kind": "active_task", "statement": "Rotating the helpbot-tls cert.", "status": "active",
             "citations": [{"type": "checkpoint", "ref": "checkpoint 002"}]},
            {"id": "c4", "kind": "fact", "subkind": "gotcha", "statement": "Rotation needs a pod restart.",
             "status": "active", "confidence": "observed", "volatility": "high", "rederive": "check the runbook",
             "due": "2026-10-30", "citations": [{"type": "note", "ref": "human told us"}]},
            {"id": "c5", "kind": "decision", "statement": "No citation, still imported.", "status": "active"},
        ]
        p = K.write(self.caps / sid / "capsule.json", json.dumps({"thread_label": label, "items": items}))
        ts = time.mktime(datetime(2026, 9, 15, 12, 0).timetuple())
        os.utime(p, (ts, ts))
        return p

    def test_session_mode_imports_active_items(self):
        self.write_capsule(SID)
        r = self.c2k("--seat", "general", "--session", SID)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"{SID8} 'Helpbot cert thread': 4 new item(s) -> general 4", r.stdout)
        got = {next(t for t in it["tags"] if t.startswith("cap:")): it for it in self.items("general")}
        self.assertEqual(sorted(got), ["cap:c1", "cap:c3", "cap:c4", "cap:c5"])
        c1, c3, c4, c5 = got["cap:c1"], got["cap:c3"], got["cap:c4"], got["cap:c5"]
        self.assertEqual((c1["kind"], c1["tier"], c1["confidence"], c1["as_of"]),
                         ("fact", "core", "observed", "2026-09-14"))
        self.assertEqual(c1["tags"], ["harvest", f"thread:{SID8}", "cap:c1"])
        self.assertEqual((c3["kind"], c3["tier"], c3["as_of"]), ("fact", "reference", "2026-09-15"))
        self.assertIn("task-snapshot", c3["tags"])
        self.assertEqual(c3["citations"], [{"type": "doc", "ref": f"session:{SID8}/checkpoints/002"}])
        self.assertEqual((c4["kind"], c4["volatility"], c4["rederive"], c4["due"]),
                         ("gotcha", "high", "check the runbook", "2026-10-30"))
        self.assertEqual(c4["citations"], [{"type": "human", "ref": "human told us"}])
        self.assertEqual(c5["citations"], [{"type": "doc", "ref": f".team/out/harvest/general-{SID8}.md#c5"}])
        r = self.c2k("--seat", "general", "--session", SID)
        self.assertIn("0 new item(s)", r.stdout)
        self.kn_validate()

    def test_skip_tasks_and_several_sessions(self):
        self.write_capsule(SID)
        self.write_capsule(K.SID2, label="Second thread")
        r = self.c2k("--seat", "general", "--session", SID, "--session", K.SID2, "--skip-tasks")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("'Helpbot cert thread': 3 new item(s)", r.stdout)
        self.assertIn("'Second thread': 3 new item(s)", r.stdout)
        its = self.items("general")
        self.assertEqual(len(its), 6)
        self.assertFalse(any("task-snapshot" in it["tags"] for it in its))

    def test_missing_capsule(self):
        r = self.c2k("--seat", "general", "--session", SID)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(f"no capsule for {SID}", r.stderr)


if __name__ == "__main__":
    unittest.main()
