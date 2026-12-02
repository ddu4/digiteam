#!/usr/bin/env python3
"""draft.py: the team draft (what the canvas or the ask_user wizard produces) and what it becomes.

A draft is `.team/team.draft.toml`: personal (it holds session and project ids), never committed.
`apply` splits it into `team.toml` (parameters, no ids, shared) and `team.local.json` (ids).

Python 3.11+ (tomllib). The writer below covers exactly the value types a team uses.
"""
import json
import os
import re
import sys
import tomllib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "toolkit", "bin"))
import hostdata as HD  # noqa: E402  (the team's host and Pi paths, shared with the toolkit)

SID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
PREFIX_RE = re.compile(r"^[A-Z]{2,5}$")
ROLES = ("repo", "service", "reviewer", "ops", "access", "presenter")
STAFFING = ("active", "lazy", "dormant")
PROFILES = ("dev", "ops")
SHARING = ("local", "personal", "shared")
LONG_LIVED = {"reviewer", "ops", "access", "presenter"}
# presenter skills are hints: the kickoff says to use the ones the session lists; none is required
PRESENTER_SKILLS = ["html-artifacts", "html-slides", "archify", "docking"]
HEADLINES = {
    "dev": ["feature_delivered", "bug_found", "bug_resolved", "incident_triaged", "incident_mitigated",
            "pr_reviewed"],
    "ops": ["request_fulfilled", "incident_triaged", "incident_mitigated", "maintenance_done",
            "access_granted", "pr_reviewed", "bug_found", "bug_resolved", "expiry_missed"],
}
SEAT_KEYS = ("name", "role", "prefix", "service", "repos", "review_repos", "repo_paths", "skills", "entities",
             "owns", "staffing", "mode", "routed_to", "staff_when", "long_lived", "model")
LOCAL_SEAT_KEYS = ("project_id", "sources", "reuse")
PI_TABLE = ("stall_minutes", "hung_minutes")  # team.toml [pi]: the Pi extension's health thresholds


# ---------- TOML writer ----------
def _str(s):
    s = str(s)
    out = []
    for ch in s:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _key(k):
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else _str(k)


def _val(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return _str(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_val(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_key(k)} = {_val(x)}" for k, x in v.items()) + " }" if v else "{}"
    raise TypeError(f"cannot write {type(v).__name__} to TOML")


def dumps(doc, comments=None):
    """doc: {table: {key: value}} plus optional "seat": [ {...}, ... ] (array of tables).
    comments: {table: "# text"} written above that table."""
    comments = comments or {}
    out = []
    for tname, tval in doc.items():
        if isinstance(tval, list):
            for row in tval:
                if tname in comments and row is tval[0]:
                    out.append(comments[tname])
                out.append(f"[[{tname}]]")
                out += [f"{_key(k)} = {_val(v)}" for k, v in row.items() if v is not None]
                out.append("")
            continue
        if tname in comments:
            out.append(comments[tname])
        out.append(f"[{tname}]")
        out += [f"{_key(k)} = {_val(v)}" for k, v in tval.items() if v is not None]
        out.append("")
    return "\n".join(out)


def loads(text):
    return tomllib.loads(text)


def load(path):
    with open(path, "rb") as f:
        return tomllib.load(f)


# ---------- defaults ----------
def suggest_prefix(name, taken):
    parts = [p for p in name.upper().split("-") if p]
    letters = "".join(parts)
    cands = []
    if len(parts) >= 2:
        ini = "".join(p[0] for p in parts)[:3]
        cands.append((ini + parts[-1][1:])[:3] if len(ini) < 3 else ini)
    cands += [letters[:3], (letters[0] + "".join(c for c in letters[1:] if c not in "AEIOU"))[:3]]
    for c in cands:
        if PREFIX_RE.fullmatch(c) and c not in taken:
            return c
    for c in letters[1:] + "XYZ":
        p = (letters[:2] + c)[:3]
        if PREFIX_RE.fullmatch(p) and p not in taken:
            return p
    for n in range(4, 6):
        p = letters[:n]
        if PREFIX_RE.fullmatch(p) and p not in taken:
            return p
    return None


def default_owns(seat, profile):
    n, role = seat["name"], seat.get("role", "repo")
    if role == "reviewer":
        return [".team/review/**", f".team/seats/{n}/**"]
    owns = [f".team/seats/{n}/**", f".team/cards/{n}.md"]
    if role == "ops":
        owns.append(".team/incidents/**")
    if role == "presenter":
        return [f".team/seats/{n}/**", ".team/out/present/**"]
    if role == "access" and profile == "ops":
        owns += [".team/maintenance.md", ".team/maintenance/**"]
    return owns


def normalize(draft):
    """Fill defaults in place-safe copy; returns a new dict."""
    d = json.loads(json.dumps(draft))
    t = d.setdefault("team", {})
    t["name"] = str(t.get("name", "")).strip()
    folder = t.get("folder") or t.get("context_root") or ""
    folder = os.path.expanduser(str(folder)) if folder else ""
    t["folder"] = os.path.normpath(folder) if os.path.isabs(folder) else folder  # relative: an error in validate
    t.setdefault("profile", "dev")
    t.setdefault("sharing", "personal")
    t.setdefault("git_init", False)
    t["light"] = bool(t.get("light", False))  # demo team: no harvest, one-minute seat onboarding
    app = HD.host(d) == HD.DEFAULT_HOST  # modes and app projects are the Copilot app's
    if app:
        t.setdefault("supervisor_mode", "interactive")
    if t["folder"] and not t.get("worktree_root"):
        import preflight  # a group folder inside a bigger repo puts worktrees under that repo's .worktrees/
        t["worktree_root"] = preflight.default_worktree_root(t["folder"])
    if t["name"] and not t.get("ops_prefix"):
        t["ops_prefix"] = f"{t['name']}-ops-"
    d.setdefault("harvest", {})
    d["contract"] = [{"seats": [str(x).strip() for x in c.get("seats") or []],
                      "shared_commits": int(c.get("shared_commits") or 0),
                      "hints": [str(h) for h in c.get("hints") or []]}
                     for c in d.get("contract") or [] if isinstance(c, dict)]
    seats = d.setdefault("seat", [])
    taken = {s["prefix"] for s in seats if s.get("prefix")}
    for s in seats:
        s["name"] = str(s.get("name", "")).strip()
        s.setdefault("role", "repo")
        s.setdefault("staffing", "active")  # an optional seat the human picked (presenter, ops) starts with the team
        if app:
            s.setdefault("mode", "interactive")
        for k in ("repos", "review_repos", "skills", "entities", "sources"):
            if s.get(k) is None:
                s.pop(k, None)
        if s["role"] == "repo" and not s.get("repos") and s["name"]:
            s["repos"] = [s["name"]]  # a member named after its repo, as the one-page builder creates them
        if s["role"] in ("repo", "service") and "review_repos" not in s and s.get("repos"):
            s["review_repos"] = list(s["repos"])
        if not s.get("prefix") and s["name"]:
            p = suggest_prefix(s["name"], taken)
            if p:
                s["prefix"] = p
                taken.add(p)
        if s["name"] and not any(str(o).startswith(".team/") for o in s.get("owns") or []):
            s["owns"] = list(s.get("owns") or []) + default_owns(s, t["profile"])  # code areas keep the seat's files
        if s["role"] == "presenter" and "skills" not in s:
            s["skills"] = list(PRESENTER_SKILLS)
        if s["role"] in LONG_LIVED:
            s.setdefault("long_lived", True)
    return d


# ---------- validation ----------
def validate(draft):
    """Returns (errors, warnings) for a normalized draft."""
    errs, warns = [], []
    t = draft.get("team") or {}
    if not NAME_RE.fullmatch(t.get("name", "")):
        errs.append("team name must be lowercase kebab-case, 2-41 chars (e.g. payments, search-ops)")
    if not t.get("folder") or not os.path.isabs(t["folder"]):
        errs.append("folder must be an absolute path")
    elif not os.path.isdir(t["folder"]):
        errs.append(f"folder {t['folder']} does not exist")
    if t.get("profile") not in PROFILES:
        errs.append(f"profile must be one of {list(PROFILES)}")
    if t.get("sharing") not in SHARING:
        errs.append(f"sharing must be one of {list(SHARING)}")
    if HD.host_error(draft):
        errs.append(HD.host_error(draft).replace("[team].host", "host"))
    if t.get("context_project_id") is not None and not isinstance(t.get("context_project_id"), str):
        errs.append("context_project_id must be a string")
    seats = draft.get("seat") or []
    if not seats:
        errs.append("a team needs at least one seat")
    names, prefixes, linked = set(), set(), {}
    for i, s in enumerate(seats):
        n = s.get("name", "")
        w = f"seat {n or '#' + str(i + 1)}"
        if not NAME_RE.fullmatch(n):
            errs.append(f"{w}: name must be lowercase kebab-case")
        if n in names:
            errs.append(f"{w}: duplicate seat name")
        if n == "supervisor":
            errs.append(f"{w}: 'supervisor' is reserved")
        names.add(n)
        p = s.get("prefix")
        if not p or not PREFIX_RE.fullmatch(p):
            errs.append(f"{w}: prefix must be 2-5 capital letters")
        elif p in prefixes:
            errs.append(f"{w}: prefix {p} already used")
        prefixes.add(p)
        if s.get("role") not in ROLES:
            errs.append(f"{w}: role must be one of {list(ROLES)}")
        if s.get("staffing") not in STAFFING:
            errs.append(f"{w}: staffing must be one of {list(STAFFING)}")
        if s.get("role") == "repo" and not s.get("repos"):
            errs.append(f"{w}: a repo seat needs at least one repo")
        if s.get("role") == "service" and not (s.get("service") or "").strip():
            warns.append(f"{w}: describe the service (one line) so routing and kickoffs are specific")
        for k in ("repos", "review_repos", "skills", "entities", "sources"):
            v = s.get(k)
            if v is not None and (not isinstance(v, list) or not all(isinstance(x, str) and x for x in v)):
                errs.append(f"{w}: {k} must be a list of strings")
        rp = s.get("repo_paths")
        if rp is not None:
            if not isinstance(rp, dict):
                errs.append(f"{w}: repo_paths must be a table repo = path")
            else:
                for r, path in rp.items():
                    if not os.path.isabs(str(path)):
                        errs.append(f"{w}: repo_paths.{r} must be an absolute path")
                    elif not os.path.isdir(str(path)):
                        warns.append(f"{w}: repo_paths.{r} {path} does not exist on this machine")
        for sid in s.get("sources") or []:
            if not SID_RE.fullmatch(sid):
                errs.append(f"{w}: linked thread '{sid}' is not a full session id")
            linked.setdefault(sid, []).append(n)
        r = s.get("reuse")
        if r:
            if not SID_RE.fullmatch(r):
                errs.append(f"{w}: reuse '{r}' is not a full session id")
            if r in (s.get("sources") or []):
                errs.append(f"{w}: {r[:8]} is both reused as the seat and harvested into it; pick one")
            if s.get("staffing") == "dormant":
                warns.append(f"{w}: dormant seat with a reused session; it will not be staffed")
            if HD.host(draft) == "claude":  # `.team/bin/team staff` always starts a new background session
                errs.append(f"{w}: reuse is not available on Claude Code (a seat is a new background session); link "
                            "that thread instead (sources), and the seat reads it during onboarding")
        if s.get("project_id") is not None and not isinstance(s.get("project_id"), str):
            errs.append(f"{w}: project_id must be a string")
    for s in seats:
        rt = s.get("routed_to")
        if rt and rt not in names:
            errs.append(f"seat {s.get('name')}: routed_to '{rt}' is not a seat")
        if rt and s.get("staffing") != "dormant":
            warns.append(f"seat {s.get('name')}: routed_to only applies while the seat is dormant")
    for sid, owners in linked.items():
        if len(owners) > 1:
            errs.append(f"thread {sid[:8]} is linked to {', '.join(owners)}: link it to one seat; the import routes "
                        "its items to the other seats by entity (give them `entities`)")
    reused = [s.get("reuse") for s in seats if s.get("reuse")]
    if len(reused) != len(set(reused)):
        errs.append("one session cannot become two seats")
    roles = {s.get("role") for s in seats}
    if "reviewer" not in roles:
        warns.append("no reviewer seat: design answers and team PRs go unreviewed")
    if t.get("profile") == "ops" and "access" not in roles:
        warns.append("ops profile without an access seat: secrets and expiry dates have no owner")
    if t.get("profile") == "dev" and "ops" not in roles:
        warns.append("dev profile without an ops seat: incidents go to the repo seats")
    if not any(s.get("staffing") == "active" for s in seats):
        warns.append("no active seat: the supervisor will have nobody to staff right away")
    warns += contract_checks(draft)
    pe, pw = pi_checks(draft)
    return errs + pe, warns + pw


def _control(s):
    """C0, DEL or C1 (0x80-0x9f, e.g. 0x9b, a terminal's CSI) in a string."""
    return any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in s)


def _bad_model(v):
    """A Pi --model value a launch record would refuse (it would read as a flag or a file) or that isn't one word."""
    if not isinstance(v, str):
        return True
    return bool(v) and (v[0] in "-@" or _control(v) or any(c.isspace() for c in v))


def _bad_repo(r):
    """Not a plain relative path inside the context root (absolute, `..`, unnormalized or a control character)."""
    return (not isinstance(r, str) or not r or os.path.isabs(r) or os.path.normpath(r) != r
            or r.split(os.sep)[0] == ".." or _control(r))


def contract_stubs(draft):
    """The draft's contracts (seatmap's proposal: two seats that change together) whose seats are both in the
    draft, as [(file name, contract)]."""
    names = {x.get("name") for x in draft.get("seat") or []}
    out, seen = [], set()
    for c in draft.get("contract") or []:
        pair = frozenset(c["seats"])
        if len(c["seats"]) == 2 and len(pair) == 2 and pair <= names and pair not in seen:  # [a, b] = [b, a]
            seen.add(pair)
            out.append((f"{c['seats'][0]}--{c['seats'][1]}.md", c))
    return out


def contract_checks(draft):
    names = {x.get("name") for x in draft.get("seat") or []}
    warns = []
    for c in draft.get("contract") or []:
        missing = [x for x in c["seats"] if x not in names]
        if len(c["seats"]) != 2 or len(set(c["seats"])) != 2:
            warns.append(f"contract {' / '.join(c['seats']) or '(no seats)'}: needs two different seats; no stub is written")
        elif missing:
            warns.append(f"contract {' / '.join(c['seats'])}: {', '.join(missing)} is not a seat in the draft; "
                         "no stub is written")
    return warns


def pi_checks(draft):
    """(errors, warnings) only a Pi draft gets: Pi --model values, repo paths, the [pi] table, and the Copilot-only
    settings it ignores (they are left out of team.toml and team.local.json). A Copilot draft only hears that a
    pi table is ignored."""
    errs, warns = [], []
    t, seats, table = draft.get("team") or {}, draft.get("seat") or [], draft.get("pi")
    if HD.host(draft) != "pi":
        if table is not None:
            warns.append('the pi table is for a team with host = "pi"; ignored')
        return errs, warns
    for k in ("context_project_id", "supervisor_mode"):
        if t.get(k) not in (None, ""):
            warns.append(f"{k} is a Copilot setting; a Pi team ignores it")
    if t.get("sharing") == "shared":
        warns.append("a shared Pi team can't be joined from another machine yet; personal or local works today")
    models = t.get("models") or {}
    if not isinstance(models, dict):
        errs.append("models must be a table: role = model")
    else:
        errs += [f"models.{k}: {v!r} is not a Pi --model value (one word, not starting with - or @)"
                 for k, v in models.items() if _bad_model(v)]
    for s in seats:
        w = f"seat {s.get('name')}"
        if "model" in s and _bad_model(s["model"]):
            errs.append(f"{w}: model {s['model']!r} is not a Pi --model value (one word, not starting with - or @)")
        for k in ("project_id", "mode"):
            if s.get(k) not in (None, ""):
                warns.append(f"{w}: {k} is a Copilot setting; a Pi team ignores it")
        repos = [r for k in ("repos", "review_repos") if isinstance(s.get(k), list) for r in s[k]]  # else: reported
        errs += [f"{w}: repo {r!r} must be a relative path inside the team's folder"
                 for r in dict.fromkeys(repos) if _bad_repo(r)]  # once each: normalize copies repos to review_repos
    if table is not None:
        if not isinstance(table, dict):
            errs.append("pi must be a table (stall_minutes, hung_minutes)")
        else:
            for k, v in table.items():
                if k not in PI_TABLE:
                    warns.append(f"pi.{k} is not a setting ({', '.join(PI_TABLE)}); ignored")
                elif isinstance(v, bool) or not isinstance(v, int) or v < 1:
                    errs.append(f"pi.{k} must be a positive whole number of minutes")
    return errs, warns


# ---------- split ----------
def to_team_toml(draft, toolkit_version="", capsule_cli=None):
    t = draft["team"]
    profile = t["profile"]
    seats = draft["seat"]
    names = {s["name"] for s in seats}
    shared = t["sharing"] == "shared"
    pi = HD.host(draft) == "pi"
    app = HD.host(draft) == HD.DEFAULT_HOST  # modes are the Copilot app's
    host = HD.host(draft)  # written for every host but the default, so a claude team stays claude
    doc = {"team": {"name": t["name"], **({"host": host} if host != HD.DEFAULT_HOST else {}), "profile": profile,
                    "context_root": t["folder"],
                    "sharing": t["sharing"], "supervisor_mode": t.get("supervisor_mode", "interactive"),
                    **({"light": True} if t.get("light") else {}),
                    "report_max_lines": int(t.get("report_max_lines", 10)), "ops_prefix": t["ops_prefix"],
                    "worktree_root": t["worktree_root"]},
           "protocol": {"core_target_lines": 50, "core_max_lines": 60},
           "metrics": {"headline_types": HEADLINES[profile]},
           "review": {"scope": "review-requested"}}
    if not app:  # modes are Copilot's
        doc["team"].pop("supervisor_mode", None)
    if shared:  # committed: every machine path goes to each person's team.local.json
        del doc["team"]["context_root"], doc["team"]["worktree_root"]
    if t.get("org"):
        doc["review"]["org"] = t["org"]
    access = next((s["name"] for s in seats if s.get("role") == "access"), None)
    routing = {}
    if access:
        routing["kinds"] = {"secret_ref": access}
        if profile == "ops":
            routing["due"] = access
    doc["routing"] = routing
    doc["ops"] = {"secret_helpers": [], "secret_paths": ["token_", "/tokens/"]}
    doc["models"] = {k: v for k, v in (t.get("models") or {}).items() if isinstance(v, str) and v}
    doc["toolkit"] = {"version": toolkit_version or "unknown"}
    if capsule_cli:
        doc["toolkit"]["capsule_cli"] = capsule_cli
    rows = []
    for s in seats:
        row = {k: s[k] for k in SEAT_KEYS if k in s and s[k] not in (None, "", [])
               and not (shared and k == "repo_paths")}
        if row.get("routed_to") not in names:
            row.pop("routed_to", None)
        if not app:
            row.pop("mode", None)
        rows.append(row)
    doc["seat"] = rows
    comments = {
        "team": "# Team parameters. Shared; never put session or project ids here (they live in team.local.json).",
        "routing": "# capsule2kn.py --route: send items by kind / due date to a seat; seat `entities` match tags and words.",
        "ops": "# opsterm.sh gate extras: secret_helpers, helper_mutating_verbs, human_only_helpers, secret_paths, secret_env.",
        "models": "# Model for each new session: [[seat]] model, else [models].<role>, else [models].default, else\n"
                  "# the app's default. Keys: default, supervisor, repo, service, reviewer, ops, access, presenter.\n"
                  "# e.g. repo = \"claude-sonnet-5.5\". `team.py model <seat>` prints the choice.",
        "seat": "# role: repo | service | reviewer | ops | access | presenter. staffing: active (now) | lazy (first assignment) | dormant (listed).\n"
                "# owns: globs anchored at the repo root (`*` within a folder, `**` any depth, `dir/` or `dir` = all of it); `!glob` takes paths back\n"
                "# out and the last match wins, e.g. [\"lib/**\", \"!lib/vendor/\"]. `team.py owner <path>` names the owners.",
    }
    text = "# Generated by /team create. Edit by hand or through the supervisor; `team.py check` validates it.\n\n" \
        + dumps(doc, comments)
    if pi:  # read by the Pi extension with these defaults; `team.py check` validates them
        given = {k: v for k, v in draft["pi"].items() if k in PI_TABLE} if isinstance(draft.get("pi"), dict) else {}
        text += ("\n# Pi health thresholds (stall: an open assignment's seat idle with no report; hung: busy with no\n"
                 "# activity). " + ("Defaults: stall_minutes = 10, hung_minutes = 20.\n" + dumps({"pi": given}) if given
                                   else "Uncomment to change.\n# [pi]\n# stall_minutes = 10\n# hung_minutes = 20\n"))
    return text


def to_local(draft, pi_paths=None):
    """team.local.json for a draft; pi_paths: the `paths` keys to record (Pi's from hostdata.to_record; on claude,
    scaffold.record_paths adds the plugin path)."""
    t = draft["team"]
    seats = draft["seat"]
    no_app = HD.host(draft) != HD.DEFAULT_HOST  # app projects are Copilot's
    out = {"supervisor": None,
            "context_project_id": None if no_app else t.get("context_project_id"),
            "seats": {},
            "projects": {} if no_app else {s["name"]: s["project_id"] for s in seats if s.get("project_id")},
            "sources": {s["name"]: list(s["sources"]) for s in seats if s.get("sources")},
            "reuse": {s["name"]: s["reuse"] for s in seats if s.get("reuse")},
            "harvest": {},
            "ops_auth": {},
            **({"paths": local_paths(t["folder"], t["worktree_root"], seats)} if t["sharing"] == "shared" else {})}
    if pi_paths:
        out.setdefault("paths", {}).update(pi_paths)
    return out


def local_paths(folder, worktree_root, seats):
    """This machine's paths for a shared team (team.local.json `paths`)."""
    return {"context_root": folder, "worktree_root": worktree_root,
            "repo_paths": {s["name"]: dict(s["repo_paths"]) for s in seats if s.get("repo_paths")}}


def draft_toml(draft):
    """The draft itself as TOML (what the canvas Create button writes)."""
    d = json.loads(json.dumps(draft))
    doc = {"team": d.get("team", {}), "harvest": d.get("harvest", {}),
           **({"pi": d["pi"]} if isinstance(d.get("pi"), dict) else {}), "seat": d.get("seat", []),
           **({"contract": d["contract"]} if d.get("contract") else {})}
    return ("# Team draft from /team create. Personal: holds session and project ids; never commit it.\n"
            "# Apply with: /team create (the agent runs `team_cli.py create apply --folder <folder>`).\n\n"
            + dumps(doc))
