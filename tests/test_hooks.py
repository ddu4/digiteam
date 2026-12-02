import io
import json
import os
import re
import subprocess
import unittest

from support import REPO, TempDir, make_team_root, set_board
from test_lifecycle import World, w_row
from claude_team import hooks, lifecycle
from claude_team.errors import TeamError


def send(to, sid=None, cwd=None, **extra):
    return {"tool_name": "SendMessage", "session_id": sid, "cwd": cwd,
            "tool_input": {"to": to, "message": "[assignment: A-001] hello\nsecond line", "content": "[ass…"}, **extra}


class Hooks:
    """Drive a hook against a World: make_ctx hands back the World's ctx (fake claude, real core)."""

    def __init__(self, w):
        self.w, self.roots = w, []

    def make_ctx(self, root):
        self.roots.append(root)
        return self.w.ctx

    def __call__(self, event, inp, env=None):
        out = io.StringIO()
        env = {"CLAUDE_PROJECT_DIR": str(self.w.root)} if env is None else env
        assert hooks.run(event, io.StringIO(json.dumps(inp)), out, env=env, make_ctx=self.make_ctx) == 0
        text = out.getvalue()
        return json.loads(text) if text.strip() else None


def stop(w, job):
    w.edit(lambda st: w_row(st, job).update(pid=None, status=None, state="done"))


class PreSend(unittest.TestCase):
    def test_outside_a_team_or_to_a_non_member_it_says_nothing(self):
        with TempDir() as d:
            w = World(d)
            w.staffed()
            h = Hooks(w)
            self.assertIsNone(h("pre-send", send("t:core", cwd=str(d)), env={}))  # no live .team/ above /tmp/…
            self.assertEqual(h.roots, [])
            self.assertIsNone(h("pre-send", {**send("t:core"), "tool_name": "Bash"}))
            self.assertIsNone(h("pre-send", send("someone-else")))
            self.assertIsNone(h("pre-send", send("core")))  # the seat name isn't an address; names are never built
            self.assertEqual(len([c for c in w.state()["calls"] if c["argv"][:1] == ["respawn"]]), 0)

    def test_a_live_member_passes_and_a_stopped_one_is_woken_first(self):
        with TempDir() as d:
            w = World(d)
            job = w.staffed().job_id
            h = Hooks(w)
            self.assertIsNone(h("pre-send", send("t:core")))
            stop(w, job)
            self.assertIsNone(h("pre-send", send("t:core")))
            self.assertTrue(w.row(job)["pid"])
            self.assertIn(["respawn", job], [c["argv"] for c in w.state()["calls"]])

    def test_down_and_unstaffed_members_are_denied_not_delivered(self):
        with TempDir() as d:
            w = World(d)
            w.staffed()
            lifecycle.down(w.ctx, ["core"])
            h = Hooks(w)
            out = h("pre-send", send("t:core"))["hookSpecificOutput"]
            self.assertEqual(out["permissionDecision"], "deny")
            self.assertRegex(out["permissionDecisionReason"], r"^NOT delivered: core is down")
            out = h("pre-send", send("t:cmux"))["hookSpecificOutput"]  # core names it, nobody staffed it
            self.assertRegex(out["permissionDecisionReason"], r"^NOT delivered: cmux is not staffed")

    def test_the_root_comes_from_claude_project_dir_before_the_cwd(self):
        # A seat in a task worktree outside the root (runtime--core §2.1, R1).
        with TempDir() as d:
            w = World(d)
            w.staffed()
            lifecycle.down(w.ctx, ["core"])
            outside = d / "worktrees" / "A-9"
            (outside / ".team").mkdir(parents=True)
            (outside / ".team" / "team.toml").write_text("[team]\nname = \"stale\"\n")  # a tracked copy: not live
            h = Hooks(w)
            out = h("pre-send", send("t:core", cwd=str(outside)))
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertEqual([os.path.realpath(r) for r in h.roots], [os.path.realpath(w.root)])

    def test_without_core_a_down_member_is_still_denied(self):
        # Runtime's launch and down records name it even when core can't be read.
        with TempDir() as d:
            w = World(d)
            w.staffed()
            lifecycle.down(w.ctx, ["core"])

            class Broken:
                def members(self):
                    raise TeamError("`team.py member` failed: boom")
            w.ctx.core = Broken()
            out = Hooks(w)("pre-send", send("t:core"))["hookSpecificOutput"]
            self.assertRegex(out["permissionDecisionReason"], r"^NOT delivered: core is down")
            notice = Hooks(w)("pre-send", send("t:cmux"))["systemMessage"]
            self.assertIn("won't receive it", notice)

    def test_an_unreadable_session_list_is_denied(self):
        with TempDir() as d:
            w = World(d)
            w.staffed()
            w.edit(lambda st: st.update(agents_fail=True))
            out = Hooks(w)("pre-send", send("t:core"))["hookSpecificOutput"]
            self.assertRegex(out["permissionDecisionReason"], r"^NOT delivered: can't read")


class PostSend(unittest.TestCase):
    def test_team_mail_is_logged_with_its_msg_id(self):
        with TempDir() as d:
            w = World(d)
            sup_sid = "5e55" + "0" * 32
            r = w.staffed()
            h = Hooks(w)
            resp = {"success": True, "message": "…", "msg_id": "80e87410-5b28-4a1b-aec5-d7c117a00001"}
            self.assertIsNone(h("post-send", {**send("t:core", sid=sup_sid), "tool_response": resp}))
            h("post-send", {**send("someone-else", sid=r.session_id), "tool_response": json.dumps(resp)})
            h("post-send", {**send("someone-else", sid=sup_sid), "tool_response": resp})  # neither end is ours
            h("post-send", {**send("t:core", sid=sup_sid), "tool_response": {"success": False}})
            lines = [json.loads(x) for x in (w.root / ".team" / "run" / "mail.jsonl").read_text().splitlines()]
            self.assertEqual(len(lines), 2)
            self.assertEqual({k: lines[0][k] for k in ("from", "to", "msg_id", "line")},
                             {"from": f"session:{sup_sid}", "to": "core", "msg_id": resp["msg_id"],
                              "line": "[assignment: A-001] hello"})
            self.assertEqual((lines[1]["from"], lines[1]["to"]), ("core", "someone-else"))
            self.assertRegex(lines[0]["at"], r"^\d{4}-\d\d-\d\dT")


class SessionStart(unittest.TestCase):
    def test_a_member_gets_its_roster_and_open_assignments(self):
        with TempDir() as d:
            w = World(d)
            r = w.staffed()
            set_board(w.root, [{"id": "A-007", "type": "task", "seat": "core", "summary": "build it", "status": "open"}])
            out = Hooks(w)("session-start", {"session_id": r.session_id, "source": "startup"})
            ctx = out["hookSpecificOutput"]["additionalContext"]
            self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
            self.assertIn("- core: `t:core` (idle) ← you", ctx)
            self.assertIn("Not staffed: supervisor, cmux, old.", ctx)
            self.assertIn("A-007 core: build it", ctx)
            self.assertNotIn("systemMessage", out)

    def test_a_fresh_launch_is_matched_by_its_rows_name_before_it_is_recorded(self):
        with TempDir() as d:
            w = World(d)
            job = w.ctx.claude.launch(lifecycle.LaunchSpec(name="t:core", prompt="hi"), cwd=w.root).job_id
            sid = w.row(job)["sessionId"]
            out = Hooks(w)("session-start", {"session_id": sid, "source": "startup"})
            self.assertIn("you are `core`", out["hookSpecificOutput"]["additionalContext"])

    def test_other_sessions_get_nothing_and_a_tainted_env_is_flagged(self):
        with TempDir() as d:
            w = World(d)
            r = w.staffed()
            h = Hooks(w)
            self.assertIsNone(h("session-start", {"session_id": "f" * 36, "source": "startup"}))
            env = {"CLAUDE_PROJECT_DIR": str(w.root), "CMUX_SOCKET_PATH": "/x", "ITERM2_COOKIE": "c"}
            out = h("session-start", {"session_id": r.session_id, "source": "resume"}, env=env)
            self.assertIn("CMUX_SOCKET_PATH, ITERM2_COOKIE", out["systemMessage"])
            self.assertNotIn("/x", json.dumps(out))  # names only, never values
            self.assertIn(out["systemMessage"], out["hookSpecificOutput"]["additionalContext"])


class Robustness(unittest.TestCase):
    def test_a_hook_bug_lets_the_send_through_and_tells_the_human(self):
        def broken(root):
            raise RuntimeError("boom")
        with TempDir() as d:
            w = World(d)
            out = io.StringIO()
            env = {"CLAUDE_PROJECT_DIR": str(w.root)}
            code = hooks.run("pre-send", io.StringIO(json.dumps(send("t:core"))), out, env=env, make_ctx=broken)
            self.assertEqual(code, 0)
            self.assertEqual(list(json.loads(out.getvalue())), ["systemMessage"])
            out = io.StringIO()
            hooks.run("pre-send", io.StringIO("not json"), out, env=env)
            self.assertEqual(out.getvalue(), "")

    def test_bin_team_hook_outside_a_team_prints_nothing(self):
        with TempDir() as d:
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(d)}
            r = subprocess.run([str(REPO / "bin" / "team"), "hook", "pre-send"], input=json.dumps(send("t:core")),
                               cwd=d, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)


HOME = "/Users/u"
REPO_DIR = "/Users/u/src/proj"


def found(command, cwd=REPO_DIR, home=HOME):
    return hooks.broad_searches(command, cwd, home)


class SearchScope(unittest.TestCase):
    """Protocol rule 12: no recursive search of /, ~ or $HOME. A daemon started from cmux makes macOS ask for
    privacy access (Photos, Music, App Data) "for cmux" when a seat walks the whole disk or the home folder."""

    DENIED = [
        'find / -name "knowledge.jsonl" -path "*runtime*" -not -path "*/digiteam/.team/*"',
        "find / -name x 2>/dev/null",
        "bfs / -name x",
        "find ~ -name x",
        "find ~/ -name x",
        "find $HOME -name x",
        'find "${HOME}" -type f',
        "find /Users -name x",
        "find /Users/u -name x",
        "find /Users/u/src/.. -name x",
        "find -L / -name x",
        "find /tmp / -name x",
        "find ~/Library -name x",
        "find ~/Pictures -name x",
        "fd knowledge /",
        "fd -H x ~",
        "rg foo ~",
        "rg -t py foo /",
        "rg -e foo $HOME",
        "rg --files /",
        "grep -r foo /",
        "grep -rn foo ~",
        "grep -R foo $HOME",
        "grep --recursive foo /",
        "grep -d recurse foo ~",
        "egrep -rl foo ~",
        "du -sh ~",
        "du -sh /",
        "ls -R /",
        "ls -laR ~",
        "cd / && find . -name x",
        "cd ~; rg foo",
        "sudo find / -name x",
        "time find / -name x",
        "FOO=1 find / -name x",
        "bash -c 'find / -name x'",
        "echo start\nfind / -name x",
        "ls | find / -name x",
        "find / -name 'unbalanced",
        "# find logs\nfind / -name x",
        "echo hi # x\nrg foo ~",
        "du -sh ~/*",
        "find ~/* -name x",
        "find /* -name x",
        "timeout 30 find / -name x",
        "timeout -s KILL 30 find / -name x",
        'bash -lc "find / -name x"',
        "sudo -u root find / -name x",
        "xargs grep -r foo ~",
        "xargs -n 1 grep -r foo /",
        "find ~/desktop -name x",
        "find ~/Library/Containers -name x",
        "nice -n 5 du -sh ~",
        "bash <<EOF\nfind / -name x\nEOF",
        "sh <<'X'\nrg foo ~\nX",
        "cat <<EOF | bash\nfind / -name x\nEOF",
        "pushd / && find .",
        "grep -r ' #x' ~",
        "rg a#b ~",
        "tree /",
        "tree ~",
        "eval 'find / -name x'",
    ]
    ALLOWED = [
        "find ./x -name y",
        "find . -name y",
        "find lib -name '*.py'",
        "rg foo .team/",
        "rg foo",
        "rg -l / lib",
        "rg --files",
        "find /Users/u/src/proj/lib -name '*.py'",
        "find ~/src/proj -name x",
        "find /tmp -name x",
        'find "$TMPDIR" -name x',
        "grep foo /etc/hosts",
        "grep -d skip foo ~/.zshrc",
        "grep -r foo lib/",
        "grep -r ~ lib/",
        "grep -n foo ~/.zshrc",
        "ls -la /",
        "ls ~",
        "ls -R lib",
        "du -sh .",
        "du -sh ~/src/proj",
        "echo find /",
        "git grep foo",
        "cat /etc/hosts | grep -r foo .",
        "cd lib && find . -name x",
        "cat > a.sh <<'EOF'\nfind \"$HOME\" -name '*.log'\nls -R /\nEOF",
        "cat <<EOF > a.txt\nrg foo ~\nEOF\nrg foo lib",
        "(cd / && ls); rg foo",
        "find / -maxdepth 1 -name x",
        "du -sh ~/src/*",
        "du -sh *",
        "echo a#b ~",
        "rg foo 2>/dev/null",
        "ls ~/*",
        "cd /tmp; cd -; find .",
        "pushd /tmp && popd && find .",
        "tree -L 1 /",
        "tree lib",
        "cat <<EOF > notes.md\nfind / -name x\nEOF",
        "",
    ]

    def test_the_bad_forms_are_found(self):
        for c in self.DENIED:
            with self.subTest(c):
                self.assertTrue(found(c), c)

    def test_in_repo_forms_pass(self):
        for c in self.ALLOWED:
            with self.subTest(c):
                self.assertEqual(found(c), [], c)

    def test_a_search_with_no_path_searches_the_cwd(self):
        self.assertTrue(found("rg foo", cwd=HOME))
        self.assertTrue(found("find . -name x", cwd="/"))
        self.assertTrue(found("grep -r foo", cwd=HOME))
        self.assertTrue(found("du -sh", cwd=HOME))
        self.assertTrue(found("du -sh *", cwd=HOME))
        self.assertTrue(found("rg foo 2>/dev/null", cwd=HOME))
        self.assertEqual(found("rg foo", cwd=REPO_DIR), [])

    def test_tilde_user_is_that_users_home(self):
        import pwd
        me = pwd.getpwuid(os.getuid())
        self.assertEqual(hooks.broad_searches(f"find ~{me.pw_name} -name x", REPO_DIR, me.pw_dir),
                         [("find", os.path.normpath(me.pw_dir))])
        self.assertEqual(found("find ~no-such-user-x -name y"), [])  # unknowable: let it run

    def test_the_finding_names_the_tool_and_the_path(self):
        self.assertEqual(found("find / -name x"), [("find", "/")])
        self.assertEqual(found("rg foo ~"), [("rg", HOME)])


def bash(command, cwd=None):
    return {"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": command}}


class PreSearch(unittest.TestCase):
    def run_hook(self, inp, env):
        out = io.StringIO()
        self.assertEqual(hooks.run("pre-search", io.StringIO(json.dumps(inp)), out, env=env), 0)
        return json.loads(out.getvalue()) if out.getvalue().strip() else None

    def test_inside_a_team_a_broad_search_is_denied_with_the_allowed_paths(self):
        with TempDir() as d:
            root = make_team_root(d / "ctx")
            env = {"CLAUDE_PROJECT_DIR": str(root), "HOME": str(d)}
            out = self.run_hook(bash("find / -name knowledge.jsonl", cwd=str(root)), env)
            o = out["hookSpecificOutput"]
            self.assertEqual((o["hookEventName"], o["permissionDecision"]), ("PreToolUse", "deny"))
            reason = o["permissionDecisionReason"]
            self.assertIn("`find /`", reason)
            self.assertIn(str(root), reason)
            self.assertIn(".team/", reason)
            self.assertIn("privacy", reason)
            self.assertIsNone(self.run_hook(bash("rg foo .team/", cwd=str(root)), env))
            self.assertIsNone(self.run_hook(bash(f"find {root}/lib -name x", cwd=str(root)), env))
            self.assertIsNone(self.run_hook({**bash("find / -name x"), "tool_name": "Read"}, env))

    def test_the_worktree_root_is_named_too(self):
        with TempDir() as d:
            root = make_team_root(d / "ctx")
            toml = root / ".team" / "team.toml"
            toml.write_text(toml.read_text().replace('host = "claude"', f'host = "claude"\nworktree_root = "{d}/wt"'))
            env = {"CLAUDE_PROJECT_DIR": str(root), "HOME": str(d)}
            reason = self.run_hook(bash("rg foo ~", cwd=str(root)), env)["hookSpecificOutput"]["permissionDecisionReason"]
            self.assertIn(f"{d}/wt", reason)

    def test_outside_a_team_it_says_nothing(self):
        with TempDir() as d:
            self.assertIsNone(self.run_hook(bash("find / -name x", cwd=str(d)), {"HOME": str(d)}))


OLD_PYTHON = "/usr/bin/python3"


def _old_python():
    try:
        out = subprocess.run([OLD_PYTHON, "-c", "import sys; print(sys.version_info < (3, 11))"], capture_output=True,
                             text=True, timeout=10).stdout.strip()
    except OSError:
        return False
    return out == "True"


@unittest.skipUnless(_old_python(), "needs a Python < 3.11 at /usr/bin/python3 (macOS)")
class WithoutPython311(unittest.TestCase):
    """bin/team on a machine with no Python 3.11+: hooks never fail a session."""

    def run_hook(self, event, cwd, project_dir=None):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(cwd), "TEAM_PYTHON": "/nonexistent/python3"}
        if project_dir:
            env["CLAUDE_PROJECT_DIR"] = str(project_dir)
        return subprocess.run([OLD_PYTHON, str(REPO / "bin" / "team"), "hook", event], input="{}", cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=30)

    def test_silent_outside_a_team_and_a_notice_inside_one(self):
        with TempDir() as d:
            for event in hooks.EVENTS:
                r = self.run_hook(event, d)
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
            root = make_team_root(d / "ctx")
            r = self.run_hook("session-start", d, project_dir=root)
            self.assertEqual(r.returncode, 0)
            self.assertIn("needs Python 3.11+", json.loads(r.stdout)["systemMessage"])
            self.assertEqual(self.run_hook("post-send", root).stdout, "")
            r = subprocess.run([OLD_PYTHON, str(REPO / "bin" / "team"), "status"], cwd=root, capture_output=True,
                               text=True, env={"PATH": "/usr/bin:/bin", "TEAM_PYTHON": "/nonexistent/python3"})
            self.assertEqual(r.returncode, 4)  # every other verb still fails loudly


class PluginFiles(unittest.TestCase):
    def test_role_agents_have_no_body(self):
        # With --agent, a non-empty agent body replaces Claude Code's whole default system prompt (2.1.332);
        # an empty one keeps it, and the role's rules ride in the appended card file (roles/).
        names = set(lifecycle.ROLE_AGENTS.values()) | {"seat"}
        self.assertEqual({p.stem for p in (REPO / "agents").glob("*.md")}, names)
        for n in names:
            text = (REPO / "agents" / f"{n}.md").read_text()
            m = re.fullmatch(r"---\n(.*?)\n---\n", text, re.S)
            self.assertTrue(m, f"agents/{n}.md must be frontmatter only")
            self.assertIn(f"name: {n}\n", m.group(1) + "\n")

    def test_hooks_json_runs_bin_team(self):
        doc = json.loads((REPO / "hooks" / "hooks.json").read_text())["hooks"]
        cmds = {ev: [h["command"] for g in groups for h in g["hooks"]] for ev, groups in doc.items()}
        self.assertEqual(cmds, {
            "PreToolUse": ['"${CLAUDE_PLUGIN_ROOT}/bin/team" hook pre-send',
                           '"${CLAUDE_PLUGIN_ROOT}/bin/team" hook pre-search'],
            "PostToolUse": ['"${CLAUDE_PLUGIN_ROOT}/bin/team" hook post-send'],
            "SessionStart": ['"${CLAUDE_PLUGIN_ROOT}/bin/team" hook session-start']})
        self.assertEqual([g.get("matcher") for g in doc["PreToolUse"]], ["SendMessage", "Bash"])
        self.assertEqual([g.get("matcher") for g in doc["PostToolUse"]], ["SendMessage"])

    def test_every_card_carries_the_search_rule(self):
        text = (REPO / "roles" / "common.md").read_text()
        self.assertIn("recursively", text)
        for word in ("`/`", "`~`", "`$HOME`", ".team/"):
            self.assertIn(word, text)


if __name__ == "__main__":
    unittest.main()
