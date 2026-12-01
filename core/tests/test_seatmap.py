"""Tests for scripts/seatmap.py: the context map of a folder and the seat proposal (design §8.1).
The exit check of M3s (design §10) runs on the maps of claude-team and pion (fixtures/seatmap/, taken at
claude-team 4ae37b7, after #10's cmux code, and pion 3a2a6d0): each proposal matches its design §14 team within one seat.
Run: python3 -W error::ResourceWarning -m unittest discover -s core/tests -p 'test_seatmap.py' -v
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.normpath(os.path.join(HERE, "..", "scripts"))
sys.path.insert(0, SCRIPTS)
import seatmap as M  # noqa: E402

GITENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "T",
          "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e"}


def fixture(name):
    with open(os.path.join(HERE, "fixtures", "seatmap", f"{name}.json")) as f:
        return json.load(f)


def owns_area(path):
    return lambda s: path in (s.get("areas") or [])


def core_areas(s):
    return any(a.startswith("core/") for a in s.get("areas") or [])


# design §14 of each repo: its seats, and what marks each one in a proposal
CLAUDE_TEAM_14 = {"runtime": owns_area("lib/claude_team"), "core": core_areas,
                  "cmux": lambda s: "cmux" in s["name"] or any("cmux" in a for a in s.get("areas") or []),
                  "reviewer": lambda s: s["role"] == "reviewer", "presenter": lambda s: s["role"] == "presenter"}
PION_14 = {"ext": owns_area("extensions/team"), "core": core_areas,
           "pi": lambda s: bool(s.get("external")) and "pi" in s["entities"],
           "reviewer": lambda s: s["role"] == "reviewer"}


def compare(proposal, spec):
    """(§14 seats with no proposed seat, proposed seats that are no §14 seat, proposed seats holding two §14 seats)."""
    hits = {name: [s["name"] for s in proposal["seats"] if is_it(s)] for name, is_it in spec.items()}
    missing = sorted(n for n, h in hits.items() if not h)
    extra = sorted(s["name"] for s in proposal["seats"] if not any(s["name"] in h for h in hits.values()))
    merged = sorted({s for h in hits.values() for s in h if sum(s in x for x in hits.values()) > 1})
    return missing, extra, merged


class ExitCheck(unittest.TestCase):
    """M3s: on this repo and on pion, the proposal matches §14 and pion §14 within one seat."""

    def test_pion_matches_its_section_14(self):
        r = M.propose(fixture("pion"))
        self.assertEqual(compare(r, PION_14), ([], [], []))
        pi = next(s for s in r["seats"] if s.get("external"))
        self.assertIn("5 milestones (M0, M1, M2, M3, M4)", pi["why"][0])  # distinct knowledge: 21.7k of docs, a checkout
        self.assertEqual(pi["repo_paths"], {"pi": os.path.expanduser("~/src/pi")})  # absolute, as the draft needs
        core = next(s for s in r["seats"] if core_areas(s))
        self.assertIn("docs/research/team-core.md", [k["path"] for k in core["knowledge"]])
        self.assertIn("scripts", core["areas"])  # pion's scripts/ vendors core: it shares commits with core, not ext

    def test_claude_team_matches_its_section_14_within_one_seat(self):
        r = M.propose(fixture("claude-team"), presenter=True)  # §14's presenter is there because the human asked
        missing, extra, merged = compare(r, CLAUDE_TEAM_14)
        # cmux's code is two files inside lib/claude_team (areas are directories, §8.1), and its 9.0k of docs are under
        # 10k with one milestone (M2): its docs go to the runtime seat, now over the budget (67.3k), which is where
        # §14 splits cmux off by hand. So the proposal is §14 less the cmux seat
        self.assertEqual((missing, extra, merged), (["cmux"], [], []))
        runtime = next(s for s in r["seats"] if CLAUDE_TEAM_14["runtime"](s))
        self.assertEqual([k["path"] for k in runtime["knowledge"][:3]],
                         ["docs/research/claude-code.md", "docs/research/cmux.md", "docs/research/spikes.md"])
        self.assertTrue(any("coupling 0.84" in w for w in runtime["why"]), runtime["why"])
        self.assertIn("claude-team: over the 60.0k budget (67.3k)", r["flags"])
        self.assertTrue(any("no seat's code or docs name it" in f and "claude-desktop" in f for f in r["flags"]))
        self.assertIn("team.local.json", r["contracts"][0]["hints"])  # §14: the member fields core writes
        self.assertIn("team status --json", r["contracts"][0]["hints"])  # §14: the schema runtime writes


def one_map(**over):
    """A small hand-made map: two code areas and their tests."""
    m = {"folder": "/x", "repo": "x", "budget": 60_000, "services": [], "plan": [], "activity": {"days": 90, "areas": {}},
         "areas": [{"path": "api", "kind": "code", "code_tokens": 30_000, "test_tokens": 0, "tokens": 30_000},
                   {"path": "web", "kind": "code", "code_tokens": 20_000, "test_tokens": 0, "tokens": 20_000},
                   {"path": "tests", "kind": "tests", "code_tokens": 0, "test_tokens": 9_000, "tokens": 9_000}],
         "docs": [], "external": {"checkouts": {}, "systems": {}, "uses": {}},
         "coupling": {"commits": 120, "per_area": {"api": 10, "web": 8, "tests": 6},
                      "pairs": [{"a": "api", "b": "web", "both": 2, "either": 16, "coupling": 0.12},
                                {"a": "api", "b": "tests", "both": 5, "either": 11, "coupling": 0.45}],
                      "sets": [["api", "tests"]] * 5 + [["api", "web"]] * 2}}
    m.update(over)
    return m


def code_seats(r):
    return {s["name"]: s["areas"] for s in r["seats"] if s.get("areas")}


class Rules(unittest.TestCase):
    def test_cohesion_keeps_coupled_areas_together_and_splits_the_rest(self):
        m = one_map()
        self.assertEqual(code_seats(M.propose(m)), {"api": ["api", "tests"], "web": ["web"]})
        m["coupling"]["pairs"][0]["coupling"] = 0.5
        self.assertEqual(code_seats(M.propose(m)), {"api": ["api", "tests", "web"]})

    def test_a_small_area_joins_the_seat_it_shares_commits_with(self):
        m = one_map()
        m["areas"].append({"path": "bin", "kind": "code", "code_tokens": 500, "test_tokens": 0, "tokens": 500})
        m["coupling"]["per_area"]["bin"] = 2
        m["coupling"]["sets"] += [["bin", "web"], ["bin", "web"]]
        r = M.propose(m)
        self.assertEqual(code_seats(r)["web"], ["bin", "web"])

    def test_a_part_of_a_split_directory_without_history_stays_with_its_siblings(self):
        m = json.loads(json.dumps(one_map()).replace('"web"', '"web/app"'))
        m["areas"][1]["parent"] = "web"
        m["areas"].append({"path": "web/canvas", "kind": "code", "code_tokens": 15_000, "test_tokens": 0,
                           "tokens": 15_000, "parent": "web"})
        m["coupling"]["per_area"]["web/canvas"] = 1  # vendored once: no evidence it stands apart
        self.assertEqual(code_seats(M.propose(m))["web"], ["web/app", "web/canvas"])
        m["coupling"]["per_area"]["web/canvas"] = 4  # its own history, and no coupling to web/app: a seat of its own
        self.assertEqual(code_seats(M.propose(m)), {"api": ["api", "tests"], "web": ["web/app"], "canvas": ["web/canvas"]})
        m["coupling"].update(commits=1, per_area={"api": 1, "web/app": 1, "web/canvas": 1, "tests": 1})
        seats = code_seats(M.propose(m))  # no history at all: it stands by size (tests joins the smallest seat)
        self.assertEqual((seats["web"], seats["canvas"]), (["web/app"], ["tests", "web/canvas"]))

    def test_distinct_knowledge_needs_material_milestones_and_a_checkout(self):
        sy = {"docs": ["docs/research/ext-api.md"], "tokens": 12_000, "checkout": "~/src/ext", "milestones": ["M0", "M2"]}
        m = one_map(docs=[{"path": "docs/research/ext-api.md", "tokens": 12_000, "headings": [], "names": {"web": 3}}],
                    external={"checkouts": {}, "systems": {"ext": dict(sy)}, "uses": {}},
                    plan=[{"id": "M0", "text": "ext", "areas": [], "systems": ["ext"], "doc": "docs/design.md"},
                          {"id": "M1", "text": "", "areas": [], "systems": [], "doc": "docs/design.md"},
                          {"id": "M2", "text": "ext", "areas": [], "systems": ["ext"], "doc": "docs/design.md"}])
        ext = [s for s in M.propose(m)["seats"] if s.get("external")]
        self.assertEqual([(s["name"], s["repos"], s["staffing"]) for s in ext], [("ext", ["ext"], "active")])
        for change in ({"checkout": None}, {"milestones": ["M2"]}, {"tokens": 9_000}):
            m2 = copy.deepcopy(m)
            m2["external"]["systems"]["ext"].update(change)
            r = M.propose(m2)
            self.assertFalse([s for s in r["seats"] if s.get("external")], change)
            web = next(s for s in r["seats"] if s["name"] == "web")  # its docs name web: web reads them
            self.assertEqual(web["knowledge"][0]["path"], "docs/research/ext-api.md")
            self.assertTrue(any(w.startswith("ext (") and "is read here" in w for w in web["why"]), web["why"])

    def test_few_commits_make_coupling_unknown_and_split_by_size_and_docs(self):
        """A repo with under FEW_COMMITS commits (a squashed import: one commit touches everything) gives no coupling
        evidence: areas split by size, a small area joins by parent, then docs, then the smallest seat."""
        m = one_map(docs=[{"path": "docs/web.md", "tokens": 2_000, "headings": [], "names": {"bin": 2, "web": 4}}])
        m["areas"].append({"path": "bin", "kind": "code", "code_tokens": 500, "test_tokens": 0, "tokens": 500})
        m["coupling"] = {"commits": 1, "per_area": {"api": 1, "web": 1, "tests": 1, "bin": 1},
                         "pairs": [{"a": x, "b": y, "both": 1, "either": 1, "coupling": 1.0}
                                   for x, y in (("api", "web"), ("api", "tests"), ("bin", "web"), ("api", "bin"))],
                         "sets": [["api", "bin", "tests", "web"]]}
        r = M.propose(m)
        self.assertEqual(code_seats(r), {"api": ["api"], "web": ["bin", "tests", "web"]})
        web = next(s for s in r["seats"] if s["name"] == "web")  # bin (docs/web.md names it and web) has no why line: < 1k
        self.assertIn("tests joins: coupling unknown, the smallest seat", web["why"])
        for st in r["seats"]:
            if st.get("areas"):
                self.assertIn("coupling unknown: 1 commit(s) of history (under 30); seats split by size and docs",
                              st["why"])
                self.assertFalse([w for w in st["why"] if w.startswith("changes together")])
        self.assertIn("1 commit(s) of history: coupling unknown, seats split by size and docs", r["flags"])
        self.assertEqual(r["contracts"], [])  # no shared-commit evidence; no design doc names both
        shuffled = copy.deepcopy(m)  # ties break on the seats' areas, not on the map's order
        shuffled["areas"].reverse()
        self.assertEqual(code_seats(M.propose(shuffled)), code_seats(r))
        even = copy.deepcopy(m)  # web + bin (doc) = api = 30k when tests comes: the tie still picks the same seat
        even["areas"][1]["code_tokens"] = even["areas"][1]["tokens"] = 29_500
        picks = {json.dumps(code_seats(M.propose(x)), sort_keys=True) for x in (even, {**even, "areas": even["areas"][::-1]})}
        self.assertEqual(len(picks), 1, picks)
        m["coupling"]["commits"] = M.FEW_COMMITS  # enough history: shared commits decide again (a tie: the largest)
        self.assertEqual(code_seats(M.propose(m)), {"api": ["api", "bin", "tests"], "web": ["web"]})

    def test_a_small_folder_is_one_seat_and_an_empty_one_only_profile_seats(self):
        m = one_map()
        for a in m["areas"]:
            a["code_tokens"] = a["tokens"] = 900
        self.assertEqual(list(code_seats(M.propose(m)).values()), [["api", "tests", "web"]])
        empty = one_map(areas=[], coupling={"commits": 0, "per_area": {}, "pairs": [], "sets": []})
        self.assertEqual([s["role"] for s in M.propose(empty)["seats"]], ["reviewer"])

    def test_an_external_seat_never_takes_a_code_seats_name(self):
        m = json.loads(json.dumps(one_map()).replace('"web"', '"ext"'))
        m["external"]["systems"]["ext"] = {"docs": [], "tokens": 12_000, "checkout": "/src/ext", "milestones": ["M0", "M1"]}
        m["plan"] = [{"id": "M0", "text": "", "areas": [], "systems": ["ext"], "doc": "d"},
                     {"id": "M1", "text": "", "areas": [], "systems": ["ext"], "doc": "d"}]
        names = [s["name"] for s in M.propose(m)["seats"]]
        self.assertEqual(names, ["api", "ext", "ext-2", "reviewer"])

    def test_a_path_inside_a_split_directory_names_only_its_part(self):
        areas = [{"path": "web/server", "kind": "code", "tokens": 9, "parent": "web"},
                 {"path": "web/ui", "kind": "code", "tokens": 5, "parent": "web"},
                 {"path": "core/.", "kind": "code", "tokens": 3, "parent": "core"},
                 {"path": "core/scripts", "kind": "code", "tokens": 3, "parent": "core"}]
        self.assertEqual(M._mentions("add `web/server/api.py`; edit core/scripts/x.py", areas),
                         {"web/server": 1, "core/scripts": 1})
        self.assertEqual(M._mentions("all of `web/` and core/ here", areas), {"web/server": 1, "core/.": 1})

    def test_your_commits_count_once_per_seat(self):
        m = one_map()
        m["activity"]["areas"] = {"api": {"my_commits": 2, "sessions": 0}, "tests": {"my_commits": 2, "sessions": 0}}
        m["activity"]["my_commit_sets"] = [["api", "tests"], ["api", "tests"]]  # two commits, each in both areas
        api = next(s for s in M.propose(m)["seats"] if s["name"] == "api")
        self.assertIn("your commits in 90 days: 2", api["why"][-1])
        self.assertEqual(api["staffing"], "lazy")  # counted per area it would be 4 (>= 3: active)

    def test_every_seat_has_every_field(self):
        r = M.propose(fixture("pion"), presenter=True)
        self.assertEqual(r["version"], 1)
        self.assertEqual({tuple(s) for s in r["seats"]}, {M.SEAT_FIELDS})
        core = next(s for s in r["seats"] if core_areas(s))
        design = next(k for k in core["knowledge"] if k["path"] == "docs/design.md")
        self.assertTrue(design["sections"] and all(isinstance(t, str) for t in design["sections"]))

    def test_budget_timing_and_profile_seats(self):
        m = one_map(budget=25_000, plan=[{"id": "M0", "text": "", "areas": ["web"], "systems": [], "doc": "d"},
                                         {"id": "M1", "text": "", "areas": [], "systems": [], "doc": "d"},
                                         {"id": "M2", "text": "", "areas": ["api"], "systems": [], "doc": "d"}],
                    services=["Dockerfile"])
        r = M.propose(m, presenter=True)
        by = {s["name"]: s for s in r["seats"]}
        self.assertTrue(any("over the 25.0k budget" in w for w in by["api"]["why"]))
        self.assertEqual(r["flags"], ["api: over the 25.0k budget (30.0k)"])
        self.assertEqual((by["web"]["staffing"], by["api"]["staffing"]), ("active", "lazy"))
        self.assertEqual([s["role"] for s in r["seats"] if not s.get("areas")], ["reviewer", "ops", "presenter"])
        self.assertIn("api/**", by["api"]["owns"])
        self.assertIn(".team/seats/api/**", by["api"]["owns"])  # the seat's own team files, as the draft defaults them


class Map(unittest.TestCase):
    """map_folder on a small git repo with history, docs, a plan and an external checkout."""

    def git(self, cwd, *args):
        subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, env=dict(os.environ, **GITENV))

    def write(self, rel, text, root=None):
        p = os.path.join(root or self.repo, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def commit(self, *files):
        for rel, text in files:
            self.write(rel, text)
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-q", "-m", "c")

    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.repo, self.ext = os.path.join(self.dir, "repo"), os.path.join(self.dir, "ext")
        for d in (self.repo, self.ext):
            os.makedirs(d)
            self.git(d, "init", "-q")
            self.git(d, "config", "user.email", "t@e")
        self.write("README.md", "ext\n", self.ext)
        self.git(self.ext, "add", "-A")
        self.git(self.ext, "commit", "-q", "-m", "x")
        self.commit(("lib/pkg/a.py", "a" * 8000), ("tests/test_a.py", "t" * 400), ("README.md", "# x\n"),
                    ("package-lock.json", "{}" * 9000), ("lib/pkg/logo.bin", "\0" * 9000),  # no code: left out
                    ("docs/guide/howto.md", "how to"))
        for i in range(3):
            self.commit((f"lib/pkg/a{i}.py", "a" * 40), (f"tests/test_a{i}.py", "t" * 40))
        self.commit(("web/ui/app.js", "w" * 4000), ("web/server/main.js", "s" * 4000))
        self.commit(("docs/design.md", "# D\n\n## 3. Parts\n`lib/pkg` writes `state.json`; `web/` reads it.\n\n"
                                       "## 10. Milestones\n| # | What |\n|---|---|\n| M0 | ext spike in `~/ext` |\n"
                                       "| M1 | `lib/pkg` core |\n| M2 | web on ext |\n"),
                    ("docs/research/ext-api.md", "## API\n" + "e" * 4000), ("docs/research/notes.md", "n" * 400))

    def test_areas_docs_coupling_external_and_plan(self):
        with mock.patch.dict(os.environ, {"HOME": self.dir}):
            m = M.map_folder(self.repo, budget=1_500)
        areas = {a["path"]: a for a in m["areas"]}
        self.assertEqual(sorted(areas), [".", "docs", "lib/pkg", "tests", "web/server", "web/ui"])  # web split, lib/pkg not
        self.assertEqual((areas["lib/pkg"]["code_tokens"], areas["tests"]["kind"], areas["web/ui"]["parent"]),
                         (2030, "tests", "web"))
        pair = next(p for p in m["coupling"]["pairs"] if (p["a"], p["b"]) == ("lib/pkg", "tests"))
        self.assertEqual((pair["both"], pair["either"], pair["coupling"]), (4, 4, 1.0))
        design = next(d for d in m["docs"] if d["path"] == "docs/design.md")
        self.assertEqual(design["names"], {"lib/pkg": 2, "web/ui": 1})  # `web/` counts for its largest part
        self.assertEqual(design["design_sections"][0]["terms"], ["state.json"])
        self.assertEqual(m["external"]["checkouts"]["ext"]["path"], "~/ext")
        self.assertEqual(m["external"]["systems"]["ext"],
                         {"docs": ["docs/research/ext-api.md"], "tokens": 1001, "checkout": "~/ext",
                          "milestones": ["M0", "M2"]})
        self.assertIn("notes", m["external"]["systems"])  # a research doc is about something else; a guide isn't
        self.assertNotIn("howto", m["external"]["systems"])
        self.assertEqual([(r["id"], r["areas"], r["systems"]) for r in m["plan"]],
                         [("M0", [], ["ext"]), ("M1", ["lib/pkg"], []), ("M2", [], ["ext"])])
        self.assertEqual(m["activity"]["areas"]["lib/pkg"]["my_commits"], 4)
        self.assertIn("lib/pkg ~ tests: 1.0 (4 of 4)", M.render_map(m))

    def test_cli_map_and_propose_by_area(self):
        def cli(*args):
            r = subprocess.run([sys.executable, os.path.join(SCRIPTS, "team_cli.py"), "create", *args],
                               capture_output=True, text=True, env=dict(os.environ, HOME=self.dir, **GITENV), timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout
        m = json.loads(cli("map", "--folder", self.repo, "--budget", "1500", "--json"))
        self.assertEqual(m["budget"], 1500)
        r = json.loads(cli("propose", "--folder", self.repo, "--presenter", "--json"))
        self.assertEqual((r["mode"], r["seats"][-1]["role"]), ("areas", "presenter"))
        self.assertIn("why:", cli("propose", "--folder", self.repo))


if __name__ == "__main__":
    unittest.main()
