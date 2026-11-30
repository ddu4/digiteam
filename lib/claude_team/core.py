"""Calls into core's toolkit (core--runtime §1.3, §1.6, §1.7): subprocesses of `<root>/.team/bin/team.py`, never an
import and never `.team/.lock`. runtime never writes team.local.json; it records ids through `team.py staff`."""
import json
import subprocess
import sys
from pathlib import Path

from .errors import EnvironmentProblem, TeamError, TimedOut

NEEDS = "core--runtime v0.4.1 (core's host = \"claude\" verbs)"


class Core:
    def __init__(self, root, python=None, timeout=60.0):
        self.root = Path(root)
        self.script = self.root / ".team" / "bin" / "team.py"
        self.python = python or sys.executable
        self.timeout = timeout

    def _run(self, *args):
        if not self.script.is_file():
            raise EnvironmentProblem(f"{self.script} is missing (core's toolkit)")
        try:
            p = subprocess.run([self.python, str(self.script), *args], cwd=self.root, capture_output=True, text=True,
                               timeout=self.timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as e:
            raise TimedOut(f"`team.py {args[0]}` didn't finish in {e.timeout:.0f} s") from e
        return p

    def _call(self, *args):
        p = self._run(*args)
        if p.returncode == 2 and ("invalid choice" in p.stderr or "unrecognized arguments" in p.stderr):
            raise EnvironmentProblem(f"core's team.py doesn't know `{' '.join(args[:2])}`: needs {NEEDS}")
        if p.returncode != 0:
            msg = (p.stderr or p.stdout).strip().splitlines()
            raise EnvironmentProblem(f"`team.py {args[0]}` failed: {msg[-1] if msg else p.returncode}")
        return p.stdout

    def _json(self, *args):
        out = self._call(*args)
        try:
            return json.loads(out)
        except ValueError as e:
            raise EnvironmentProblem(f"`team.py {' '.join(args)}` printed no JSON: {e}") from e

    def members(self):
        """{member: record} for every member core knows, `in_team: false` included (§1.3)."""
        doc = self._json("member", "--json")
        if doc.get("version") != 1 or not isinstance(doc.get("members"), dict):
            raise EnvironmentProblem(f"`team.py member --json` gave an unknown shape (needs version 1): {NEEDS}")
        return doc["members"]

    def board(self):
        """Open board rows (§1.7)."""
        doc = self._json("status", "--json")
        if doc.get("version") != 1:
            raise EnvironmentProblem("`team.py status --json` gave an unknown version")
        return doc.get("assignments") or []

    def model(self, member):
        return self._call("model", member).strip()

    def kickoff(self, member, assignment, resume=False):
        """{"card", "prompt", "marker"} from `kickoff --split --json` (core M3, contract A11). Only a core without that
        verb (argparse: exit 2, unrecognized arguments) falls back to {"card": None, "prompt": <plain kickoff>,
        "marker": None}; any other failure is an error, never a silent fallback."""
        p = self._run("kickoff", member, "--assignment", assignment, "--split", "--json", *(["--resume"] if resume else []))
        if p.returncode == 2 and "unrecognized arguments" in p.stderr and resume:  # a reseat needs core's resume prompt
            raise EnvironmentProblem(f"core's team.py has no `kickoff --resume --split` (core M3): {NEEDS}")
        if p.returncode == 2 and "unrecognized arguments" in p.stderr:  # only a missing --split, nothing else
            return {"card": None, "prompt": self._call("kickoff", member, "--assignment", assignment), "marker": None}
        if p.returncode != 0:
            msg = (p.stderr or p.stdout).strip().splitlines()
            raise EnvironmentProblem(f"`team.py kickoff {member} --split` failed: {msg[-1] if msg else p.returncode}")
        try:
            doc = json.loads(p.stdout)
        except ValueError as e:
            raise EnvironmentProblem(f"`team.py kickoff {member} --split --json` printed no JSON: {e}") from e
        if not isinstance(doc, dict) or not isinstance(doc.get("prompt"), str) or not isinstance(
                doc.get("card"), (str, type(None))):
            raise EnvironmentProblem(f"`team.py kickoff {member} --split --json` lacks a {{card, prompt}}: {NEEDS}")
        return {"card": doc.get("card"), "prompt": doc["prompt"], "marker": doc.get("marker")}

    def record_staff(self, member, session, job, launched_at, *, replace=False, reseat=False):
        args = ["staff", member, "--session", session, "--job", job, "--launched-at", launched_at, "--json"]
        if replace:
            args.append("--replace")
        if reseat:
            args.append("--reseat")
        return self._json(*args)

    def plugin_source(self):
        """`team.py paths --json` → claude_team_plugin {root, source, enabled}, or None when core lacks it."""
        try:
            return self._json("paths", "--json").get("claude_team_plugin")
        except TeamError:
            return None
