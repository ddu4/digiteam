"""Tests for scripts/preflight.py: git state, repo mode (sub repo checkouts and their activity), existing
.team, git init with the whitelist, and the .git/info/exclude handling.

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_preflight.py' -v
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timezone

SCRIPTS = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
sys.path.insert(0, SCRIPTS)
sys.path.insert(0, os.path.join(os.path.dirname(SCRIPTS), "toolkit", "bin"))
import preflight as PF  # noqa: E402
import hostdata as HD  # noqa: E402

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
GITENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(cwd, *args, env=None):
    e = dict(os.environ, **GITENV, **(env or {}))
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, env=e)
    if r.returncode:
        raise AssertionError(f"git {args}: {r.stderr}")
    return r.stdout.strip()


def repo(path, email="me@example.com"):
    os.makedirs(path, exist_ok=True)
    git(path, "init", "-q")
    git(path, "config", "user.email", email)
    git(path, "config", "user.name", "Me")
    git(path, "config", "commit.gpgsign", "false")


def commit(path, when, email="me@example.com", msg="c"):
    with open(os.path.join(path, "f.txt"), "a") as f:
        f.write(msg + "\n")
    git(path, "add", "f.txt")
    git(path, "-c", f"user.email={email}", "commit", "-q", "-m", msg,
        env={"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when})


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp())
        self._env = {k: os.environ.get(k) for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "CAPSULE_CLI")}
        os.environ.update(GITENV)
        os.environ["CAPSULE_CLI"] = os.path.join(self.dir, "no-capsule")

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.dir, ignore_errors=True)

    def pre(self, folder, **kw):
        return PF.preflight(folder, now=NOW, with_capsule=False, **kw)


class IgnoreLists(unittest.TestCase):
    def test_exclude_list_covers_every_whitelist_ignore(self):
        ignores = [ln for ln in PF.WHITELIST.splitlines()
                   if ln.startswith(".team/")]
        self.assertTrue(ignores)
        self.assertEqual(sorted(ignores), sorted(PF.PERSONAL_FILES))

    def test_host_runtime_dir_is_personal_in_both_lists(self):
        self.assertIn(".team/run/", PF.PERSONAL_FILES)
        self.assertIn(".team/run/", PF.WHITELIST.splitlines())


class RuntimeDirIgnored(Base):
    """`.team/run/` (inboxes, events, locks of a host runtime) never reaches git, whatever the sharing mode,
    while the team's own files stay visible to git."""
    RUN = [".team/run/inbox/api/new/m-1.json", ".team/run/events/api.jsonl", ".team/run/seats/api.lock/owner",
           ".team/run/inbox/api/held"]

    def ignored(self, folder, rel):
        os.makedirs(os.path.dirname(os.path.join(folder, rel)), exist_ok=True)
        with open(os.path.join(folder, rel), "w") as f:
            f.write("x\n")
        r = subprocess.run(["git", "-C", folder, "check-ignore", "-q", rel], capture_output=True,
                           env=dict(os.environ, **GITENV))
        return r.returncode == 0

    def check_mode(self, folder):
        for rel in self.RUN:
            with self.subTest(rel=rel):
                self.assertTrue(self.ignored(folder, rel))
        self.assertFalse(self.ignored(folder, ".team/protocol.md"))  # tracked in every mode

    def test_own_repo_whitelist(self):
        PF.git_init(self.dir)
        self.check_mode(self.dir)

    def test_existing_repo_local_and_shared(self):
        for sharing in ("local", "shared"):
            with self.subTest(sharing=sharing):
                f = os.path.join(self.dir, sharing)
                repo(f)
                PF.ignore_team(f, sharing)
                self.check_mode(f)


class Plain(Base):
    def test_pi_host_skips_canvas_and_capsule_probes(self):
        cp = self.pre(self.dir)
        self.assertNotIn("host", cp)
        self.assertIsNotNone(cp["canvas"])
        p = PF.preflight(self.dir, now=NOW, host="pi")  # with_capsule left on: the host alone skips the probe
        self.assertEqual(p["host"], "pi")
        self.assertIsNone(p["canvas"])
        self.assertEqual(p["capsule"], {"cli": None, "version": None, "estimate": False, "ok": False, "copilot_only": True})
        self.assertEqual(p["name_suggestion"], cp["name_suggestion"])  # the rest is host-neutral

    def test_missing_folder(self):
        p = self.pre(os.path.join(self.dir, "nope"))
        self.assertFalse(p["exists"])

    def test_non_git_folder(self):
        f = os.path.join(self.dir, "My Context")
        os.makedirs(f)
        p = self.pre(f)
        self.assertFalse(p["git"]["is_repo"])
        self.assertTrue(p["git_init_needed"])
        self.assertEqual(p["sharing"], "local")
        self.assertFalse(p["repo_mode"])
        self.assertEqual(p["name_suggestion"], "my-context")
        self.assertTrue(p["python"]["ok"])

    def test_existing_team_and_draft(self):
        os.makedirs(os.path.join(self.dir, ".team"))
        open(os.path.join(self.dir, ".team", "team.draft.toml"), "w").close()
        p = self.pre(self.dir)
        self.assertTrue(p["team_dir"]["exists"])
        self.assertTrue(p["team_dir"]["draft"].endswith("team.draft.toml"))
        self.assertFalse(p["team_dir"]["toml"])
        open(os.path.join(self.dir, ".team", "team.toml"), "w").close()
        p = self.pre(self.dir)
        self.assertTrue(p["team_dir"]["toml"])
        self.assertTrue(any("already exists" in w for w in p["warnings"]))

    def test_capsule_info_reads_the_version(self):
        stub = os.path.join(self.dir, "capsule")
        with open(stub, "w") as f:
            f.write("#!/usr/bin/env bash\necho 'capsule 0.19.0 (/x)'\n")
        os.chmod(stub, os.stat(stub).st_mode | stat.S_IEXEC)
        os.environ["CAPSULE_CLI"] = stub
        self.assertEqual(PF.capsule_info(), {"cli": stub, "version": "0.19.0", "estimate": True, "ok": False})
        with open(stub, "w") as f:
            f.write("#!/usr/bin/env bash\necho 'capsule 0.20.0 (/x)'\n")
        self.assertEqual(PF.capsule_info()["ok"], True)
        with open(stub, "w") as f:
            f.write("#!/usr/bin/env bash\necho 'capsule 0.18.1'\n")
        self.assertFalse(PF.capsule_info()["estimate"])
        os.makedirs(os.path.join(self.dir, "ctx"))
        p = PF.preflight(os.path.join(self.dir, "ctx"), now=NOW)
        self.assertTrue(any("older than 0.20" in w for w in p["warnings"]))

    def test_canvas_state(self):
        home = os.path.join(self.dir, "home")
        os.makedirs(os.path.join(home, ".copilot"))
        ctx = os.path.join(self.dir, "ctx")
        os.makedirs(os.path.join(ctx, ".github", "extensions", "x"))
        old = os.environ.get("HOME")
        os.environ["HOME"] = home
        try:
            self.assertEqual(PF.canvas_state(ctx), {"disabled": False, "repo_config": [".github/extensions"]})
            with open(os.path.join(home, ".copilot", "settings.json"), "w") as f:
                f.write('{"extensions": {"disabledExtensions": ["plugin:capsule-team:team-builder"]}}')
            self.assertTrue(PF.canvas_state(ctx)["disabled"])
            self.assertEqual(self.pre(ctx)["canvas"]["repo_config"], [".github/extensions"])
        finally:
            os.environ["HOME"] = old

    def test_dangling_capsule_link_counts_as_not_installed(self):
        stub = os.path.join(self.dir, "capsule")
        with open(stub, "w") as f:
            f.write(f'#!/usr/bin/env bash\nexec bash "{self.dir}/gone/capsule-cli.sh" "$@"\n')
        os.environ["CAPSULE_CLI"] = stub
        info = PF.capsule_info()
        self.assertEqual((info["cli"], info["broken"]), (None, stub))
        os.makedirs(os.path.join(self.dir, "ctx"))
        p = PF.preflight(os.path.join(self.dir, "ctx"), now=NOW)
        self.assertTrue(any("points at a capsule that is gone" in w for w in p["warnings"]), p["warnings"])
        self.assertFalse(any("older than 0.20" in w for w in p["warnings"]))


class RepoMode(Base):
    def test_remote_ssh_and_https(self):
        for url in ("org-1@github.com:acme/blueprint.git", "https://github.com/acme/gtm"):
            f = os.path.join(self.dir, url.split("/")[-1].replace(".git", ""))
            repo(f)
            git(f, "remote", "add", "origin", url)
            p = self.pre(f)
            self.assertFalse(p["repo_mode"], url)  # a remote alone is not repo mode
            self.assertEqual(p["sharing"], "personal")
            self.assertEqual(p["git"]["owner"], "acme")
            self.assertEqual(p["name_suggestion"], p["git"]["repo"])

    def test_other_remote_is_not_repo_mode(self):
        repo(self.dir)
        git(self.dir, "remote", "add", "origin", "git@github.com:someone/thing.git")
        p = self.pre(self.dir)
        self.assertFalse(p["repo_mode"])
        self.assertEqual(p["git"]["owner"], "someone")

    def test_git_checkouts_under_the_folder_turn_on_repo_mode_with_activity(self):
        a = os.path.join(self.dir, "svc-a")
        repo(a)
        commit(a, "2026-10-15T10:00:00Z", msg="mine recent")
        commit(a, "2026-08-10T10:00:00Z", msg="mine older")
        commit(a, "2026-10-16T10:00:00Z", email="other@example.com", msg="theirs")
        repo(os.path.join(self.dir, "svc-b"))
        git(a, "worktree", "add", "-q", "--detach", os.path.join(self.dir, "svc-a-wt"))  # a `.git` file
        os.makedirs(os.path.join(self.dir, "docs"))  # a plain folder, not a checkout
        repo(os.path.join(self.dir, ".cache"))       # hidden: never a sub repo
        p = self.pre(self.dir)
        self.assertTrue(p["repo_mode"])
        self.assertEqual(p["repo_mode_reasons"], ["3 git checkouts under the folder"])
        self.assertTrue(p["git_init_needed"])  # the folder itself is not a repo
        rows = {m["name"]: m for m in p["subrepos"]}
        self.assertEqual(list(rows), ["svc-a", "svc-a-wt", "svc-b"])
        self.assertTrue(all(r["is_git"] for r in rows.values()))
        self.assertEqual(rows["svc-a"]["checkout"], a)
        self.assertEqual((rows["svc-a"]["my_commits_30d"], rows["svc-a"]["my_commits_90d"]), (1, 2))
        self.assertTrue(rows["svc-a"]["last_commit"].startswith("2026-10-16"))
        self.assertIsNone(rows["svc-b"]["last_commit"])
        self.assertNotIn("workspace_spec", p)

    def test_one_checkout_is_not_repo_mode(self):
        repo(self.dir)
        repo(os.path.join(self.dir, "only"))
        os.makedirs(os.path.join(self.dir, "plain"))
        p = self.pre(self.dir)
        self.assertFalse(p["repo_mode"])
        self.assertEqual((p["repo_mode_reasons"], p["subrepos"]), ([], []))

    def test_subfolder_of_a_repo_warns(self):
        repo(self.dir)
        sub = os.path.join(self.dir, "ops")
        os.makedirs(sub)
        p = self.pre(sub)
        self.assertTrue(p["git"]["is_repo"])
        self.assertFalse(p["git"]["is_root"])
        self.assertTrue(any("not its root" in w for w in p["warnings"]))


class Mutations(Base):
    def test_git_init_whitelists_only_the_team_folder(self):
        f = os.path.join(self.dir, "ctx")
        os.makedirs(os.path.join(f, ".team", "seats", "a"))
        gi = PF.git_init(f)
        self.assertTrue(os.path.isfile(gi))
        ignored = lambda p: subprocess.run(["git", "-C", f, "check-ignore", "-q", p]).returncode == 0
        self.assertTrue(ignored("notes.txt"))
        self.assertTrue(ignored("secrets/key.pem"))
        self.assertFalse(ignored(".team/protocol.md"))
        self.assertFalse(ignored(".team/seats/a/knowledge.jsonl"))
        self.assertFalse(ignored(".gitignore"))
        for personal in (".team/team.local.json", ".team/team.draft.toml", ".team/bin/__pycache__/x.pyc",
                         ".team/seats/a/tokens/t"):
            self.assertTrue(ignored(personal), personal)
        with self.assertRaises(RuntimeError):
            PF.git_init(f)  # already a repo

    def test_git_init_keeps_a_foreign_gitignore_unless_forced(self):
        with open(os.path.join(self.dir, ".gitignore"), "w") as f:
            f.write("*.log\n")
        with self.assertRaises(RuntimeError):
            PF.git_init(self.dir)
        PF.git_init(self.dir, force=True)
        self.assertTrue(os.path.isfile(os.path.join(self.dir, ".gitignore.bak")))
        with open(os.path.join(self.dir, ".gitignore")) as f:
            self.assertIn("!/.team/", f.read())

    def test_personal_mode_excludes_the_team_folder_idempotently(self):
        repo(self.dir)
        p = PF.ignore_team(self.dir, "personal")
        PF.ignore_team(self.dir, "personal")
        with open(p) as f:
            text = f.read()
        self.assertEqual(text.count("/.team/\n"), 1)
        os.makedirs(os.path.join(self.dir, ".team"))
        open(os.path.join(self.dir, ".team", "x.md"), "w").close()
        self.assertEqual(git(self.dir, "status", "--porcelain"), "")
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".gitignore")))

    def test_local_mode_in_an_existing_repo_excludes_personal_files_only(self):
        repo(self.dir)
        sub = os.path.join(self.dir, "ctx")
        os.makedirs(os.path.join(sub, ".team"))
        PF.ignore_team(sub, "local")
        for name in ("team.local.json", "protocol.md"):
            open(os.path.join(sub, ".team", name), "w").close()
        out = git(self.dir, "status", "--porcelain", "-uall")
        self.assertIn("ctx/.team/protocol.md", out)
        self.assertNotIn("team.local.json", out)

    def test_host_files_follow_the_team_toml_when_no_host_is_given(self):
        """join and share call ignore_team without a host: a claude team's `.cmux/` line comes from its team.toml."""
        repo(self.dir)
        os.makedirs(os.path.join(self.dir, ".team"))
        with open(os.path.join(self.dir, ".team", "team.toml"), "w") as f:
            f.write('[team]\nname = "t"\nhost = "claude"\nsharing = "shared"\n')
        with open(PF.ignore_team(self.dir, "shared")) as f:
            self.assertIn("/.cmux/", f.read().splitlines())
        other = os.path.join(self.dir, "other")
        repo(other)
        with open(PF.ignore_team(other, "local")) as f:
            self.assertNotIn(".cmux", f.read())  # no team.toml: the default host has no host files

    def test_ignore_is_a_no_op_outside_git(self):
        self.assertIsNone(PF.ignore_team(self.dir, "personal"))


class ClaudeTrust(Base):
    """host = "claude": Claude Code trusts a folder at or above it, but never past its git repo root (claude-team PR #9)."""

    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.dir, "home")
        self.folder = os.path.join(self.dir, "work", "team")
        os.makedirs(self.folder)
        self.env = {"HOME": self.home}

    def trust(self, *dirs, cfg_dir=None):
        path = os.path.join(cfg_dir or self.home, ".claude.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"projects": {d: {"hasTrustDialogAccepted": True} for d in dirs}}, f)

    def problem(self, **env):
        return HD.claude_trust_problem(self.folder, {**self.env, **env})

    def test_trust_comes_from_the_folder_or_a_parent_but_not_past_a_repo_root(self):
        self.assertIsNone(self.problem())  # no config: unknown, say nothing (runtime maps Claude's own error)
        self.trust(os.path.join(self.dir, "work"))
        self.assertIsNone(self.problem())  # a parent's trust covers a plain folder
        before = HD.claude_trust_problem(self.folder, self.env, repo_root=True)  # judged as after create's git init
        repo(self.folder)
        p = self.problem()
        self.assertEqual(before, p)
        self.assertEqual(p, f"Claude Code doesn't trust {self.folder} (a git repo root doesn't inherit its parent "
                            f"folder's trust): run `claude` in {self.folder} once and choose \"Yes, I trust this "
                            f"folder\", then retry")
        self.trust(os.path.realpath(self.folder))
        self.assertIsNone(self.problem())
        alt = os.path.join(self.dir, "alt")
        self.trust(cfg_dir=alt)
        self.assertIn("doesn't trust", self.problem(CLAUDE_CONFIG_DIR=alt))

    def test_claude_preflight_reports_trust_and_skips_canvas_and_capsule(self):
        """Not a repo yet: create's git init will make it a repo root, so the parent's trust won't count."""
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            self.trust(os.path.join(self.dir, "work"))
            p = self.pre(self.folder, host="claude")
        self.assertEqual((p["host"], p["canvas"], p["capsule"]["copilot_only"]), ("claude", None, True))
        self.assertTrue(p["git_init_needed"])
        self.assertIn("a git repo root doesn't inherit its parent folder's trust", p["trust"])
        self.assertIn(p["trust"], p["warnings"])


if __name__ == "__main__":
    unittest.main()
