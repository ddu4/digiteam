"""Shared helpers for the team toolkit tests (imported by test_*.py; not a test module itself).

Every helper works in throwaway directories: a fake HOME, a temp context root with `.team/bin/` holding
COPIES of the toolkit (each tool resolves `.team/` as the parent of its own dir), and `CAPSULE_CLI`
pointed at a path that does not exist so no real capsule is ever touched.

Tools run either as programs (`py`, a subprocess) or in-process (`load_tool` + `run_main`: the copy's
main() with patched argv, environment and stdio; the exit code comes from SystemExit). In-process skips a
Python start per call; whatever the tool spawns itself (kn.py, metrics.py, capsule) still runs as a program.
"""
import contextlib
import importlib.util
import io
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

PLUGIN = Path(__file__).resolve().parents[2]          # plugins/capsule-team
TOOLKIT = PLUGIN / "toolkit" / "bin"
SCRIPTS = PLUGIN / "scripts"
TEAM_CLI = SCRIPTS / "team_cli.py"
CAPSULE_SCRIPTS = PLUGIN.parent / "capsule-mem" / "scripts"

SID1 = "a1b2c3d4-1111-4111-8111-111111111111"
SID2 = "b2c3d4e5-2222-4222-8222-222222222222"


def tmpdir(case, prefix="team-test-"):
    """A fresh temp dir removed when the test (or class, for setUpClass) finishes."""
    d = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    (case.addClassCleanup if isinstance(case, type) else case.addCleanup)(shutil.rmtree, d, True)
    return d


def base_env(home, **extra):
    env = dict(os.environ, HOME=str(home), CAPSULE_CLI=str(Path(home) / "no-such-capsule-cli"),
               PYTHONDONTWRITEBYTECODE="1")
    for k in ("CAPSULE_HOME", "TMUX"):
        env.pop(k, None)
    for k in [k for k in env if k.startswith(("TEAM_PI_", "PI_CODING_AGENT_", "CLAUDE_TEAM_"))
              or k in ("CLAUDE_CONFIG_DIR", "TEAM_PYTHON")]:  # host paths: tests set their own
        env.pop(k)
    env.update({k: str(v) for k, v in extra.items()})
    return env


def run(cmd, env, input=None, cwd=None, timeout=60):
    return subprocess.run([str(c) for c in cmd], env=env, input=input, cwd=cwd, capture_output=True,
                          text=True, timeout=timeout)


def py(script, *args, env, input=None, cwd=None, timeout=60):
    return run([sys.executable, script, *args], env, input=input, cwd=cwd, timeout=timeout)


_N = itertools.count()


def load_tool(path):
    """Import a toolkit copy (e.g. <ctx>/.team/bin/team.py) as a fresh module. capsule2kn imports `kn` from
    its own bin/ by name, so any cached `kn` is set aside while it loads, and sys.path is restored."""
    path = Path(path)
    saved_kn, saved_path = sys.modules.pop("kn", None), list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location(f"{path.stem}_under_test_{next(_N)}", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop("kn", None)
        if saved_kn is not None:
            sys.modules["kn"] = saved_kn
        sys.path[:] = saved_path
    return mod


def run_main(mod, args, env, input=None):
    """Run mod.main() as if `<tool> args` were run with `env`; returns a CompletedProcess."""
    argv = [Path(mod.__file__).name, *(str(a) for a in args)]
    out, err, rc = io.StringIO(), io.StringIO(), 0
    with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(sys, "stdin", io.StringIO(input or "")), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            mod.main()
        except SystemExit as e:
            if isinstance(e.code, str):
                err.write(e.code + "\n")
                rc = 1
            else:
                rc = e.code or 0
    return subprocess.CompletedProcess(argv, rc, out.getvalue(), err.getvalue())


def run_parallel(cmds, env, timeout=120):
    """Start every command at once, then wait for all; returns CompletedProcess objects in order."""
    procs = [subprocess.Popen([str(c) for c in cmd], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for cmd in cmds]
    out = []
    for p in procs:
        with p:
            so, se = p.communicate(timeout=timeout)
        out.append(subprocess.CompletedProcess(p.args, p.returncode, so, se))
    return out


def dead_pid():
    """The pid of a process that has exited (and been reaped)."""
    r = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
    return int(r.stdout)


def tmp_files(team):
    return sorted(str(p.relative_to(team)) for p in Path(team).rglob("*.tmp"))


def write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def read_jsonl(path):
    path = Path(path)
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def toolkit_team(root, toml_text, seat_dirs=()):
    """Minimal context root: .team/bin/ (toolkit copies), .team/team.toml, .team/seats/<seat>/."""
    team = Path(root) / ".team"
    (team / "bin").mkdir(parents=True, exist_ok=True)
    for f in TOOLKIT.iterdir():
        if f.is_file() and f.suffix == ".py":
            shutil.copy2(f, team / "bin" / f.name)
    write(team / "team.toml", toml_text)
    for s in seat_dirs:
        (team / "seats" / s).mkdir(parents=True, exist_ok=True)
    return team


def draft(folder, profile="dev", sources=(SID1,)):
    """A team with every role: repo, service, reviewer, ops, access, plus a dormant repo seat routed to helpbot."""
    return {"team": {"name": "acme" if profile == "dev" else "acme-ops", "folder": str(folder),
                     "profile": profile, "sharing": "personal"},
            "seat": [
                {"name": "blueprint", "role": "repo", "prefix": "BLU", "repos": ["blueprint-runtime"],
                 "entities": ["bp-api"], **({"sources": list(sources)} if sources else {})},
                {"name": "helpbot", "role": "service", "prefix": "HLP", "service": "Helpbot chat API",
                 "entities": ["helpbot-api"]},
                {"name": "reviewer", "role": "reviewer", "prefix": "REV"},
                {"name": "ops", "role": "ops", "prefix": "OPS"},
                {"name": "access", "role": "access", "prefix": "ACC"},
                {"name": "legacy", "role": "repo", "prefix": "LEG", "repos": ["legacy-svc"],
                 "staffing": "dormant", "routed_to": "helpbot"},
            ]}


def scaffold(case, home, folder, profile="dev", sources=(SID1,)):
    """Create a real team with the builder (`create draft-write` + `create apply`) in a fresh git repo."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    env = base_env(home)
    r = run(["git", "init", "-q", folder], env)
    case.assertEqual(r.returncode, 0, r.stderr)
    r = py(TEAM_CLI, "create", "draft-write", "--draft", "-", env=env,
           input=json.dumps(draft(folder, profile, sources)))
    case.assertEqual(r.returncode, 0, r.stdout + r.stderr)
    r = py(TEAM_CLI, "create", "apply", "--folder", folder, env=env)
    case.assertEqual(r.returncode, 0, r.stdout + r.stderr)
    return folder / ".team"


# ---------- Pi session files (host = "pi") ----------
PI_FIXTURES = Path(__file__).resolve().parent / "pi"   # golden Pi 1.6.0 files, see pi/README.md


def pi_usage(total, cost=0.0):
    """A Pi usage block: `total` tokens split as input/output/cacheRead/cacheWrite, `cost` USD."""
    return {"input": total // 4, "output": total // 4, "cacheRead": total // 4, "cacheWrite": total - 3 * (total // 4),
            "totalTokens": total, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": cost}}


def pi_msg(role, text="", **message):
    return {"type": "message", "message": {"role": role, "content": [{"type": "text", "text": text}], **message}}


def pi_user(text):
    return pi_msg("user", text)


def pi_assistant(text, total=100, cost=0.0, calls=(), stop="stop"):
    """An assistant answer; calls: [(tool name, arguments)] as toolCall parts after the text."""
    e = pi_msg("assistant", text, usage=pi_usage(total, cost), stopReason=stop, provider="faux", model="faux-1")
    e["message"]["content"] += [{"type": "toolCall", "id": f"call_{i}", "name": n, "arguments": args}
                                for i, (n, args) in enumerate(calls)]
    return e


def pi_tool_result(text, name="lab", total=None, cost=0.0):
    return pi_msg("toolResult", text, toolName=name, toolCallId="call_0",
                  **({"usage": pi_usage(total, cost)} if total else {}))


def pi_mail(text, frm="supervisor", kind="envelope", tid="m-1"):
    return {"type": "custom_message", "customType": "team.message", "content": text, "display": True,
            "details": {"teamId": tid, "from": frm, "to": "api", "kind": kind}}


def pi_file(folder, sid, entries, cwd="/work", start="2026-11-20T10:00:00", tail="", name=None, ids=True):
    """Write a Pi 1.6.0-shaped session file <folder>/<ts>_<sid>.jsonl and return its path: a header, then the
    entries in file order, each with an 8-hex id and a parentId chaining to the previous entry unless it names
    its own parent (`"parent": <index>` for a branch). One timestamp a minute from `start`. `tail` goes after
    the last newline (a line still being written). ids=False writes an old linear file without ids."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    t0 = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
    stamp = lambda i: (t0 + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    lines = [{"type": "session", "version": 3 if ids else 1, "id": sid, "timestamp": stamp(0), "cwd": cwd}]
    if name:
        entries = [{"type": "session_info", "name": name}] + list(entries)
    made = []
    for i, e in enumerate(entries):
        e = json.loads(json.dumps(e))
        parent = e.pop("parent", None)
        if ids:
            e["id"] = f"{i + 1:08x}"
            e["parentId"] = made[parent]["id"] if parent is not None else (made[-1]["id"] if made else None)
        e["timestamp"] = stamp(i + 1)
        made.append(e)
    p = folder / f"{stamp(0).replace(':', '-').replace('.', '-')}_{sid}.jsonl"
    p.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines + made) + tail)
    return p


# ---------- Claude Code transcripts (host = "claude") ----------
def claude_user(text, kind="human", at="2026-11-28T10:00:00Z", peer="acme:reviewer", **kw):
    """A user entry: origin kind human/peer (from `peer`), or kind=None for none (a slash command or a tool result)."""
    e = {"type": "user", "timestamp": at, "message": {"role": "user", "content": text},
         **({"isMeta": True} if kind == "peer" else {}), **kw}  # Claude writes team mail as a meta entry
    if kind:
        e["origin"] = {"kind": kind, **({"name": peer} if kind == "peer" else {})}
    return e


def claude_queued(text, kind="human", at="2026-11-28T10:00:40Z"):
    """A message typed while the session was busy: only an attachment records it."""
    return {"type": "attachment", "timestamp": at, "attachment": {"type": "queued_command", "prompt": text,
            "commandMode": "prompt", **({"origin": {"kind": kind}} if kind else {})}}


def claude_synthetic(text="API Error: Connection closed", at="2026-11-28T10:05:00Z"):
    return {"type": "assistant", "timestamp": at, "message": {"id": "msg_syn", "role": "assistant", "model": "<synthetic>",
            "content": [{"type": "text", "text": text}], "usage": {"input_tokens": 0, "output_tokens": 0}}}


def claude_tool_result(at="2026-11-28T10:00:00Z"):
    return {"type": "user", "timestamp": at, "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}]}, "toolUseResult": {"usage": {}}}


def claude_assistant(text="ok", msg_id="msg_1", at="2026-11-28T10:00:05Z", inp=10, out=20, read=1000, write=200,
                     tools=(), model="claude-haiku-5-5", ttl=None):
    """One line of an assistant message; repeat msg_id for the extra lines Claude writes per content block.
    ttl "1h" or "5m": usage.cache_creation splits the write by cache tier, as Claude Code records it."""
    content = ([{"type": "text", "text": text}] if text else []) + [
        {"type": "tool_use", "id": tid, "name": name, "input": {}} for tid, name in tools]
    usage = {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": read,
             "cache_creation_input_tokens": write}
    if ttl:
        usage["cache_creation"] = {"ephemeral_1h_input_tokens": write if ttl == "1h" else 0,
                                   "ephemeral_5m_input_tokens": write if ttl == "5m" else 0}
    return {"type": "assistant", "timestamp": at, "message": {"id": msg_id, "role": "assistant", "model": model,
            "content": content, "usage": usage}}


def claude_compact(pre, post, at="2026-11-28T10:01:00Z"):
    return [{"type": "system", "subtype": "compact_boundary", "timestamp": at,
             "compactMetadata": {"trigger": "manual", "preTokens": pre, "postTokens": post}},
            {"type": "user", "timestamp": at, "isCompactSummary": True,
             "message": {"role": "user", "content": "Summary of the conversation so far."}}]


def claude_command(name, args="", at="2026-11-28T10:00:30Z"):
    return {"type": "user", "timestamp": at, "message": {"role": "user", "content":
            f"<command-name>{name}</command-name>\n<command-message>{name[1:]}</command-message>\n"
            f"<command-args>{args}</command-args>"}}


def claude_file(home, sid, entries, cwd="/work/acme", sub=None, tail=""):
    """Write ~/.claude/projects/<slug>/<sid>.jsonl (and <sid>/subagents/agent-1.jsonl for `sub`) under `home`."""
    d = Path(home) / ".claude" / "projects" / cwd.replace("/", "-")
    lines = [json.dumps({"sessionId": sid, **e, "cwd": cwd}) for e in entries]  # an entry's own sessionId: a copy
    f = write(d / f"{sid}.jsonl", "\n".join(lines) + "\n" + tail)
    if sub:
        write(d / sid / "subagents" / "agent-1.jsonl", "\n".join(json.dumps(e) for e in sub) + "\n")
    return f
