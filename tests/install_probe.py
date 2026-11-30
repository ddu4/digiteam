#!/usr/bin/env python3
"""Install probe for M4 packaging (design §10): digiteam from its GitHub marketplace into a clean, isolated Claude config, then
`/team create`'s path through the installed copy, `team doctor`, and a supervisor plus one seat staffed against a fake
Messages API. Run by a human (it needs network access to GitHub):

    python3 tests/install_probe.py                       # installs the default branch
    python3 tests/install_probe.py --ref my-branch       # a branch, before it merges

Zero tokens: no model is called. Every `claude` call uses CLAUDE_CONFIG_DIR=<out>/cfg (its own daemon, never your
~/.claude or ~/.claude.json, whose mtimes it compares before and after). It removes its jobs and stops its daemon,
and leaves the scratch dir as evidence; results go to <out>/result.json (default out: /tmp/digiteam-install-probe).
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests"))
from fakeapi import FakeApi  # noqa: E402

ap = argparse.ArgumentParser(description="digiteam install probe (zero tokens, isolated Claude config)")
ap.add_argument("--repo", default="ddu4/digiteam", help="the marketplace's GitHub owner/repo")
ap.add_argument("--ref", help="a branch, tag or commit (default: the repo's default branch)")
ap.add_argument("--out", default="/tmp/digiteam-install-probe", help="the scratch dir (emptied first)")
args = ap.parse_args()
MARKET = json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text())["name"]
PLUGIN = json.loads((REPO / ".claude-plugin" / "plugin.json").read_text())["name"]
PID = f"{PLUGIN}@{MARKET}"

B = os.path.realpath(args.out)
shutil.rmtree(B, ignore_errors=True)
CFG, F = f"{B}/cfg", f"{B}/team-root"
os.makedirs(CFG)
os.makedirs(F)
with open(f"{CFG}/.claude.json", "w") as f:
    json.dump({"hasCompletedOnboarding": True}, f)
with open(f"{B}/key.sh", "w") as f:
    f.write("#!/bin/sh\necho fake-probe-key\n")
os.chmod(f"{B}/key.sh", 0o755)
with open(f"{CFG}/settings.json", "w") as f:
    json.dump({"apiKeyHelper": f"{B}/key.sh"}, f)
HOME = os.environ["HOME"]
CLAUDE = shutil.which("claude") or f"{HOME}/.local/bin/claude"
before = {p: os.stat(p).st_mtime for p in (f"{HOME}/.claude.json", f"{HOME}/.claude/settings.json") if os.path.exists(p)}
ENV = {"HOME": HOME, "PATH": f"{os.path.dirname(CLAUDE)}:{os.path.dirname(sys.executable)}:/usr/bin:/bin",
       "LANG": "en_US.UTF-8", "CLAUDE_CONFIG_DIR": CFG, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
log = []


def run(argv, cwd=None, env=None, check=True, input=None):
    t = time.time()
    p = subprocess.run(argv, cwd=cwd, env=env or ENV, capture_output=True, text=True, timeout=180, input=input)
    log.append({"argv": argv, "rc": p.returncode, "s": round(time.time() - t, 1),
                "out": (p.stdout or "")[-1500:], "err": (p.stderr or "")[-800:]})
    print(f"$ {' '.join(argv)[:160]}  -> {p.returncode} ({log[-1]['s']} s)")
    if check and p.returncode != 0:
        print(p.stdout[-2000:], p.stderr[-2000:])
        raise SystemExit(f"failed: {argv}")
    return p


results = {}
with FakeApi() as api:
    TEAM_ENV = {**ENV, "ANTHROPIC_BASE_URL": api.url}
    try:
        # 1. a clean config: the marketplace from GitHub, then the plugin
        run([CLAUDE, "plugin", "marketplace", "add", "--json", args.repo + (f"#{args.ref}" if args.ref else "")])
        run([CLAUDE, "plugin", "install", "--json", PID])
        [entry] = [p for p in json.loads(run([CLAUDE, "plugin", "list", "--json"]).stdout)
                   if p["id"] == PID]
        P = entry["installPath"]
        sha = json.load(open(f"{CFG}/plugins/installed_plugins.json"))["plugins"][PID][0].get("gitCommitSha")
        results["install"] = {**{k: entry.get(k) for k in ("id", "version", "scope", "enabled", "installPath")},
                              "gitCommitSha": sha, "bin_team_exec": os.access(f"{P}/bin/team", os.X_OK)}
        # 2. /team create's path (commands/team.md: core's team_cli.py from the installed copy)
        cli = [sys.executable, f"{P}/core/scripts/team_cli.py", "create"]
        draft = {"team": {"name": "probe", "folder": F, "profile": "dev", "sharing": "local", "git_init": True,
                          "host": "claude"},
                 "seat": [{"name": "alpha", "role": "repo"}]}
        chk = json.loads(run([*cli, "draft-check", "--draft", "-", "--json"], input=json.dumps(draft)).stdout)
        results["draft_errors"] = chk["errors"]
        run([*cli, "draft-write", "--folder", F, "--draft", "-"], input=json.dumps(draft))
        run([*cli, "apply", "--folder", F])
        local = json.load(open(f"{F}/.team/team.local.json"))
        results["paths_recorded"] = (local.get("paths") or {}).get("claude_team_plugin")
        # the human's two steps after create on a gateway: trust the new repo root, name a permission mode
        real = os.path.realpath(F)
        cfgj = json.load(open(f"{CFG}/.claude.json"))
        cfgj.setdefault("projects", {})[real] = {"hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True}
        json.dump(cfgj, open(f"{CFG}/.claude.json", "w"))
        with open(f"{F}/.team/team.toml", "a") as f:
            f.write('\n[claude]\npermission_mode = "dontAsk"\nenv_pass = ["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"]\n')
        TEAM = f"{F}/.team/bin/team"
        paths = json.loads(run([sys.executable, f"{F}/.team/bin/team.py", "paths", "--json"], cwd=F,
                               env=TEAM_ENV).stdout)["claude_team_plugin"]
        results["resolver"] = paths
        # 3. doctor
        doc = json.loads(run([TEAM, "doctor", "--json"], cwd=F, env=TEAM_ENV, check=False).stdout)
        results["doctor"] = {c["check"]: [c["level"], c["detail"][:220]] for c in doc["checks"]}
        # 4. staff the supervisor (create's last step on claude) and the seat
        results["staff_supervisor"] = run([TEAM, "staff", "supervisor", "--assignment", "A-001", "--json"], cwd=F,
                                          env=TEAM_ENV).stdout
        a = run([sys.executable, f"{F}/.team/bin/team.py", "assign", "--type", "task", "--seat", "alpha", "--summary",
                 "Onboarding", "--key", "onboard-alpha"], cwd=F, env=TEAM_ENV).stdout.strip().splitlines()[-1]
        results["staff_alpha"] = run([TEAM, "staff", "alpha", "--assignment", a, "--json"], cwd=F, env=TEAM_ENV).stdout
        time.sleep(8)
        st = json.loads(run([TEAM, "status", "--json"], cwd=F, env=TEAM_ENV).stdout)
        results["status"] = {m["member"]: [m["state"], m["job_id"], m["problems"]] for m in st["members"]}
        flags = {}
        for m in st["members"]:
            if m["job_id"]:
                fl = json.load(open(f"{CFG}/jobs/{m['job_id']}/state.json"))["respawnFlags"]
                tr = [x for x in os.listdir(f"{CFG}/projects") if os.path.exists(f"{CFG}/projects/{x}/{m['session_id']}.jsonl")]
                text = open(f"{CFG}/projects/{tr[0]}/{m['session_id']}.jsonl").read() if tr else ""
                flags[m["member"]] = {"plugin_dir": "--plugin-dir" in fl, "agent": fl[fl.index("--agent") + 1] if "--agent" in fl else None,
                                      "roster_hook": f"{PLUGIN}: you are `{m['member']}`" in text}
        results["seats"] = flags
        results["api_streamed"] = sum(1 for r in api.requests if r["stream"])
    finally:
        try:
            if os.path.exists(f"{F}/.team/bin/team"):
                run([f"{F}/.team/bin/team", "down", "--rm", "supervisor", "alpha"], cwd=F, env=TEAM_ENV, check=False)
            rows = json.loads(run([CLAUDE, "agents", "--json", "--all"], check=False).stdout or "[]")
            for r in rows:
                if r.get("kind") == "background" and r.get("id"):
                    run([CLAUDE, "rm", r["id"]], check=False)
            run([CLAUDE, "daemon", "stop", "--any"], check=False)
            results["daemon_after"] = run([CLAUDE, "daemon", "status"], check=False).stdout.strip()[:60]
        finally:
            after = {p: os.stat(p).st_mtime for p in before}
            results["home_untouched"] = after == before
            json.dump({"results": results, "log": log}, open(f"{B}/result.json", "w"), indent=1)
            print(json.dumps(results, indent=1))
            ok = bool(results.get("install", {}).get("enabled") and not results.get("draft_errors")
                      and all(v[0] == "ok" for k, v in results.get("doctor", {}).items() if k.startswith("plugin"))
                      and results.get("seats") and all(not s["plugin_dir"] and s["roster_hook"]
                                                       for s in results["seats"].values())
                      and results["home_untouched"])
            print(f"\n{'PASS' if ok else 'FAIL'}: {B}/result.json")
