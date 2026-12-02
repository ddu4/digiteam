#!/usr/bin/env python3
"""scaffold.py: turn a validated draft into `.team/` (templates + toolkit + git ignore handling).

Templates live in <plugin>/templates/{common,<profile>}/ (profile files win). Two kinds of markers:
  {{#flag}} ... {{/flag}}  kept when flag is on: dev | ops (profile), local | personal (sharing),
                           capsule (installed, Copilot host), presenter (the team has a presenter seat),
                           copilot | pi | claude (the host, team.toml [team] host)
  {{key}}                  filled at creation; kickoff/*.md keep their per-seat keys for `team.py kickoff`
Host vocabulary (HOST_WORDS, filled at creation like any key): a tool named outside a {{#copilot}} block is a key,
so one sentence serves both hosts; {{#copilot}} blocks keep the Copilot wording as written.
The toolkit (<plugin>/toolkit/bin/) is copied as-is; team.toml configures it. A host may add files of its own
(HOST_FILES, from <plugin>/toolkit/<host>/): claude gets the .team/bin/team shim (design §7.1).
Idempotent: existing files are kept unless force=True. dry_run reports without writing.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date, datetime, timezone

import draft as D
import preflight as PF

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
TEMPLATES = os.path.join(PLUGIN, "templates")
TOOLKIT = os.path.join(PLUGIN, "toolkit", "bin")
# .team/bin/<name> -> (<plugin>/toolkit/<host>/<name>, mode); the mode is set here because the toolkit rule
# (.py/.sh executable) would leave an extensionless file 0644
HOST_FILES = {"claude": {"team": 0o755}}
sys.path.insert(0, TOOLKIT)
import hostdata as HD  # noqa: E402
# The Pi names are the host extension's tools (pinned by its contract; renaming one is a contract change).
HOST_WORDS = {
    "copilot": {"send": "send_session_message", "ask": "ask_user", "staff": "create_session",
                "status": "get_sessions_status", "terminal": "the terminal canvas"},
    "pi": {"send": "team_send", "ask": "ask_human", "staff": "team_staff", "status": "team_status",
           "terminal": "a terminal"},
    "claude": {"send": "SendMessage", "ask": "AskUserQuestion", "staff": ".team/bin/team staff",
               "status": ".team/bin/team status", "terminal": "the member's cmux workspace"},
}
BLOCK_RE = re.compile(r"\{\{#(\w+)\}\}(.*?)\{\{/\1\}\}", re.S)
KEY_RE = re.compile(r"\{\{(\w+)\}\}")


def plugin_version():
    try:
        with open(os.path.join(PLUGIN, ".claude-plugin", "plugin.json")) as f:
            return json.load(f).get("version", "unknown")
    except (OSError, ValueError):
        return "unknown"


def render(text, values, flags):
    while True:  # blocks can nest ({{#full}} around {{#ops}}): render until none is left
        new = BLOCK_RE.sub(lambda m: m.group(2) if m.group(1) in flags else "", text)
        if new == text:
            break
        text = new
    return KEY_RE.sub(lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), text)


def roles_block(seats, profile):
    by = {}
    for s in seats:
        by.setdefault(s.get("role", "repo"), []).append(s)

    def names(lst):
        live = [s["name"] for s in lst if s.get("staffing") != "dormant"]
        dormant = [s["name"] for s in lst if s.get("staffing") == "dormant"]
        return ", ".join(live) + (f"; dormant: {', '.join(dormant)}" if dormant else "")

    out = ["- **Supervisor**: top-level session in the context root. Owns intake, `board.md`, `risks.md`, staffing,"
           " outcomes, retros. Routes work; never runs ops commands or edits seat code."]
    if by.get("repo"):
        out.append(f"- **Repo seats** ({names(by['repo'])}): one repo each; own `seats/<seat>/` and"
                   " `cards/<seat>.md`; code only in a worktree, draft PRs.")
    if by.get("service"):
        out.append(f"- **Service seats** ({names(by['service'])}): one service's ops and code context each; own"
                   " `seats/<seat>/` and `cards/<seat>.md`; code only in a worktree, draft PRs.")
    if by.get("access"):
        out.append(f"- **Access** ({names(by['access'])}): privileged access, secrets and expiry dates"
                   + ("; owns `maintenance.md`" if profile == "ops" else "")
                   + ". Other seats route access needs to it as a `request`.")
    if by.get("ops"):
        out.append(f"- **Ops** ({names(by['ops'])}): incident triage through `bin/opsterm.sh`, read-only by default;"
                   " owns `incidents/`. Mitigations are proposed; the human approves.")
    if by.get("reviewer"):
        out.append(f"- **Reviewer** ({names(by['reviewer'])}): read-only on all seat repos; owns `review/`; team"
                   " and outside PRs, design-answer checks, risk re-checks.")
    if by.get("presenter"):
        out.append(f"- **Presenter** ({names(by['presenter'])}): turns team write-ups into HTML pages, slides, diagrams"
                   " and narrated videos; owns `out/present/`; read-only on seat repos; adds no claims of its own."
                   " Every presentation request goes to it; the supervisor never makes one itself.")
    return "\n".join(out)


def template_files(profile):
    """{relpath: abspath}, profile files overriding common ones."""
    files = {}
    for layer in ("common", profile):
        root = os.path.join(TEMPLATES, layer)
        for dp, dn, fn in os.walk(root):
            dn[:] = [d for d in dn if d != "__pycache__"]
            for f in fn:
                if f.startswith(".") or f.endswith(".pyc"):
                    continue
                ab = os.path.join(dp, f)
                files[os.path.relpath(ab, root)] = ab
    return files


def toolkit_files():
    return sorted(f for f in os.listdir(TOOLKIT)
                  if not f.startswith(".") and not f.endswith(".pyc") and os.path.isfile(os.path.join(TOOLKIT, f)))


def host_files(host):
    """[(name, src, mode)]: the host's own files for .team/bin/ (none for copilot and pi)."""
    return [(f, os.path.join(PLUGIN, "toolkit", host, f), mode) for f, mode in sorted(HOST_FILES.get(host, {}).items())]


def claude_dev_plugin(folder):
    """host claude: {"claude_team_plugin": <dir>} when the plugin running create (the one that vendors this core/) isn't
    the copy Claude Code loads as the installed plugin, e.g. a `--plugin-dir` build: without it `.team/bin/team` finds
    no plugin, or another copy, and `staff` exits 4. {} when the installed copy is this one, or no plugin holds core/."""
    root = os.path.dirname(PLUGIN)
    if not os.path.isfile(os.path.join(root, "bin", "team")):
        return {}
    env = {k: v for k, v in os.environ.items() if k != HD.CLAUDE_PLUGIN_ENV}  # a session's env doesn't last
    found = HD.claude_team_plugin({}, env, folder)["root"]
    return {} if found and os.path.realpath(found) == os.path.realpath(root) else {"claude_team_plugin": root}


def record_paths(draft, pi_paths=None):
    """The `paths` keys apply records: Pi's (given), and on claude the plugin running create (claude_dev_plugin)."""
    dev = claude_dev_plugin(draft["team"]["folder"]) if HD.host(draft) == "claude" else {}
    return {**(pi_paths or {}), **dev} or None


def plan(draft, capsule_cli=None, pi_paths=None):
    """Everything apply would write: [(relpath under .team, content|None, src|None, mode)]."""
    t = draft["team"]
    host = HD.host(draft)
    if host in ("pi", "claude"):
        capsule_cli = None  # capsule harvest is Copilot-only in v1
    profile, sharing = t["profile"], t["sharing"]
    seats = draft["seat"]
    values = {"team": t["name"], "context_root": t["folder"], "profile": profile,
              "roles": roles_block(seats, profile), "report_max_lines": t.get("report_max_lines", 10),
              "ops_prefix": t["ops_prefix"], "worktree_root": t["worktree_root"],
              "seat_prefixes": ", ".join(f"{s['name']} {s['prefix']}" for s in seats),
              "date": date.today().isoformat(), "toolkit_version": plugin_version(), **HOST_WORDS.get(host, {})}
    flags = {profile, sharing, host, "light" if t.get("light") else "full"} | ({"capsule"} if capsule_cli else set()) \
        | ({"presenter"} if any(s.get("role") == "presenter" for s in seats) else set())
    out = []
    # kickoffs keep machine paths as placeholders: team.py fills them per machine (team.py paths)
    kick_values = {k: v for k, v in values.items() if k not in ("context_root", "worktree_root")}
    for rel, src in sorted(template_files(profile).items()):
        with open(src) as f:
            text = render(f.read(), kick_values if rel.startswith("kickoff/") else values, flags)
        if not rel.startswith("kickoff/"):
            left = sorted(set(KEY_RE.findall(text)))
            if left:
                raise ValueError(f"template {rel}: unfilled placeholder(s) {left}")
        out.append((rel, text, None, 0o644))
    for f in toolkit_files():
        src = os.path.join(TOOLKIT, f)
        out.append((f"bin/{f}", None, src, 0o755 if f.endswith((".py", ".sh")) else 0o644))
    for f, src, mode in host_files(host):
        out.append((f"bin/{f}", None, src, mode))
    out.append(("team.toml", D.to_team_toml(draft, plugin_version(), capsule_cli), None, 0o644))
    out.append(("team.local.json", json.dumps(stamp_reuse(D.to_local(draft, record_paths(draft, pi_paths)), {}), indent=1)
                + "\n", None, 0o600))
    out.append(("outcomes.jsonl", "", None, 0o644))
    for s in seats:
        if s.get("staffing") != "dormant" or s.get("role") == "reviewer" or s.get("sources"):
            out.append((f"seats/{s['name']}/.keep", "", None, 0o644))
    for d in ("cards", "out/harvest", "metrics"):
        out.append((f"{d}/.keep", "", None, 0o644))
    if not os.path.exists(os.path.join(t["folder"], ".team", "team.toml")):  # a new team only: once there is a
        for name, c in D.contract_stubs(draft):  # team, contracts/ is the supervisor's (renamed, deleted, edited)
            out.append((f"contracts/{name}", contract_stub(c), None, 0o644))
    return out


def contract_stub(c):
    """A `contracts/<a>--<b>.md` stub from the seat proposal; the supervisor fills it in (or deletes it)."""
    a, b = c["seats"]
    why = f"{c['shared_commits']} shared commit(s)" if c.get("shared_commits") else "a design doc names both"
    hints = f"; candidate interfaces: {', '.join(c['hints'])}" if c.get("hints") else ""
    return (f"# Contract: {a} / {b} (stub)\n"
            f"> From /team create's seat proposal: {a} and {b} change together ({why}{hints}). The supervisor fills\n"
            f"> this in and renames it `<provider>--<consumer>.md`, or deletes it if there is no interface here.\n\n"
            "- Interface: (endpoint, event, schema, file or CLI)\n- Owner seat:\n- Consumers:\n- Version: 0.1\n"
            "- Open changes: none\n")


def applied_owners(folder, draft, from_draft=False):
    """{seat: owns} from the team.toml on disk (what apply kept or wrote); from the draft when there is none yet
    or a dry run with --force would replace it. None when team.toml can't be read: `team.py check` says why."""
    p = os.path.join(folder, ".team", "team.toml")
    try:
        seats = (D.load(p) if os.path.exists(p) and not from_draft else D.loads(D.to_team_toml(draft))).get("seat") or []
    except (OSError, ValueError):
        return None
    return {s["name"]: list(s.get("owns") or []) for s in seats if s.get("name")}


def contract_files(folder, draft, dry_run=False):
    d = os.path.join(folder, ".team", "contracts")
    have = {f for f in (os.listdir(d) if os.path.isdir(d) else []) if f.endswith(".md") and f != "README.md"}
    if dry_run and not os.path.exists(os.path.join(folder, ".team", "team.toml")):  # only stubs plan() would write
        have |= {name for name, _ in D.contract_stubs(draft)}
    return sorted(have)


def stamp_reuse(local, existing):
    """reuse_since: when each reused session joined the team (kept across re-applies), so metrics count only
    what it did as a team member, not its earlier life."""
    old = existing.get("reuse_since") or {}
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    local["reuse_since"] = {sid: old.get(sid) or at for sid in (local.get("reuse") or {}).values()}
    return local


def merge_local(existing, new):
    """Keep live ids from an existing team.local.json; take links from the new draft, the Pi paths apply was
    given, and the claude plugin path when none is set (every other `paths` key stays as the person set it)."""
    merged = dict(existing)
    new_pi = {k: v for k, v in (new.get("paths") or {}).items() if k in HD.PATH_KEYS}
    if new_pi:
        merged["paths"] = {**(existing.get("paths") or {}), **new_pi}
    dev = (new.get("paths") or {}).get("claude_team_plugin")
    if dev and not (merged.get("paths") or {}).get("claude_team_plugin"):
        merged["paths"] = {**(merged.get("paths") or {}), "claude_team_plugin": dev}
    for k in ("context_project_id",):
        if new.get(k):
            merged[k] = new[k]
    for k in ("projects", "sources", "reuse"):
        merged[k] = dict(new.get(k) or {})
    for k in ("supervisor", "seats", "harvest", "ops_auth"):
        merged.setdefault(k, new.get(k))
    return stamp_reuse(merged, existing)


def git_commit(folder, msg, paths):
    """Commit exactly `paths` (relative to folder); whatever else the user has staged stays staged."""
    rc, _ = PF.git(folder, "add", "--", *paths)
    if rc:
        return False, "git add failed"
    r = subprocess.run(["git", "-C", folder, "commit", "-q", "-m", msg, "--only", "--", *paths],
                       capture_output=True, text=True)
    return r.returncode == 0, (r.stderr or r.stdout).strip()[:300]


def whitelisted(folder):
    """A folder this builder already put under git: repo root with the whitelist .gitignore."""
    g = PF.git_state(folder)
    return g["is_repo"] and g["is_root"] and "!/.team/" in PF._read(os.path.join(folder, ".gitignore"))


def apply(draft, force=False, dry_run=False, capsule_cli=None, run_tools=True, pi_paths=None):
    """Write `.team/`. Returns a report dict. pi_paths: `paths.pi_*` to record (host = pi)."""
    t = draft["team"]
    folder = t["folder"]
    team = os.path.join(folder, ".team")
    rep = {"folder": folder, "created": [], "kept": [], "overwritten": [], "git": [], "warnings": [], "checks": []}
    items = plan(draft, capsule_cli, pi_paths)
    own_repo = bool(t.get("git_init"))
    if own_repo and whitelisted(folder):
        rep["git"].append("git already initialised here with the whitelist .gitignore")
    elif own_repo:
        if dry_run:
            if PF.git_state(folder)["is_repo"]:
                raise RuntimeError(f"{folder} is already inside a git repo; set git_init = false in the draft")
            rep["git"].append("would run git init and write a whitelist .gitignore")
        else:
            gi = PF.git_init(folder, force=force)
            rep["git"].append(f"git init; whitelist {gi}")
    elif not dry_run:
        p = PF.ignore_team(folder, t["sharing"], HD.host(draft))
        if p:
            rep["git"].append(f"{'excluded .team/' if t['sharing'] == 'personal' else 'excluded personal team files'} in {p}")
    elif PF.git_state(folder)["is_repo"]:
        rep["git"].append(f"would add .team ignore lines ({t['sharing']}) to .git/info/exclude")
    for rel, content, src, mode in items:
        dst = os.path.join(team, rel)
        exists = os.path.exists(dst)
        if rel == "team.local.json" and exists:
            if dry_run:
                rep["kept"].append(rel + " (merged)")
                continue
            with open(dst) as f:
                try:
                    cur = json.load(f)
                except ValueError:
                    cur = {}
            content = json.dumps(merge_local(cur, D.to_local(draft, record_paths(draft, pi_paths))), indent=1) + "\n"
            rep["overwritten"].append(rel + " (merged)")
        elif exists and not force:
            rep["kept"].append(rel)
            continue
        else:
            (rep["overwritten"] if exists else rep["created"]).append(rel)
        if dry_run:
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if src:
            shutil.copyfile(src, dst)
        else:
            tmp = dst + ".tmp"
            with open(tmp, "w") as f:
                f.write(content)
            os.replace(tmp, dst)
        os.chmod(dst, mode)
    rep["owners"] = applied_owners(folder, draft, from_draft=dry_run and force)  # the summary reports these
    if rep["owners"] is None:
        rep["warnings"].append("team.toml can't be read, so owners are unknown: run `team.py check`")
    rep["contracts"] = contract_files(folder, draft, dry_run)
    if dry_run or not run_tools:
        return rep
    py = sys.executable
    board_has_onboarding = False
    try:
        with open(os.path.join(team, "board.md")) as f:
            board_has_onboarding = "| supervisor | Onboarding" in f.read()
    except OSError:
        pass
    if not board_has_onboarding:
        r = subprocess.run([py, os.path.join(team, "bin", "team.py"), "assign", "--type", "task", "--seat", "supervisor",
                            "--summary", "Onboarding: import harvests, staff active seats, check"],
                           capture_output=True, text=True)
        rep["onboarding_assignment"] = r.stdout.strip() if r.returncode == 0 else None
        if r.returncode:
            rep["warnings"].append("could not add the onboarding row: " + r.stderr.strip()[:200])
    else:
        rep["onboarding_assignment"] = "A-001"
    for args in (["team.py", "check"], ["kn.py", "validate"]):
        r = subprocess.run([py, os.path.join(team, "bin", args[0]), *args[1:]], capture_output=True, text=True,
                           cwd=folder)
        rep["checks"].append({"cmd": " ".join(args), "ok": r.returncode == 0,
                              "out": (r.stdout + r.stderr).strip().splitlines()[-3:]})
    if t["sharing"] == "shared":
        rep["git"].append("shared team: nothing committed; the supervisor shares .team/ through a branch and PR")
    elif own_repo or (t["sharing"] == "local" and PF.git_state(folder)["is_repo"]):
        paths = [".gitignore", ".team"] if own_repo else [".team"]
        ok, msg = git_commit(folder, f"team: create {t['name']} ({t['profile']} profile)", paths)
        rep["git"].append("committed .team/" if ok else "nothing new to commit" if "nothing" in msg else f"commit skipped: {msg}")
    return rep
