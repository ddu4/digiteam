"""Tests for scripts/catalog.py with a synthetic ~/.copilot: session-store.db, data.db, session-state
dirs (with and without workspace.yaml / events.jsonl), capsule and harvest dirs. Covers listing, badges,
fallbacks when a database is missing, search, per-seat suggestions, project matching and the repo-mode
seat proposal.

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_catalog.py' -v
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone

SCRIPTS = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
sys.path.insert(0, SCRIPTS)
import catalog as C  # noqa: E402

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)


def sid(n):
    return f"{n:08x}-0000-4000-8000-{n:012x}"


def make_db(path, ddl, rows):
    con = sqlite3.connect(path)
    try:
        con.executescript(ddl)
        for sql, vals in rows:
            con.executemany(sql, vals)
        con.commit()
    finally:
        con.close()


class Home(unittest.TestCase):
    """A fake HOME with five sessions:
    1  in session-store + app name, cwd in the api checkout, capsule, 12 turns, newest
    2  in session-store only (summary), cwd elsewhere, repository owner/api
    3  session-state only (workspace.yaml), title mentions 'billing', archived in data.db
    4  capsule reducer run (cwd inside the capsule home): automation
    5  session-state dir without events.jsonl: never listed
    """

    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp())
        self._env = {k: os.environ.get(k) for k in ("HOME", "CAPSULE_HOME")}
        os.environ["HOME"] = self.home
        os.environ.pop("CAPSULE_HOME", None)
        C._real.cache_clear()
        c = os.path.join(self.home, ".copilot")
        self.api = os.path.join(self.home, "src", "api")
        os.makedirs(self.api)
        st = os.path.join(c, "session-state")
        for n, (cwd, ts) in {1: (self.api, 1000), 2: ("/work/other", 900), 3: (self.home + "/src/billing", 800),
                              4: (os.path.join(c, "capsule", sid(1)), 1100)}.items():
            d = os.path.join(st, sid(n))
            os.makedirs(d)
            with open(os.path.join(d, "events.jsonl"), "w") as f:
                f.write("{}\n")
            os.utime(os.path.join(d, "events.jsonl"), (1_760_000_000 + ts, 1_760_000_000 + ts))
            if n == 3:
                with open(os.path.join(d, "workspace.yaml"), "w") as f:
                    f.write(f"id: {sid(3)}\ncwd: {cwd}\nrepository: owner/billing\nbranch: main\n"
                            "summary: Fix billing export\ncreated_at: 2026-09-01T00:00:00Z\n")
            if n == 4:
                with open(os.path.join(d, "workspace.yaml"), "w") as f:
                    f.write(f"id: {sid(4)}\ncwd: {cwd}\nsummary: You are the capsule reducer\n")
        os.makedirs(os.path.join(st, sid(5)))
        make_db(os.path.join(c, "session-store.db"),
                "CREATE TABLE sessions(id, cwd, repository, branch, summary, created_at, updated_at);"
                "CREATE TABLE turns(session_id, turn_index);",
                [("INSERT INTO sessions VALUES (?,?,?,?,?,?,?)",
                  [(sid(1), self.api, "owner/api", "feat", "first prompt", "2026-10-01T00:00:00Z", "2026-10-19T00:00:00Z"),
                   (sid(2), "/work/other", "owner/api", "main", "Review api pull request", "2026-09-01T00:00:00Z",
                    "2026-10-10T00:00:00Z")]),
                 ("INSERT INTO turns VALUES (?,?)", [(sid(1), i) for i in range(12)] + [(sid(2), 0)])])
        make_db(os.path.join(c, "data.db"),
                "CREATE TABLE workspaces(session_id, name, archived_at, updated_at);"
                "CREATE TABLE projects(id, name, main_repo_path, github_owner, github_repo, last_opened_at, container_kind);",
                [("INSERT INTO workspaces VALUES (?,?,?,?)",
                  [(sid(1), "API seat work", None, "2026-10-20T00:00:00Z"), (sid(3), "", "2026-10-01", None)]),
                 ("INSERT INTO projects VALUES (?,?,?,?,?,?,?)",
                  [("p-api", "api", self.api, "owner", "api", "2026-10-19T00:00:00Z", "repository"),
                   ("p-api-old", "api", "/elsewhere/api", "owner", "api", "2026-10-20T00:00:00Z", "repository"),
                   ("p-ctx", "ctx", self.home + "/ctx", "acme", "ctx", "2026-10-01", "repository")])])
        cap = os.path.join(c, "capsule", sid(1))
        os.makedirs(cap)
        with open(os.path.join(cap, "capsule.json"), "w") as f:
            json.dump({"thread_label": "API memory", "items": [{"status": "active"}, {"status": "retired"}, {}]}, f)
        open(os.path.join(cap, "inject-off"), "w").close()
        hv = os.path.join(c, "capsule", ".harvest", sid(2))
        os.makedirs(hv)
        with open(os.path.join(hv, "harvest.jsonl"), "w") as f:
            f.write('{"id": "h-a", "status": "active"}\n{"id": "h-b", "status": "obsolete"}\n')

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        C._real.cache_clear()
        shutil.rmtree(self.home, ignore_errors=True)


class Listing(Home):
    def test_sources_merge_with_badges(self):
        rows = {r["id"]: r for r in C.list_sessions()}
        self.assertEqual(set(rows), {sid(1), sid(2), sid(3), sid(4)})
        a = rows[sid(1)]
        self.assertEqual((a["name"], a["name_source"], a["turns"]), ("API seat work", "app", 12))
        self.assertEqual(a["capsule"], {"label": "API memory", "active": 2, "injecting": False})
        self.assertEqual(rows[sid(2)]["name"], "Review api pull request")
        self.assertEqual(rows[sid(2)]["name_source"], "summary")
        self.assertEqual(rows[sid(2)]["harvest"], {"active": 1, "running": False})
        b = rows[sid(3)]
        self.assertEqual((b["name"], b["cwd"], b["repository"], b["turns"]), ("Fix billing export", self.home + "/src/billing", "owner/billing", None))
        self.assertTrue(b["archived"])
        self.assertTrue(rows[sid(4)]["automation"])
        self.assertFalse(a["automation"])

    def test_order_exclude_and_archived(self):
        ids = [r["id"] for r in C.list_sessions()]
        self.assertEqual(ids[0], sid(1))  # data.db updated_at 2026-10-20 is the newest activity
        self.assertNotIn(sid(1), [r["id"] for r in C.list_sessions(exclude={sid(1)})])
        self.assertNotIn(sid(3), [r["id"] for r in C.list_sessions(with_archived=False)])

    def test_missing_databases_fall_back_to_session_state(self):
        os.remove(os.path.join(self.home, ".copilot", "session-store.db"))
        os.remove(os.path.join(self.home, ".copilot", "data.db"))
        rows = {r["id"]: r for r in C.list_sessions()}
        self.assertEqual(set(rows), {sid(1), sid(2), sid(3), sid(4)})
        self.assertEqual(rows[sid(3)]["name"], "Fix billing export")
        self.assertEqual(rows[sid(1)]["name"], "")
        self.assertEqual(C.app_projects(), [])

    def test_search(self):
        ss = C.list_sessions()
        self.assertEqual([r["id"] for r in C.search(ss, "billing")["items"]], [sid(3)])
        self.assertEqual({r["id"] for r in C.search(ss, "owner/api")["items"]}, {sid(1), sid(2)})
        self.assertEqual(C.search(ss, "api memory")["items"][0]["id"], sid(1))  # capsule label
        self.assertEqual(C.search(ss, "API REVIEW")["total"], 1)
        self.assertEqual([r["id"] for r in C.search(ss, "", cwd_under=self.home + "/src")["items"]], [sid(1), sid(3)])
        page = C.search(ss, "", limit=1, offset=1)
        self.assertEqual((page["total"], len(page["items"])), (4, 1))
        self.assertEqual(C.search(ss, sid(2)[:8])["items"][0]["id"], sid(2))


class Suggest(Home):
    def test_ranking_and_reasons(self):
        ss = C.list_sessions()
        seat = {"name": "api", "repos": ["api"], "repo_paths": {"api": self.api}}
        got = C.suggest(ss, seat, now=NOW)
        self.assertEqual([g["id"] for g in got], [sid(1), sid(2)])
        self.assertIn("cwd in the seat's checkout", got[0]["reasons"])
        self.assertTrue(any(r.startswith("capsule") for r in got[0]["reasons"]))
        self.assertIn("repository owner/api", got[1]["reasons"])
        self.assertGreater(got[0]["score"], got[1]["score"])

    def test_title_words_and_threshold(self):
        ss = C.list_sessions()
        got = C.suggest(ss, {"name": "billing", "repos": [], "service": "billing export"}, now=NOW)
        self.assertEqual([g["id"] for g in got], [sid(3)])
        self.assertEqual(C.suggest(ss, {"name": "billing", "repos": []}, now=NOW), [])  # one word is not enough
        self.assertEqual(C.suggest(ss, {"name": "zzz", "repos": ["nothing"]}, now=NOW), [])

    def test_automation_runs_are_never_suggested(self):
        ss = C.list_sessions()
        got = C.suggest(ss, {"name": "capsule", "repos": ["capsule"], "repo_paths": {"capsule": self.home + "/.copilot/capsule"}}, now=NOW)
        self.assertNotIn(sid(4), [g["id"] for g in got])


class Projects(Home):
    def test_normalize_shapes(self):
        a = C.normalize_projects({"projects": [{"id": "1", "name": "x", "path": "/p", "repo": "o/x"}, {"name": "no id"}]})
        self.assertEqual(a, [{"id": "1", "name": "x", "main_repo_path": "/p", "github_repo": "o/x", "last_opened_at": None,
                              "container_kind": None, "source": "list_projects"}])

    def test_match_repo_prefers_the_context_root_then_recency(self):
        pj = C.app_projects()
        m = C.match_repo(pj, "api", root=self.home)
        self.assertEqual(m["flag"], "duplicate")
        self.assertEqual(m["pick"]["id"], "p-api")  # under the root wins over a more recent one elsewhere
        m = C.match_repo(pj, "api", root="/nowhere")
        self.assertEqual(m["pick"]["id"], "p-api-old")  # then most recently opened
        m = C.match_repo(pj, "api", root="/nowhere", prefer="/elsewhere/../" + self.api.lstrip("/"))
        self.assertEqual(m["pick"]["id"], "p-api")  # a known checkout path wins over both
        self.assertEqual(C.match_repo(pj, "ghost")["flag"], "missing")
        f = C.match_folder(pj, self.home + "/ctx")
        self.assertEqual((f["pick"]["id"], f["flag"]), ("p-ctx", None))
        self.assertEqual(C.match_folder(pj, "/x", "acme/ctx")["pick"]["id"], "p-ctx")


class FillProjects(Home):
    def test_project_then_checkout_then_note(self):
        ctx = self.home + "/ctx"
        os.makedirs(ctx + "/web")
        d = {"team": {"folder": ctx}, "seat": [
            {"name": "api", "role": "repo", "repos": ["api"]},
            {"name": "web", "role": "repo", "repos": ["web"]},
            {"name": "ghost", "role": "repo", "repos": ["ghost"]},
            {"name": "keep", "role": "repo", "repos": ["api"], "repo_paths": {"api": "/mine"}, "project_id": "x"},
            {"name": "reviewer", "role": "reviewer"}]}
        notes = C.fill_projects(d, C.app_projects())
        api, web, ghost, keep, rev = d["seat"]
        self.assertEqual((api["project_id"], api["repo_paths"]), ("p-api", {"api": self.api}))  # existing dir wins
        self.assertEqual(web["repo_paths"], {"web": ctx + "/web"})
        self.assertNotIn("project_id", web)
        self.assertNotIn("repo_paths", ghost)
        self.assertEqual((keep["project_id"], keep["repo_paths"]), ("x", {"api": "/mine"}))
        self.assertNotIn("repo_paths", rev)
        self.assertTrue(any("ghost: no checkout" in n for n in notes))
        self.assertTrue(any("api: 2 projects" in n for n in notes))

    def test_a_seat_by_area_works_in_the_folders_own_repo(self):
        top = self.home + "/mono"
        os.makedirs(top + "/svc")
        subprocess.run(["git", "init", "-q", top], check=True, capture_output=True)
        d = {"team": {"folder": top + "/svc"}, "seat": [{"name": "core", "role": "repo", "repos": ["mono"]}]}
        self.assertEqual(C.fill_projects(d, []), [])
        self.assertEqual(d["seat"][0]["repo_paths"], {"mono": top})  # the repo holding the folder, not <folder>/mono
        os.makedirs(top + "/svc/mono")  # a package named like the repo (django/django) is no checkout
        d["seat"][0].pop("repo_paths")
        C.fill_projects(d, [])
        self.assertEqual(d["seat"][0]["repo_paths"], {"mono": top})


class Propose(Home):
    def pre(self, rows):
        return {"folder": self.home + "/ctx", "git": {"owner": "acme", "repo": "ctx"}, "subrepos": rows}

    def row(self, name, checkout=None, m30=0, m90=0):
        return {"name": name, "checkout": checkout, "is_git": bool(checkout), "remote": None, "last_commit": None,
                "my_commits_30d": m30, "my_commits_90d": m90}

    def test_staffing_grouping_and_profile_seats(self):
        rows = [self.row("api", self.api, m30=3, m90=5), self.row("queue-server"), self.row("queue-worker"),
                self.row("ui-tools"), self.row("ui-agents"), self.row("billing-backend", "/x", m90=2)]
        out = C.propose(self.pre(rows), C.app_projects(), C.list_sessions(), "dev", now=NOW)
        seats = {s["name"]: s for s in out["seats"]}
        self.assertEqual(seats["api"]["staffing"], "active")
        self.assertEqual(seats["api"]["project_id"], "p-api")
        self.assertEqual(seats["api"]["project_flag"], "duplicate")
        self.assertEqual(seats["billing-backend"]["staffing"], "lazy")
        self.assertEqual(seats["queue"]["repos"], ["queue-server", "queue-worker"])
        self.assertEqual(seats["queue"]["staffing"], "dormant")
        self.assertIn("ui-tools", seats)  # 'ui' is too short a token to group on
        self.assertNotIn("ui", seats)
        self.assertEqual((seats["reviewer"]["role"], seats["ops"]["role"]), ("reviewer", "ops"))
        self.assertNotIn("skills", seats["ops"])  # no default skills: they are environment-specific
        self.assertEqual(seats["api"]["suggested_threads"][0]["id"], sid(1))
        self.assertTrue(any("ui-tools: missing project" in f for f in out["flags"]))
        self.assertFalse(any("queue" in f for f in out["flags"]))  # grouped dormant repos are not flagged
        self.assertEqual(out["context_project"]["pick"]["id"], "p-ctx")

    def test_group_name_never_clashes_with_another_seat(self):
        rows = [self.row("search", self.api, m30=3), self.row("search-api"), self.row("search-indexer"),
                self.row("ops-a"), self.row("ops-b"), self.row("idx-a"), self.row("idx-b")]
        out = C.propose(self.pre(rows), [], [], "dev", now=NOW)
        names = [s["name"] for s in out["seats"]]
        self.assertEqual(len(names), len(set(names)), names)
        self.assertIn("search-api", names)  # left as its own seat: 'search' is taken
        self.assertIn("ops-a", names)       # 'ops' is the profile's ops seat
        self.assertIn("idx", names)         # no clash: still grouped

    def test_recent_sessions_make_a_seat_active_and_ops_profile_seats(self):
        hint = C.staffing_hint(self.row("api", self.api), C.list_sessions(), NOW)
        self.assertEqual(hint[0], "active")
        out = C.propose(self.pre([self.row("svc")]), [], [], "ops", now=NOW)
        roles = [(s["name"], s["role"], s["staffing"]) for s in out["seats"]]
        self.assertEqual(roles, [("svc", "service", "dormant"), ("access", "access", "active"),
                                 ("reviewer", "reviewer", "active")])


if __name__ == "__main__":
    unittest.main()
