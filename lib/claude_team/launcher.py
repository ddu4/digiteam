"""The one adapter over Claude Code's background-session CLI (design §12): `claude --bg`, `agents --json --all`,
`respawn`, `stop`, `rm`, `attach` and `daemon status`. Everything else in the plugin goes through it.

Rules it enforces (runtime--core §2.1):
- the real binary, never cmux's wrapper (it injects hooks and --session-id); never `--bare`;
- every call runs with `envguard.claude_env` (contract A-E1);
- stop/rm/respawn/attach take a job id, never a name (`attach` also matches part of a name);
- the session list is always read with `--all` (without it stopped seats are missing, design §7.3).
Whether a job may be respawned (never a live one, B6) is the caller's decision; `Row.live` tells it.
"""
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import envguard
from .errors import EnvironmentProblem, TeamError, TimedOut

MIN_VERSION = (2, 1, 332)
VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
JOB_ID_RE = re.compile(r"^[0-9a-f]{8}$")
BACKGROUNDED_RE = re.compile(r"backgrounded · ([0-9a-f]{8})(?: · ([^\n]+))?")
COLLISION_RE = re.compile(r"^(?P<base>.+) \((?P<n>\d+)\)$")
ENV_NAME_RE = re.compile(r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)=")


def fmt_version(v):
    return ".".join(map(str, v))


@dataclass(frozen=True)
class Row:
    """One row of `claude agents --json --all` (2.1.332 shape, design §7.3)."""
    kind: str
    id: str | None = None
    session_id: str | None = None
    name: str | None = None
    state: str | None = None
    status: str | None = None
    pid: int | None = None
    waiting_for: str | None = None
    cwd: str | None = None
    started_at: int | None = None

    @classmethod
    def from_json(cls, d):
        return cls(kind=d.get("kind") or "unknown", id=d.get("id"), session_id=d.get("sessionId"), name=d.get("name"),
                   state=d.get("state"), status=d.get("status"), pid=d.get("pid"), waiting_for=d.get("waitingFor"),
                   cwd=d.get("cwd"), started_at=d.get("startedAt"))

    @property
    def background(self):
        return self.kind == "background"

    @property
    def live(self):
        return self.pid is not None

    @property
    def inbox_bound(self):
        """A live process that reports a status: its inbox socket is registered (spike 3)."""
        return self.pid is not None and self.status is not None

    def raw(self):
        """The `claude` sub-object of `team status --json` (not stable across Claude Code versions)."""
        out = {"id": self.id, "kind": self.kind, "state": self.state, "status": self.status, "name": self.name,
               "startedAt": self.started_at}
        if self.waiting_for:
            out["waitingFor"] = self.waiting_for
        return out


def collision_base(name):
    """`"t:core (2)"` → `"t:core"`. A plain `claude --bg --name` on a taken name is not renamed on 2.1.332 (both
    jobs keep the exact name); Claude Code can still rename a duplicate to `name (N)` on other paths, so status
    catches it."""
    m = COLLISION_RE.match(name or "")
    return m.group("base") if m else None


def by_id(rows, job_id):
    return next((r for r in rows if r.background and r.id == job_id), None)


def by_session(rows, session_id, kind="background"):
    return next((r for r in rows if r.kind == kind and r.session_id == session_id), None)


def named(rows, name):
    """Background rows with exactly this name, newest first."""
    return sorted((r for r in rows if r.background and r.name == name), key=lambda r: -(r.started_at or 0))


def related(rows, name):
    """Background rows named `name` or `name (N)`: every job that claims a member's name."""
    return [r for r in rows if r.background and (r.name == name or collision_base(r.name) == name)]


def action_row(rows, name, session_id):
    """The row a verb may act on: exact name **and** the recorded session id (core--runtime inv. 3)."""
    return next((r for r in rows if r.background and r.name == name and r.session_id == session_id), None)


def _is_wrapper(path):
    """cmux's `claude` is a bash script that injects hooks and --session-id."""
    if "cmux" in str(path).lower():
        return True
    try:
        with open(path, "rb") as f:
            head = f.read(600)
    except OSError:
        return True
    return head.startswith(b"#!") and b"cmux" in head.lower()


def find_claude(home=None, path_env=None):
    """The real `claude`: the native installer's `~/.local/bin/claude`, else the first on PATH that isn't a
    cmux wrapper."""
    home = Path(home or os.path.expanduser("~"))
    native = home / ".local" / "bin" / "claude"
    if native.exists() and os.access(native, os.X_OK) and not _is_wrapper(native.resolve()):
        return str(native.resolve())
    for d in (path_env if path_env is not None else os.environ.get("PATH", "")).split(os.pathsep):
        c = Path(d or ".") / "claude"
        if c.is_file() and os.access(c, os.X_OK) and not _is_wrapper(c.resolve()):
            return str(c.resolve())
    raise EnvironmentProblem("claude not found (looked at ~/.local/bin/claude and PATH, skipping cmux's wrapper)")


@dataclass
class LaunchSpec:
    """The flags of a seat launch (design §6). The daemon stores them per job (`respawnFlags`), so a respawn
    reuses them (spike 2). `settings["env"]` may hold only non-secret provider selectors, since the daemon stores
    it in clear (spikes row 4); a key goes through `apiKeyHelper` (a helper path)."""
    name: str
    prompt: str
    agent: str | None = None
    model: str | None = None
    permission_mode: str | None = None
    settings: dict | None = None
    append_system_prompt: str | None = None  # the card text: the documented inline flag (design §6)
    plugin_dir: str | None = None
    autocompact: str | None = None  # the auto-compact window (team.toml [claude] autocompact, contract A8)

    def flags(self):
        """Every flag but `--bg` and the prompt: what a revive (`--bg --resume`) repeats (contract A-RT1)."""
        if not self.name or "\n" in self.name:
            raise ValueError("a launch needs a one-line name")
        a = ["--name", self.name]
        if self.plugin_dir:
            a += ["--plugin-dir", str(self.plugin_dir)]
        if self.agent:
            a += ["--agent", self.agent]
        if self.append_system_prompt:
            if self.append_system_prompt.startswith("-"):
                raise ValueError("the appended system prompt must not start with '-'")
            a += ["--append-system-prompt", self.append_system_prompt]
        if self.settings is not None:
            problems = envguard.settings_env_problems((self.settings.get("env") or {}))
            if problems:
                raise ValueError("; ".join(problems))
            a += ["--settings", json.dumps(self.settings, separators=(",", ":"), sort_keys=True)]
        if self.model:
            a += ["--model", self.model]
        if self.permission_mode:
            a += ["--permission-mode", self.permission_mode]
        if self.autocompact:
            a += ["--autocompact", str(self.autocompact)]
        return a

    def argv(self):
        if not self.prompt or self.prompt.startswith("-"):
            raise ValueError("the first prompt must be non-empty and must not start with '-'")
        return ["--bg", *self.flags(), self.prompt]


@dataclass(frozen=True)
class Launched:
    job_id: str
    name: str | None  # as `claude --bg` printed it


@dataclass(frozen=True)
class DaemonStatus:
    running: bool
    pid: int | None
    sock_dir: str | None


NOT_TRUSTED = "Workspace not trusted"  # 2.1.332's `claude --bg` error in a folder without an accepted trust prompt


def trust_line(folder, repo=False):
    """The one line staff/up/doctor print for an untrusted context root (runtime--core exit 4)."""
    return (f"Claude Code doesn't trust {folder}"
            + (" (a git repo root doesn't inherit its parent folder's trust)" if repo else "")
            + f": run `claude` in {folder} once and choose \"Yes, I trust this folder\", then retry")


def _check_job_id(job_id):
    if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
        raise ValueError(f"not a job id: {job_id!r} (stop/rm/respawn/attach take an 8-hex job id, never a name)")


class Claude:
    def __init__(self, binary=None, *, base_env=None, env_pass=(), extra_env=None, timeout=60.0):
        self.binary = binary or find_claude()
        self._env = envguard.claude_env(os.environ if base_env is None else base_env, env_pass, extra_env)
        self.timeout = timeout

    @property
    def env(self):
        return dict(self._env)

    def run(self, args, *, cwd=None, timeout=None, check=True):
        try:
            p = subprocess.run([self.binary, *args], cwd=cwd, env=self._env, capture_output=True, text=True,
                               timeout=timeout or self.timeout, stdin=subprocess.DEVNULL)
        except FileNotFoundError as e:
            raise EnvironmentProblem(f"can't run {self.binary}: {e}") from e
        except subprocess.TimeoutExpired as e:
            raise TimedOut(f"`claude {' '.join(args[:2])}` didn't finish in {e.timeout:.0f} s") from e
        if check and p.returncode != 0:
            if NOT_TRUSTED in (p.stderr or "") + (p.stdout or ""):
                raise EnvironmentProblem(trust_line(cwd or os.getcwd()))
            tail = (p.stderr or p.stdout).strip().splitlines()[-1:] or [""]
            raise TeamError(f"`claude {' '.join(args[:2])}` failed ({p.returncode}): {tail[0][:300]}")
        return p

    def version(self):
        p = self.run(["--version"], check=False)
        m = VERSION_RE.search(p.stdout or "")
        if p.returncode != 0 or not m:
            raise EnvironmentProblem(f"can't read the Claude Code version from {self.binary}")
        return tuple(int(x) for x in m.groups())

    def require_version(self, minimum=MIN_VERSION):
        v = self.version()
        if v < minimum:
            raise EnvironmentProblem(f"Claude Code {fmt_version(v)} is older than {fmt_version(minimum)}, "
                                     "the version the seat runtime is tested on")
        return v

    def agents(self):
        """Every session, stopped ones included (`--all`)."""
        p = self.run(["agents", "--json", "--all"], check=False)
        if p.returncode != 0:
            raise EnvironmentProblem(f"can't read Claude's session list: {(p.stderr or p.stdout).strip()[:300]}")
        try:
            data = json.loads(p.stdout or "[]")
        except ValueError as e:
            raise EnvironmentProblem(f"can't read Claude's session list: {e}") from e
        return [Row.from_json(d) for d in data if isinstance(d, dict)]

    def plugins(self, cwd=None):
        """`claude plugin list --json` (zero tokens, read-only): the installed plugins as Claude Code sees them from
        `cwd` (scope, enabled, version, installPath; `readFromFolder` for a directory marketplace)."""
        p = self.run(["plugin", "list", "--json"], cwd=cwd, check=False)
        if p.returncode != 0:
            raise EnvironmentProblem(f"`claude plugin list` failed: {(p.stderr or p.stdout).strip()[:300]}")
        try:
            data = json.loads(p.stdout or "[]")
        except ValueError as e:
            raise EnvironmentProblem(f"`claude plugin list --json` printed no JSON: {e}") from e
        return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []

    def _launched(self, p):
        m = BACKGROUNDED_RE.search((p.stdout or "") + "\n" + (p.stderr or ""))
        if not m:
            raise TeamError(f"`claude --bg` printed no job id: {(p.stdout or p.stderr).strip()[:300]}")
        return Launched(job_id=m.group(1), name=(m.group(2) or "").strip() or None)

    def launch(self, spec, cwd):
        return self._launched(self.run(spec.argv(), cwd=cwd))

    def revive(self, session_id, spec, prompt, cwd):
        """`claude --bg --resume <sid> <flags> <prompt>` for a removed job (contract A-RT1). The caller checks
        the guards before and re-lists after."""
        if not prompt or prompt.startswith("-"):
            raise ValueError("the revive prompt must be non-empty and must not start with '-'")
        return self._launched(self.run(["--bg", "--resume", session_id, *spec.flags(), prompt], cwd=cwd))

    def resume(self, session_id, prompt, cwd):
        """`claude --bg --resume <sid> <prompt>` with **no other flags**: wakes the stopped job with its saved options and
        ids (2.1.332; with any flag Claude starts a copy, spikes RT1a). `team compact` sends `/compact` this way."""
        if not prompt or prompt.startswith("-"):
            raise ValueError("the prompt must be non-empty and must not start with '-'")
        return self._launched(self.run(["--bg", "--resume", session_id, prompt], cwd=cwd))

    def respawn(self, job_id):
        _check_job_id(job_id)
        self.run(["respawn", job_id])

    def stop(self, job_id):
        _check_job_id(job_id)
        self.run(["stop", job_id])

    def rm(self, job_id):
        _check_job_id(job_id)
        self.run(["rm", job_id])

    def attach_argv(self, job_id):
        _check_job_id(job_id)
        return [self.binary, "attach", job_id]

    def wait_inbox(self, job_id, timeout=30.0, poll=0.5):
        """Wait until the job's row has a pid and a status (its inbox is bound), then return the row."""
        end = time.monotonic() + timeout
        while True:
            row = by_id(self.agents(), job_id)
            if row and row.inbox_bound:
                return row
            if time.monotonic() >= end:
                raise TimedOut(f"job {job_id} didn't come up in {timeout:.0f} s")
            time.sleep(poll)

    def daemon_status(self):
        p = self.run(["daemon", "status"], check=False)
        text = (p.stdout or "") + (p.stderr or "")
        pid = re.search(r"^pid:\s+(\d+)", text, re.M)
        sock = re.search(r"sock dir:\s+(\S+)", text)
        return DaemonStatus(running=bool(pid), pid=int(pid.group(1)) if pid else None,
                            sock_dir=sock.group(1) if sock else None)


def process_env_names(pid):
    """The environment variable **names** of a process (`ps -E`); values are never kept."""
    try:
        out = subprocess.run(["ps", "-E", "-ww", "-o", "command=", "-p", str(int(pid))], capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    names = sorted(set(ENV_NAME_RE.findall(out)))
    return names or None  # no names at all means unreadable (macOS hides the env of Apple's own binaries)
