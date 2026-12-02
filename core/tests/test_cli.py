"""End-to-end tests for scripts/team_cli.py (what the /team command runs) and the team-builder canvas
server (extensions/team-builder, through tests/fixtures/canvas_harness.mjs with a stub SDK).

Everything runs against a fake HOME without capsule, so no real sessions, projects or credits are touched.

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_cli.py' -v
"""
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
import sys
import tempfile
import threading
import time
import tomllib
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.normpath(os.path.join(HERE, ".."))
CLI = os.path.join(PLUGIN, "scripts", "team_cli.py")
HARNESS = os.path.join(HERE, "fixtures", "canvas_harness.mjs")
EXT = os.path.join(PLUGIN, "extensions", "team-builder")
SID1 = "11111111-2222-3333-4444-555555555555"
SUP = "99999999-8888-7777-6666-555555555555"
NODE = shutil.which("node")
# the one warning the wizard's fixture draft gets: a generic team-design hint (no ops seat), on either host
WIZARD_WARNINGS = ["dev profile without an ops seat: incidents go to the repo seats"]


class Env(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp())
        self.home = os.path.join(self.root, "home")
        self.ctx = os.path.join(self.root, "ctx")
        os.makedirs(self.ctx)
        st = os.path.join(self.home, ".copilot", "session-state", SID1)
        os.makedirs(st)
        with open(os.path.join(st, "events.jsonl"), "w") as f:
            f.write(json.dumps({"type": "user.message", "data": {"content": "q " * 500}}) + "\n")
            f.write(json.dumps({"type": "assistant.message", "data": {"content": "a " * 500}}) + "\n")
        with open(os.path.join(st, "workspace.yaml"), "w") as f:
            f.write(f"id: {SID1}\ncwd: {self.root}/src/api\nrepository: owner/api\nsummary: Work on the api repo\n")
        con = sqlite3.connect(os.path.join(self.home, ".copilot", "data.db"))
        try:
            con.executescript("CREATE TABLE projects(id, name, main_repo_path, github_owner, github_repo, last_opened_at, "
                              "container_kind); CREATE TABLE workspaces(session_id, name, archived_at, updated_at);")
            con.execute("INSERT INTO projects VALUES ('p-ctx','ctx',?,NULL,NULL,'2026-10-01','folder')", (self.ctx,))
            con.commit()
        finally:
            con.close()
        self.env = dict(os.environ, HOME=self.home, CAPSULE_CLI=os.path.join(self.root, "no-capsule"),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="T",
                        GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@e")
        self.env.pop("CAPSULE_HOME", None)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def cli(self, *args, input=None, ok=True):
        r = subprocess.run([sys.executable, CLI, "create", *args], capture_output=True, text=True, env=self.env,
                           input=input, timeout=120)
        if ok:
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return r

    def draft(self, **team):
        return {"team": {"name": "demo", "folder": self.ctx, "profile": "dev", "sharing": "local", "git_init": True,
                         **team},
                "seat": [{"name": "api", "role": "repo", "repos": ["api"], "sources": [SID1]},
                         {"name": "reviewer", "role": "reviewer", "staffing": "lazy"},
                         {"name": "ops", "role": "ops", "staffing": "lazy"}]}


class Flow(Env):
    def test_whole_flow(self):
        p = json.loads(self.cli("preflight", "--folder", self.ctx, "--json").stdout)
        self.assertTrue(p["git_init_needed"])
        self.assertIsNone(p["capsule"]["cli"])
        text = self.cli("preflight", "--folder", self.ctx).stdout
        self.assertIn("git init needed", text)
        self.assertIn("not installed", text)

        r = self.cli("draft-write", "--draft", "-", "--json", input=json.dumps(self.draft()))
        path = json.loads(r.stdout)["path"]
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        shown = json.loads(self.cli("draft-show", "--folder", self.ctx, "--json").stdout)
        self.assertEqual([s["name"] for s in shown["draft"]["seat"]], ["api", "reviewer", "ops"])

        chk = json.loads(self.cli("draft-check", "--draft", path, "--json").stdout)
        self.assertEqual(chk["errors"], [])
        self.assertIn("no capsule", chk["harvest"]["threads"][0]["basis"])
        self.assertFalse(chk["harvest"]["capsule"])
        self.assertTrue(any("git init" in a for a in chk["approvals"]))
        self.assertTrue(any("create_project" in a for a in chk["approvals"]))
        self.assertEqual(chk["sessions"][0]["who"], "supervisor")

        dry = self.cli("apply", "--folder", self.ctx, "--dry-run").stdout
        self.assertIn("would create", dry)
        self.assertFalse(os.path.exists(os.path.join(self.ctx, ".team", "team.toml")))
        out = self.cli("apply", "--folder", self.ctx).stdout
        self.assertIn("ok: team.py check", out)
        self.assertIn("committed .team/", out)
        self.assertIn("supervisor onboarding assignment: A-001", out)
        self.assertIn("owns (api): .team/seats/api/**, .team/cards/api.md", out)  # from the applied team.toml
        self.assertIn("contracts: none", out)

        kick = self.cli("kickoff", "supervisor", "--folder", self.ctx, "--assignment", "A-001").stdout
        self.assertIn("supervisor** of the `demo` team", kick)
        self.cli("record", "--folder", self.ctx, "--supervisor", SUP, "--context-project", "p-ctx")
        with open(os.path.join(self.ctx, ".team", "team.local.json")) as f:
            loc = json.load(f)
        self.assertEqual((loc["supervisor"], loc["context_project_id"]), (SUP, "p-ctx"))
        self.assertEqual(loc["sources"], {"api": [SID1]})

        h = self.cli("harvest", "status", "--folder", self.ctx)  # no capsule is a normal state
        self.assertIn("capsule is not installed", h.stdout)
        h = self.cli("harvest", "start", "--folder", self.ctx, ok=False)
        self.assertEqual(h.returncode, 1)
        seat = self.cli("kickoff", "api", "--folder", self.ctx).stdout
        self.assertIn("It starts empty: threads `11111111` are linked to you but no capsule harvest", seat)
        self.assertNotIn("Items harvested from", seat)
        self.assertIn("No threads are linked to you", self.cli("kickoff", "ops", "--folder", self.ctx).stdout)

    def test_errors_exit_non_zero(self):
        bad = self.draft()
        bad["seat"].append({"name": "api", "role": "repo", "repos": ["x"]})
        r = self.cli("draft-check", "--draft", "-", input=json.dumps(bad), ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("duplicate seat", r.stdout)
        r = self.cli("draft-write", "--draft", "-", input=json.dumps(bad), ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertFalse(os.path.exists(os.path.join(self.ctx, ".team", "team.draft.toml")))
        self.cli("draft-write", "--draft", "-", "--allow-errors", input=json.dumps(bad))

    def test_apply_needs_git_or_git_init(self):
        self.cli("draft-write", "--draft", "-", input=json.dumps(self.draft(git_init=False)))
        r = self.cli("apply", "--folder", self.ctx, ok=False)
        self.assertIn("not a git repo", r.stderr)
        r = self.cli("apply", "--folder", os.path.join(self.root, "nowhere"), ok=False)
        self.assertIn("no draft", r.stderr)

    def test_toml_draft_input_and_sessions(self):
        toml = ('[team]\nname = "demo"\nfolder = "%s"\ngit_init = true\nsharing = "local"\n\n'
                '[[seat]]\nname = "api"\nrepos = ["api"]\n' % self.ctx)
        self.cli("draft-write", "--draft", "-", input=toml)
        s = json.loads(self.cli("sessions", "--json", "--query", "api").stdout)
        self.assertEqual(s["total"], 1)
        self.assertEqual(s["items"][0]["name"], "Work on the api repo")
        sg = json.loads(self.cli("suggest", "--json", "--seat-json", json.dumps({"name": "api", "repos": ["api"]})).stdout)
        self.assertEqual(sg[0]["id"], SID1)
        pj = json.loads(self.cli("projects", "--json").stdout)
        self.assertEqual(pj[0]["id"], "p-ctx")
        pushed = json.loads(self.cli("projects", "--json", "--projects", "-",
                                     input=json.dumps({"projects": [{"id": "x", "name": "n"}]})).stdout)
        self.assertEqual(pushed[0]["source"], "list_projects")
        est = json.loads(self.cli("estimate", "--json", "--session", SID1).stdout)
        self.assertEqual(est["threads"][0]["windows"], 1)
        self.assertIsNone(est["credits_estimate"])


def D_load(path):
    with open(path, "rb") as f:
        return tomllib.load(f)


class PiHost(Env):
    """`host = "pi"`: the host travels in the draft; apply records the Pi paths; capsule is never probed."""

    def setUp(self):
        super().setUp()
        self.calls = os.path.join(self.root, "capsule-calls.log")
        stub = os.path.join(self.root, "capsule")
        with open(stub, "w") as f:  # an installed capsule: a Copilot team would probe it and record it
            f.write(f'#!/usr/bin/env bash\necho "$*" >> "{self.calls}"\necho "capsule 0.25.0"\n')
        os.chmod(stub, 0o755)
        self.env["CAPSULE_CLI"] = stub
        for k in [k for k in self.env if k.startswith(("TEAM_PI_", "PI_CODING_AGENT_"))]:
            self.env.pop(k)
        self.agent = os.path.join(self.root, "agent")
        os.makedirs(self.agent)
        self.link = os.path.join(self.root, "agent-link")
        os.symlink(self.agent, self.link)

    def local(self):
        with open(os.path.join(self.ctx, ".team", "team.local.json")) as f:
            return json.load(f)

    def capsule_calls(self):
        if not os.path.exists(self.calls):
            return []
        with open(self.calls) as f:
            return f.read().splitlines()

    def test_apply_records_realpathed_pi_paths_and_never_probes_capsule(self):
        self.cli("draft-write", "--draft", "-", input=json.dumps(self.draft(host="pi")))
        with open(os.path.join(self.ctx, ".team", "team.draft.toml")) as f:
            self.assertIn('host = "pi"', f.read())
        r = self.cli("apply", "--folder", self.ctx, ok=False)
        self.assertIn("a Pi team needs --pi-session-dir", r.stderr)
        out = self.cli("apply", "--folder", self.ctx, "--pi-agent-dir", self.link,
                       "--pi-session-dir", os.path.join(self.link, "teams", "demo-1a2b3c4d", "sessions"),
                       "--pi-session-root", self.link).stdout
        self.assertIn("ok: team.py check", out)
        self.assertIn(f"pi_session_dir = {self.agent}/teams/demo-1a2b3c4d/sessions", out)
        self.assertEqual(self.local()["paths"], {"pi_agent_dir": self.agent,
                                                 "pi_session_dir": os.path.join(self.agent, "teams", "demo-1a2b3c4d", "sessions"),
                                                 "pi_session_roots": [self.agent]})
        with open(os.path.join(self.ctx, ".team", "team.toml")) as f:
            toml = f.read()
        self.assertIn('host = "pi"', toml)
        self.assertNotIn("capsule_cli", toml)
        self.assertEqual(self.capsule_calls(), [])
        paths = json.loads(subprocess.run([sys.executable, os.path.join(self.ctx, ".team", "bin", "team.py"), "paths",
                                           "--json"], capture_output=True, text=True, env=self.env).stdout)
        self.assertEqual(paths["pi_session_dir"], os.path.join(self.agent, "teams", "demo-1a2b3c4d", "sessions"))

    def test_env_overrides_are_never_recorded_and_reapply_keeps_recorded_paths(self):
        self.cli("draft-write", "--draft", "-", input=json.dumps(self.draft(host="pi")))
        self.env["TEAM_PI_SESSION_DIR"] = os.path.join(self.agent, "one-off")  # tests and one-off runs only
        r = self.cli("apply", "--folder", self.ctx, ok=False)
        self.assertIn("a Pi team needs --pi-session-dir", r.stderr)
        self.assertIn("TEAM_PI_SESSION_DIR is a one-off override and is never recorded", r.stderr)
        env_dir = os.path.join(self.agent, "s")
        self.env["TEAM_PI_AGENT_DIR"] = os.path.join(self.root, "one-off-agent")
        self.cli("apply", "--folder", self.ctx, "--pi-session-dir", env_dir)
        self.assertEqual(self.local()["paths"]["pi_session_dir"], env_dir)
        self.assertEqual(self.local()["paths"]["pi_agent_dir"], os.path.join(self.home, ".pi", "agent"))  # Pi's default
        loc = self.local()
        loc["paths"]["mine"] = "kept"
        loc["supervisor"] = SUP
        with open(os.path.join(self.ctx, ".team", "team.local.json"), "w") as f:
            json.dump(loc, f)
        self.cli("apply", "--folder", self.ctx, "--force", "--pi-session-root", self.agent)  # env still set
        loc = self.local()
        self.assertEqual(loc["supervisor"], SUP)
        self.assertEqual(loc["paths"]["mine"], "kept")
        self.assertEqual(loc["paths"]["pi_session_dir"], env_dir)  # recorded, not the env override
        self.assertEqual(loc["paths"]["pi_session_roots"], [self.agent])

    def test_sessions_suggest_and_propose_list_pi_threads(self):
        roots = os.path.join(HERE, "fixtures", "pi", "5-roots")
        want = {"01a200f3-30f5-746f-bd7e-c446ee5f90fc", "01a200f3-31dc-704f-8db8-9f00219b60c4",
                "a854d771-efbb-4248-ba2a-0c2f4c5cbc4a"}
        flags = ["--host", "pi", "--pi-agent-dir", os.path.join(roots, "agent"), "--pi-session-root", os.path.join(roots, "custom")]
        r = json.loads(self.cli("sessions", *flags, "--json").stdout)
        self.assertEqual({x["id"] for x in r["items"]}, want)
        self.assertNotIn(SID1, {x["id"] for x in r["items"]})  # no Copilot thread on a Pi listing
        self.assertIn("fx: api", self.cli("sessions", *flags).stdout)
        self.env["TEAM_PI_AGENT_DIR"] = os.path.join(roots, "agent")  # a read-time override counts here
        r = json.loads(self.cli("sessions", "--host", "pi", "--json").stdout)
        self.assertEqual({x["id"] for x in r["items"]}, {"01a200f3-30f5-746f-bd7e-c446ee5f90fc", "a854d771-efbb-4248-ba2a-0c2f4c5cbc4a"})
        del self.env["TEAM_PI_AGENT_DIR"]
        seat = json.dumps({"name": "api", "role": "repo", "repos": ["api"]})
        sug = json.loads(self.cli("suggest", "--seat-json", seat, *flags, "--json").stdout)
        self.assertTrue({x["id"] for x in sug} <= want)
        prop = json.loads(self.cli("propose", "--folder", self.ctx, *flags, "--json").stdout)
        self.assertEqual(prop["projects_source"], "none (Pi has no app projects)")
        self.assertEqual(self.capsule_calls(), [])
        r = self.cli("sessions", "--pi-agent-dir", roots, ok=False)
        self.assertIn("need --host pi", r.stderr)
        cop = json.loads(self.cli("sessions", "--json").stdout)
        self.assertIn(SID1, {x["id"] for x in cop["items"]})

    def test_copilot_apply_refuses_pi_flags(self):
        self.cli("draft-write", "--draft", "-", input=json.dumps(self.draft()))
        r = self.cli("apply", "--folder", self.ctx, "--pi-agent-dir", self.agent, ok=False)
        self.assertIn('need a team with host = "pi"', r.stderr)
        self.cli("apply", "--folder", self.ctx, "--pi-session-root", "")  # an empty value is no flag
        with open(os.path.join(self.ctx, ".team", "team.toml")) as f:
            toml = f.read()
        self.assertIn("capsule_cli", toml)  # the Copilot team found the installed capsule
        self.assertNotIn("host", tomllib.loads(toml)["team"])
        self.assertNotIn("paths", self.local())

    def test_draft_check_estimate_and_preflight_skip_capsule_and_copilot_data(self):
        r = json.loads(self.cli("draft-check", "--draft", "-", "--json", input=json.dumps(self.draft(host="pi"))).stdout)
        self.assertEqual(r["errors"], [])
        self.assertIn("capsule harvest is Copilot-only in v1", r["harvest"]["threads"][0]["basis"])
        self.assertFalse(r["harvest"]["capsule"])
        self.assertNotIn("capsule_cli", r["team_toml"])
        est = json.loads(self.cli("estimate", "--session", SID1, "--host", "pi", "--json").stdout)
        self.assertEqual((est["windows"], est["capsule"], est["credits_estimate"]), (0, False, None))
        self.assertEqual(self.capsule_calls(), [])
        cop = json.loads(self.cli("estimate", "--session", SID1, "--json").stdout)  # Copilot: probes capsule
        self.assertTrue(cop["capsule"])
        self.assertTrue(self.capsule_calls())
        text = self.cli("preflight", "--folder", self.ctx, "--host", "pi").stdout
        self.assertIn("capsule:    Copilot-only in v1", text)
        self.assertNotIn("canvas:", text)
        api = os.path.join(self.root, "src", "api")
        os.makedirs(api)
        con = sqlite3.connect(os.path.join(self.home, ".copilot", "data.db"))
        try:
            con.execute("INSERT INTO projects VALUES ('p-api','api',?,NULL,NULL,'2026-10-02','repository')", (api,))
            con.commit()
        finally:
            con.close()
        seat = lambda: D_load(os.path.join(self.ctx, ".team", "team.draft.toml"))["seat"][0]
        self.cli("draft-write", "--draft", "-", input=json.dumps(self.draft()))
        self.assertEqual((seat().get("project_id"), seat().get("repo_paths")), ("p-api", {"api": api}))
        self.cli("draft-write", "--draft", "-", input=json.dumps(self.draft(host="pi")))  # no app projects on Pi
        self.assertEqual((seat().get("project_id"), seat().get("repo_paths")), (None, None))
        os.makedirs(os.path.join(self.ctx, "api"))
        self.cli("draft-write", "--draft", "-", input=json.dumps(self.draft(host="pi")))  # checkouts still found
        self.assertEqual(seat().get("repo_paths"), {"api": os.path.join(self.ctx, "api")})


class PiCreate(Env):
    """`/team create` on Pi end to end, from the wizard's draft (fixtures/pi/wizard-draft.json, the same JSON the Pi
    extension's wizard builds) through apply, trust, the supervisor and its kickoff, and a re-apply."""

    WIZARD = os.path.join(HERE, "fixtures", "pi", "wizard-draft.json")

    def thread(self, folder, sid):
        os.makedirs(folder, exist_ok=True)
        p = os.path.join(folder, f"2026-11-20T10-00-00-000Z_{sid}.jsonl")
        with open(p, "w") as f:
            f.write(json.dumps({"type": "session", "version": 3, "id": sid, "timestamp": "2026-11-20T10:00:00.000Z",
                                "cwd": self.ctx}) + "\n")
        return p

    def team_py(self, *args, ok=True):
        r = subprocess.run([sys.executable, os.path.join(self.ctx, ".team", "bin", "team.py"), *args],
                           capture_output=True, text=True, env=self.env, timeout=60)
        if ok:
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return r

    def local(self):
        with open(os.path.join(self.ctx, ".team", "team.local.json")) as f:
            return json.load(f)

    def setUp(self):
        super().setUp()
        for k in [k for k in self.env if k.startswith(("TEAM_PI_", "PI_CODING_AGENT_"))]:
            self.env.pop(k)
        self.agent = os.path.join(self.root, "agent")
        with open(self.WIZARD) as f:
            self.wizard = json.load(f)
        self.wizard["team"]["folder"] = self.ctx  # the wizard's cwd; draft-write's --folder sets it the same way
        subprocess.run(["git", "init", "-q", self.ctx], check=True, env=self.env)
        for repo in ("api", "web"):
            os.makedirs(os.path.join(self.ctx, repo))
        self.sessions = os.path.join(self.agent, "teams", "demo-1a2b3c4d", "sessions")
        self.flags = ["--pi-agent-dir", self.agent, "--pi-session-dir", self.sessions]

    def test_wizard_draft_from_draft_write_to_a_reapply(self):
        text = json.dumps(self.wizard)
        r = json.loads(self.cli("draft-check", "--draft", "-", "--pi-agent-dir", self.agent, "--json", input=text,
                                ok=False).stdout)
        missing = [w for w in r["warnings"] if "is not among this machine's Pi sessions" in w]
        self.assertEqual(len(missing), 2, r["warnings"])  # the linked and the reused thread aren't on this machine yet
        for sid in ("019a1b2c-3d4e-7f60-8a9b-0c1d2e3f4a5b", "019a1b2c-3d4e-7f60-8a9b-0c1d2e3f4a5c"):
            self.thread(os.path.join(self.agent, "sessions", "--ctx--"), sid)
        self.cli("draft-write", "--folder", self.ctx, "--draft", "-", input=text)
        r = json.loads(self.cli("draft-check", "--draft", "-", "--pi-agent-dir", self.agent, "--json", input=text).stdout)
        self.assertEqual((r["errors"], r["warnings"]), ([], WIZARD_WARNINGS))
        self.assertNotIn("create_session", json.dumps(r["sessions"]) + json.dumps(r["approvals"]))
        self.cli("apply", "--folder", self.ctx, "--dry-run", *self.flags)
        rep = json.loads(self.cli("apply", "--folder", self.ctx, *self.flags, "--json").stdout)
        self.assertEqual((rep["onboarding_assignment"], rep["warnings"]), ("A-001", WIZARD_WARNINGS))
        with open(os.path.join(self.ctx, ".team", "team.toml")) as f:
            toml_text = f.read()
        cfg = tomllib.loads(toml_text)
        self.assertEqual((cfg["team"]["host"], cfg["pi"]), ("pi", {"stall_minutes": 10, "hung_minutes": 20}))
        self.assertNotIn("supervisor_mode", toml_text)
        self.assertFalse([s for s in cfg["seat"] if "mode" in s])
        self.assertEqual((self.local()["projects"], self.local()["reuse"]),
                         ({}, {"web": "019a1b2c-3d4e-7f60-8a9b-0c1d2e3f4a5c"}))
        trust = {"approve": True, "root": self.ctx, "resources": [".pi/extensions"], "ancestor_resources": [],
                 "digest": "sha256:" + "ab" * 32, "at": "2026-11-22T17:00:00.000Z"}
        self.team_py("trust", "--set", json.dumps(trust))
        self.cli("record", "--folder", self.ctx, "--supervisor", SUP)
        self.assertFalse(json.loads(self.team_py("staff", "supervisor", "--session", SUP, "--json").stdout)["changed"])
        kick = self.cli("kickoff", "supervisor", "--folder", self.ctx, "--assignment", "A-001").stdout
        for want in ("`team_staff([<seat>, …])`", "/team trust", "Onboarding (assignment A-001"):
            self.assertIn(want, kick)
        self.assertNotIn("create_session", kick)
        loc = self.local()
        self.cli("apply", "--folder", self.ctx, *self.flags)  # a re-run of /team create
        again = self.local()
        self.assertEqual({k: again[k] for k in ("pi_trust", "supervisor", "paths")},
                         {k: loc[k] for k in ("pi_trust", "supervisor", "paths")})
        with open(os.path.join(self.ctx, ".team", "board.md")) as f:
            self.assertEqual(f.read().count("| supervisor | Onboarding"), 1)

    def test_apply_never_moves_a_staffed_team_or_reuses_a_member_file(self):
        self.cli("draft-write", "--folder", self.ctx, "--draft", "-", input=json.dumps(self.wizard))
        self.cli("apply", "--folder", self.ctx, *self.flags)
        moved = ["--pi-agent-dir", self.agent, "--pi-session-dir", os.path.join(self.agent, "teams", "demo-ffffffff", "sessions")]
        self.cli("apply", "--folder", self.ctx, *moved)  # nobody staffed yet: the dir may still change
        self.cli("apply", "--folder", self.ctx, *self.flags)
        self.cli("record", "--folder", self.ctx, "--supervisor", SUP)
        for extra in ([], ["--force"], ["--dry-run"]):
            r = self.cli("apply", "--folder", self.ctx, *moved, *extra, ok=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(f"this team's members live in {self.sessions}; apply won't move them", r.stderr)
        self.assertEqual(self.local()["paths"]["pi_session_dir"], self.sessions)
        self.thread(self.sessions, "019a1b2c-3d4e-7f60-8a9b-0c1d2e3f4a5c")  # web's reused thread, as a member file
        r = self.cli("apply", "--folder", self.ctx, *self.flags, ok=False)
        self.assertIn("seat web: the reused thread 019a1b2c-3d4e-7f60-8a9b-0c1d2e3f4a5c is a member file", r.stderr)


class ClaudeCreate(Env):
    """`/team create` on host claude, as core/commands/team.md "Host claude" runs it (design §10, M3)."""

    def setUp(self):
        super().setUp()
        self.env.pop("CLAUDE_CONFIG_DIR", None)  # the fixture's ~/.claude.json, not the caller's config

    def test_create_on_claude(self):
        with open(os.path.join(self.home, ".claude.json"), "w") as f:  # trusted above the new repo only: not enough
            json.dump({"projects": {self.root: {"hasTrustDialogAccepted": True}}}, f)
        pre = json.loads(self.cli("preflight", "--folder", self.ctx, "--host", "claude", "--json").stdout)
        self.assertEqual((pre["canvas"], pre["capsule"]["copilot_only"]), (None, True))
        self.assertIn("a git repo root doesn't inherit its parent folder's trust", pre["trust"])
        self.assertIn("trust:      NOT TRUSTED", self.cli("preflight", "--folder", self.ctx, "--host", "claude").stdout)
        no_init = json.loads(self.cli("draft-check", "--draft", "-", "--json",
                                      input=json.dumps(self.draft(host="claude", git_init=False))).stdout)
        self.assertFalse([w for w in no_init["warnings"] if "trust" in w])  # no git init: the parent's trust holds
        d = self.draft(host="claude")  # git_init: the folder becomes a repo root
        chk = json.loads(self.cli("draft-check", "--draft", "-", "--json", input=json.dumps(d)).stdout)
        self.assertEqual(chk["errors"], [])
        self.assertIn(pre["trust"], chk["warnings"])
        self.assertEqual(chk["sessions"][0]["how"], "a Claude Code background session (`.team/bin/team staff supervisor`)")
        self.assertTrue(any("no capsule harvest on Claude Code" in a for a in chk["approvals"]), chk["approvals"])
        self.assertFalse([a for a in chk["approvals"] if "create_project" in a or "create_session" in a])
        self.assertFalse(chk["harvest"]["capsule"])
        self.cli("draft-write", "--folder", self.ctx, "--draft", "-", input=json.dumps(d))
        self.cli("apply", "--folder", self.ctx)
        self.assertTrue(os.path.isdir(os.path.join(self.ctx, ".git")))
        with open(os.path.join(self.ctx, ".team", "team.toml"), "rb") as f:
            toml = tomllib.load(f)
        self.assertEqual(toml["team"]["host"], "claude")
        self.assertNotIn("supervisor_mode", toml["team"])
        self.assertFalse([s for s in toml["seat"] if "mode" in s])
        self.assertEqual(os.stat(os.path.join(self.ctx, ".team", "bin", "team")).st_mode & 0o777, 0o755)
        r = subprocess.run([sys.executable, os.path.join(self.ctx, ".team", "bin", "team.py"), "paths", "--json"],
                           capture_output=True, text=True, env=self.env, timeout=60)
        found = json.loads(r.stdout)["claude_team_plugin"]  # not installed here (a --plugin-dir build): recorded, else staff exits 4
        self.assertEqual((found["root"], found["source"]), (os.path.dirname(os.path.dirname(HERE)), "paths"))
        r = subprocess.run([sys.executable, os.path.join(self.ctx, ".team", "bin", "team.py"), "kickoff", "supervisor",
                            "--assignment", "A-001"], capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Onboarding (assignment A-001", r.stdout)
        est = json.loads(self.cli("estimate", "--session", SID1, "--host", "claude", "--json").stdout)
        self.assertIn("linked threads are not harvested on Claude Code", est["threads"][0]["basis"])


@unittest.skipUnless(NODE, "node not installed")
class CanvasFolderDefault(Env):
    """With no folder from the agent, the canvas uses the chat's working folder (session workspace.yaml);
    a standalone chat (cwd under ~/.copilot) gets no default."""

    def open(self, cwd):
        st = os.path.join(self.home, ".copilot", "session-state", SUP)
        os.makedirs(st, exist_ok=True)
        with open(os.path.join(st, "workspace.yaml"), "w") as f:
            f.write(f"id: {SUP}\ncwd: {cwd}\n")
        proc = subprocess.Popen([NODE, HARNESS, EXT, "", SUP], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, env=self.env)
        try:
            url, _, q = json.loads(proc.stdout.readline())["url"].partition("?")
            req = urllib.request.Request(url + "api/state", headers={"X-Team-Token": q.removeprefix("t=")})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        finally:
            proc.stdin.close()
            proc.wait(timeout=20)
            proc.stdout.close()

    def test_chat_folder_is_the_default(self):
        st = self.open(self.ctx)
        self.assertEqual((st["folder"], st["folderSource"]), (self.ctx, "chat"))

    def test_standalone_chat_has_no_default(self):
        st = self.open(os.path.join(self.home, ".copilot", "chats", "2026-10-20", "x"))
        self.assertEqual(st["folder"], "")


@unittest.skipUnless(NODE, "node not installed")
class Canvas(Env):
    def setUp(self):
        super().setUp()
        self.proc = subprocess.Popen([NODE, HARNESS, EXT, self.ctx, SUP], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, env=self.env)
        self.lines = []
        first = self.proc.stdout.readline()
        self.assertTrue(first, "harness printed nothing")
        full = json.loads(first)["url"]
        self.page_url = full
        self.url, _, query = full.partition("?")
        self.token = query.removeprefix("t=")
        self.reader = threading.Thread(target=lambda: [self.lines.append(l) for l in self.proc.stdout], daemon=True)
        self.reader.start()

    def tearDown(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=20)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            self.proc.stdout.close()
        super().tearDown()

    def http(self, path, body=None, headers=None, raw=False):
        h = {"Content-Type": "application/json", "X-Team-Token": self.token}
        h.update(headers or {})
        h = {k: v for k, v in h.items() if v is not None}
        req = urllib.request.Request(self.url + path.lstrip("/"), method="POST" if body is not None else "GET",
                                     data=(body if isinstance(body, bytes) else json.dumps(body).encode()) if body is not None else None,
                                     headers=h)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status if raw else json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            e.close()
            if raw:
                return e.code
            raise

    def action(self, name, inp=None):
        n = len(self.lines)
        self.proc.stdin.write(json.dumps({"action": name, "input": inp or {}}) + "\n")
        self.proc.stdin.flush()
        end = time.time() + 30
        while time.time() < end:
            for l in self.lines[n:]:
                try:
                    obj = json.loads(l)
                except ValueError:
                    continue
                if obj.get("action") == name or "error" in obj:
                    return obj
            time.sleep(0.05)
        self.fail(f"no reply to {name}")

    def test_propose_maps_the_folder_and_a_proposed_seat_saves(self):
        os.makedirs(os.path.join(self.ctx, "app"))
        with open(os.path.join(self.ctx, "app", "main.py"), "w") as f:
            f.write("x = 1\n" * 200)
        r = self.http(f"/api/propose?folder={self.ctx}")
        self.assertEqual((r["version"], r["mode"]), (1, "areas"))
        app = next(s for s in r["seats"] if s["role"] == "repo")
        self.assertEqual((app["name"], app["areas"]), ("app", ["app"]))
        self.assertEqual(self.http("/api/propose?folder=relative", raw=True), 400)
        with urllib.request.urlopen(self.page_url, timeout=30) as p:
            html = p.read().decode()
        self.assertIn("/api/propose", html)
        self.assertIn("Use these seats", html)
        # what the page sends after "Use these seats": the proposed seat's owns, entities and staffing
        seat = {"name": "app", "role": "repo", "repos": app["repos"], "owns": app["owns"], "entities": app["entities"],
                "staffing": app["staffing"], "sources": []}
        out = self.http("/api/create", {"draft": {"team": {"name": "demo", "folder": self.ctx, "profile": "dev",
                                                           "sharing": "local", "git_init": True}, "seat": [seat]}})
        self.assertTrue(out["ok"], out)
        with open(os.path.join(self.ctx, ".team", "team.draft.toml"), "rb") as f:
            saved = tomllib.load(f)["seat"][0]
        self.assertEqual((saved["owns"][0], saved["staffing"]), ("app/**", app["staffing"]))

    def test_requests_need_the_panel_token_host_and_json(self):
        self.assertTrue(self.token and len(self.token) >= 32)
        with urllib.request.urlopen(self.page_url, timeout=30) as r:
            self.assertIn("Team builder", r.read().decode())
        self.assertEqual(self.http("/", raw=True, headers={"X-Team-Token": None}), 403)  # page without ?t=
        self.assertEqual(self.http("/api/state", raw=True, headers={"X-Team-Token": None}), 403)
        self.assertEqual(self.http("/api/state", raw=True, headers={"X-Team-Token": "wrong"}), 403)
        self.assertEqual(self.http("/api/state", raw=True, headers={"Host": "evil.example:80"}), 403)
        self.assertEqual(self.http("/api/draft", b'{"draft": {}}', raw=True, headers={"Content-Type": "text/plain"}), 403)
        self.assertEqual(self.http("/api/state", raw=True), 200)

    def test_one_page_backend(self):
        st = self.http("/api/state")
        self.assertEqual((st["folder"], st["folderSource"], st["sessionId"], st["projects"]), (self.ctx, "agent", SUP, None))
        pre = self.http(f"/api/preflight?folder={self.ctx}")
        self.assertTrue(pre["git_init_needed"])
        api_dir = os.path.join(self.root, "src", "api")
        os.makedirs(api_dir)
        got = self.action("set_projects", {"projects": [{"id": "p-api", "name": "api", "main_repo_path": api_dir}]})
        self.assertEqual(got["result"], {"received": 1})
        self.assertEqual(self.http("/api/state")["projects"][0]["id"], "p-api")
        ss = self.http("/api/sessions")
        self.assertEqual([s["id"] for s in ss["items"]], [SID1])
        sg = self.http("/api/suggest", {"seat": {"name": "api", "repos": ["api"]}})
        self.assertEqual(sg[0]["id"], SID1)
        bad = self.http("/api/create", {"draft": {"team": {"name": "X", "folder": self.ctx}, "seat": []}})
        self.assertFalse(bad["ok"])
        self.assertTrue(bad["errors"])
        # exactly what the page sends: members are named after their repos; reviewer/ops optional
        page_draft = {"team": {"name": "demo", "folder": self.ctx, "profile": "dev", "sharing": "local", "git_init": True},
                      "seat": [{"name": "api", "role": "repo", "repos": ["api"], "sources": [SID1]},
                               {"name": "reviewer", "role": "reviewer", "staffing": "active"}]}
        made = self.http("/api/create", {"draft": page_draft})
        self.assertTrue(made["ok"] and made["sent"], made)
        self.assertTrue(any('"sent"' in l and "Continue /team create" in l for l in self.lines))
        shown = json.loads(self.cli("draft-show", "--folder", self.ctx, "--json").stdout)["draft"]
        api = shown["seat"][0]
        self.assertEqual((api["project_id"], api["repo_paths"]), ("p-api", {"api": api_dir}))
        gd = self.action("get_draft")["result"]
        self.assertEqual(gd["saved_to"], made["path"])
        ld = self.action("load_draft", {})["result"]
        self.assertEqual(ld["seats"], 2)
        self.assertEqual(self.http("/api/state")["draftRev"], 1)
        stale = {"draft": {"team": {"name": "old", "folder": "/elsewhere"}, "seat": []}, "rev": 0}
        self.assertEqual(self.http("/api/draft", stale, raw=True), 409)  # autosave from before the agent's change
        self.assertEqual(self.http("/api/state")["draft"]["team"]["name"], "demo")
        self.assertEqual(self.http("/api/draft", b'{"draft": {', raw=True), 400)  # unparseable body keeps the draft
        self.assertEqual(self.http("/api/draft", b'[1]', raw=True), 400)
        self.assertEqual(self.http("/api/state")["draft"]["team"]["name"], "demo")
        self.assertEqual(self.http("/api/draft", {**stale, "rev": 1}, raw=True), 200)
        self.assertIn("no_draft", json.dumps(self.action("load_draft", {"folder": self.root})))
        self.cli("apply", "--folder", self.ctx)
        self.assertTrue(os.path.isfile(os.path.join(self.ctx, ".team", "kickoff", "reviewer.md")))
        import tomllib
        with open(os.path.join(self.ctx, ".team", "team.toml"), "rb") as f:
            seats = {x["name"]: x["staffing"] for x in tomllib.load(f)["seat"]}
        self.assertEqual(seats, {"api": "active", "reviewer": "active"})  # a ticked optional seat starts with the team
        status = subprocess.run([sys.executable, os.path.join(self.ctx, ".team", "bin", "team.py"), "status"],
                                capture_output=True, text=True, cwd=self.ctx).stdout
        self.assertRegex(status, r"reviewer\s+reviewer\s+active")

    def test_page_staffs_ticked_optional_seats(self):
        with open(os.path.join(EXT, "page.html")) as f:
            page = f.read()
        for role in ("reviewer", "ops"):
            self.assertIn(f'{{ name: "{role}", role: "{role}", staffing: "active" }}', page)
        # the presenter is optional and off by default; ticked, it starts with the team (active)
        self.assertIn('{ name: "presenter", role: "presenter", staffing: "active" }', page)
        self.assertIn('<input type="checkbox" id="presenter">', page)
        self.assertIn("presenter: false", page)

    def test_page_draft_round_trip_keeps_repos(self):
        with open(os.path.join(EXT, "page.html")) as f:
            page = f.read()
        fns = page[page.index("function draft()"):page.index("let saveT")]
        fns += page[page.index("function fromDraft("):page.index("// ---------- render")]
        d = {"team": {"name": "t", "folder": "/f"},
             "seat": [{"name": "core", "role": "repo", "repos": ["a", "b"], "repo_paths": {"a": "/f/a"}},
                      {"name": "solo", "role": "repo", "repos": ["solo"], "owns": [".team/seats/solo/**", ".team/cards/solo.md"]},
                      {"name": "web", "role": "repo", "repos": ["x"], "owns": ["app/**", ".team/seats/app/**"],
                       "entities": ["app"], "staffing": "lazy"},  # a proposed seat "app", renamed to web
                      {"name": "reviewer", "role": "reviewer", "staffing": "active"},
                      {"name": "presenter", "role": "presenter", "staffing": "active"}]}
        js = (f"let S = {{}};\n{fns}\nfromDraft({json.dumps(d)});\n"
              "console.log(JSON.stringify([S.members, draft().seat, S.presenter]));")
        r = subprocess.run([NODE, "-e", js], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        members, seats, presenter = json.loads(r.stdout)
        self.assertEqual([m["repos"] for m in members], [["a", "b"], [], ["x"]])
        self.assertEqual(members[0]["repo_paths"], {"a": "/f/a"})
        self.assertEqual([s.get("repos") for s in seats], [["a", "b"], ["solo"], ["x"], None, None])
        self.assertEqual(seats[1], {"name": "solo", "role": "repo", "repos": ["solo"], "sources": []})  # as before: no owns
        self.assertEqual((seats[2]["owns"], seats[2]["entities"], seats[2]["staffing"]), (["app/**"], ["app"], "lazy"))
        self.assertTrue(presenter)
        self.assertEqual(seats[-1], {"name": "presenter", "role": "presenter", "staffing": "active"})

    def test_page_script_parses(self):
        with open(os.path.join(EXT, "page.html")) as f:
            page = f.read()
        js = page[page.index("<script>") + 8:page.index("</script>")]
        tmp = os.path.join(self.root, "page.mjs")
        with open(tmp, "w") as f:
            f.write(js)
        for p in (tmp, os.path.join(EXT, "extension.mjs"), os.path.join(EXT, "data.mjs")):
            r = subprocess.run([NODE, "--check", p], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)


class PythonVersion(unittest.TestCase):
    def test_toolkit_runs_when_python3_is_old(self):
        old = "/usr/bin/python3"
        r = subprocess.run([old, "-c", "import sys; print(sys.version_info >= (3, 11))"], capture_output=True, text=True)
        if r.returncode or r.stdout.strip() != "False" or not shutil.which("python3.12") and not shutil.which("python3.14"):
            self.skipTest("needs an old /usr/bin/python3 and a newer python3.1x")
        tmp = Path(tempfile.mkdtemp(prefix="team-oldpy-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        bin_ = tmp / ".team" / "bin"
        bin_.mkdir(parents=True)
        (tmp / ".team" / "seats" / "x").mkdir(parents=True)
        for f in Path(PLUGIN, "toolkit", "bin").iterdir():
            if f.is_file():
                shutil.copy2(f, bin_ / f.name)
        (tmp / ".team" / "team.toml").write_text('[team]\nname = "t"\n[[seat]]\nname = "x"\nrole = "repo"\n')
        fake = tmp / "fakebin"
        fake.mkdir()
        (fake / "python3").symlink_to(old)
        env = dict(os.environ, PATH=f"{fake}{os.pathsep}{os.environ['PATH']}")
        env.pop("TEAM_PY_REEXEC", None)
        for cmd in (["python3", ".team/bin/team.py", "paths"], ["python3", ".team/bin/kn.py", "validate", "--seat", "x"],
                    ["bash", ".team/bin/opsterm.sh", "classify", "ls"]):
            with self.subTest(cmd=cmd[1]):
                r = subprocess.run(cmd, capture_output=True, text=True, cwd=tmp, env=env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_old_python_prints_the_upgrade_prompt(self):
        old = "/usr/bin/python3"
        r = subprocess.run([old, "-c", "import sys; print(sys.version_info >= (3, 11))"], capture_output=True, text=True)
        if r.returncode or r.stdout.strip() != "False":
            self.skipTest("needs an old /usr/bin/python3")
        r = subprocess.run([old, os.path.join(PLUGIN, "scripts", "team_cli.py"), "create", "preflight", "--folder", "/tmp"],
                           capture_output=True, text=True, env=dict(os.environ, TEAM_PY_REEXEC="1"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PYTHON_UPGRADE", r.stderr)
        self.assertIn("brew install python@3.12", r.stderr)


if __name__ == "__main__":
    unittest.main()
