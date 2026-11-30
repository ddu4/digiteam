"""Read-only view of a team: team.toml and the plugin's own manifest.

team.local.json is read through core's `team.py member --json` (core--runtime §1.3), not here.
"""
import json
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import envguard
from .errors import EnvironmentProblem

PLUGIN_ROOT = Path(__file__).resolve().parents[2]


def plugin_manifest(root=PLUGIN_ROOT):
    try:
        return json.loads((Path(root) / ".claude-plugin" / "plugin.json").read_text())
    except (OSError, ValueError) as e:
        raise EnvironmentProblem(f"can't read the plugin manifest under {root}: {e}") from e


def plugin_name(root=PLUGIN_ROOT):
    """The plugin's name, the namespace of its agents (`<name>:<role>`). Read, never hard-coded."""
    return plugin_manifest(root)["name"]


def plugin_version(root=PLUGIN_ROOT):
    return plugin_manifest(root).get("version", "unknown")


@dataclass(frozen=True)
class Seat:
    name: str
    role: str
    staffing: str


@dataclass(frozen=True)
class Team:
    root: Path
    name: str
    host: str
    seats: tuple
    env_pass: tuple
    permission_mode: str | None
    provider_check: str
    autocompact: str | None = None  # `--autocompact` at launch: "auto" or a token count (>= 100000); None: Claude's own

    @property
    def team_dir(self):
        return self.root / ".team"

    @property
    def run_dir(self):
        return self.team_dir / "run"

    def members(self):
        """`supervisor` first, then the seats in team.toml order."""
        return ["supervisor", *(s.name for s in self.seats)]

    def seat(self, name):
        return next((s for s in self.seats if s.name == name), None)


def load_team(root):
    root = Path(root)
    path = root / ".team" / "team.toml"
    try:
        cfg = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise EnvironmentProblem(f"can't read {path}: {e}") from e
    team = cfg.get("team") or {}
    if (team.get("host") or "copilot") != "claude":
        raise EnvironmentProblem(f'{path}: [team] host is {team.get("host") or "copilot"!r}, not "claude": '
                                 "this runtime runs Claude Code teams only")
    claude = cfg.get("claude") or {}
    env_pass = claude.get("env_pass") or []
    if not isinstance(env_pass, list):
        raise EnvironmentProblem(f"{path}: [claude] env_pass must be a list of names")
    problems = envguard.env_pass_problems(env_pass)
    if problems:
        raise EnvironmentProblem(f"{path}: " + "; ".join(problems))
    autocompact = parse_autocompact(claude.get("autocompact"), path)
    seats = tuple(Seat(s.get("name"), s.get("role", "repo"), s.get("staffing", "active"))
                  for s in cfg.get("seat") or [] if s.get("name"))
    return Team(root=root, name=team.get("name") or root.name, host="claude", seats=seats,
                env_pass=tuple(env_pass), permission_mode=claude.get("permission_mode"),
                provider_check=claude.get("provider_check") or "any", autocompact=autocompact)


AUTOCOMPACT_MIN = 100_000  # `claude --help` (2.1.332): "auto, or at least 100k tokens"


def parse_autocompact(value, path):
    """`[claude] autocompact` → the `--autocompact` value, or None when unset. Core passes unknown `[claude]` keys
    through, so runtime checks this one."""
    if value is None:
        return None
    if value == "auto":
        return "auto"
    if isinstance(value, int) and not isinstance(value, bool) and value >= AUTOCOMPACT_MIN:
        return str(value)
    raise EnvironmentProblem(f'{path}: [claude] autocompact must be "auto" or a token count of at least '
                             f"{AUTOCOMPACT_MIN}, not {value!r}")
