"""Find the context root: the directory holding a live `.team/` (runtime--core §2.1, core--runtime inv. 7).

A `.team/` is live only if it holds both team.toml and the personal team.local.json, which is never
tracked. A tracked copy in a task worktree fails the check, and the walk continues upward. No
environment variable names the root.
"""
import os
from pathlib import Path

from .errors import EnvironmentProblem


def is_live_home(team_dir):
    team_dir = Path(team_dir)
    return (team_dir / "team.toml").is_file() and (team_dir / "team.local.json").is_file()


def _walk_up(start):
    p = Path(start).resolve()
    for d in (p, *p.parents):
        if is_live_home(d / ".team"):
            return d
    return None


def find_root(explicit=None, *, cwd=None, project_dir=None):
    """`explicit` (--root; may name the root or its .team/), else a walk up from `project_dir`
    (CLAUDE_PROJECT_DIR: a seat's launch cwd, so hooks in a task worktree still find the team), else
    from `cwd`. Raises EnvironmentProblem (exit 4) when nothing qualifies."""
    if explicit:
        p = Path(explicit).resolve()
        if p.name == ".team":
            p = p.parent
        if not is_live_home(p / ".team"):
            raise EnvironmentProblem(f"{p} is not a team root (no .team/ with team.toml and team.local.json)")
        return p
    starts = [s for s in (project_dir, cwd if cwd is not None else os.getcwd()) if s]
    for s in starts:
        found = _walk_up(s)
        if found:
            return found
    raise EnvironmentProblem("no team root above " + " or ".join(map(str, starts))
                             + " (a .team/ with team.toml and team.local.json)")
