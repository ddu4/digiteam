"""Shared test helpers. Run: python3 -W error::ResourceWarning -m unittest discover -s tests"""
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "lib"))
sys.path.insert(0, str(REPO / "tests"))


def make_team_root(base, *, name="t", seats=(("core", "repo", "active"),), claude=None, live=True, core=False):
    """A minimal context root: .team/team.toml (+ team.local.json when `live`; + a fake core team.py when `core`)."""
    root = Path(base)
    team = root / ".team"
    team.mkdir(parents=True, exist_ok=True)
    lines = ["[team]", f'name = "{name}"', 'host = "claude"', ""]
    if claude:
        lines.append("[claude]")
        for k, v in claude.items():
            lines.append(f"{k} = {json.dumps(v)}")
        lines.append("")
    for n, role, staffing in seats:
        lines += ["[[seat]]", f'name = "{n}"', f'role = "{role}"', f'staffing = "{staffing}"', ""]
    (team / "team.toml").write_text("\n".join(lines))
    if live:
        (team / "team.local.json").write_text("{}\n")
    if core:
        install_core(root)
    return root


KICKOFF = "Kickoff for this seat: read your knowledge and report."
SPLIT_SEAT = "CARD-{{seat}}: you own {{seat}}.\n{{prompt_split}}\n" + KICKOFF + "\n"  # host blocks: resolved at create


def split_kickoff(root):
    """A claude seat template with core's card/prompt split, so `kickoff --resume` (a reseat) can render."""
    (Path(root) / ".team" / "kickoff" / "seat.md").write_text(SPLIT_SEAT)


def install_core(root, assignments=()):
    """The real vendored core toolkit (core/toolkit/bin) with the least it needs: kickoff templates and a board."""
    team = Path(root) / ".team"
    (team / "bin").mkdir(parents=True, exist_ok=True)
    for f in (REPO / "core" / "toolkit" / "bin").glob("*.py"):
        (team / "bin" / f.name).write_text(f.read_text())
    (team / "kickoff").mkdir(exist_ok=True)
    for t in ("seat.md", "supervisor.md", "reviewer.md", "presenter.md", "ops.md", "access.md"):
        (team / "kickoff" / t).write_text(KICKOFF + "\n")
    set_board(root, assignments)


def set_board(root, assignments):
    rows = "".join(f"| {a['id']} | {a['type']} | {a['seat']} | {a['summary']} | {a['status']} |  |\n" for a in assignments)
    (Path(root) / ".team" / "board.md").write_text(
        "## Assignments\n| id | type | seat | summary | status | links |\n|---|---|---|---|---|---|\n" + rows)


def fake_claude(tmp, state=None):
    """An executable fake `claude` plus its state file; returns (binary, state_path)."""
    tmp = Path(tmp)
    state_path = tmp / "fake-claude-state.json"
    state_path.write_text(json.dumps(state or {"rows": [], "calls": []}))
    binary = tmp / "claude"
    binary.write_text(f"#!{sys.executable}\nimport runpy, sys\nsys.argv[0] = {str(REPO / 'tests' / 'fake_claude.py')!r}\n"
                      f"runpy.run_path(sys.argv[0], run_name='__main__')\n")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(binary), state_path


def read_state(state_path):
    return json.loads(Path(state_path).read_text())


class TempDir:
    def __enter__(self):
        self._td = tempfile.TemporaryDirectory()
        return Path(os.path.realpath(self._td.name))

    def __exit__(self, *exc):
        self._td.cleanup()
