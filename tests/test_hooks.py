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
            "PreToolUse": ['"${CLAUDE_PLUGIN_ROOT}/bin/team" hook pre-send'],
            "PostToolUse": ['"${CLAUDE_PLUGIN_ROOT}/bin/team" hook post-send'],
            "SessionStart": ['"${CLAUDE_PLUGIN_ROOT}/bin/team" hook session-start']})
        self.assertEqual({g.get("matcher") for ev in ("PreToolUse", "PostToolUse") for g in doc[ev]}, {"SendMessage"})


if __name__ == "__main__":
    unittest.main()
