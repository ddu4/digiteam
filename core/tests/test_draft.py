"""Tests for scripts/draft.py: TOML writer, defaults, validation, and the split into team.toml
(parameters, no ids) and team.local.json (ids).

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_draft.py' -v
"""
import os
import re
import shutil
import sys
import tempfile
import tomllib
import unittest

SCRIPTS = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
sys.path.insert(0, SCRIPTS)
import draft as D  # noqa: E402

SID1 = "11111111-2222-3333-4444-555555555555"
SID2 = "66666666-7777-8888-9999-aaaaaaaaaaaa"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def base(folder, **team):
    return {"team": {"name": "demo", "folder": folder, "profile": "dev", **team},
            "seat": [{"name": "api-service", "role": "repo", "repos": ["api-service"], "sources": [SID1],
                      "project_id": "proj-1"},
                     {"name": "reviewer", "role": "reviewer", "staffing": "lazy"},
                     {"name": "ops", "role": "ops", "staffing": "lazy"}]}


class Toml(unittest.TestCase):
    def test_round_trip_of_every_value_type(self):
        doc = {"t": {"s": 'quote " back \\ nl \n tab \t ctl \x01 ü 中', "i": 3, "f": 1.5, "b": True, "n": None,
                     "l": ["a", 'b"', 1, False], "d": {"plain": "x", "with space": "y"}, "e": {}},
               "seat": [{"name": "a", "repos": []}, {"name": "b", "repo_paths": {"b-repo": "/p/b"}}]}
        back = tomllib.loads(D.dumps(doc))
        self.assertEqual(back["t"]["s"], doc["t"]["s"])
        self.assertEqual(back["t"]["l"], doc["t"]["l"])
        self.assertEqual(back["t"]["d"], doc["t"]["d"])
        self.assertEqual(back["t"]["e"], {})
        self.assertNotIn("n", back["t"])
        self.assertEqual([s["name"] for s in back["seat"]], ["a", "b"])
        self.assertEqual(back["seat"][1]["repo_paths"], {"b-repo": "/p/b"})

    def test_comments_are_written_once(self):
        text = D.dumps({"seat": [{"name": "a"}, {"name": "b"}]}, {"seat": "# seats"})
        self.assertEqual(text.count("# seats"), 1)


class Defaults(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_prefixes_are_unique_and_valid(self):
        taken = set()
        for name in ["blueprint-service", "blueprint-runtime", "example-web", "reviewer", "ops", "access",
                     "a-b-c-d", "xy", "worker", "worker-service"]:
            p = D.suggest_prefix(name, taken)
            self.assertRegex(p, r"^[A-Z]{2,5}$", name)
            self.assertNotIn(p, taken, name)
            taken.add(p)

    def test_normalize_fills_defaults(self):
        d = D.normalize(base(self.dir))
        t = d["team"]
        self.assertEqual(t["worktree_root"], self.dir + "-worktrees")
        self.assertEqual(t["ops_prefix"], "demo-ops-")
        self.assertEqual((t["sharing"], t["git_init"], t["supervisor_mode"]), ("personal", False, "interactive"))
        api, rev, ops = d["seat"]
        self.assertEqual(api["review_repos"], ["api-service"])
        self.assertEqual(api["staffing"], "active")
        self.assertIn(".team/seats/api-service/**", api["owns"])
        self.assertEqual(rev["owns"], [".team/review/**", f".team/seats/{rev['name']}/**"])
        self.assertTrue(rev["long_lived"])
        self.assertIn(".team/incidents/**", ops["owns"])
        self.assertEqual(len({s["prefix"] for s in d["seat"]}), 3)

    def test_member_without_repos_is_named_after_its_repo(self):
        d = D.normalize({"team": {"name": "pay", "folder": self.dir}, "seat": [{"name": "payments-api"}]})
        self.assertEqual((d["seat"][0]["role"], d["seat"][0]["repos"]), ("repo", ["payments-api"]))
        self.assertEqual(D.validate(d)[0], [])

    def test_access_owns_the_calendar_only_in_ops_profile(self):
        d = {"team": {"name": "x", "folder": self.dir, "profile": "ops"}, "seat": [{"name": "access", "role": "access"}]}
        self.assertIn(".team/maintenance.md", D.normalize(d)["seat"][0]["owns"])
        d["team"]["profile"] = "dev"
        self.assertNotIn(".team/maintenance.md", D.normalize(d)["seat"][0]["owns"])

    def test_presenter_defaults(self):
        d = D.normalize({"team": {"name": "demo", "folder": self.dir},
                         "seat": [{"name": "api"}, {"name": "presenter", "role": "presenter"}]})
        p = d["seat"][1]
        self.assertEqual((p["staffing"], p["long_lived"]), ("active", True))
        self.assertEqual(p["owns"], [".team/seats/presenter/**", ".team/out/present/**"])
        self.assertEqual(p["skills"], D.PRESENTER_SKILLS)
        self.assertNotIn("repos", p)
        self.assertNotIn("review_repos", p)
        self.assertEqual(D.validate(d)[0], [])
        mine = D.normalize({"team": {"name": "x", "folder": self.dir},
                            "seat": [{"name": "deck", "role": "presenter", "staffing": "active", "skills": []}]})
        self.assertEqual((mine["seat"][0]["staffing"], mine["seat"][0]["skills"]), ("active", []))

    def test_normalize_does_not_mutate_its_input(self):
        d = base(self.dir)
        D.normalize(d)
        self.assertNotIn("prefix", d["seat"][0])


class Validate(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def errs(self, d):
        return D.validate(D.normalize(d))

    def test_valid_draft(self):
        e, w = self.errs(base(self.dir))
        self.assertEqual(e, [])
        self.assertEqual(w, [])

    def test_team_level_errors(self):
        for team, want in [({"name": "Bad Name"}, "kebab"), ({"folder": "rel/path"}, "absolute"),
                           ({"folder": "/nonexistent/zz"}, "does not exist"), ({"profile": "qa"}, "profile"),
                           ({"sharing": "public"}, "sharing"),
                           ({"host": "vscode"}, "host must be one of copilot, pi, claude (got 'vscode')")]:
            d = base(self.dir)
            d["team"].update(team)
            e, _ = self.errs(d)
            self.assertTrue(any(want in x for x in e), (team, e))

    def test_seat_errors(self):
        cases = [
            (lambda d: d["seat"].append({"name": "api-service", "role": "repo", "repos": ["x"]}), "duplicate seat"),
            (lambda d: d["seat"].append({"name": "supervisor", "role": "ops"}), "reserved"),
            (lambda d: d["seat"][0].update(prefix="toolong"), "prefix"),
            (lambda d: d["seat"][1].update(prefix=d["seat"][0].get("prefix") or "API") or d["seat"][0].update(prefix="API"), "already used"),
            (lambda d: d["seat"][0].update(role="boss"), "role"),
            (lambda d: d["seat"][0].update(staffing="maybe"), "staffing"),
            (lambda d: d["seat"][0].update(role="repo", repos=[], name=""), "kebab-case"),
            (lambda d: d["seat"][0].update(sources=["abc"]), "not a full session id"),
            (lambda d: d["seat"][0].update(reuse=SID1), "both reused"),
            (lambda d: d["seat"][0].update(routed_to="nobody"), "routed_to"),
            (lambda d: d["seat"][0].update(repo_paths={"api-service": "relative"}), "absolute"),
            (lambda d: [s.update(reuse=SID2) for s in d["seat"][1:]], "two seats"),
            (lambda d: d.update(seat=[]), "at least one seat"),
        ]
        for mutate, want in cases:
            d = base(self.dir)
            mutate(d)
            e, _ = self.errs(d)
            self.assertTrue(any(want in x for x in e), (want, e))

    def test_warnings(self):
        d = base(self.dir)
        d["seat"] = [d["seat"][0], {"name": "web", "role": "repo", "repos": ["web"], "sources": [SID1]}]
        _, w = self.errs(d)
        self.assertTrue(any("no reviewer" in x for x in w), w)
        self.assertTrue(any("without an ops seat" in x for x in w), w)
        e, _ = self.errs(d)
        self.assertTrue(any("linked to api-service, web: link it to one seat" in x for x in e), e)
        d = {"team": {"name": "x", "folder": self.dir, "profile": "ops"},
             "seat": [{"name": "svc", "role": "service", "repos": ["svc"], "staffing": "lazy"}]}
        _, w = self.errs(d)
        self.assertTrue(any("without an access seat" in x for x in w), w)
        self.assertTrue(any("describe the service" in x for x in w), w)
        self.assertTrue(any("no active seat" in x for x in w), w)
        d["seat"][0]["repo_paths"] = {"svc": "/nonexistent/svc"}
        _, w = self.errs(d)
        self.assertTrue(any("does not exist on this machine" in x for x in w), w)


class PiDraft(unittest.TestCase):
    """host = "pi": the rules only a Pi draft gets. It comes from the Pi extension's wizard: untrusted input."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def check(self, d):
        return D.validate(D.normalize(d))

    def test_models_must_be_pi_model_values(self):
        for bad in ("-x", "--approve", "@prompt.md", "two words", "tab\there", "nl\n", "m\x9bx"):
            with self.subTest(bad=bad):
                errs = self.check(base(self.dir, host="pi", models={"repo": bad}))[0]
                self.assertIn(f"models.repo: {bad!r} is not a Pi --model value (one word, not starting with - or @)", errs)
                d = base(self.dir, host="pi")
                d["seat"][0]["model"] = bad
                self.assertTrue(any("model " + repr(bad) in e for e in self.check(d)[0]), bad)
        self.assertEqual(self.check(base(self.dir, host="pi", models={"repo": "anthropic/claude-sonnet-5", "default": ""}))[0], [])
        self.assertEqual(self.check(base(self.dir, models={"repo": "-x"}))[0], [])  # Copilot: unchanged

    def test_copilot_settings_are_warned_about_and_left_out(self):
        d = base(self.dir, host="pi", context_project_id="ctx-proj", supervisor_mode="autopilot")
        d["seat"][0]["mode"] = "autopilot"
        n = D.normalize(d)
        errs, warns = D.validate(n)
        self.assertEqual(errs, [])
        for w in ("context_project_id is a Copilot setting", "supervisor_mode is a Copilot setting",
                  "seat api-service: project_id is a Copilot setting", "seat api-service: mode is a Copilot setting"):
            self.assertTrue(any(x.startswith(w) for x in warns), w)
        text = D.to_team_toml(n, "0.1.0")
        self.assertNotIn("supervisor_mode", text)
        self.assertFalse([s for s in tomllib.loads(text)["seat"] if "mode" in s])
        self.assertIn("`!glob` takes paths back\n# out and the last match wins", text)  # owns syntax, above [[seat]]
        loc = D.to_local(n)
        self.assertEqual((loc["projects"], loc["context_project_id"]), ({}, None))
        plain = D.normalize(base(self.dir, host="pi"))  # nothing given, nothing warned
        self.assertFalse([w for w in D.validate(plain)[1] if "Copilot setting" in w and "project_id" not in w])
        cop = D.normalize(base(self.dir, context_project_id="ctx-proj"))  # Copilot: as before
        self.assertIn("supervisor_mode", D.to_team_toml(cop, "0.1.0"))
        self.assertEqual(D.to_local(cop)["projects"], {"api-service": "proj-1"})

    def test_repos_stay_inside_the_folder(self):
        for bad in ("../x", "/etc", "a/../b", "a//b", "./a", "x\n", "a\x9bb"):
            with self.subTest(bad=bad):
                d = base(self.dir, host="pi")
                d["seat"][0]["repos"] = [bad]  # normalize copies it to review_repos: still one error
                msg = f"seat api-service: repo {bad!r} must be a relative path inside the team's folder"
                self.assertEqual(self.check(d)[0].count(msg), 1)
        d = base(self.dir, host="pi")
        d["seat"][0]["repos"] = ["group/sub"]
        self.assertEqual(self.check(d)[0], [])
        d["seat"][0]["repos"] = "api"  # not a list: the error, never a crash
        self.assertIn("seat api-service: repos must be a list of strings", self.check(d)[0])

    def test_the_pi_table(self):
        d = D.normalize({**base(self.dir, host="pi"), "pi": {"stall_minutes": 5}})
        self.assertEqual(D.validate(d)[0], [])
        self.assertEqual(tomllib.loads(D.to_team_toml(d, "0.1.0"))["pi"], {"stall_minutes": 5})
        self.assertEqual(tomllib.loads(D.draft_toml(d))["pi"], {"stall_minutes": 5})  # the draft file keeps it
        for v in (0, -1, True, "10", 1.5):
            with self.subTest(v=v):
                errs = self.check({**base(self.dir, host="pi"), "pi": {"hung_minutes": v}})[0]
                self.assertIn("pi.hung_minutes must be a positive whole number of minutes", errs)
        self.assertIn("pi must be a table (stall_minutes, hung_minutes)", self.check({**base(self.dir, host="pi"), "pi": 5})[0])
        errs, warns = self.check({**base(self.dir, host="pi"), "pi": {"nap_minutes": 3}})
        self.assertIn("pi.nap_minutes is not a setting (stall_minutes, hung_minutes); ignored", warns)
        errs, warns = self.check({**base(self.dir), "pi": {"stall_minutes": 5}})
        self.assertIn('the pi table is for a team with host = "pi"; ignored', warns)
        self.assertNotIn("[pi]", D.to_team_toml(D.normalize({**base(self.dir), "pi": {"stall_minutes": 5}}), "0.1.0"))

    def test_a_shared_pi_team_is_warned_about(self):
        warns = self.check(base(self.dir, host="pi", sharing="shared"))[1]
        self.assertIn("a shared Pi team can't be joined from another machine yet; personal or local works today", warns)

    def test_a_trailing_newline_never_passes_an_id_prefix_or_key(self):
        for host in ("copilot", "pi"):
            d = base(self.dir, host=host)
            d["seat"][0]["sources"] = [SID1 + "\n"]
            d["seat"][1]["reuse"] = SID1[:-1] + "9\n"
            d["seat"][2]["prefix"] = "OPS\n"
            errs = self.check(d)[0]
            self.assertTrue(any("is not a full session id" in e and "linked thread" in e for e in errs), (host, errs))
            self.assertTrue(any("reuse" in e and "is not a full session id" in e for e in errs), (host, errs))
            self.assertIn("seat ops: prefix must be 2-5 capital letters", errs)
        text = D.dumps({"models": {"repo\n": "x"}})  # a key with a newline is quoted, never written bare
        self.assertEqual(tomllib.loads(text)["models"], {"repo\n": "x"})


class Split(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_team_toml_has_no_ids_and_parses(self):
        d = base(self.dir, context_project_id="ctx-proj")
        d["seat"][1]["reuse"] = SID2
        d = D.normalize(d)
        text = D.to_team_toml(d, "0.1.0", "/x/capsule")
        self.assertIsNone(UUID.search(text), "session ids must stay out of team.toml")
        self.assertNotIn("proj-1", text)
        self.assertNotIn("ctx-proj", text)
        cfg = tomllib.loads(text)
        self.assertEqual(cfg["team"]["context_root"], self.dir)
        self.assertEqual(cfg["metrics"]["headline_types"], D.HEADLINES["dev"])
        self.assertEqual(cfg["toolkit"], {"version": "0.1.0", "capsule_cli": "/x/capsule"})
        self.assertEqual([s["name"] for s in cfg["seat"]], ["api-service", "reviewer", "ops"])
        self.assertNotIn("sources", cfg["seat"][0])
        loc = D.to_local(d)
        self.assertEqual(loc["sources"], {"api-service": [SID1]})
        self.assertEqual(loc["reuse"], {"reviewer": SID2})
        self.assertEqual(loc["projects"], {"api-service": "proj-1"})
        self.assertEqual(loc["context_project_id"], "ctx-proj")
        self.assertIsNone(loc["supervisor"])

    def test_pi_host_in_team_toml_and_local(self):
        d = D.normalize(base(self.dir, host="pi"))
        self.assertEqual(self.errs_of(d), [])
        text = D.to_team_toml(d, "0.1.0")
        cfg = tomllib.loads(text)
        self.assertEqual(cfg["team"]["host"], "pi")
        self.assertNotIn("pi", cfg)  # thresholds are commented defaults the Pi extension reads
        self.assertIn("# [pi]\n# stall_minutes = 10\n# hung_minutes = 20\n", text)
        rec = {"pi_agent_dir": "/a", "pi_session_dir": "/a/teams/demo-1/sessions", "pi_session_roots": []}
        self.assertEqual(D.to_local(d, rec)["paths"], rec)
        self.assertNotIn("paths", D.to_local(d))
        shared = D.normalize(base(self.dir, host="pi", sharing="shared"))
        loc = D.to_local(shared, rec)
        self.assertEqual(loc["paths"]["context_root"], self.dir)  # the shared machine paths stay
        self.assertEqual(loc["paths"]["pi_session_dir"], rec["pi_session_dir"])

    def test_copilot_team_toml_has_no_host_or_pi_lines(self):
        for team in ({}, {"host": "copilot"}):
            with self.subTest(team=team):
                text = D.to_team_toml(D.normalize(base(self.dir, **team)), "0.1.0")
                self.assertNotIn("host", tomllib.loads(text)["team"])
                self.assertNotIn("[pi]", text)

    def errs_of(self, d):
        return D.validate(d)[0]

    def test_routing_follows_the_access_seat(self):
        d = D.normalize({"team": {"name": "x", "folder": self.dir, "profile": "ops"},
                         "seat": [{"name": "svc", "role": "service", "repos": ["svc"], "service": "s"},
                                  {"name": "keys", "role": "access"},
                                  {"name": "old", "role": "service", "repos": ["old"], "staffing": "dormant",
                                   "routed_to": "keys"}]})
        cfg = tomllib.loads(D.to_team_toml(d))
        self.assertEqual(cfg["routing"], {"kinds": {"secret_ref": "keys"}, "due": "keys"})
        self.assertEqual(cfg["seat"][2]["routed_to"], "keys")
        d["team"]["profile"] = "dev"
        self.assertNotIn("due", tomllib.loads(D.to_team_toml(d))["routing"])

    def test_models_in_team_toml(self):
        d = base(self.dir)
        d["team"]["models"] = {"repo": "claude-sonnet-5.5", "reviewer": "", "x": 3}
        d["seat"][0]["model"] = "gpt-5.6-luna"
        cfg = tomllib.loads(D.to_team_toml(D.normalize(d)))
        self.assertEqual(cfg["models"], {"repo": "claude-sonnet-5.5"})
        self.assertEqual(cfg["seat"][0]["model"], "gpt-5.6-luna")
        self.assertNotIn("model", cfg["seat"][1])
        self.assertEqual(tomllib.loads(D.to_team_toml(D.normalize(base(self.dir))))["models"], {})

    def test_presenter_seat_in_team_toml(self):
        raw = base(self.dir)
        raw["seat"].append({"name": "presenter", "role": "presenter"})
        d = D.normalize(raw)
        self.assertEqual(D.validate(d)[0], [])
        cfg = tomllib.loads(D.to_team_toml(d))
        self.assertEqual((cfg["seat"][-1]["role"], cfg["seat"][-1]["staffing"]), ("presenter", "active"))
        self.assertNotIn("presenter", cfg)  # narration settings live in [tts], added by hand when wanted
        self.assertNotIn("tts", cfg)

    def test_draft_toml_round_trip(self):
        d = D.normalize(base(self.dir))
        back = D.normalize(D.loads(D.draft_toml(d)))
        self.assertEqual(back["seat"], d["seat"])
        self.assertEqual(back["team"], d["team"])


class Owns(unittest.TestCase):
    def test_code_areas_in_owns_keep_the_seats_own_files(self):
        d = D.normalize(base("/tmp/demo"))
        d["seat"][0]["owns"] = ["api/**"]  # a seat by area (create propose), or renamed in the canvas
        d["seat"][1].pop("owns", None)
        d = D.normalize(d)
        n0, n1 = d["seat"][0]["name"], d["seat"][1]["name"]
        self.assertEqual(d["seat"][0]["owns"], ["api/**", f".team/seats/{n0}/**", f".team/cards/{n0}.md"])
        self.assertIn(f".team/seats/{n1}/**", d["seat"][1]["owns"])


class ClaudeDraft(unittest.TestCase):
    """host = "claude": the host stays in team.toml; no Copilot modes or app projects; no reuse (a seat is new)."""

    def test_claude_draft_keeps_its_host_and_drops_copilot_settings(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        d = D.normalize(base(folder, host="claude", context_project_id="proj-ctx"))
        self.assertEqual(D.validate(d)[0], [])
        toml = tomllib.loads(D.to_team_toml(d))
        self.assertEqual(toml["team"]["host"], "claude")
        self.assertNotIn("supervisor_mode", toml["team"])
        self.assertNotIn("pi", toml)
        self.assertTrue(all("mode" not in s for s in toml["seat"]))
        loc = D.to_local(d)
        self.assertEqual((loc["context_project_id"], loc["projects"]), (None, {}))

    def test_reuse_is_refused_on_claude(self):
        d = base(tempfile.gettempdir(), host="claude")
        d["seat"][1]["reuse"] = SID2
        errs, _ = D.validate(D.normalize(d))
        self.assertTrue(any("reuse is not available on Claude Code" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
