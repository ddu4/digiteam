"""Tests for toolkit/bin/kn.py, the per-seat knowledge store.

Covers: auto ids with team.toml prefixes and the initials fallback; validation errors (statement length,
citations, due/as_of dates, verified evidence, unknown fields) with nothing written; batch add with
`_ref` / `supersedes: "@x"`; update and supersede adding to list fields (citations, tags, watch_paths)
without duplicates, and --replace / --drop-* (`_replace` / `_drop` in --json) changing them; supersede, retire, archive; render (budget switch to `short`, `[as of]` and
`[due]`); `due` ordering; `query`; `validate`; the built-in secret scanner; the store lock
(`.team/.kn.lock`: parallel writers lose nothing, dead-pid reclaim, live/no-pid lock timeout, readers
unaffected) and unique temp files (none left behind).

Each test copies the toolkit into a temp `.team/bin/` with its own team.toml and a fake HOME.

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_kn.py' -v
"""
import contextlib
import io
import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
import teamkit as K  # noqa: E402

TOML = """[team]
name = "kn-test"
profile = "ops"
context_root = "/unused"

[[seat]]
name = "blueprint-runtime"
role = "repo"
prefix = "BPR"

[[seat]]
name = "access"
role = "access"
prefix = "ACC"
"""
SEATS = ("blueprint-runtime", "access", "data-pipeline-svc", "ops")
CITE = {"type": "doc", "ref": "docs/runbook.md"}


class KnTest(unittest.TestCase):
    def setUp(self):
        root = K.tmpdir(self, "kn-")
        self.home = root / "home"
        self.home.mkdir()
        self.team = K.toolkit_team(root / "ctx", TOML, SEATS)
        self.env = K.base_env(self.home)

    def kn(self, *args, input=None, real=False):
        """Run the copy's kn.py: in-process by default, as a program with real=True."""
        if real:
            return K.py(self.team / "bin" / "kn.py", *args, env=self.env, input=input)
        if not hasattr(self, "_tool"):
            self._tool = K.load_tool(self.team / "bin" / "kn.py")
        return K.run_main(self._tool, args, self.env, input=input)

    def ok(self, *args, input=None, real=False):
        r = self.kn(*args, input=input, real=real)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def add(self, seat, statement, kind="fact", *extra):
        return self.ok("add", "--seat", seat, "--kind", kind, "--statement", statement,
                       "--cite", "doc:docs/x.md", *extra)

    def add_json(self, seat, objs, *extra):
        return self.ok("add", "--seat", seat, "--json", json.dumps(objs), *extra)

    def items(self, seat, archive=False):
        name = "knowledge.archive.jsonl" if archive else "knowledge.jsonl"
        return K.read_jsonl(self.team / "seats" / seat / name)

    def by_id(self, seat, archive=False):
        return {it["id"]: it for it in self.items(seat, archive)}

    def md(self, seat):
        with open(self.team / "seats" / seat / "knowledge.md", encoding="utf-8") as f:
            return f.read()

    def snapshot(self, seat):
        d = self.team / "seats" / seat
        out = {}
        for name in ("knowledge.jsonl", "knowledge.md", "knowledge.archive.jsonl"):
            p = d / name
            out[name] = p.read_bytes() if p.exists() else None
        return out


class Ids(KnTest):
    def test_auto_ids_use_team_toml_prefix_and_kind_code(self):
        r = self.ok("add", "--seat", "blueprint-runtime", "--kind", "fact", "--statement", "Builds need JDK 17.",
                    "--cite", "doc:docs/x.md", real=True)   # also a smoke test of kn.py run as a program
        self.assertIn("added 1: BPR-FCT-001", r.stdout)
        self.add("blueprint-runtime", "Second fact.")
        self.add("blueprint-runtime", "Use gradle 8.", "decision")
        self.add("access", "Vault kv-helpbot holds the TLS cert.", "secret_ref")
        self.assertEqual(sorted(self.by_id("blueprint-runtime")), ["BPR-DEC-001", "BPR-FCT-001", "BPR-FCT-002"])
        self.assertEqual(list(self.by_id("access")), ["ACC-SRF-001"])
        it = self.by_id("blueprint-runtime")["BPR-FCT-001"]
        self.assertEqual((it["status"], it["tier"], it["citations"]),
                         ("active", "core", [{"type": "doc", "ref": "docs/x.md"}]))
        self.assertIn("[BPR-FCT-001] Builds need JDK 17.", self.md("blueprint-runtime"))

    def test_prefix_falls_back_to_initials(self):
        self.assertIn("DPS-FCT-001", self.add("data-pipeline-svc", "Kafka topic is dps-events.").stdout)
        self.assertIn("OX-GOT-001", self.add("ops", "Restart needs a drain first.", "gotcha").stdout)
        self.ok("validate", "--seat", "data-pipeline-svc")
        self.ok("validate", "--seat", "ops")

    def test_numbering_continues_after_archive(self):
        self.add("access", "First.")
        self.ok("retire", "--seat", "access", "--id", "ACC-FCT-001", "--reason", "obsolete")
        self.ok("archive", "--seat", "access")
        self.assertIn("ACC-FCT-002", self.add("access", "Second.").stdout)

    def test_unknown_seat(self):
        r = self.kn("add", "--seat", "nope", "--kind", "fact", "--statement", "x", "--cite", "doc:y")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unknown seat 'nope'", r.stderr)


class Validation(KnTest):
    CASES = [
        ("statement over 200", {"statement": "x" * 201}, "statement is 201 chars (max 200)"),
        ("no citation", {"citations": []}, "active item needs at least 1 citation"),
        ("bad due", {"due": "2026-11-1"}, "due must be YYYY-MM-DD"),
        ("bad as_of", {"as_of": "Oct 1 2026"}, "as_of must be YYYY-MM-DD"),
        ("verified, no sha", {"confidence": "verified", "citations": [{"type": "code", "ref": "src/a.py:3"}]},
         "verified needs a code or pr citation with a sha"),
        ("verified, doc sha", {"confidence": "verified", "citations": [{"type": "doc", "ref": "d.md", "sha": "abc1234"}]},
         "verified needs a code or pr citation with a sha"),
        ("unknown field", {"owner": "me"}, "unknown fields ['owner']"),
        ("bad citation type", {"citations": [{"type": "slack", "ref": "x"}]}, "citation needs type in"),
        ("bad kind", {"kind": "musing", "id": "BPR-FCT-009"}, "kind 'musing' not in"),
        ("statement newline", {"statement": "a\nb"}, "statement contains a newline"),
    ]

    def test_errors_write_nothing(self):
        self.add("blueprint-runtime", "Existing item.")
        before = self.snapshot("blueprint-runtime")
        for name, override, msg in self.CASES:
            with self.subTest(name):
                obj = {"kind": "fact", "statement": "A valid statement.", "citations": [CITE], **override}
                r = self.kn("add", "--seat", "blueprint-runtime", "--json", json.dumps(obj))
                self.assertNotEqual(r.returncode, 0, r.stdout)
                self.assertIn(msg, r.stderr)
                self.assertIn("nothing written", r.stderr)
                self.assertEqual(self.snapshot("blueprint-runtime"), before)

    def test_impossible_calendar_date_is_rejected(self):
        r = self.kn("add", "--seat", "access", "--kind", "fact", "--statement", "Cert expires.",
                    "--cite", "doc:x.md", "--due", "2026-02-30")
        self.assertNotEqual(r.returncode, 0, "2026-02-30 is not a date")
        self.assertIn("due must be", r.stderr)

    def test_error_in_a_batch_rejects_the_whole_batch(self):
        objs = [{"kind": "fact", "statement": "fine", "citations": [CITE]},
                {"kind": "fact", "statement": "y" * 250, "citations": [CITE]}]
        r = self.kn("add", "--seat", "access", "--json", json.dumps(objs))
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.team / "seats" / "access" / "knowledge.jsonl").exists())
        self.assertFalse((self.team / "seats" / "access" / "knowledge.md").exists())

    def test_verified_with_code_or_pr_sha_is_accepted(self):
        self.add("blueprint-runtime", "Retry is 3x.", "fact", "--confidence", "verified",
                 "--cite", "code:src/retry.py:12@0874308abc")
        self.add("blueprint-runtime", "Merged the fix.", "fact", "--confidence", "verified", "--cite", "pr:#565@abc1234")
        its = self.by_id("blueprint-runtime")
        self.assertEqual(its["BPR-FCT-001"]["citations"][1], {"type": "code", "sha": "0874308abc", "ref": "src/retry.py:12"})
        self.assertEqual(its["BPR-FCT-002"]["citations"][1], {"type": "pr", "sha": "abc1234", "ref": "#565"})

    def test_validate_command_reports_hand_edits(self):
        self.add("access", "Good item.")
        p = self.team / "seats" / "access" / "knowledge.jsonl"
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps({"id": "ACC-FCT-000", "kind": "fact", "statement": "s", "status": "active",
                                "tier": "core"}) + "\n")
        r = self.kn("validate", "--seat", "access")
        self.assertEqual(r.returncode, 1)
        self.assertIn("items are not sorted by id", r.stdout)
        self.assertIn("ACC-FCT-000: active item needs at least 1 citation", r.stdout)
        p.write_text("{not json\n")
        r = self.kn("validate", "--seat", "access")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not valid JSON on one line", r.stderr)

    def test_validate_clean_store(self):
        self.add("access", "Good item.")
        r = self.ok("validate")
        self.assertIn("access: 1 item(s), 0 archived, 0 error(s)", r.stdout)
        self.assertIn("[leak patterns: builtin]", r.stdout)


class Lifecycle(KnTest):
    def test_batch_add_with_ref_and_supersedes(self):
        objs = [{"_ref": "old", "kind": "fact", "statement": "bp-api listens on 8080.", "citations": [CITE]},
                {"kind": "fact", "statement": "bp-api listens on 9090.", "citations": [CITE], "supersedes": "@old"},
                {"kind": "decision", "statement": "Move to 9090.", "citations": [CITE]}]
        r = self.add_json("blueprint-runtime", objs)
        self.assertIn("added 3: BPR-FCT-001 BPR-FCT-002 BPR-DEC-001", r.stdout)
        its = self.by_id("blueprint-runtime")
        self.assertEqual((its["BPR-FCT-001"]["status"], its["BPR-FCT-001"]["superseded_by"]), ("superseded", "BPR-FCT-002"))
        self.assertEqual(its["BPR-FCT-002"]["supersedes"], "BPR-FCT-001")
        self.assertFalse(any("_ref" in it for it in its.values()))
        md = self.md("blueprint-runtime")
        self.assertNotIn("8080", md)
        self.assertIn("Superseded: 1. Retired: 0.", md)

    def test_jsonl_file_batch_and_plain_id_supersedes(self):
        self.add("access", "Cert expires 2026-11-01.")
        batch = K.write(self.team.parent / "batch.jsonl",
                        json.dumps({"kind": "fact", "statement": "Cert renewed to 2027.", "citations": [CITE],
                                    "supersedes": "ACC-FCT-001"}) + "\n")
        self.ok("add", "--seat", "access", "--json", "@" + str(batch))
        its = self.by_id("access")
        self.assertEqual(its["ACC-FCT-001"]["superseded_by"], "ACC-FCT-002")

    def test_json_from_stdin(self):
        lines = "".join(json.dumps({"kind": "fact", "statement": f"From stdin {n}.", "citations": [CITE]}) + "\n"
                        for n in range(2))
        self.assertIn("added 2: ACC-FCT-001 ACC-FCT-002", self.ok("add", "--seat", "access", "--json", "-", input=lines).stdout)

    def test_unresolved_supersedes_writes_nothing(self):
        r = self.kn("add", "--seat", "access", "--json",
                    json.dumps({"kind": "fact", "statement": "x", "citations": [CITE], "supersedes": "@ghost"}))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("supersedes '@ghost' does not resolve", r.stderr)
        self.assertFalse((self.team / "seats" / "access" / "knowledge.jsonl").exists())

    def test_supersede_retire_archive(self):
        self.add("blueprint-runtime", "Deploys go through the release pipeline.", "runbook", "--tag", "deploy")
        self.add("blueprint-runtime", "Old flag feature-a is on.")
        self.add("blueprint-runtime", "Flag feature-a was removed.")
        self.add("blueprint-runtime", "Keep this one.")
        r = self.ok("supersede", "--seat", "blueprint-runtime", "--id", "BPR-RBK-001",
                    "--statement", "Deploys go through the pipeline.", "--cite", "doc:docs/deploy.md")
        self.assertIn("BPR-RBK-001 superseded by BPR-RBK-002", r.stdout)
        new = self.by_id("blueprint-runtime")["BPR-RBK-002"]
        self.assertEqual((new["kind"], new["tags"], new["supersedes"]), ("runbook", ["deploy"], "BPR-RBK-001"))
        self.ok("supersede", "--seat", "blueprint-runtime", "--id", "BPR-FCT-001", "--by", "BPR-FCT-002")
        self.assertEqual(self.by_id("blueprint-runtime")["BPR-FCT-001"]["superseded_by"], "BPR-FCT-002")
        self.ok("retire", "--seat", "blueprint-runtime", "--id", "BPR-FCT-002", "--reason", "flag removed",
                "--at", "2026-10-01")
        it = self.by_id("blueprint-runtime")["BPR-FCT-002"]
        self.assertEqual((it["status"], it["retire_reason"], it["retired_at"]), ("retired", "flag removed", "2026-10-01"))
        self.assertIn("Superseded: 2. Retired: 1.", self.md("blueprint-runtime"))

        r = self.ok("archive", "--seat", "blueprint-runtime")
        self.assertIn("archived 3 item(s)", r.stdout)
        self.assertEqual(sorted(self.by_id("blueprint-runtime")), ["BPR-FCT-003", "BPR-RBK-002"])
        self.assertEqual(sorted(self.by_id("blueprint-runtime", archive=True)),
                         ["BPR-FCT-001", "BPR-FCT-002", "BPR-RBK-001"])
        self.ok("validate", "--seat", "blueprint-runtime")  # supersedes still resolve across the archive
        q = self.ok("query", "--seat", "blueprint-runtime", "--id", "BPR-RBK-001", "--json")
        self.assertEqual(q.stdout, "")
        q = self.ok("query", "--seat", "blueprint-runtime", "--id", "BPR-RBK-001", "--include-archive", "--json")
        self.assertEqual(json.loads(q.stdout)["status"], "superseded")


class ListFields(KnTest):
    """update and supersede add to citations/tags/watch_paths; --replace and --drop-* change them on purpose."""
    SEAT = "blueprint-runtime"

    def setUp(self):
        super().setUp()
        self.add(self.SEAT, "bp-api listens on 8080.", "fact", "--cite", "code:src/api.py:10@aaaaaaa",
                 "--tag", "api", "--watch", "src/api.py")

    def it(self, iid="BPR-FCT-001"):
        return self.by_id(self.SEAT)[iid]

    def refs(self, iid="BPR-FCT-001"):
        return [(c["type"], c["ref"], c.get("sha")) for c in self.it(iid)["citations"]]

    def test_cite_tag_watch_append_and_skip_duplicates(self):
        self.ok("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--cite", "pr:#12@bbbbbbb",
                "--cite", "doc:docs/x.md", "--tag", "api", "--tag", "port", "--watch", "src/api.py", "--watch", "src/cfg.py")
        self.assertEqual(self.refs(), [("doc", "docs/x.md", None), ("code", "src/api.py:10", "aaaaaaa"), ("pr", "#12", "bbbbbbb")])
        self.assertEqual(self.it()["tags"], ["api", "port"])
        self.assertEqual(self.it()["watch_paths"], ["src/api.py", "src/cfg.py"])

    def test_json_patch_appends_single_and_bulk(self):
        self.ok("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--json",
                json.dumps({"citations": [{"type": "pr", "ref": "#12"}], "tags": ["port"]}))
        self.ok("update", "--seat", self.SEAT, "--json",
                json.dumps([{"id": "BPR-FCT-001", "citations": [{"type": "pr", "ref": "#12"}, {"type": "doc", "ref": "d.md"}]}]))
        self.assertEqual([r[:2] for r in self.refs()],
                         [("doc", "docs/x.md"), ("code", "src/api.py:10"), ("pr", "#12"), ("doc", "d.md")])
        self.assertEqual(self.it()["tags"], ["api", "port"])

    def test_flags_and_json_lists_add_up(self):
        self.ok("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--tag", "port",
                "--json", json.dumps({"tags": ["tls"]}))
        self.assertEqual(self.it()["tags"], ["api", "port", "tls"])

    def test_replace_sets_the_list(self):
        self.ok("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--replace", "citations", "--cite", "pr:#12",
                "--replace", "tags", "--tag", "port")
        self.assertEqual(self.refs(), [("pr", "#12", None)])
        self.assertEqual(self.it()["tags"], ["port"])
        self.assertEqual(self.it()["watch_paths"], ["src/api.py"])

    def test_replace_without_values_fails(self):
        before = self.snapshot(self.SEAT)
        r = self.kn("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--replace", "tags")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--replace tags", r.stderr)
        self.assertEqual(self.snapshot(self.SEAT), before)

    def test_drop_by_ref_any_sha_or_exact_sha(self):
        self.ok("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--cite", "code:src/api.py:10@ccccccc")
        self.ok("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--drop-cite", "code:src/api.py:10@aaaaaaa")
        self.assertEqual(self.refs(), [("doc", "docs/x.md", None), ("code", "src/api.py:10", "ccccccc")])
        self.ok("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--drop-cite", "code:src/api.py:10",
                "--drop-tag", "api", "--drop-watch", "src/api.py")
        it = self.it()
        self.assertEqual(self.refs(), [("doc", "docs/x.md", None)])
        self.assertNotIn("tags", it)
        self.assertNotIn("watch_paths", it)

    def test_drop_then_add_swaps(self):
        self.ok("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--drop-cite", "code:src/api.py:10",
                "--cite", "code:src/api.py:12@ddddddd")
        self.assertEqual(self.refs(), [("doc", "docs/x.md", None), ("code", "src/api.py:12", "ddddddd")])

    def test_drop_that_matches_nothing_writes_nothing(self):
        before = self.snapshot(self.SEAT)
        for flag, val in (("--drop-cite", "pr:#404"), ("--drop-tag", "nope"), ("--drop-watch", "nope/**")):
            r = self.kn("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", flag, val)
            self.assertNotEqual(r.returncode, 0, flag)
            self.assertIn("matches nothing", r.stderr)
        self.assertEqual(self.snapshot(self.SEAT), before)

    def test_dropping_every_citation_fails_validation(self):
        before = self.snapshot(self.SEAT)
        r = self.kn("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--drop-cite", "code:src/api.py:10",
                    "--drop-cite", "doc:docs/x.md")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.snapshot(self.SEAT), before)

    def test_bulk_replace_and_drop_keys(self):
        self.add(self.SEAT, "bp-api has two replicas.", "fact", "--tag", "api")
        self.ok("update", "--seat", self.SEAT, "--json", json.dumps([
            {"id": "BPR-FCT-001", "_replace": "tags", "tags": ["port"]},
            {"id": "BPR-FCT-002", "_drop": {"citations": ["doc:docs/x.md"], "tags": ["api"]},
             "citations": [{"type": "pr", "ref": "#7"}]}]))
        self.assertEqual(self.it()["tags"], ["port"])
        two = self.it("BPR-FCT-002")
        self.assertEqual(self.refs("BPR-FCT-002"), [("pr", "#7", None)])
        self.assertNotIn("tags", two)

    def test_new_values_are_deduplicated(self):
        self.ok("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--replace", "tags", "--tag", "port", "--tag", "port")
        self.assertEqual(self.it()["tags"], ["port"])

    def test_supersede_by_refuses_list_edits(self):
        self.add(self.SEAT, "bp-api listens on 9090.")
        r = self.kn("supersede", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--by", "BPR-FCT-002", "--drop-tag", "api")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--by links an existing item", r.stderr)
        r = self.kn("supersede", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--by", "BPR-FCT-002",
                    "--json", json.dumps({"_drop": {"tags": ["api"]}, "tags": ["x"]}))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--by links an existing item", r.stderr)
        self.assertEqual(self.by_id(self.SEAT)["BPR-FCT-001"]["status"], "active")

    def test_supersede_refuses_drop_cite(self):
        r = self.kn("supersede", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--statement", "x.",
                    "--cite", "doc:d.md", "--drop-cite", "doc:docs/x.md")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("nothing to --drop-cite", r.stderr)

    def test_drop_value_may_be_a_single_string(self):
        self.ok("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--json", json.dumps({"_drop": {"tags": "api"}}))
        self.assertNotIn("tags", self.it())

    def test_repin_recipe_swaps_the_sha(self):
        self.ok("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--drop-cite", "code:src/api.py:10",
                "--cite", "code:src/api.py:10@eeeeeee")
        self.assertEqual(self.refs(), [("doc", "docs/x.md", None), ("code", "src/api.py:10", "eeeeeee")])

    def test_unset_then_add(self):
        self.ok("update", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--unset", "tags", "--tag", "port")
        self.assertEqual(self.it()["tags"], ["port"])

    def test_supersede_keeps_inherited_tags_and_watch(self):
        self.ok("supersede", "--seat", self.SEAT, "--id", "BPR-FCT-001", "--statement", "bp-api listens on 9090.",
                "--cite", "doc:docs/y.md", "--tag", "port", "--watch", "src/cfg.py")
        new = self.it("BPR-FCT-002")
        self.assertEqual(new["tags"], ["api", "port"])
        self.assertEqual(new["watch_paths"], ["src/api.py", "src/cfg.py"])
        self.ok("supersede", "--seat", self.SEAT, "--id", "BPR-FCT-002", "--statement", "bp-api listens on 9091.",
                "--cite", "doc:docs/y.md", "--drop-tag", "api", "--replace", "watch_paths", "--watch", "src/new.py")
        newer = self.it("BPR-FCT-003")
        self.assertEqual((newer["tags"], newer["watch_paths"]), (["port"], ["src/new.py"]))


class Render(KnTest):
    def test_due_and_as_of_shown(self):
        self.add("access", "TLS cert helpbot-tls in kv-helpbot.", "secret_ref", "--due", "2026-11-30",
                 "--as-of", "2026-10-01")
        self.add("access", "Owner is the helpbot team.", "contact", "--as-of", "2026-09-01")
        md = self.md("access")
        self.assertIn("- [ACC-SRF-001] TLS cert helpbot-tls in kv-helpbot. [as of 2026-10-01] [due 2026-11-30] (docs/x.md)", md)
        self.assertIn("- [ACC-CNT-001] Owner is the helpbot team. [as of 2026-09-01] (docs/x.md)", md)
        self.assertLess(md.index("## Secret ref"), md.index("## Contact"))

    def test_reference_items_are_counted_not_shown(self):
        self.add("access", "Core item.")
        self.add("access", "Reference item.", "fact", "--tier", "reference")
        md = self.md("access")
        self.assertNotIn("Reference item.", md)
        self.assertIn("Reference items not shown: 1 (fact 1)", md)

    def test_budget_switches_to_short(self):
        objs = [{"kind": "fact", "statement": f"Fact {n:03d} " + ("long words " * 17).strip() + ".",
                 "short": f"Fact {n:03d} short.", "citations": [CITE]} for n in range(70)]
        self.assertTrue(all(len(o["statement"]) <= 200 for o in objs))
        self.add_json("blueprint-runtime", objs, "--no-render")
        md_path = self.team / "seats" / "blueprint-runtime" / "knowledge.md"
        self.assertFalse(md_path.exists())
        dry = self.ok("render", "--seat", "blueprint-runtime", "--dry-run")
        self.assertIn("dry-run blueprint-runtime:", dry.stdout)
        self.assertFalse(md_path.exists(), "dry-run writes nothing")
        r = self.ok("render", "--seat", "blueprint-runtime")
        self.assertRegex(r.stdout, r"rendered .*knowledge\.md: \d+ lines, \d+ bytes, \d+ shortened")
        self.assertNotIn("over budget", r.stderr)
        md = self.md("blueprint-runtime")
        self.assertLessEqual(len(md.encode()), 12288)
        self.assertLessEqual(len(md.splitlines()), 150)
        n_short = md.count(" short.")
        self.assertTrue(0 < n_short < 70, n_short)
        self.assertEqual(n_short + md.count(" long words."), 70)
        self.assertTrue(all("short" in it and "long words" in it["statement"] for it in self.items("blueprint-runtime")))

    def test_small_store_uses_full_statements(self):
        self.add_json("access", [{"kind": "fact", "statement": "Full statement here.", "short": "Short.",
                                  "citations": [CITE]}])
        md = self.md("access")
        self.assertIn("Full statement here.", md)
        self.assertNotIn("Short.", md)


class ReadCommands(KnTest):
    def test_due_orders_overdue_first(self):
        self.add("blueprint-runtime", "Renew cert A.", "fact", "--due", "2026-10-25")
        self.add("blueprint-runtime", "Rotate key B.", "fact", "--due", "2026-10-10")
        self.add("blueprint-runtime", "Far away C.", "fact", "--due", "2026-12-31")
        self.add("blueprint-runtime", "No due date.")
        self.add("blueprint-runtime", "Retired D.", "fact", "--due", "2026-10-12")
        self.ok("retire", "--seat", "blueprint-runtime", "--id", "BPR-FCT-005", "--reason", "done")
        self.add("access", "Due today E.", "secret_ref", "--due", "2026-10-20")
        self.add("access", "On the horizon F.", "fact", "--due", "2026-11-03")
        r = self.ok("due", "--within", "14", "--today", "2026-10-20")
        lines = r.stdout.splitlines()
        self.assertEqual(lines, [
            "OVERDUE 2026-10-10 [BPR-FCT-002] (blueprint-runtime) Rotate key B.",
            "DUE 2026-10-20 [ACC-SRF-001] (access) Due today E.",
            "DUE 2026-10-25 [BPR-FCT-001] (blueprint-runtime) Renew cert A.",
            "DUE 2026-11-03 [ACC-FCT-001] (access) On the horizon F.",
        ])
        self.assertIn("4 item(s) due by 2026-11-03 across 2 seat(s)", r.stderr)
        r = self.ok("due", "--seat", "access", "--within", "0", "--today", "2026-10-20")
        self.assertEqual(r.stdout.splitlines(), ["DUE 2026-10-20 [ACC-SRF-001] (access) Due today E."])

    def test_query_by_id_kind_text(self):
        self.add("blueprint-runtime", "Builds need JDK 17.", "fact", "--tag", "build")
        self.add("blueprint-runtime", "Use gradle 8 everywhere.", "decision")
        self.add("access", "Vault kv-helpbot has the gradle token name.", "secret_ref")
        self.ok("retire", "--seat", "blueprint-runtime", "--id", "BPR-FCT-001", "--reason", "upgraded")

        def ids(*args):
            r = self.ok("query", *args, "--json")
            return [json.loads(l)["id"] for l in r.stdout.splitlines()]

        self.assertEqual(ids("--kind", "decision"), ["BPR-DEC-001"])
        self.assertEqual(ids("--text", "GRADLE"), ["ACC-SRF-001", "BPR-DEC-001"])  # seats sorted, case-insensitive
        self.assertEqual(ids("--text", "gradle", "--seat", "access"), ["ACC-SRF-001"])
        self.assertEqual(ids("--id", "BPR-FCT-001", "--id", "ACC-SRF-001"), ["ACC-SRF-001", "BPR-FCT-001"])
        self.assertEqual(ids("--status", "retired"), ["BPR-FCT-001"])
        self.assertEqual(ids("--text", "jdk"), [], "retired items are not active")
        r = self.ok("query", "--kind", "decision")
        self.assertIn("[BPR-DEC-001] (decision/core) Use gradle 8 everywhere. (docs/x.md)", r.stdout)
        self.assertIn("-- 1 item(s) across 2 seat(s)", r.stderr)


class SecretScan(KnTest):
    def rejected(self, statement, label):
        before = self.snapshot("access")
        r = self.kn("add", "--seat", "access", "--kind", "fact", "--statement", statement, "--cite", "doc:x.md")
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn(f"POSSIBLE SECRET ({label})", r.stderr)
        self.assertEqual(self.snapshot("access"), before)

    def test_github_token_rejected(self):
        self.rejected("CI token is ghp_" + "Ab3x" * 10, "GitHub token")

    def test_pem_header_rejected(self):
        self.rejected("Key starts with -----BEGIN " + "RSA PRIVATE KEY----- in the vault", "PEM private key")

    def test_long_blob_rejected(self):
        self.rejected("value " + "Qm9vYXJ" * 10, "long base64 blob")

    def test_long_paths_accepted(self):
        path = "services/blueprint/runtime/handlers/ingest/pipeline/config/defaults/settings"
        self.assertGreaterEqual(len(path), 60)
        self.add("access", f"Config lives at {path} in the repo.")
        self.assertEqual(len(self.items("access")), 1)
        self.ok("validate", "--seat", "access")


class ImportMd(KnTest):
    MD = """# blueprint-runtime knowledge
verified @ blueprint-runtime:0e25301c on 2026-10-26
> Plain-markdown store. Keep under 180 lines.

## Capability inventory
- Routes: `/threads` (app/routes/threads.ts:12)
- Jobs: nightly compaction

## Setup and gotchas
- Tests: `npm test` takes about 4 minutes;
  continuation line joined
  - nested detail joined too
- """ + "long " * 60 + """

## Open questions
1. Who owns the queue?
A paragraph without a bullet.
"""

    def write_md(self, text=None):
        K.write(self.team / "seats" / "blueprint-runtime" / "knowledge.md", text or self.MD)

    def test_import_md_items_kinds_citations(self):
        self.write_md()
        r = self.ok("import-md", "--seat", "blueprint-runtime")
        self.assertIn("imported 5 item(s)", r.stdout)
        items = self.items("blueprint-runtime")
        kinds = [it["kind"] for it in items]
        self.assertEqual(kinds.count("capability"), 2)
        self.assertEqual(kinds.count("open_question"), 1)
        by_text = {it["statement"]: it for it in items}
        joined = next(s for s in by_text if s.startswith("Tests:"))
        self.assertIn("continuation line joined; nested detail joined too", joined)
        cut = [it for it in items if "import-truncated" in it["tags"]]
        self.assertEqual(len(cut), 1)
        self.assertLessEqual(len(cut[0]["statement"]), 200)
        for it in items:
            self.assertEqual(it["confidence"], "observed")
            self.assertEqual(it["verified_at"], {"sha": "0e25301c", "date": "2026-10-26"})
            self.assertRegex(it["citations"][0]["ref"], r"^seats/blueprint-runtime/knowledge.pre-kn.md:L\d+$")
        keep = self.team / "seats" / "blueprint-runtime" / "knowledge.pre-kn.md"
        self.assertEqual(keep.read_text(), self.MD)
        self.assertIn("GENERATED by", self.md("blueprint-runtime"))
        self.assertIn("verified @ blueprint-runtime:0e25301c", self.md("blueprint-runtime"))
        self.ok("validate", "--seat", "blueprint-runtime")

    def test_import_md_from_outside_source_creates_seat_folder(self):
        src = self.team / "review" / "knowledge.md"
        K.write(src, "# Review knowledge\n## Invariants\n- never merge on red\n")
        d = self.team / "seats" / "access"
        shutil.rmtree(d)
        self.ok("import-md", "--seat", "access", "--source", str(src))
        self.assertEqual(len(self.items("access")), 1)
        self.assertEqual((d / "knowledge.pre-kn.md").read_text(), src.read_text())
        r = self.kn("import-md", "--seat", "nobody", "--source", str(src))
        self.assertNotEqual(r.returncode, 0)

    def test_import_md_refuses_twice_and_generated(self):
        self.write_md()
        self.ok("import-md", "--seat", "blueprint-runtime")
        r = self.kn("import-md", "--seat", "blueprint-runtime")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("already has knowledge.jsonl", r.stderr + r.stdout)
        self.add("access", "a fact")
        K.write(self.team / "seats" / "access" / "knowledge.jsonl", "")
        r = self.kn("import-md", "--seat", "access")
        self.assertIn("generated by kn.py render", r.stderr + r.stdout)

    def test_import_md_dry_run_writes_nothing(self):
        self.write_md()
        before = self.snapshot("blueprint-runtime")
        r = self.ok("import-md", "--seat", "blueprint-runtime", "--dry-run")
        self.assertIn("would import 5", r.stdout)
        self.assertEqual(self.snapshot("blueprint-runtime"), before)

    def test_import_md_secret_blocks_write(self):
        token = "ghp_" + "a" * 36
        for text in ("## Facts\n- token " + token + "\n",
                     "## Facts\n- " + "Safe documentation. " * 20 + token + "\n",
                     "<!-- " + token + " -->\n## Facts\n- Safe documentation.\n"):
            with self.subTest(text_length=len(text)):
                self.write_md(text)
                for flags in ([], ["--dry-run"]):
                    r = self.kn("import-md", "--seat", "blueprint-runtime", *flags)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn("POSSIBLE SECRET", r.stderr)
                    self.assertNotIn(token, r.stdout + r.stderr)
                    self.assertEqual(self.md("blueprint-runtime"), text)
                    self.assertFalse((self.team / "seats" / "blueprint-runtime" / "knowledge.jsonl").exists())
                    self.assertFalse((self.team / "seats" / "blueprint-runtime" / "knowledge.pre-kn.md").exists())


class Locking(KnTest):
    def load_kn(self):
        return K.load_tool(self.team / "bin" / "kn.py")

    def lock(self, pid=None):
        d = self.team / ".kn.lock"
        d.mkdir()
        if pid is not None:
            (d / "pid").write_text(str(pid))
        return d

    def test_parallel_adds_all_land(self):
        cmds = [[sys.executable, self.team / "bin" / "kn.py", "add", "--seat", "access", "--kind", "fact",
                 "--statement", f"Parallel fact {n}.", "--cite", "doc:x.md"] for n in range(10)]
        rs = K.run_parallel(cmds, self.env)
        self.assertEqual([r.returncode for r in rs], [0] * 10, [r.stderr for r in rs])
        its = self.items("access")
        self.assertEqual([it["id"] for it in its], [f"ACC-FCT-{n:03d}" for n in range(1, 11)])
        self.assertEqual(sorted(it["statement"] for it in its), sorted(f"Parallel fact {n}." for n in range(10)))
        self.assertEqual(self.md("access").count("- [ACC-FCT-"), 10, "the last render saw every item")
        self.ok("validate", "--seat", "access")
        self.assertEqual(K.tmp_files(self.team), [])
        self.assertFalse((self.team / ".kn.lock").exists())

    def test_dead_pid_lock_is_reclaimed(self):
        self.lock(K.dead_pid())
        self.add("access", "After a crashed writer.")
        self.assertEqual(len(self.items("access")), 1)
        self.assertFalse((self.team / ".kn.lock").exists())

    def test_live_lock_times_out_and_writes_nothing(self):
        kn = self.load_kn()
        self.assertEqual(kn.StoreLock().timeout, 30)
        lock = self.team / ".kn.lock"
        argv = ["kn.py", "add", "--seat", "access", "--kind", "fact", "--statement", "Blocked.", "--cite", "doc:x.md"]
        for name, pid in (("live pid", os.getpid()), ("no pid file yet", None)):
            with self.subTest(name):
                self.lock(pid)
                with mock.patch.object(kn.StoreLock.__init__, "__defaults__", (0.1,)), \
                        mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as cm:
                        kn.main()
                self.assertEqual(str(cm.exception.code), f"kn: knowledge store locked by another writer ({lock}); "
                                                         "remove it if no kn.py is running")
                self.assertTrue(lock.is_dir(), "a waiting writer never removes a live lock")
                self.assertFalse((self.team / "seats" / "access" / "knowledge.jsonl").exists())
                (lock / "pid").unlink(missing_ok=True)
                lock.rmdir()

    def test_readers_do_not_take_the_lock(self):
        self.add("access", "Readable while locked.", "fact", "--due", "2026-11-01")
        self.lock(os.getpid())
        for args in (("query", "--seat", "access"), ("validate", "--seat", "access"), ("due", "--today", "2026-10-30")):
            with self.subTest(args[0]):
                r = self.kn(*args)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("ACC-FCT-001" if args[0] != "validate" else "1 item(s)", r.stdout)

    def test_failed_commands_release_the_lock_and_leave_no_temp_files(self):
        self.add("access", "Existing.")
        r = self.kn("add", "--seat", "access", "--kind", "fact", "--statement", "x" * 300, "--cite", "doc:x.md")
        self.assertNotEqual(r.returncode, 0)
        r = self.kn("retire", "--seat", "access", "--id", "ACC-FCT-404", "--reason", "gone")
        self.assertIn("no item 'ACC-FCT-404'", r.stderr)
        self.assertFalse((self.team / ".kn.lock").exists())
        self.assertEqual(K.tmp_files(self.team), [])
        kn = self.load_kn()
        target = self.team / "seats" / "access" / "knowledge.jsonl"
        before = target.read_bytes()
        with mock.patch.object(kn.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                kn.write_text_atomic(target, "new content\n")
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(K.tmp_files(self.team), [], "the temp file is removed when the rename fails")

    def test_stale_lock_reclaim_is_exclusive(self):
        kn = self.load_kn()
        self.lock(K.dead_pid())
        first, second = kn.StoreLock(timeout=0.1), kn.StoreLock(timeout=0.1)
        real_stale, held = kn.StoreLock._stale, []

        def racing_stale(lock):
            stale = real_stale(lock)
            if lock is second and stale and not held:
                held.append(first.__enter__())   # the other waiter reclaims the dead lock in between
            return stale

        with mock.patch.object(kn.StoreLock, "_stale", racing_stale):
            with self.assertRaises(SystemExit):   # the second waiter must now wait for the first one
                second.__enter__()


if __name__ == "__main__":
    unittest.main()
