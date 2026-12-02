"""Tests for scripts/scaffold.py and the shipped templates/toolkit: dev and ops teams in local (git init)
and personal (shared repo, .git/info/exclude) modes, idempotent re-apply, --force, dry run, the
generated files' hygiene (no unfilled placeholders, no ids in team.toml, protocol under its cap), and that
templates and toolkit carry no names from the teams they were generalized from.

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_scaffold.py' -v
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.normpath(os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
import draft as D  # noqa: E402
import scaffold as S  # noqa: E402

SID1 = "11111111-2222-3333-4444-555555555555"
SID2 = "66666666-7777-8888-9999-aaaaaaaaaaaa"
GITENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e",
          "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e"}
TEAM_NAMES = re.compile(r"\b(helpbot|blueprint)", re.I)
HOSTS = ("copilot", "pi", "claude")
# the Pi host extension's tools and commands, as its contract pins them (renaming one is a contract change)
PI_NAMES = ("team_send", "ask_human", "team_staff", "team_grant", "team_status", "team_stop", "/team up", "/team down",
            "/team attach <seat>", "/team create", "/team trust")
COPILOT_ONLY = re.compile(r"send_session_message|create_session|notify_on_idle|assignment_id|create_pull_request|"
                          r"update_pull_request|rename_session|get_sessions_status|list_projects|container_kind|"
                          r"workspace_type|canvas|~/\.copilot|session-state|\bthe app\b|autopilot|[Ii]nteractive mode|"
                          r"code-review agent|prompt cache|credits|ask_user")


def git(cwd, *args):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, env=dict(os.environ, **GITENV))
    return r.stdout.strip()


def dev_draft(folder, **team):
    """On claude, `web` reuses nothing: Claude Code has no reuse (draft.validate)."""
    reuse = {} if team.get("host") == "claude" else {"reuse": SID2}
    return {"team": {"name": "demo", "folder": folder, "profile": "dev", **team},
            "seat": [{"name": "api", "role": "repo", "repos": ["api"], "sources": [SID1], "project_id": "p1"},
                     {"name": "web", "role": "repo", "repos": ["web"], **reuse},
                     {"name": "old-batch", "role": "repo", "repos": ["batch-a", "batch-b"], "staffing": "dormant"},
                     {"name": "reviewer", "role": "reviewer", "staffing": "lazy"},
                     {"name": "ops", "role": "ops", "staffing": "lazy"},
                     {"name": "keys", "role": "access", "staffing": "lazy"}]}


def for_host(host, folder):
    """(team keys, apply kwargs) for a draft on this host; Pi teams record their session dir."""
    if host == "copilot":
        return {}, {}
    if host == "claude":
        return {"host": "claude"}, {}
    agent = os.path.join(folder, "pi-agent")
    return {"host": "pi"}, {"pi_paths": {"pi_agent_dir": agent, "pi_session_dir": os.path.join(agent, "teams", "t", "sessions"),
                                         "pi_session_roots": []}}


def ops_draft(folder, **team):
    return {"team": {"name": "svc-ops", "folder": folder, "profile": "ops", **team},
            "seat": [{"name": "keys-svc", "role": "service", "service": "key requests", "repos": ["keys-fe"],
                      "entities": ["keys"]},
                     {"name": "access", "role": "access"}, {"name": "reviewer", "role": "reviewer"},
                     {"name": "legacy", "role": "service", "repos": ["legacy"], "staffing": "dormant", "routed_to": "access"}]}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp())
        self._env = {k: os.environ.get(k) for k in list(GITENV) + ["CAPSULE_CLI"]}
        os.environ.update(GITENV)
        os.environ["CAPSULE_CLI"] = os.path.join(self.dir, "no-capsule")

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.dir, ignore_errors=True)

    def apply(self, d, **kw):
        d = D.normalize(d)
        errs, _ = D.validate(d)
        self.assertEqual(errs, [])
        return S.apply(d, **kw)

    def team(self, *p):
        return os.path.join(self.dir, ".team", *p)

    def read(self, *p):
        with open(self.team(*p)) as f:
            return f.read()

    def run_tool(self, *args):
        return subprocess.run([sys.executable, self.team("bin", args[0]), *args[1:]], capture_output=True, text=True,
                              cwd=self.dir)


class Render(unittest.TestCase):
    def test_blocks_and_keys(self):
        t = "a{{#dev}}D{{/dev}}{{#ops}}O\n{{/ops}}b {{x}} {{unknown}}"
        self.assertEqual(S.render(t, {"x": 1}, {"dev"}), "aDb 1 {{unknown}}")
        self.assertEqual(S.render(t, {"x": 1}, {"ops"}), "aO\nb 1 {{unknown}}")

    def test_roles_block(self):
        d = D.normalize(dev_draft("/x"))
        text = S.roles_block(d["seat"], "dev")
        self.assertIn("**Repo seats** (api, web; dormant: old-batch)", text)
        self.assertIn("**Reviewer** (reviewer)", text)
        self.assertNotIn("maintenance.md", text)
        self.assertNotIn("Service seats", text)
        self.assertNotIn("Presenter", text)
        d["seat"].append(D.normalize({"team": {"name": "demo", "folder": "/x"},
                                      "seat": [{"name": "deck", "role": "presenter"}]})["seat"][0])
        self.assertIn("**Presenter** (deck): ", S.roles_block(d["seat"], "dev"))


class Local(Base):
    def test_dev_team_from_scratch_with_git_init(self):
        rep = self.apply(dev_draft(self.dir, git_init=True, sharing="local"))
        self.assertTrue(all(c["ok"] for c in rep["checks"]), rep["checks"])
        self.assertEqual(rep["onboarding_assignment"], "A-001")
        self.assertIn("committed .team/", rep["git"])
        tracked = git(self.dir, "ls-files").splitlines()
        self.assertIn(".team/protocol.md", tracked)
        self.assertIn(".team/bin/kn.py", tracked)
        self.assertNotIn(".team/team.local.json", tracked)
        self.assertNotIn(".team/team.draft.toml", tracked)
        for f in ("protocol-ref.md", "knowledge-schema.md", "GENERIC.md", "board.md", "risks.md", "kickoff/supervisor.md",
                  "kickoff/seat.md", "kickoff/reviewer.md", "kickoff/ops.md", "kickoff/access.md", "contracts/README.md",
                  "incidents/TEMPLATE.md", "review/log.md", "outcomes.jsonl"):
            self.assertTrue(os.path.isfile(self.team(f)), f)
        for f in ("requests/TEMPLATE.md", "maintenance.md"):
            self.assertFalse(os.path.exists(self.team(f)), f)
        self.assertTrue(os.path.isdir(self.team("seats", "api")))
        self.assertFalse(os.path.isdir(self.team("seats", "old-batch")))
        for tool in ("kn.py", "team.py", "metrics.py", "capsule2kn.py", "opsterm.sh", "test-opsterm-gate.sh"):
            self.assertTrue(os.access(self.team("bin", tool), os.X_OK), tool)
        self.assertEqual(os.stat(self.team("team.local.json")).st_mode & 0o777, 0o600)
        self.assertIn("A-001 | task | supervisor | Onboarding", self.read("board.md"))

    def test_generated_files_are_clean(self):
        self.apply(dev_draft(self.dir, git_init=True, sharing="local"))
        for dp, _, fn in os.walk(self.team()):
            if "/bin" in dp or "/kickoff" in dp:
                continue
            for f in fn:
                with open(os.path.join(dp, f)) as fh:
                    self.assertNotIn("{{", fh.read(), os.path.join(dp, f))
        toml_text = self.read("team.toml")
        self.assertNotRegex(toml_text, r"[0-9a-f]{8}-[0-9a-f]{4}-")
        self.assertNotIn("p1", re.sub(r'"[^"]*"', "", toml_text))
        cfg = tomllib.loads(toml_text)
        self.assertEqual(cfg["team"]["sharing"], "local")
        loc = json.loads(self.read("team.local.json"))
        self.assertEqual((loc["sources"], loc["reuse"], loc["projects"]), ({"api": [SID1]}, {"web": SID2}, {"api": "p1"}))
        n = len(self.read("protocol.md").splitlines())
        self.assertLessEqual(n, 50, "a typical dev team's core protocol stays under the 50-line target")

    def test_build_retro_rules_render_for_every_host_and_profile(self):
        """Stacked PRs, queued assignments, search scope, facts in briefs, shared files and public-repo branches
        reach new teams, host-neutral."""
        for host in HOSTS:
            for profile in ("dev", "ops"):
                with self.subTest(host=host, profile=profile):
                    folder = os.path.join(self.dir, f"retro-{host}-{profile}")
                    os.makedirs(folder)
                    team, kw = for_host(host, folder)
                    d = (dev_draft if profile == "dev" else ops_draft)(folder, git_init=True, sharing="local", **team)
                    rep = self.apply(d, **kw)
                    self.assertTrue(all(c["ok"] for c in rep["checks"]), rep["checks"])
                    with open(os.path.join(folder, ".team", "protocol.md")) as f:
                        proto = f.read()
                    with open(os.path.join(folder, ".team", "protocol-ref.md")) as f:
                        ref = f.read()
                    self.assertRegex(proto, r"\n\d+\. Never search `/`, `~` or `\$HOME` recursively")
                    self.assertLessEqual(len(proto.splitlines()), 50)
                    for want in ("- **Stacked PRs**: after the base PR merges, run `gh pr edit <n> --base <default>`",
                                 "- **Queued assignments**: when several assignments are queued for you",
                                 "- **Search scope**: never search `/`, `~` or `$HOME` recursively",
                                 "- **Facts in briefs**: check toolkit facts against the team's own `.team/bin/`"):
                        self.assertIn(want, ref)
                    self.assertEqual("for cmux" in ref, host == "claude")  # the cmux privacy prompt is Claude's
                    # shared files and public-repo branches: a protocol rule on dev; ops' protocol is full, so its ref
                    shared = "**Shared files**: propose `team.toml`, `protocol*.md`"
                    self.assertIn(shared, proto if profile == "dev" else ref)
                    self.assertIn("never write them", proto if profile == "dev" else ref)
                    self.assertIn("`--branch <slug>`", ref)
                    if profile == "dev":
                        self.assertIn("(public repo: `team/<slug>`, A-ids only in `.team/`)", proto)

    def test_every_kickoff_renders(self):
        self.apply(dev_draft(self.dir, git_init=True, sharing="local"))
        for who in ("supervisor", "api", "web", "old-batch", "reviewer", "ops", "keys"):
            r = self.run_tool("team.py", "kickoff", who, "--assignment", "A-007")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("{{", r.stdout, who)
            self.assertIn("A-007", r.stdout, who)
        sup = self.run_tool("team.py", "kickoff", "supervisor").stdout
        self.assertIn("only committer", sup)
        self.assertIn('`"branch"` when that project\'s `container_kind`', sup)
        self.assertIn("omit\n     it only for a `folder` project", sup)
        self.assertIn('notify_on_idle: "always"', sup)
        self.assertNotIn("excluded", sup)
        self.assertIn("name `demo: <seat>`", sup)  # seats get a fixed name that PRs never replace
        self.assertIn("never `create_pull_request`", sup)
        self.assertIn("the printed text from (b), copied exactly", sup)  # seats get the rendered kickoff, never the command
        self.assertIn(f"Team home: `{self.team()}`", self.run_tool("team.py", "kickoff", "api").stdout)
        for who in ("api", "keys"):
            ko = self.run_tool("team.py", "kickoff", who).stdout
            self.assertIn("`gh pr create --draft`", ko)
            self.assertIn("Never use `create_pull_request` or `update_pull_request`", ko)
            self.assertIn(f"Keep your name `demo: {who}`", ko)
        self.assertIn("never `create_pull_request`", self.read("protocol.md"))

    def test_presenter_seat(self):
        d = dev_draft(self.dir, git_init=True, sharing="local")
        d["seat"].append({"name": "presenter", "role": "presenter"})
        rep = self.apply(d)
        self.assertTrue(all(c["ok"] for c in rep["checks"]), rep["checks"])
        self.assertTrue(os.access(self.team("bin", "present.py"), os.X_OK))
        self.assertIn("**Presenter** (presenter)", self.read("protocol.md"))
        self.assertLessEqual(len(self.read("protocol.md").splitlines()), 50)
        ref = self.read("protocol-ref.md")
        self.assertIn("## Presenting (presenter)", ref)
        self.assertNotIn("{{", ref)
        sup = self.run_tool("team.py", "kickoff", "supervisor").stdout
        self.assertIn("go to the\n  presenter seat", sup)
        self.assertIn("Do not make them\n  yourself or load presentation skills", sup)
        self.assertIn("the supervisor never makes one itself", self.read("protocol.md"))
        ko = self.run_tool("team.py", "kickoff", "presenter", "--assignment", "A-007")
        self.assertEqual(ko.returncode, 0, ko.stderr)
        for want in ("**presenter** seat (presenter)", "A-007", "python3 .team/bin/present.py check",
                     "`html-artifacts`, `html-slides`, `archify`, `docking`", "tts.py say",
                     ".team/out/present/_smoke/", ".team/seats/presenter/style.md"):
            self.assertIn(want, ko.stdout)
        self.assertNotIn("{{", ko.stdout)
        self.assertRegex(self.run_tool("team.py", "status").stdout, r"presenter\s+presenter\s+active")
        for path in (".team/seats/presenter/venv/bin/python", ".team/out/present/A-001/video.mp4"):
            self.assertEqual(subprocess.run(["git", "-C", self.dir, "check-ignore", "-q", path]).returncode, 0, path)
        self.assertNotEqual(subprocess.run(["git", "-C", self.dir, "check-ignore", "-q",
                                            ".team/out/present/A-001/sources.md"]).returncode, 0)

    def test_kickoff_reports_do_not_use_board_ids_as_app_assignment_ids(self):
        for host in HOSTS:
            for profile in ("dev", "ops"):
                for light in (False, True):
                    with self.subTest(host=host, profile=profile, light=light):
                        self.check_report_wording(host, profile, light)

    def check_report_wording(self, host, profile, light):
        folder = os.path.join(self.dir, f"{host}-{profile}-{light}")
        os.makedirs(folder)
        team, kw = for_host(host, folder)
        d = dev_draft(folder, profile=profile, light=light, **team)
        d["seat"] += [{"name": "presenter", "role": "presenter"},
                      {"name": "worker", "role": "service", "service": "background jobs"}]
        self.apply(d, **kw)
        with open(os.path.join(folder, ".team/protocol.md")) as f:
            protocol = f.read()
        if host == "copilot":
            self.assertIn("Send it with no `assignment_id`", protocol)
            self.assertIn("app-returned `assignment_id` when supplied (never the board A-id)", protocol)
        elif host == "claude":
            self.assertIn("Send it with `SendMessage` to the seat's name from `.team/bin/team status`; the A-id is only "
                          "in the header.", protocol)
            self.assertIn("Send with `SendMessage`, matching `purpose` in the header's `status:` (`handoff` = `done`; there "
                          "is no `purpose` parameter), to the supervisor's name; the A-id is only in the header.", protocol)
            self.assertNotIn("assignment_id", protocol)
        else:
            self.assertIn('Send it with `team_send(to: <seat>, kind: "envelope")`; the A-id is only in the header.',
                          protocol)
            self.assertIn('Send with `team_send`, matching `purpose` (`to: "supervisor", kind: "report"`); the A-id is '
                          "only in the header.", protocol)
            self.assertNotIn("assignment_id", protocol)
        supervisor = subprocess.run([sys.executable, os.path.join(folder, ".team/bin/team.py"),
                                     "kickoff", "supervisor", "--assignment", "A-007"],
                                    capture_output=True, text=True, cwd=folder)
        self.assertEqual(supervisor.returncode, 0, supervisor.stderr)
        self.assertIn({"copilot": "Send envelopes without `assignment_id`",
                       "pi": 'Send envelopes with `team_send(to: <seat>, kind: "envelope")`',
                       "claude": "Send envelopes with `SendMessage` to the seat's name from `.team/bin/team status`"}[host],
                      supervisor.stdout)
        for who in ("api", "worker", "reviewer", "ops", "keys", "presenter"):
            r = subprocess.run([sys.executable, os.path.join(folder, ".team/bin/team.py"),
                                "kickoff", who, "--assignment", "A-007"], capture_output=True,
                               text=True, cwd=folder)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("header `[assignment: A-007]`", r.stdout, who)
            if host == "copilot":
                self.assertIn("omit `assignment_id` unless the app supplied one", r.stdout, who)
                self.assertIn("app-returned identity, never the board A-id", r.stdout, who)
            elif host == "claude":
                self.assertIn("Reports: `SendMessage` to the supervisor's name with the protocol's report text", r.stdout, who)
                self.assertNotIn("assignment_id", r.stdout, who)
            else:
                self.assertIn('Reports: `team_send(to: "supervisor", kind: "report", purpose: …)`', r.stdout, who)
                self.assertNotIn("assignment_id", r.stdout, who)
            self.assertNotRegex(r.stdout, r"assignment_id\s*[=:]\s*[`'\"]?A-007")

    def test_host_vocabulary_in_every_rendered_file(self):
        """Each host's kickoffs, protocol and reference name its own tools; Pi and Claude teams get none of Copilot's."""
        self.assertEqual({h: sorted(w) for h, w in S.HOST_WORDS.items()},
                         {h: sorted(S.HOST_WORDS["copilot"]) for h in HOSTS})
        lines = {}
        for host in HOSTS:
            for profile in ("dev", "ops"):
                with self.subTest(host=host, profile=profile):
                    folder = os.path.join(self.dir, f"{host}-{profile}")
                    os.makedirs(folder)
                    team, kw = for_host(host, folder)
                    d = dev_draft(folder, profile=profile, git_init=True, sharing="local", **team)
                    d["seat"].append({"name": "presenter", "role": "presenter"})
                    rep = self.apply(d, **kw)
                    self.assertTrue(all(c["ok"] for c in rep["checks"]), rep["checks"])
                    texts = {}
                    for f in ("protocol.md", "protocol-ref.md", "GENERIC.md", "knowledge-schema.md"):
                        with open(os.path.join(folder, ".team", f)) as fh:
                            texts[f] = fh.read()
                    for who in ("supervisor", "api", "reviewer", "ops", "keys", "presenter"):
                        r = subprocess.run([sys.executable, os.path.join(folder, ".team/bin/team.py"), "kickoff", who,
                                            "--assignment", "A-007"], capture_output=True, text=True, cwd=folder)
                        self.assertEqual(r.returncode, 0, r.stderr)
                        texts[who] = r.stdout
                    every = "\n".join(texts.values())
                    self.assertNotIn("{{", "\n".join(v for k, v in texts.items()))
                    lines[host, profile] = len(texts["protocol.md"].splitlines())
                    if host == "copilot":
                        for want in ("send_session_message", "create_session", "get_sessions_status",
                                     "never `create_pull_request`", "terminal canvas" if profile == "ops" else "canvas"):
                            self.assertIn(want, every)
                        self.assertNotRegex(every, r"team_(send|staff|grant|status|stop)\b|ask_human")
                        continue
                    self.assertEqual(lines[host, profile], lines["copilot", profile])  # same protocol line budget
                    m = COPILOT_ONLY.search(every)
                    self.assertIsNone(m, m and every[max(0, m.start() - 80):m.end() + 20])
                    if host == "claude":
                        self.check_claude_wording(texts, every)
                        continue
                    for want in PI_NAMES:
                        self.assertIn(want, texts["supervisor"] + texts["protocol-ref.md"] + texts["GENERIC.md"], want)
                    self.assertIn("`team_staff([<seat>, …])`", texts["supervisor"])
                    self.assertIn('`team_grant(a: <seat>, b: <reviewer>, assignment: A-<id>, why: "review loop")`',
                                  texts["supervisor"])
                    self.assertIn("**Address members by name** (`team_send(to: …)`", texts["protocol.md"])
                    self.assertIn("never a PR branch in the session's own checkout.", texts["protocol.md"])
                    for who in ("api", "keys"):  # the worktree rule stays; the app's rename rule goes
                        self.assertIn("`gh pr create --draft`", texts[who])
                        self.assertIn("Never check out a PR or\n  `team/` branch in your session's own checkout", texts[who])
                        self.assertIn("each opened by the supervisor's `team_grant`", texts[who])
                    for who in ("api", "reviewer", "ops", "keys", "presenter"):
                        self.assertIn('Messages go through `team_send`; the supervisor is `to: "supervisor"`', texts[who])
                    self.assertIn("python3 .team/bin/team.py transcript <id>", texts["api"])
                    self.assertIn(f"Offline harvest (read-only, no waking): `{SID1}`", texts["api"])
                    self.assertIn("ask the human (`ask_human`) to attach a terminal", texts["protocol-ref.md"])
                    self.assertIn("the human has a terminal attached", texts["ops"])
                    self.assertIn("`open <file>` on macOS, `xdg-open <file>` on Linux", texts["presenter"])
                    self.assertIn("cited items (`turn <id>:...`)", texts["api"])  # a full Pi id, as team.py transcript takes
                    self.assertIn("tries to start it from its launch record", texts["supervisor"])
                    self.assertIn("size only, cache n/a", texts["protocol-ref.md"])

    def check_claude_wording(self, texts, every):
        for want in ("SendMessage", "AskUserQuestion", ".team/bin/team staff", ".team/bin/team status", "team down"):
            self.assertIn(want, every)
        self.assertNotRegex(every, r"team_(send|staff|grant|status|stop)\b|ask_human")
        self.assertIn('.team/bin/team staff <seat> --assignment "$A"', texts["supervisor"])
        self.assertIn("**Address members by name** (from `.team/bin/team status`; never build one)", texts["protocol.md"])
        self.assertIn("never a PR branch in the session's own checkout.", texts["protocol.md"])
        for who in ("api", "keys"):  # the worktree rule stays; the app's rename rule goes
            self.assertIn("`gh pr create --draft`", texts[who])
            self.assertIn("Never check out a PR or\n  `team/` branch in your session's own checkout", texts[who])
            self.assertIn("Seat-to-seat only in named pairs (protocol rule 7), by `SendMessage` to the other member's name",
                          texts[who])
        for who in ("api", "reviewer", "ops", "keys", "presenter"):
            self.assertIn("Messages go through `SendMessage` to a member's name from `.team/bin/team status`", texts[who])
        self.assertIn("python3 .team/bin/team.py transcript <id>", texts["api"])
        self.assertIn("cited items (`turn <id8>:...`)", texts["api"])
        self.assertIn("ask the human (`AskUserQuestion`) to attach a terminal", texts["protocol-ref.md"])
        self.assertIn("the human has a terminal attached", texts["ops"])
        self.assertIn("`open <file>` on macOS, `xdg-open <file>` on Linux", texts["presenter"])
        self.assertIn("idle time and cache state", texts["protocol-ref.md"])

    def test_claude_kickoffs_split_into_card_and_first_prompt(self):
        """host = "claude": each kickoff splits at {{prompt_split}} into the card (identity and rules, appended to the
        system prompt) and the first prompt (onboarding), which team.py marks; the split precedes both onboardings."""
        for light in (False, True):
            folder = os.path.join(self.dir, f"split-{light}")
            os.makedirs(folder)
            d = dev_draft(folder, light=light, sharing="personal", host="claude")
            d["seat"].append({"name": "presenter", "role": "presenter"})
            self.apply(d)
            for who in ("supervisor", "api", "reviewer", "ops", "keys", "presenter"):
                with self.subTest(light=light, who=who):
                    r = subprocess.run([sys.executable, os.path.join(folder, ".team/bin/team.py"), "kickoff", who,
                                        "--assignment", "A-007", "--split", "--json"], capture_output=True, text=True,
                                       cwd=folder)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    out = json.loads(r.stdout)
                    marker, _, prompt = out["prompt"].partition("\n")
                    self.assertEqual(marker, "[team prompt: kickoff A-007]")
                    first = "Light onboarding (demo team; assignment A-007" if light and who == "api" else \
                        "Onboarding (assignment A-007"
                    self.assertTrue(prompt.startswith(first), prompt[:200])
                    self.assertIn(f"**{who}**" if who in ("supervisor", "reviewer") else f"**{who}** seat", out["card"])
                    self.assertIn("Bookkeeping goes through" if who == "supervisor" else "Reports: `SendMessage`", out["card"])
                    self.assertNotIn(first, out["card"])  # the onboarding steps are the prompt, not the card
                    self.assertNotIn("{{", out["card"] + out["prompt"])
                    self.assertNotIn("\x00", out["card"] + out["prompt"])

    def test_no_presenter_section_without_the_seat(self):
        self.apply(dev_draft(self.dir, git_init=True, sharing="local"))
        self.assertNotIn("Presenting", self.read("protocol-ref.md"))
        self.assertTrue(os.path.isfile(self.team("kickoff", "presenter.md")))  # kickoffs ship for every role

    def test_light_team_renders_short_onboarding(self):
        d = dev_draft(self.dir, git_init=True, sharing="local")
        d["team"]["light"] = True
        self.apply(d)
        self.assertIn("light = true", self.read("team.toml"))
        ko = self.run_tool("team.py", "kickoff", "api").stdout
        self.assertIn("Light onboarding (demo team", ko)
        self.assertNotIn("Offline harvest (read-only", ko)
        self.assertNotIn("{{", ko)
        self.assertIn("Do not write `knowledge.md`", ko)
        sup = self.run_tool("team.py", "kickoff", "supervisor").stdout
        self.assertIn("light (demo) team", sup)
        # staffing order: assign (the A-id) before rendering the kickoff, then create, then staff
        a, b, c, dd = (sup.index(x) for x in ("team.py assign --type task --seat <seat>", "team.py kickoff <seat> --assignment $A",
                                               "Otherwise `create_session`", "team.py staff <seat> --session"))
        self.assertTrue(a < b < c < dd, (a, b, c, dd))
        self.assertIn("never retype or summarize it", sup)
        self.assertIn("launch message says the human\n   already approved staffing", sup)
        self.assertNotIn("presenter seat as a `task`", sup)  # no presenter seat on this team: no routing rule
        self.assertNotIn("harvest status", sup)
        self.assertNotIn("harvest state", sup)
        full = self.read("kickoff", "seat.md")
        self.assertNotIn("{{#full}}", full)

    def test_light_team_upgrade_path_keeps_state(self):
        d = dev_draft(self.dir, git_init=True, sharing="local")
        d["team"]["light"] = True
        self.apply(d)
        with open(self.team("board.md"), "a") as f:
            f.write("board edit\n")
        # the documented upgrade: drop light from draft and team.toml, delete the two kickoffs, apply without force
        d["team"]["light"] = False
        toml = self.read("team.toml").replace("light = true\n", "")
        with open(self.team("team.toml"), "w") as f:
            f.write(toml)
        for k in ("seat.md", "supervisor.md"):
            os.remove(self.team("kickoff", k))
        self.apply(d)
        self.assertIn("board edit", self.read("board.md"))
        self.assertNotIn("light = true", self.read("team.toml"))
        self.assertIn("harvest status", self.run_tool("team.py", "kickoff", "supervisor").stdout)
        self.assertNotIn("Light onboarding", self.run_tool("team.py", "kickoff", "api").stdout)

    def test_reapply_keeps_files_and_merges_local_ids(self):
        self.apply(dev_draft(self.dir, git_init=True, sharing="local"))
        joined = json.loads(self.read("team.local.json"))["reuse_since"]
        self.assertEqual(len(joined), 1)
        loc = json.loads(self.read("team.local.json"))
        loc["reuse_since"] = {sid: "2026-01-01T00:00:00Z" for sid in joined}  # as if adopted long ago
        loc["pi_trust"], loc["assign_keys"] = {"approve": False}, {"staff-api-1": "A-002"}  # keys apply doesn't own
        with open(self.team("team.local.json"), "w") as f:
            json.dump(loc, f)
        self.assertEqual(self.run_tool("team.py", "staff", "supervisor", "--session", SID2).returncode, 0)
        with open(self.team("protocol.md"), "a") as f:
            f.write("local edit\n")
        d = dev_draft(self.dir, git_init=False, sharing="local")
        d["seat"][0]["sources"] = [SID1, "abcdefab-0000-4000-8000-000000000000"]
        rep = self.apply(d)
        self.assertIn("protocol.md", rep["kept"])
        self.assertIn("local edit", self.read("protocol.md"))
        loc = json.loads(self.read("team.local.json"))
        self.assertEqual(loc["supervisor"], SID2)
        self.assertEqual((loc["pi_trust"], loc["assign_keys"]), ({"approve": False}, {"staff-api-1": "A-002"}))
        self.assertEqual(len(loc["sources"]["api"]), 2)
        self.assertEqual(self.read("board.md").count("| supervisor | Onboarding"), 1)
        d["seat"][0]["sources"] = []
        self.apply(d)
        loc = json.loads(self.read("team.local.json"))
        self.assertNotIn("api", loc["sources"])  # links come from the draft; unlinked threads are dropped
        self.assertEqual(set(loc["reuse_since"].values()), {"2026-01-01T00:00:00Z"})  # join time is kept
        self.assertEqual(loc["supervisor"], SID2)
        rep = self.apply(d, force=True)
        self.assertIn("protocol.md", rep["overwritten"])
        self.assertNotIn("local edit", self.read("protocol.md"))

    def test_reapply_after_git_init_and_git_init_command(self):
        self.apply(dev_draft(self.dir, git_init=True, sharing="local"))
        rep = self.apply(dev_draft(self.dir, git_init=True, sharing="local"))
        self.assertIn("git already initialised here with the whitelist .gitignore", rep["git"])
        self.assertIn("nothing new to commit", rep["git"])
        rep = self.apply(dev_draft(self.dir, git_init=True, sharing="local"), dry_run=True)
        self.assertNotIn("would run git init", " ".join(rep["git"]))
        self.assertEqual(len(git(self.dir, "log", "--oneline").splitlines()), 1)

    def test_dry_run_writes_nothing(self):
        rep = self.apply(dev_draft(self.dir, git_init=True, sharing="local"), dry_run=True)
        self.assertGreater(len(rep["created"]), 20)
        self.assertEqual(os.listdir(self.dir), [])
        self.assertTrue(any("would run git init" in g for g in rep["git"]))

    def test_claude_team_gets_the_shim_and_keeps_its_host(self):
        """host = "claude": team.toml keeps the host and .team/bin/team is the shim, executable although it has no .py
        (design §7.1); join's toolkit refresh puts it back. Copilot and Pi teams never get it."""
        import join as J
        for host in ("copilot", "pi", "claude"):
            with self.subTest(host=host):
                folder = os.path.join(self.dir, f"shim-{host}")
                os.makedirs(folder)
                team, kw = for_host(host, folder)
                rep = self.apply(dev_draft(folder, sharing="personal", **team), **kw)  # outside git: bin/ untracked
                self.assertTrue(all(c["ok"] for c in rep["checks"]), rep["checks"])
                shim = os.path.join(folder, ".team", "bin", "team")
                with open(os.path.join(folder, ".team", "team.toml"), "rb") as f:
                    self.assertEqual(tomllib.load(f)["team"].get("host"), None if host == "copilot" else host)
                if host != "claude":
                    self.assertFalse(os.path.exists(shim))
                    self.assertNotIn("team", J.install_toolkit(folder))
                    continue
                self.assertEqual(os.stat(shim).st_mode & 0o777, 0o755)
                with open(shim) as f, open(os.path.join(S.PLUGIN, "toolkit", "claude", "team")) as g:
                    self.assertEqual(f.read(), g.read())
                os.remove(shim)
                self.assertIn("team", J.install_toolkit(folder))
                self.assertEqual(os.stat(shim).st_mode & 0o777, 0o755)


class ClaudeDevPlugin(Base):
    """host = "claude": apply records the plugin running create unless it is the installed copy (else a
    `--plugin-dir` build leaves the shim with no plugin, and `staff` exits 4)."""

    def local(self, folder):
        with open(os.path.join(folder, ".team", "team.local.json")) as f:
            return json.load(f)

    def test_recorded_unless_installed_and_a_persons_value_is_kept(self):
        root = os.path.dirname(S.PLUGIN)
        for installed, want in ((None, root), (root, None)):
            with self.subTest(installed=installed):
                folder = os.path.join(self.dir, f"dev-{bool(installed)}")
                os.makedirs(folder)
                with mock.patch.object(S.HD, "claude_team_plugin", return_value={"root": installed}):
                    self.apply(dev_draft(folder, sharing="personal", host="claude"))
                self.assertEqual((self.local(folder).get("paths") or {}).get("claude_team_plugin"), want)
        folder = os.path.join(self.dir, "dev-False")
        loc = self.local(folder)
        loc["paths"]["claude_team_plugin"] = "/my/checkout"
        with open(os.path.join(folder, ".team", "team.local.json"), "w") as f:
            json.dump(loc, f)
        self.apply(dev_draft(folder, sharing="personal", host="claude"))  # a re-run of create
        self.assertEqual(self.local(folder)["paths"]["claude_team_plugin"], "/my/checkout")
        pi = os.path.join(self.dir, "pi")
        os.makedirs(pi)
        team, kw = for_host("pi", pi)
        self.apply(dev_draft(pi, sharing="personal", **team), **kw)
        self.assertNotIn("claude_team_plugin", self.local(pi).get("paths") or {})


class LocalInSharedRepo(Base):
    def test_commit_takes_only_the_team_folder(self):
        git(self.dir, "init", "-q")
        with open(os.path.join(self.dir, "wip.txt"), "w") as f:
            f.write("a\n")
        git(self.dir, "add", "wip.txt")
        git(self.dir, "commit", "-q", "-m", "init")
        with open(os.path.join(self.dir, "wip.txt"), "a") as f:
            f.write("b\n")
        with open(os.path.join(self.dir, "other.txt"), "w") as f:
            f.write("o\n")
        git(self.dir, "add", "wip.txt", "other.txt")
        ctx = os.path.join(self.dir, "ctx")
        os.makedirs(ctx)
        d = dev_draft(ctx, sharing="local")
        d = D.normalize(d)
        rep = S.apply(d)
        self.assertIn("committed .team/", rep["git"])
        files = git(self.dir, "show", "--name-only", "--format=", "HEAD").splitlines()
        self.assertTrue(files and all(f.startswith("ctx/.team/") for f in files), files)
        self.assertNotIn("ctx/.team/team.local.json", files)
        self.assertEqual(sorted(git(self.dir, "diff", "--cached", "--name-only").splitlines()), ["other.txt", "wip.txt"])


class ClosingSummary(Base):
    """What /team create's closing summary reads: apply's `owners` come from the team.toml on disk after apply (a
    kept, hand-edited one wins over the draft), and the proposal's contracts become `contracts/` stubs."""

    def draft(self):
        d = dev_draft(self.dir, git_init=True, sharing="local")
        d["contract"] = [{"seats": ["api", "web"], "shared_commits": 7, "hints": ["`--json`", "schema.json"]},
                         {"seats": ["web", "api"], "shared_commits": 7},  # the same pair: one stub
                         {"seats": ["api", "gone"], "shared_commits": 1}]
        return d

    def test_contract_stubs_from_the_proposal(self):
        n = D.normalize(self.draft())
        errs, warns = D.validate(n)
        self.assertEqual(errs, [])
        self.assertIn("contract api / gone: gone is not a seat in the draft; no stub is written", warns)
        rep = S.apply(n)
        stub = self.read("contracts", "api--web.md")
        for want in ("api", "web", "7 shared commit(s)", "`--json`, schema.json", "<provider>--<consumer>.md"):
            self.assertIn(want, stub)
        self.assertFalse(os.path.exists(self.team("contracts", "api--gone.md")))
        self.assertEqual(rep["contracts"], ["api--web.md"])
        with open(self.team("contracts", "api--web.md"), "w") as f:
            f.write("# edited\n")
        S.apply(n)
        self.assertEqual(self.read("contracts", "api--web.md"), "# edited\n")  # kept, as every team file
        S.apply(n, force=True, run_tools=False)
        self.assertEqual(self.read("contracts", "api--web.md"), "# edited\n")  # --force leaves contracts/ alone
        os.rename(self.team("contracts", "api--web.md"), self.team("contracts", "api--web-cli.md"))
        S.apply(n, run_tools=False)  # renamed as the stub says: no second stub
        self.assertFalse(os.path.exists(self.team("contracts", "api--web.md")))
        os.remove(self.team("contracts", "api--web-cli.md"))
        S.apply(n, run_tools=False)  # deleted: stays deleted
        self.assertEqual(os.listdir(self.team("contracts")), ["README.md"])
        self.assertEqual(S.apply(n, dry_run=True)["contracts"], [])  # a dry run names no stub it won't write
        self.assertIn("[[contract]]", D.draft_toml(n))
        self.assertEqual(tomllib.loads(D.draft_toml(n))["contract"][0]["seats"], ["api", "web"])

    def test_owners_come_from_the_applied_team_toml(self):
        n = D.normalize(self.draft())
        rep = S.apply(n)
        self.assertIn(".team/seats/api/**", rep["owners"]["api"])
        toml = self.read("team.toml").replace('owns = [".team/seats/web/**", ".team/cards/web.md"]',
                                              'owns = ["docs/**", "*.md"]', 1)
        self.assertIn('owns = ["docs/**", "*.md"]', toml)
        with open(self.team("team.toml"), "w") as f:
            f.write(toml)
        rep = S.apply(n)  # the draft has no owns for web; the kept team.toml does
        self.assertIn("team.toml", rep["kept"])
        self.assertEqual(rep["owners"]["web"], ["docs/**", "*.md"])
        dry = S.apply(n, dry_run=True)
        self.assertEqual(dry["owners"]["web"], ["docs/**", "*.md"])
        dry = S.apply(n, dry_run=True, force=True)  # --force would replace team.toml: the draft's owners
        self.assertIn("team.toml", dry["overwritten"])
        self.assertEqual(dry["owners"]["web"], [".team/seats/web/**", ".team/cards/web.md"])
        with open(self.team("team.toml"), "a") as f:
            f.write("not toml [\n")
        rep = S.apply(n, run_tools=False)
        self.assertIsNone(rep["owners"])  # never the draft's owners in place of a broken team.toml
        self.assertTrue(any("owners are unknown" in w for w in rep["warnings"]))


CMUX_LIB = os.path.join(PLUGIN, "..", "lib")  # digiteam's runtime; absent where core is used on its own


class CmuxEntryStaysUntracked(Base):
    """host = "claude": cmux's "Team: <name>" entry (`<folder>/.cmux/cmux.json`, written by `team view command
    --write`) holds absolute paths, so it is per machine and /team create keeps it out of git in every mode."""

    def write_entry(self, folder):
        if os.path.isdir(os.path.join(CMUX_LIB, "claude_team")):
            sys.path.insert(0, CMUX_LIB)
            try:
                from claude_team import cmux
            finally:
                sys.path.remove(CMUX_LIB)
            return str(cmux.write_command_entry(folder, "demo"))
        p = os.path.join(folder, ".cmux", "cmux.json")  # the same file, as cmux.py writes it
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump({"commands": [{"name": "Team: demo", "workspace": {"cwd": folder}}]}, f)
        return p

    def test_fresh_claude_create_and_cmux_entry_leave_git_status_clean_of_cmux(self):
        for sharing, sub in (("personal", ""), ("local", ""), ("shared", ""), ("local", "ctx")):
            with self.subTest(sharing=sharing, sub=sub):
                top = os.path.join(self.dir, f"{sharing}-{sub or 'root'}")
                os.makedirs(top)
                git(top, "init", "-q")
                folder = os.path.join(top, sub) if sub else top
                os.makedirs(folder, exist_ok=True)
                self.apply(dev_draft(folder, sharing=sharing, host="claude"))
                p = self.write_entry(folder)
                self.assertTrue(os.path.isfile(p))
                out = git(top, "status", "--porcelain", "-uall")
                self.assertNotIn(".cmux", out)
                if sharing != "personal":
                    seen = out + "\n" + git(top, "ls-files")  # local commits .team/; shared leaves it untracked
                    self.assertIn(".team/protocol.md", seen)  # the exclude hides only the per-machine files

    def test_other_hosts_get_no_cmux_line(self):
        top = os.path.join(self.dir, "copilot")
        os.makedirs(top)
        git(top, "init", "-q")
        self.apply(dev_draft(top, sharing="local"))
        with open(os.path.join(top, ".git", "info", "exclude")) as f:
            self.assertNotIn(".cmux", f.read())


class Personal(Base):
    def test_ops_team_in_a_shared_repo_stays_out_of_git(self):
        git(self.dir, "init", "-q")
        git(self.dir, "remote", "add", "origin", "git@github.com:acme/ctx.git")
        with open(os.path.join(self.dir, "README.md"), "w") as f:
            f.write("shared\n")
        rep = self.apply(ops_draft(self.dir, sharing="personal"))
        self.assertTrue(all(c["ok"] for c in rep["checks"]), rep["checks"])
        self.assertFalse(any("committed" in g for g in rep["git"]))
        self.assertEqual(git(self.dir, "status", "--porcelain"), "?? README.md")
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".gitignore")))
        for f in ("requests/TEMPLATE.md", "maintenance/TEMPLATE.md", "maintenance.md", "kickoff/access.md"):
            self.assertTrue(os.path.isfile(self.team(f)), f)
        self.assertFalse(os.path.exists(self.team("contracts")))
        cfg = tomllib.loads(self.read("team.toml"))
        self.assertEqual(cfg["routing"], {"kinds": {"secret_ref": "access"}, "due": "access"})
        self.assertEqual(cfg["metrics"]["headline_types"], D.HEADLINES["ops"])
        self.assertIn("maintenance.md", self.read("protocol.md"))
        self.assertLessEqual(len(self.read("protocol.md").splitlines()), 50)
        sup = self.run_tool("team.py", "kickoff", "supervisor").stdout
        self.assertIn("Never commit `.team/`", sup)
        self.assertNotIn("only committer", sup)
        seat = self.run_tool("team.py", "kickoff", "keys-svc").stdout
        self.assertIn("Safety (non-negotiable)", seat)
        self.assertIn("svc-ops-", self.read("protocol-ref.md"))


class Hygiene(unittest.TestCase):
    def test_no_reference_team_names_in_templates_or_toolkit(self):
        for root in ("templates", "toolkit", "scripts", "extensions"):
            for dp, _, fn in os.walk(os.path.join(PLUGIN, root)):
                for f in fn:
                    if f.endswith((".pyc", ".png")):
                        continue
                    p = os.path.join(dp, f)
                    with open(p, encoding="utf-8") as fh:
                        text = fh.read()
                    m = TEAM_NAMES.search(text)
                    self.assertIsNone(m, f"{os.path.relpath(p, PLUGIN)}: '{m and m.group(0)}'")

    def test_kickoff_placeholders_are_known_to_team_py(self):
        with open(os.path.join(PLUGIN, "toolkit", "bin", "team.py")) as f:
            src = f.read()
        body = src[src.index("def kickoff_values"):src.index("def render_kickoff")]
        known = set(re.findall(r'"(\w+)":', body)) | set(re.findall(r'vals\["(\w+)"\]', body))
        for f in os.listdir(os.path.join(PLUGIN, "templates", "common", "kickoff")):
            with open(os.path.join(PLUGIN, "templates", "common", "kickoff", f)) as fh:
                keys = set(re.findall(r"\{\{(\w+)\}\}", fh.read()))
            # the host vocabulary is filled at creation (scaffold.HOST_WORDS), never by team.py kickoff
            self.assertEqual(keys - known - {"worktree_root"} - set(S.HOST_WORDS["copilot"]), set(), f)


if __name__ == "__main__":
    unittest.main()
