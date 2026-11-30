"""Tests for sharing a team through its context repo (scripts/join.py, team_cli.py create share|join,
team.py paths|share): convert a personal team, commit it, a teammate clones and joins, shares a change.

Real git with a bare "origin"; no app, no network.

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_join.py' -v
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.normpath(os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
import draft as D  # noqa: E402
import join as J  # noqa: E402
import preflight as PF  # noqa: E402
import scaffold as S  # noqa: E402

GITENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e",
          "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e"}
PROJ = "abcdef01-0000-4000-8000-000000000001"
SID = "0a1b2c3d-0000-4000-8000-00000000000a"


def git(cwd, *args):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, env=dict(os.environ, **GITENV))
    if r.returncode:
        raise AssertionError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout.strip()


class Shared(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="team-join-"))
        self._env = {k: os.environ.get(k) for k in list(GITENV) + ["CAPSULE_CLI"]}
        os.environ.update(GITENV)
        os.environ["CAPSULE_CLI"] = os.path.join(self.dir, "no-capsule")
        self.origin = os.path.join(self.dir, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        self.alice = self.clone("alice")
        with open(os.path.join(self.alice, "README.md"), "w") as f:
            f.write("context\n")
        git(self.alice, "add", "README.md")
        git(self.alice, "commit", "-qm", "init")
        git(self.alice, "push", "-q", "origin", "HEAD:main")
        git(self.alice, "remote", "set-head", "origin", "main")
        os.makedirs(os.path.join(self.alice, "api"))
        d = D.normalize({"team": {"name": "demo", "folder": self.alice, "profile": "dev", "sharing": "personal"},
                         "seat": [{"name": "api", "role": "repo", "repos": ["api"], "project_id": PROJ,
                                   "repo_paths": {"api": os.path.join(self.alice, "api")}},
                                  {"name": "reviewer", "role": "reviewer"}]})
        self.assertEqual(D.validate(d)[0], [])
        S.apply(d)
        self.kn(self.alice, "add", "--seat", "api", "--kind", "fact", "--statement", "The api pins Python 3.11.",
                "--cite", "code:pyproject.toml")

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.dir, ignore_errors=True)

    def clone(self, who):
        dst = os.path.join(self.dir, who)
        subprocess.run(["git", "clone", "-q", self.origin, dst], check=True, capture_output=True, env=dict(os.environ, **GITENV))
        return dst

    def tool(self, folder, name, *args, ok=True):
        r = subprocess.run([sys.executable, os.path.join(folder, ".team", "bin", name), *args], capture_output=True,
                           text=True, cwd=folder, env=dict(os.environ, **GITENV))
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def kn(self, folder, *args):
        return self.tool(folder, "kn.py", *args)

    def read(self, folder, *p):
        with open(os.path.join(folder, ".team", *p)) as f:
            return f.read()

    def share_and_push(self):
        J.convert(self.alice)
        git(self.alice, "add", ".team")
        git(self.alice, "commit", "-qm", "team: share")
        git(self.alice, "push", "-q", "origin", "HEAD:main")
        return set(git(self.alice, "show", "--name-only", "--format=", "HEAD").splitlines())

    def test_convert_moves_machine_details_out_of_team_toml(self):
        rep = J.convert(self.alice)
        toml = tomllib.loads(self.read(self.alice, "team.toml"))
        self.assertEqual(toml["team"]["sharing"], "shared")
        self.assertNotIn("context_root", toml["team"])
        self.assertNotIn("worktree_root", toml["team"])
        self.assertTrue(all("repo_paths" not in s and "project_id" not in s for s in toml["seat"]))
        loc = json.loads(self.read(self.alice, "team.local.json"))
        self.assertEqual(loc["paths"]["context_root"], self.alice)
        self.assertEqual(loc["paths"]["repo_paths"]["api"], {"api": os.path.join(self.alice, "api")})
        self.assertIn("re-rendered", rep["kickoff"])
        self.assertIn("python3 .team/bin/team.py share", self.read(self.alice, "kickoff", "supervisor.md"))
        self.tool(self.alice, "team.py", "check")
        paths = json.loads(self.tool(self.alice, "team.py", "paths", "--json").stdout)
        self.assertEqual(paths["repo_paths"]["api"], {"api": os.path.join(self.alice, "api")})
        J.convert(self.alice)  # idempotent
        self.assertEqual(tomllib.loads(self.read(self.alice, "team.toml")), toml)

    def test_commit_carries_the_team_but_not_personal_files(self):
        files = self.share_and_push()
        for f in (".team/team.toml", ".team/protocol.md", ".team/kickoff/seat.md", ".team/seats/api/knowledge.jsonl"):
            self.assertIn(f, files)
        for f in (".team/team.local.json", ".team/board.md", ".team/risks.md", ".team/outcomes.jsonl",
                  ".team/bin/team.py"):
            self.assertNotIn(f, files)
        self.assertNotIn("/Users/", "".join(git(self.alice, "show", f"HEAD:{f}") for f in (".team/team.toml",)))

    def test_teammate_joins_and_shares_a_change(self):
        self.share_and_push()
        bob = self.clone("bob")
        self.assertFalse(os.path.exists(os.path.join(bob, ".team", "bin")), "the toolkit is not committed")
        os.makedirs(os.path.join(bob, "api"))
        pre = PF.preflight(bob, with_capsule=False)
        self.assertTrue(pre["team_dir"]["shared"] and pre["team_dir"]["tracked"] and not pre["team_dir"]["joined"])
        self.assertTrue(any("/team join" in w for w in pre["warnings"]))
        rep = J.join(bob, projects=[])
        self.assertIn("team.py", rep["toolkit"])
        self.assertEqual(set(rep["created"]) & set(J.PERSONAL_NEW), set(J.PERSONAL_NEW))
        self.assertTrue(all(c["ok"] for c in rep["checks"]), rep["checks"])
        self.assertRegex(rep["onboarding_assignment"], r"^A-\d{3}$")
        loc = json.loads(self.read(bob, "team.local.json"))
        self.assertEqual(loc["paths"]["context_root"], bob)
        self.assertEqual(loc["paths"]["repo_paths"]["api"], {"api": os.path.join(bob, "api")})
        self.assertIsNone(loc["supervisor"])
        ko = self.tool(bob, "team.py", "kickoff", "api").stdout
        self.assertIn(os.path.join(bob, "api"), ko)
        self.assertNotIn(self.alice, ko)
        self.assertIn("It already holds 1 item(s) from the team", ko)
        self.assertEqual(git(bob, "status", "--porcelain"), "", "join leaves nothing to commit")

        self.kn(bob, "add", "--seat", "api", "--kind", "gotcha", "--statement", "Tests need a local redis.",
                "--cite", "code:tests/conftest.py")
        self.assertIn("seats/api/knowledge.jsonl", self.tool(bob, "team.py", "share", "--dry-run").stdout)
        out = self.tool(bob, "team.py", "share", "--no-push").stdout
        branch = out.split("committed on ", 1)[1].split()[0]
        files = set(git(bob, "show", "--name-only", "--format=", branch).splitlines())
        self.assertIn(".team/seats/api/knowledge.jsonl", files)
        self.assertFalse(any(f.endswith(("board.md", "team.local.json")) for f in files), files)
        self.assertEqual(git(bob, "rev-parse", "--abbrev-ref", "HEAD"), "main", "the live checkout never switches")

        self.tool(bob, "team.py", "staff", "supervisor", "--session", "12345678-1234-4123-8123-123456789abc")
        with self.assertRaisesRegex(RuntimeError, "already set up here"):
            J.join(bob, projects=[])

    def test_share_merge_sync_cycle(self):
        self.share_and_push()
        bob = self.clone("bob")
        J.join(bob, projects=[])
        git(bob, "branch", "--set-upstream-to", "origin/main")
        git(bob, "remote", "set-head", "origin", "main")
        self.kn(bob, "add", "--seat", "api", "--kind", "gotcha", "--statement", "Tests need a local redis.",
                "--cite", "code:tests/conftest.py")
        git(bob, "mv", ".team/kickoff/seat.md", ".team/kickoff/repo-seat.md")
        branch = self.tool(bob, "team.py", "share").stdout.split("committed on ", 1)[1].split()[0]
        files = git(bob, "show", "--name-status", "--format=", branch)
        self.assertIn(".team/kickoff/seat.md", files)
        self.assertNotIn("A\t.team/kickoff/seat.md", files, "a staged rename deletes the old path")
        git(self.alice, "fetch", "-q")
        git(self.alice, "push", "-q", "origin", f"origin/{branch}:main")  # the PR merges
        self.assertIn("nothing to share", self.tool(bob, "team.py", "share").stdout)
        self.assertIn("fast-forwarded", self.tool(bob, "team.py", "sync").stdout)
        self.assertEqual(git(bob, "rev-parse", "HEAD"), git(bob, "rev-parse", "origin/main"))
        self.assertEqual(git(bob, "status", "--porcelain"), "")

    def test_share_stops_on_a_file_a_teammate_changed_too(self):
        self.share_and_push()
        bob = self.clone("bob")
        J.join(bob, projects=[])
        self.kn(self.alice, "add", "--seat", "api", "--kind", "fact", "--statement", "Deploys go through CI.",
                "--cite", "doc:README.md")
        git(self.alice, "commit", "-qam", "team: more")
        git(self.alice, "push", "-q", "origin", "HEAD:main")
        self.kn(bob, "add", "--seat", "api", "--kind", "fact", "--statement", "Bob's fact.", "--cite", "doc:README.md")
        r = self.tool(bob, "team.py", "share", "--no-push", ok=False)
        self.assertIn("so did you: .team/seats/api/knowledge.jsonl", r.stderr)
        r = self.tool(bob, "team.py", "sync", ok=False)
        self.assertIn("unshared edits", r.stderr)

    def test_share_flags_seat_folders_the_repo_gitignore_hides(self):
        with open(os.path.join(self.alice, ".gitignore"), "w") as f:
            f.write("api/\n")  # a context repo ignores its sub repo checkouts by name, at any depth
        rep = J.convert(self.alice)
        self.assertEqual(rep["hidden_seats"], [{"seat": "api", "file": ".gitignore", "line": "!/.team/seats/*/"}])
        r = self.tool(self.alice, "team.py", "share", "--dry-run", ok=False)
        self.assertIn("!/.team/seats/*/", r.stderr)
        with open(os.path.join(self.alice, ".gitignore"), "a") as f:
            f.write(J.GITIGNORE_FIX + "\n")
        self.assertEqual(J._hidden_seats(self.alice), [])
        self.assertIn("seats/api/knowledge.jsonl", self.tool(self.alice, "team.py", "share", "--dry-run").stdout)
        with open(os.path.join(self.alice, ".gitignore"), "a") as f:
            f.write(".my-notes/\n")  # a personal edit next to the fix
        dry = self.tool(self.alice, "team.py", "share", "--dry-run").stdout
        self.assertIn("add    !/.team/seats/*/ to .gitignore", dry)
        out = self.tool(self.alice, "team.py", "share", "--no-push").stdout  # base has no .gitignore yet
        self.assertIn("with the repo .gitignore change", out)
        branch = out.split("committed on ", 1)[1].split()[0]
        files = set(git(self.alice, "show", "--name-only", "--format=", branch).splitlines())
        self.assertIn(".team/seats/api/knowledge.jsonl", files)
        gi = git(self.alice, "show", f"{branch}:.gitignore")
        self.assertIn(J.GITIGNORE_FIX, gi)
        self.assertNotIn(".my-notes/", gi)

    def test_join_keeps_found_checkouts_over_an_empty_earlier_paths(self):
        self.share_and_push()
        bob = self.clone("bob")
        os.makedirs(os.path.join(bob, "api"))
        with open(os.path.join(bob, ".team", "team.local.json"), "w") as f:
            json.dump({"paths": {"context_root": "", "repo_paths": {}}, "projects": {"api": None}}, f)
        rep = J.join(bob, projects=[], dry_run=True)
        self.assertEqual(rep["team_local"]["paths"]["repo_paths"], {"api": {"api": os.path.join(bob, "api")}})
        self.assertEqual(rep["team_local"]["paths"]["context_root"], bob)

    def test_join_keeps_every_earlier_paths_key_and_records_pi_paths(self):
        self.share_and_push()
        bob = self.clone("bob")
        with open(os.path.join(bob, ".team", "team.local.json"), "w") as f:
            json.dump({"paths": {"pi_agent_dir": "/old/agent", "pi_session_roots": [], "mine": "x"}}, f)
        rep = J.join(bob, projects=[], dry_run=True)
        self.assertEqual({k: rep["team_local"]["paths"][k] for k in ("pi_agent_dir", "pi_session_roots", "mine")},
                         {"pi_agent_dir": "/old/agent", "pi_session_roots": [], "mine": "x"})
        seen = []

        def pi_paths_for(host, local_path):
            seen.append((host, local_path))
            return {"pi_session_dir": "/new/sessions"}
        rep = J.join(bob, projects=[], dry_run=True, pi_paths_for=pi_paths_for)
        self.assertEqual(seen, [("copilot", os.path.join(bob, ".team", "team.local.json"))])
        self.assertEqual(rep["team_local"]["paths"]["pi_session_dir"], "/new/sessions")
        self.assertEqual(rep["team_local"]["paths"]["pi_agent_dir"], "/old/agent")
        self.assertEqual(rep["team_local"]["paths"]["context_root"], bob)

    def join_cli(self, folder, *args, home=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TEAM_PI_", "PI_CODING_AGENT_"))}
        env.update(GITENV, PYTHONDONTWRITEBYTECODE="1", **({"HOME": home} if home else {}))
        return subprocess.run([sys.executable, os.path.join(PLUGIN, "scripts", "team_cli.py"), "create", "join",
                               "--folder", folder, "--dry-run", "--json", *args], capture_output=True, text=True, env=env)

    def test_claude_join_records_its_plugin_and_keeps_live_members(self):
        """host claude: no Copilot app projects; a --plugin-dir plugin is recorded as apply does; the trust
        line is relayed; a rerun with --force keeps the members' records (their jobs are runtime's)."""
        toml = self.read(self.alice, "team.toml")
        with open(os.path.join(self.alice, ".team", "team.toml"), "w") as f:
            f.write(toml.replace("[team]\n", '[team]\nhost = "claude"\n', 1))
        for rel in ("run/launch/supervisor.json", "run/mail.jsonl", "bin/team"):  # runtime's state and the shim
            os.makedirs(os.path.dirname(os.path.join(self.alice, ".team", rel)), exist_ok=True)
            with open(os.path.join(self.alice, ".team", rel), "w") as f:
                f.write("x\n")
        shared = self.share_and_push()
        self.assertFalse([p for p in shared if p.startswith((".team/run/", ".team/bin/"))], shared)
        carol = self.clone("carol")
        home = os.path.join(self.dir, "home")
        os.makedirs(os.path.join(home, ".copilot"))
        con = sqlite3.connect(os.path.join(home, ".copilot", "data.db"))
        try:
            con.executescript("CREATE TABLE projects(id, name, main_repo_path, github_owner, github_repo, "
                              "last_opened_at, container_kind)")
            con.execute("INSERT INTO projects VALUES ('p-carol','carol',?,NULL,NULL,'2026-10-01','repository')", (carol,))
            con.commit()
        finally:
            con.close()
        with open(os.path.join(home, ".claude.json"), "w") as f:
            json.dump({"projects": {}}, f)
        r = self.join_cli(carol, home=home)
        self.assertEqual(r.returncode, 0, r.stderr)
        rep = json.loads(r.stdout)
        self.assertEqual((rep["host"], rep["team_local"]["context_project_id"], rep["projects"]), ("claude", None, {}))
        self.assertEqual(rep["team_local"]["paths"]["claude_team_plugin"], os.path.dirname(PLUGIN))
        self.assertTrue(any(n.startswith(f"Claude Code doesn't trust {carol}") for n in rep["notes"]), rep["notes"])
        self.assertFalse([n for n in rep["notes"] if "create_project" in n])
        env = dict(os.environ, HOME=home, **GITENV)
        r = subprocess.run([sys.executable, os.path.join(PLUGIN, "scripts", "team_cli.py"), "create", "join",
                            "--folder", carol], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("context project", r.stdout)
        path = os.path.join(carol, ".team", "team.local.json")
        loc = json.load(open(path))
        loc["supervisor"] = SID
        loc["members"] = {"supervisor": {"name": "demo:supervisor", "session_id": SID, "generation": 1}}
        with open(path, "w") as f:
            json.dump(loc, f)
        r = subprocess.run([sys.executable, os.path.join(PLUGIN, "scripts", "team_cli.py"), "create", "join",
                            "--folder", carol, "--force", "--json"], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        after = json.load(open(path))
        self.assertEqual((after["supervisor"], after["members"]), (SID, loc["members"]))

    def test_join_cli_records_pi_paths_only_for_a_pi_team(self):
        self.share_and_push()
        bob = self.clone("bob")
        r = self.join_cli(bob, "--projects", "[]", "--pi-agent-dir", "/x")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn('need a team with host = "pi"', r.stderr)
        toml = self.read(self.alice, "team.toml")
        with open(os.path.join(self.alice, ".team", "team.toml"), "w") as f:
            f.write(toml.replace("[team]\n", '[team]\nhost = "pi"\n', 1))
        git(self.alice, "commit", "-qam", "team: host pi")
        git(self.alice, "push", "-q", "origin", "HEAD:main")
        carol = self.clone("carol")
        home = os.path.join(self.dir, "home")  # a Copilot app project for carol's folder: Pi must not use it
        os.makedirs(os.path.join(home, ".copilot"))
        con = sqlite3.connect(os.path.join(home, ".copilot", "data.db"))
        try:
            con.executescript("CREATE TABLE projects(id, name, main_repo_path, github_owner, github_repo, "
                              "last_opened_at, container_kind)")
            con.execute("INSERT INTO projects VALUES ('p-carol','carol',?,NULL,NULL,'2026-10-01','repository')", (carol,))
            con.commit()
        finally:
            con.close()
        r = self.join_cli(carol, home=home)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("a Pi team needs --pi-session-dir", r.stderr)
        agent = os.path.join(self.dir, "agent")
        os.makedirs(agent)
        os.symlink(agent, os.path.join(self.dir, "agent-link"))
        link = os.path.join(self.dir, "agent-link")
        r = self.join_cli(carol, "--pi-agent-dir", link, "--pi-session-dir", os.path.join(link, "teams", "demo-1", "sessions"),
                          home=home)
        self.assertEqual(r.returncode, 0, r.stderr)
        rep = json.loads(r.stdout)
        p = rep["team_local"]["paths"]
        self.assertEqual((p["pi_agent_dir"], p["pi_session_dir"], p["pi_session_roots"]),
                         (agent, os.path.join(agent, "teams", "demo-1", "sessions"), []))
        self.assertIsNone(rep["team_local"]["context_project_id"])  # no Copilot app project on a Pi join
        self.assertFalse([n for n in rep["notes"] if "create_project" in n])

    def test_share_never_reverts_a_teammates_gitignore(self):
        self.share_and_push()
        bob = self.clone("bob")
        J.join(bob, projects=[])
        with open(os.path.join(self.alice, ".gitignore"), "w") as f:
            f.write("build/\n")
        git(self.alice, "add", ".gitignore")
        git(self.alice, "commit", "-qm", "ignore build")
        git(self.alice, "push", "-q", "origin", "HEAD:main")
        self.kn(bob, "add", "--seat", "api", "--kind", "fact", "--statement", "Bob's fact.", "--cite", "doc:README.md")
        out = self.tool(bob, "team.py", "share", "--no-push").stdout  # bob is behind; no .gitignore edit of his
        branch = out.split("committed on ", 1)[1].split()[0]
        self.assertEqual(git(bob, "show", f"{branch}:.gitignore"), "build/")
        self.assertNotIn(".gitignore", git(bob, "show", "--name-only", "--format=", branch))
        with open(os.path.join(bob, ".gitignore"), "w") as f:
            f.write("dist/\n.my-notes/\n")  # personal ignore edits never travel
        self.kn(bob, "add", "--seat", "api", "--kind", "fact", "--statement", "Another fact.", "--cite", "doc:README.md")
        out = self.tool(bob, "team.py", "share", "--no-push").stdout
        branch = out.split("committed on ", 1)[1].split()[0]
        self.assertEqual(git(bob, "show", f"{branch}:.gitignore"), "build/")

    def test_strip_machine_resolves_the_seat_name_at_the_end_of_its_table(self):
        text = ('[team]\nname = "x"\ncontext_root = "/a"\n\n[[seat]]\nproject_id = "p1"\nrepo_paths = { r = "/a/r" }\n'
                'name = "one"\n\n[[seat]]\nrepo_paths = { s = "/a/s" }\nname = "two"\n')
        out, removed = J.strip_machine(text)
        self.assertEqual(removed["seat"], {"one": {"project_id": "p1", "repo_paths": {"r": "/a/r"}},
                                           "two": {"repo_paths": {"s": "/a/s"}}})
        self.assertNotIn("repo_paths", out)
        with self.assertRaisesRegex(RuntimeError, "has no name"):
            J.strip_machine('[[seat]]\nproject_id = "p"\n')

    def test_join_reruns_refresh_the_toolkit(self):
        self.share_and_push()
        bob = self.clone("bob")
        J.join(bob, projects=[])
        self.tool(bob, "team.py", "staff", "supervisor", "--session", "12345678-1234-4123-8123-123456789abc")
        tp = os.path.join(bob, ".team", "bin", "team.py")
        with open(tp, "w") as f:
            f.write("# an older plugin's toolkit\n")
        ex = os.path.join(bob, ".git", "info", "exclude")
        with open(ex) as f:
            old = f.read()
        with open(ex, "w") as f:  # joined before bin/ was personal
            f.write(old.replace("/.team/bin/\n", ""))
        with self.assertRaisesRegex(RuntimeError, "already set up here"):
            J.join(bob, projects=[], dry_run=True)
        with open(tp) as f:
            self.assertNotIn("def cmd_share", f.read(), "a dry run writes nothing")
        with open(ex) as f:
            self.assertNotIn("/.team/bin/", f.read().splitlines())
        with self.assertRaisesRegex(RuntimeError, r"already set up here.*toolkit refreshed"):
            J.join(bob, projects=[])
        with open(tp) as f:
            self.assertIn("def cmd_share", f.read())
        self.assertEqual(git(bob, "status", "--porcelain", ".team/bin"), "", "the refreshed toolkit stays personal")

    def test_a_tracked_toolkit_is_left_whole(self):
        J.convert(self.alice)
        git(self.alice, "add", "-f", ".team/bin")
        git(self.alice, "add", ".team")
        git(self.alice, "commit", "-qm", "an older share that committed bin/")
        git(self.alice, "push", "-q", "origin", "HEAD:main")
        bob = self.clone("bob")
        os.remove(os.path.join(bob, ".team", "bin", "tts.py"))
        git(bob, "rm", "-q", "--cached", ".team/bin/tts.py")
        git(bob, "commit", "-qm", "a toolkit from before tts.py")
        rep = J.join(bob, projects=[])
        self.assertEqual(rep["toolkit"], [])
        self.assertTrue(any("git rm -r --cached .team/bin" in n for n in rep["notes"]), rep["notes"])
        self.assertFalse(os.path.exists(os.path.join(bob, ".team", "bin", "tts.py")), "no mixed versions")
        self.assertTrue(any("git rm -r --cached" in g for g in J.convert(self.alice)["git"]))

    def test_convert_refreshes_an_old_toolkit_and_keeps_team_files(self):
        old = os.path.join(self.alice, ".team", "bin", "team.py")
        with open(old, "w") as f:
            f.write("# an old toolkit without share/sync/paths\n")
        extra = os.path.join(self.alice, ".team", "bin", "acme-token.sh")
        with open(extra, "w") as f:
            f.write("echo token-ok\n")
        rep = J.convert(self.alice)
        self.assertIn("team.py", rep["toolkit"])
        with open(old) as f:
            self.assertIn("def cmd_share", f.read())
        self.assertTrue(os.path.exists(extra))
        self.tool(self.alice, "team.py", "paths")

    def test_tracked_legacy_helpers_also_prevent_mixed_toolkits(self):
        J.convert(self.alice)
        legacy = os.path.join(self.alice, ".team", "bin", "legacy helper.sh")
        with open(legacy, "w") as f:
            f.write("echo old toolkit\n")
        git(self.alice, "add", "-f", ".team/bin/legacy helper.sh")
        self.assertEqual(J.tracked_toolkit(self.alice), ["legacy helper.sh"])
        self.assertEqual(J.install_toolkit(self.alice), [])

    def test_preflight_points_at_join_only_for_a_committed_shared_team(self):
        J.convert(self.alice)  # shared but not committed yet
        pre = PF.preflight(self.alice, with_capsule=False)
        self.assertFalse(pre["team_dir"]["tracked"])
        self.assertFalse(any("/team join" in w for w in pre["warnings"]))

    def test_join_twice_reuses_the_open_onboarding_row(self):
        self.share_and_push()
        bob = self.clone("bob")
        first = J.join(bob, projects=[])["onboarding_assignment"]
        second = J.join(bob, projects=[])["onboarding_assignment"]
        self.assertEqual(first, second)
        self.assertEqual(self.read(bob, "board.md").count("| supervisor | Onboarding"), 1)

    def test_share_needs_origin_head_and_a_working_fetch(self):
        self.share_and_push()
        bob = self.clone("bob")
        J.join(bob, projects=[])
        git(bob, "config", "remote.origin.followRemoteHEAD", "never")  # newer git restores origin/HEAD on fetch
        git(bob, "remote", "set-head", "origin", "-d")
        r = self.tool(bob, "team.py", "share", "--dry-run", ok=False)
        self.assertIn("git remote set-head origin -a", r.stderr)
        git(bob, "remote", "set-head", "origin", "main")
        git(bob, "remote", "set-url", "origin", os.path.join(self.dir, "gone.git"))
        r = self.tool(bob, "team.py", "sync", "--dry-run", ok=False)
        self.assertIn("git fetch origin failed", r.stderr)

    def test_join_and_preflight_refuse_a_git_worktree(self):
        self.share_and_push()
        wt = os.path.join(self.dir, "alice-wt")
        git(self.alice, "worktree", "add", "-q", wt, "-b", "side")
        self.assertEqual(PF.worktree_of(wt), self.alice)
        self.assertIsNone(PF.worktree_of(self.alice))
        pre = PF.preflight(wt, with_capsule=False)
        self.assertTrue(any(f"WORKTREE: {self.alice}" in w for w in pre["warnings"]))
        with self.assertRaisesRegex(RuntimeError, f"git worktree of {self.alice}.*--folder {self.alice}"):
            J.join(wt, projects=[])
        self.assertFalse(os.path.exists(os.path.join(wt, ".team", "team.local.json")))

    def test_join_needs_a_shared_team(self):
        with self.assertRaisesRegex(RuntimeError, "not a shared team"):
            J.join(self.alice, projects=[])

    def test_cli_join_and_share(self):
        cli = os.path.join(PLUGIN, "scripts", "team_cli.py")
        r = subprocess.run([sys.executable, cli, "create", "share", "--folder", self.alice, "--dry-run"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would move to team.local.json: context_root, worktree_root, api.repo_paths", r.stdout)
        self.share_and_push()
        bob = self.clone("bob")
        r = subprocess.run([sys.executable, cli, "create", "join", "--folder", bob, "--projects", "[]"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("supervisor onboarding assignment: A-", r.stdout)
        self.assertIn("api: no checkout found for api", r.stdout)

    def test_cli_join_prints_the_supervisor_kickoff_and_summarizes_dormant_seats(self):
        toml = os.path.join(self.alice, ".team", "team.toml")
        with open(toml, "a") as f:
            f.write('\n[[seat]]\nname = "old-a"\nrole = "repo"\nrepos = ["old-a"]\nstaffing = "dormant"\n'
                    '\n[[seat]]\nname = "old-b"\nrole = "repo"\nrepos = ["old-b"]\nstaffing = "dormant"\n')
        self.share_and_push()
        bob = self.clone("bob")
        cli = os.path.join(PLUGIN, "scripts", "team_cli.py")
        r = subprocess.run([sys.executable, cli, "create", "join", "--folder", bob, "--projects", "[]", "--kickoff"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("2 dormant seat(s) without a checkout (old-a, old-b): fine until staffed", r.stdout)
        self.assertNotIn("old-a: no checkout", r.stdout)
        ko = r.stdout.split("--- kickoff\n", 1)[1].split("--- end kickoff", 1)[0]
        self.assertIn("You are the **supervisor** of the `demo` team", ko)
        self.assertIn(f"assignment {r.stdout.split('onboarding assignment: ')[1].split()[0]}", ko)


class MonorepoGroup(unittest.TestCase):
    """A nested team keeps its own name, worktree root and shareable seat knowledge."""

    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="team-core-"))
        self._env = {k: os.environ.get(k) for k in list(GITENV) + ["CAPSULE_CLI"]}
        os.environ.update(GITENV)
        os.environ["CAPSULE_CLI"] = os.path.join(self.dir, "no-capsule")
        self.origin = os.path.join(self.dir, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        self.core = os.path.join(self.dir, "core")
        subprocess.run(["git", "clone", "-q", self.origin, self.core], check=True, capture_output=True,
                       env=dict(os.environ, **GITENV))
        self.group = os.path.join(self.core, "product", "eng", "feed", "feed-lite")
        os.makedirs(os.path.join(self.group, "ssr-ui-lib"))
        with open(os.path.join(self.core, ".gitignore"), "w") as f:
            f.write(".worktrees/\n")
        with open(os.path.join(self.group, ".gitignore"), "w") as f:
            f.write("# AUTO-GENERATED BY WORKSPACE CLI - DO NOT EDIT\nssr-ui-lib/\n# END AUTO-GENERATED BY WORKSPACE CLI\n")
        git(self.core, "add", "-A")
        git(self.core, "commit", "-qm", "init")
        git(self.core, "push", "-q", "origin", "HEAD:main")
        git(self.core, "remote", "set-head", "origin", "main")

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_group_folder_team(self):
        pre = PF.preflight(self.group, with_capsule=False)
        self.assertFalse(pre["repo_mode"])
        self.assertEqual(pre["name_suggestion"], "feed-lite")  # not the repo's name
        wt_root = PF.default_worktree_root(self.group)
        self.assertEqual(wt_root, os.path.join(self.core, ".worktrees", "team", "product", "eng", "feed", "feed-lite"))
        d = D.normalize({"team": {"name": "feed-lite", "folder": self.group, "profile": "dev", "sharing": "personal"},
                         "seat": [{"name": "ssr-ui-lib", "role": "repo", "repos": ["ssr-ui-lib"]}]})
        self.assertEqual(D.validate(d)[0], [])
        self.assertEqual(d["team"]["worktree_root"], wt_root)
        S.apply(d)
        self.assertEqual(git(self.core, "status", "--porcelain"), "", "the personal team leaves core's status clean")
        rep = J.convert(self.group)
        self.assertEqual(rep["hidden_seats"], [{"seat": "ssr-ui-lib", "file": "product/eng/feed/feed-lite/.gitignore",
                                                "line": "!/.team/seats/*/"}])
        r = subprocess.run([sys.executable, os.path.join(self.group, ".team", "bin", "team.py"), "share", "--dry-run"],
                           capture_output=True, text=True, cwd=self.group)
        self.assertIn("`!/.team/seats/*/` at the end of product/eng/feed/feed-lite/.gitignore", r.stderr)
        with open(os.path.join(self.group, ".gitignore"), "a") as f:
            f.write("!/.team/seats/*/\n")  # after the generated block, which a regeneration rewrites
        out = subprocess.run([sys.executable, os.path.join(self.group, ".team", "bin", "team.py"), "share", "--no-push"],
                             capture_output=True, text=True, cwd=self.group)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("add    !/.team/seats/*/ to product/eng/feed/feed-lite/.gitignore", out.stdout)
        branch = out.stdout.split("committed on ", 1)[1].split()[0]
        files = set(git(self.core, "show", "--name-only", "--format=", branch).splitlines())
        self.assertIn("product/eng/feed/feed-lite/.team/team.toml", files)
        self.assertIn("product/eng/feed/feed-lite/.gitignore", files)
        self.assertTrue(out.stdout.split(" in ", 1)[1].startswith(wt_root), out.stdout)

    def test_draft_write_refuses_a_worktree_folder(self):
        wt = os.path.join(self.core, ".worktrees", "s2")
        git(self.core, "worktree", "add", "-q", wt, "-b", "s2")
        folder = os.path.join(wt, "product", "eng", "feed", "feed-lite")
        draft = json.dumps({"team": {"name": "feed-lite", "folder": folder}, "seat": [{"name": "ssr-ui-lib"}]})
        r = subprocess.run([sys.executable, os.path.join(PLUGIN, "scripts", "team_cli.py"), "create", "draft-write",
                            "--draft", draft], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(f"git worktree of {self.group}", r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(folder, ".team")))

    def test_worktree_of_keeps_the_group_path(self):
        wt = os.path.join(self.core, ".worktrees", "s1")
        git(self.core, "worktree", "add", "-q", wt, "-b", "s1")
        self.assertEqual(PF.worktree_of(os.path.join(wt, "product", "eng", "feed", "feed-lite")), self.group)
        self.assertEqual(PF.worktree_of(wt), self.core)


if __name__ == "__main__":
    unittest.main()
