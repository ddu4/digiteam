#!/usr/bin/env python3
"""harvest.py: capsule harvest for linked threads, through capsule's public CLI only.

- estimate(): `capsule harvest estimate --session S --json` per thread (read-only, capsule >= 0.19).
  Older capsule or no capsule: an approximation from the transcript, labelled as such.
- start(): delegates to the team's own `.team/bin/team.py harvest start`, so the builder and the
  supervisor share one implementation (state lands in team.local.json).
Capsule is optional. Without it, linked threads become each seat's offline-harvest sources.
"""
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "toolkit", "bin"))
import hostdata as HD  # noqa: E402  (the team's host; shared with the toolkit)

DELTA_BYTES = 65536


_ALIVE = {}  # path -> runs (a probe per path, so a changed CAPSULE_CLI is honoured)


def capsule_cli():
    """The capsule CLI, or None. A bin link left behind by an uninstalled capsule (exit 127) counts as none."""
    found = None
    for c in (os.environ.get("CAPSULE_CLI"), os.path.expanduser("~/.copilot/capsule/bin/capsule"),
              os.path.expanduser("~/.claude/capsule/bin/capsule")):
        if c and os.path.isfile(c):
            if c not in _ALIVE:
                try:
                    rc = subprocess.run(["bash", c, "version"], capture_output=True, text=True, timeout=20).returncode
                except (OSError, subprocess.TimeoutExpired):
                    rc = 127
                _ALIVE[c] = rc != 127
            found = c if _ALIVE[c] else None
            break
    return found


def _approx(sid):
    """Bytes of user + assistant text in the transcript (what a harvest window is cut from).
    Copilot transcripts only; a Claude Code thread reports "no transcript on this machine"."""
    p = os.path.expanduser(f"~/.copilot/session-state/{sid}/events.jsonl")
    n = turns = 0
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"user.message"' not in line and '"assistant.message"' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                c = (e.get("data") or {}).get("content") or ""
                n += len(c.encode())
                turns += e.get("type") == "user.message"
    except OSError:
        return None
    return {"session": sid, "pending_bytes": n, "user_turns": turns,
            "windows": (n + DELTA_BYTES - 1) // DELTA_BYTES if n else 0, "model": None,
            "credits_per_window": None, "credits_estimate": None, "running": False,
            "basis": "approximate: transcript bytes (capsule harvest estimate unavailable)"}


def estimate_one(sid, model=None, cli=None):
    cli = cli or capsule_cli()
    if cli:
        try:
            r = subprocess.run(["bash", cli, "harvest", "estimate", "--session", sid, "--json",
                                *(["--model", model] if model else [])], capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            return {"session": sid, "error": f"capsule harvest estimate: {e}"}
        if r.returncode == 0:
            try:
                return json.loads(r.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                return {"session": sid, "error": "capsule harvest estimate printed no JSON"}
        err = (r.stderr or r.stdout).strip()
        if "unknown option" not in err and "unknown subcommand" not in err:
            # a real answer from capsule (unknown or ambiguous session, no transcript): show it
            return {"session": sid, "error": err.splitlines()[-1] if err else f"exit {r.returncode}"}
        # capsule < 0.19 has no `harvest estimate`: approximate below
    est = _approx(sid)
    if est is None:
        return {"session": sid, "error": "no transcript on this machine"}
    if not cli:
        est["basis"] = "no capsule CLI: the seat harvests this thread offline instead"
    return est


def estimate(sids, model=None, host="copilot"):
    if host in ("pi", "claude"):  # capsule harvest is Copilot-only in v1: no capsule run, no ~/.copilot transcript read
        basis = HD.COPILOT_ONLY_HARVEST if host == "pi" else HD.COPILOT_ONLY_HARVEST.replace("on Pi", "on Claude Code")
        rows = [{"session": s, "windows": 0, "credits_estimate": None, "basis": basis} for s in sids]
        return {"threads": rows, "windows": 0, "credits_estimate": None, "capsule": False}
    cli = capsule_cli()
    with ThreadPoolExecutor(max_workers=4) as ex:
        rows = list(ex.map(lambda s: estimate_one(s, model, cli), sids))
    total = sum(r.get("credits_estimate") or 0 for r in rows)
    ok = [r for r in rows if not r.get("error")]
    known = bool(ok) and all(r.get("credits_estimate") is not None for r in ok)
    return {"threads": rows, "windows": sum(r.get("windows") or 0 for r in rows),
            "credits_estimate": round(total, 1) if known else None, "capsule": bool(cli)}


def team_py(folder, *args):
    tp = os.path.join(folder, ".team", "bin", "team.py")
    if not os.path.isfile(tp):
        sys.exit(f"team: no {tp}; run `create apply` first")
    return subprocess.run([sys.executable, tp, *args], cwd=folder)
