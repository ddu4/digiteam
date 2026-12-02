#!/usr/bin/env python3
"""team.py: supervisor bookkeeping for a .team/ (standard library only; Python 3.11+).

Every write is atomic (temp file + rename) under a lock, so the supervisor spends one command per
bookkeeping step instead of hand-editing tables. Copied as-is into every team; configured by team.toml.

  team.py assign  --type T --seat S --summary "..." [--links L] [--key K]
                                                                        new board row A-<nnn>; a --key already used
                                                                        prints its row's A-<nnn> instead (retries)
  team.py close   A-<nnn> --status "done: ..." [--links L] [--knowledge "unchanged: <why>"]
                                                                        set an assignment's status; a done
                                                                        seat assignment needs the seat's
                                                                        knowledge.jsonl changed, or --knowledge
  team.py decision --text "..." --why "..." [--by human]                Decisions row
  team.py retro   --after "..." --slowed "..." --wrong "..." --change "..." [--status proposed]
  team.py outcome --json '<obj>'                                        bin/metrics.py add
  team.py risk add --risk "..." --area A --owner O --trigger "..." [--source S]   R-<nnn>
  team.py risk update R-<nnn> --status S
  team.py open incident|request|maintenance --seat S --title "..."      I-/Q-/M-<nnn>.md from TEMPLATE.md
  team.py kickoff <seat|supervisor> [--assignment A-<nnn>]              print the rendered kickoff
        [--split [--json]] [--resume]                                   --split: card (system prompt) and first prompt;
                                                                        --resume: the reseat prompt instead of onboarding
  team.py staff <seat|supervisor> --session <id> [--replace] [--json]  record a session id (Pi: another member's
                                                                        id is refused; changing one needs --replace)
        [--job <8hex> --launched-at <UTC> [--reseat]]                   claude: also the member's job and launch time;
                                                                        --reseat starts a new generation (members.<m>)
  team.py member [<m> | --team] [--set K=V] [--unset K] [--json]        claude: the member records; --set only the
                                                                        cmux ids (cmux_workspace_id, --team group_id)
  team.py trust [--set '<json>'] [--json]                               Pi: the human's project-trust answer
                                                                        (team.local.json pi_trust)
  team.py model <seat|supervisor>                                       the model for a new session of this role
                                                                        ([[seat]] model, [models].<role>/default)
  team.py context [--json]                                              each team session's context size, idle time,
                                                                        prompt-cache state and next cold-call cost
                                                                        (Pi: size only, cache n/a)
  team.py transcript <session-id|file> [--all-branches] [--json]        a session as user/assistant text (read-only;
                                                                        offline harvest of a linked thread)
  team.py link <seat> --session <id> [--session <id> ...]               link existing threads to a seat (harvest them)
  team.py unlink <seat> --session <id>                                  remove a linked thread
  team.py harvest start|status|import [--session S] [--model M]         capsule harvest for linked threads
  team.py status [--json [--all]]                                       board / staffing summary; --json: open board
                                                                        rows as JSON (--all: every row)
  team.py check                                                         protocol line cap, team.toml, board
  team.py paths [--json] [--set K=V] [--unset K]                        this machine's context root, worktree root, repo
                                                                        checkouts; claude: the team plugin, and
                                                                        --set claude_team_plugin=<dir> (a dev checkout)
  team.py worktree A-<nnn> [--repo R] [--seat S]                        create (or find) the task worktree on branch
                                                                        team/A-<nnn>; print its path
  team.py share [--dry-run] [--no-push]                                 shared team: changed shared files -> a branch off the default
  team.py sync [--dry-run]                                              shared team: bring .team/ up to the default branch

Session ids live only in team.local.json (personal). team.toml holds parameters, never ids. In a shared team
(sharing = "shared", committed to the context repo) team.toml holds no machine paths either: each person's
team.local.json `paths` has them, and anything missing is derived from where .team/ is.
"""
import argparse, hashlib, json, os, re, shutil, subprocess, sys, time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

if sys.version_info < (3, 11) and not os.environ.get("TEAM_PY_REEXEC"):
    # an older python3 is first on PATH: rerun under an installed 3.11+ (tomllib) when there is one
    import shutil as _sh
    for _c in ("python3.14", "python3.13", "python3.12", "python3.11", "/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
        _p = _sh.which(_c)
        if _p and subprocess.run([_p, "-c", "import tomllib"], capture_output=True).returncode == 0:
            os.environ["TEAM_PY_REEXEC"] = "1"
            os.execv(_p, [_p, os.path.abspath(__file__), *sys.argv[1:]])
    sys.exit(f"{os.path.basename(__file__)} needs Python 3.11+ (tomllib); this is {sys.version.split()[0]}. "
             "Install one, e.g. brew install python@3.12.")

TEAM = Path(__file__).resolve().parent.parent
ROOT = TEAM.parent
BIN = TEAM / "bin"
BOARD, RISKS, LOCAL, TOML = TEAM / "board.md", TEAM / "risks.md", TEAM / "team.local.json", TEAM / "team.toml"
SID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
KEY_RE = re.compile(r"[A-Za-z0-9._:-]{1,80}")  # assign --key (fullmatch)
ROLES = {"repo", "service", "reviewer", "ops", "access", "presenter"}
STAFFING = {"active", "lazy", "dormant"}
PROFILES = {"dev", "ops"}
WORK = {"incident": ("incidents", "I"), "request": ("requests", "Q"), "maintenance": ("maintenance", "M")}
CACHE_TTL_S = 300                 # fallback when a usage record has no cacheExpiresAt
# Fallback estimates in credits per million tokens; recorded prices take precedence.
CACHE_WRITE_BY_MODEL = {"claude-opus-5.5": 500, "claude-opus-5": 625, "claude-opus-4.8": 625,
                        "claude-sonnet-5.5": 250, "gpt-6.1-sol": 250, "claude-haiku-5.5": 12.5, "gpt-5.6-luna": 25}
KICKOFF_BY_ROLE = {"reviewer": "reviewer.md", "ops": "ops.md", "access": "access.md", "presenter": "presenter.md"}


def die(msg):
    sys.exit(f"team: {msg}")


def cfg():
    import tomllib
    try:
        return tomllib.loads(TOML.read_text())
    except FileNotFoundError:
        die(f"no {TOML}")
    except tomllib.TOMLDecodeError as e:
        die(f"team.toml: {e}")


def seats():
    return {s["name"]: s for s in cfg().get("seat", []) if s.get("name")}


BRANCH_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,60}")  # team.py worktree --branch: team/<slug>


# ---------- owns ----------
def _owns_re(pat):
    """A repo-root-relative glob as a regex: `*` and `?` stay in one directory, `**` spans any depth, a trailing
    `/` (or `/**`) means everything under that folder, and a glob-free path also covers what is under it (`lib`
    = `lib/`). A leading `./` is dropped (seatmap writes `./*` for the root's own files)."""
    while pat.startswith("./"):
        pat = pat[2:]
    pat = pat.lstrip("/")
    if pat.endswith("/"):
        pat += "**"
    elif not any(c in pat for c in "*?"):
        return re.compile(re.escape(pat) + r"(?:/.*)?\Z")
    out, i = "", 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pat.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pat[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pat[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pat[i]), i + 1
    return re.compile(out + r"\Z")


def owns_match(path, patterns):
    """Whether `owns` covers a repo-root-relative path. `!pattern` takes paths back out; the last pattern that
    matches decides (as in .gitignore), so `["lib/**", "!lib/cmux.py"]` owns lib/ except cmux.py.
    Unlike .gitignore: every pattern is anchored at the repo root (`*.md` is the root's files only; `**/*.md`
    is any depth), `[ab]` and `\\!` are literal, and `**` inside a name (`foo**bar`) also crosses folders."""
    path = os.path.normpath(str(path)).replace(os.sep, "/").lstrip("/")
    owned = False
    for p in patterns or []:
        if not isinstance(p, str):
            continue  # `team.py check` reports it
        neg = p.startswith("!")
        body = p[1:] if neg else p
        if body and _owns_re(body).match(path):
            owned = not neg
    return owned


def owners(path, all_seats=None):
    return [n for n, s in (all_seats or seats()).items() if owns_match(path, s.get("owns"))]


def owns_errors(name, patterns):
    errs, positive = [], False
    for p in patterns or []:
        if not isinstance(p, str):
            errs.append(f"seat {name}: owns entry {p!r} must be a string (a glob)")
        elif not p.strip("!"):
            errs.append(f"seat {name}: owns '{p}' is empty")
        elif p.startswith("!") and not positive:
            errs.append(f"seat {name}: owns '{p}' comes before any pattern it could narrow (the last match wins)")
        else:
            positive = positive or not p.startswith("!")
    return errs


def local():
    try:
        return json.loads(LOCAL.read_text())
    except FileNotFoundError:
        return {}
    except ValueError as e:
        die(f"team.local.json: {e}")


_HD = None
NO_HOSTDATA = "bin/hostdata.py is missing: copy the toolkit into .team/bin/ again (this team's host is not copilot)"


class _CopilotOnly:
    """Stands in for bin/hostdata.py in an older or partial toolkit copy: Copilot needs nothing from it,
    any other host stops with a clear message."""

    @staticmethod
    def _host(cfg):
        return ((cfg or {}).get("team") or {}).get("host")

    def host(self, cfg):
        if self._host(cfg) not in (None, "", "copilot"):
            die(NO_HOSTDATA)
        return "copilot"

    def host_error(self, cfg):
        return None if self._host(cfg) in (None, "", "copilot") else NO_HOSTDATA


def hd():
    """bin/hostdata.py next to this file: the team's host (team.toml [team] host) and, for Pi, its paths."""
    global _HD
    if _HD is None:
        if str(BIN) not in sys.path:
            sys.path.insert(0, str(BIN))
        try:
            import hostdata
        except ImportError:
            hostdata = _CopilotOnly()
        _HD = hostdata
    return _HD


def default_worktree_root(root):
    """Next to the context root, or <repo>/.worktrees/team/<group path> for a group folder inside a bigger repo
    (same rule as the plugin's preflight.default_worktree_root)."""
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, cwd=root)
    top = os.path.realpath(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else ""
    real = os.path.realpath(root)
    if not top or top == real or not real.startswith(top + os.sep):
        return root.rstrip("/") + "-worktrees"
    return os.path.join(top, ".worktrees", "team", os.path.relpath(real, top))


def machine():
    """This machine's paths. Precedence: team.local.json `paths`, then team.toml, then derived from where
    .team/ is (context root = its parent; worktrees next to it; a seat's repo = <context root>/<repo> if checked out)."""
    t, mine = cfg().get("team") or {}, local().get("paths") or {}
    root = mine.get("context_root") or t.get("context_root") or str(ROOT)
    wt = mine.get("worktree_root") or t.get("worktree_root") or default_worktree_root(root)
    repo_paths = {}
    for n, s in seats().items():
        rp = dict(s.get("repo_paths") or {})
        rp.update((mine.get("repo_paths") or {}).get(n) or {})
        for r in s.get("repos") or []:
            if r not in rp and os.path.isdir(os.path.join(root, r)):
                rp[r] = os.path.join(root, r)
        repo_paths[n] = rp
    return {"context_root": root, "worktree_root": wt, "repo_paths": repo_paths}


def write_atomic(path, text):
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class Lock:
    """mkdir lock: one bookkeeping writer at a time (board, risks, team.local.json). It holds the owner's
    pid; a lock whose process is gone is taken over. opsterm.sh uses the same lock for team.local.json."""

    def __init__(self, timeout=15):
        self.path, self.timeout = TEAM / ".lock", timeout

    def _owner(self):
        try:
            return int((self.path / "pid").read_text().strip())
        except (OSError, ValueError):
            return None

    def _stale(self):
        try:
            os.kill(int((self.path / "pid").read_text().strip()), 0)
            return False
        except ProcessLookupError:
            return True
        except (OSError, ValueError):
            return False

    def _reclaim(self):
        """Remove a dead owner's lock under a second mkdir guard, re-checking under it (same protocol as
        kn.py and opsterm.sh), so two waiters that saw the same dead pid cannot both take the lock."""
        guard = self.path.with_name(self.path.name + ".reclaim")
        try:
            guard.mkdir()
        except FileExistsError:
            try:
                if time.time() - guard.stat().st_mtime > 10:
                    guard.rmdir()
            except OSError:
                pass
            time.sleep(0.01)
            return
        try:
            if self._stale():
                shutil.rmtree(self.path, ignore_errors=True)
        finally:
            guard.rmdir()

    PARENT_GRACE = 2.0  # the caller may hold it for a moment while this runs; longer means it waits for us

    def __enter__(self):
        end, parent_since = time.time() + self.timeout, None
        while True:
            try:
                self.path.mkdir()
                (self.path / "pid").write_text(str(os.getpid()))
                return self
            except FileExistsError:
                if self._owner() == os.getppid():  # past the grace, waiting would deadlock: the caller waits for us
                    parent_since = parent_since or time.time()
                    if time.time() - parent_since > self.PARENT_GRACE:
                        die(f"{self.path} is held by the process that started this one (pid {os.getppid()}); "
                            "release the team lock before running team.py")
                else:
                    parent_since = None
                if self._stale():
                    self._reclaim()
                else:
                    time.sleep(0.1)
                if time.time() > end and self.path.exists():
                    die(f"locked by another writer ({self.path}); remove it if no team.py is running")

    def __exit__(self, *exc):
        shutil.rmtree(self.path, ignore_errors=True)


# ---------- markdown tables ----------
def cell(s):
    return " ".join(str(s or "").split()).replace("|", "\\|")


def split_row(line):
    parts = re.split(r"(?<!\\)\|", line.strip().strip("|"))
    return [p.strip() for p in parts]


def section(lines, heading):
    """(start, end) line indexes of the body under `## heading` (prefix match)."""
    for i, l in enumerate(lines):
        if l.startswith("## ") and l[3:].strip().lower().startswith(heading.lower()):
            j = i + 1
            while j < len(lines) and not lines[j].startswith("## "):
                j += 1
            return i + 1, j
    die(f"no '## {heading}' section")


def table_rows(lines, heading):
    s, e = section(lines, heading)
    rows = [i for i in range(s, e) if lines[i].startswith("|")]
    if len(rows) < 2:
        die(f"'## {heading}' has no table header")
    return rows


def append_row(path, heading, cells):
    lines = path.read_text().splitlines()
    rows = table_rows(lines, heading)
    lines.insert(rows[-1] + 1, "| " + " | ".join(cell(c) for c in cells) + " |")
    write_atomic(path, "\n".join(lines) + "\n")


def next_id(path, heading, prefix):
    lines = path.read_text().splitlines()
    nums = [int(m.group(1)) for i in table_rows(lines, heading)[2:]
            for m in [re.match(rf"{prefix}-(\d+)$", split_row(lines[i])[0])] if m]
    return f"{prefix}-{(max(nums) + 1 if nums else 1):03d}"


def update_row(path, heading, rid, updates):
    lines = path.read_text().splitlines()
    rows = table_rows(lines, heading)
    head = [h.lower() for h in split_row(lines[rows[0]])]
    for i in rows[2:]:
        c = split_row(lines[i])
        if c[0] == rid:
            for col, val in updates.items():
                if col not in head:
                    die(f"no column '{col}' in '## {heading}'")
                k = head.index(col)
                while len(c) <= k:
                    c.append("")
                c[k] = cell(val)
            lines[i] = "| " + " | ".join(c) + " |"
            write_atomic(path, "\n".join(lines) + "\n")
            return
    die(f"no row '{rid}' in '## {heading}'")


def find_row(path, heading, rid):
    """The row whose first cell is rid, as {header: cell}, or None."""
    lines = path.read_text().splitlines()
    rows = table_rows(lines, heading)
    head = [h.lower() for h in split_row(lines[rows[0]])]
    for i in rows[2:]:
        c = split_row(lines[i])
        if c and c[0] == rid:
            return dict(zip(head, c + [""] * (len(head) - len(c))))
    return None


def get_row(path, heading, rid):
    return find_row(path, heading, rid) or die(f"no row '{rid}' in '## {heading}'")


def kn_state(seat):
    """A seat's knowledge store: None (supervisor or no seat folder), "md-only" (a hand-written knowledge.md,
    not on kn.py), "none" (nothing yet) or a short hash of knowledge.jsonl."""
    d = TEAM / "seats" / seat
    if seat == "supervisor" or not d.is_dir():
        return None
    kj = d / "knowledge.jsonl"
    if kj.exists():
        return hashlib.sha256(kj.read_bytes()).hexdigest()[:16]
    return "md-only" if (d / "knowledge.md").exists() else "none"


MD_ONLY = ("keeps a hand-written knowledge.md (no knowledge.jsonl); move it onto kn.py: "
           "`python3 .team/bin/kn.py import-md --seat {seat}`, then the seat rewrites items tagged import-truncated")


# ---------- board / risks ----------
def cmd_assign(a):
    if a.seat not in seats() and a.seat != "supervisor":
        die(f"unknown seat '{a.seat}' (team.toml)")
    key = getattr(a, "key", None)  # new option: callers that build their own Namespace omit it
    if key is not None and not KEY_RE.fullmatch(key):
        die(f"--key must be 1-80 of A-Z a-z 0-9 . _ : - (got {key!r})")
    with Lock():
        keys = local().get("assign_keys") or {}
        aid = keys.get(key) if key else None
        if aid:  # a retried step (e.g. staffing) gets its first row back instead of a second one
            row = find_row(BOARD, "Assignments", aid)
            if row:
                if row.get("seat") != a.seat:
                    die(f"--key {key} is {aid}, an assignment for {row.get('seat')}, not {a.seat}")
                print(aid)
                return
            # no row (a crash before it, or it was removed): add it again under the id the key reserved
        else:
            aid = next_id(BOARD, "Assignments", "A")
            # a key reserves its id, so no other assignment takes it while its row is missing
            held = [int(m.group(1)) for v in keys.values() for m in [re.fullmatch(r"A-(\d+)", str(v))] if m]
            if held and int(aid[2:]) <= max(held):
                aid = f"A-{max(held) + 1:03d}"
        if key:  # the key goes first: after a crash before the row, the retry finds a key without a row and adds it
            loc = local()
            loc.setdefault("assign_keys", {})[key] = aid
            write_atomic(LOCAL, json.dumps(loc, indent=1) + "\n")
        append_row(BOARD, "Assignments", [aid, a.type, a.seat, a.summary, "open", a.links or ""])
        st = kn_state(a.seat)
        if st is not None:
            # baseline for close: a done assignment should leave the seat's knowledge changed
            loc = local()
            loc.setdefault("kn_at", {})[aid] = st
            write_atomic(LOCAL, json.dumps(loc, indent=1) + "\n")
    print(aid)
    if st == "md-only":
        print(f"warn: {a.seat} " + MD_ONLY.format(seat=a.seat), file=sys.stderr)


def cmd_close(a):
    with Lock():
        row = get_row(BOARD, "Assignments", a.id)
        loc = local()
        base = (loc.get("kn_at") or {}).get(a.id)
        word = (re.match(r"[a-z-]+", a.status.strip().lower()) or [""])[0]
        done = word == "done" and row.get("type") != "fyi"
        final = word in ("done", "cancelled", "canceled", "dropped", "abandoned", "superseded", "closed", "wontfix")
        if done and not a.knowledge:
            seat, st = row.get("seat", ""), kn_state(row.get("seat", ""))
            if st == "md-only" and base is not None:
                die(f"{a.id}: {seat} " + MD_ONLY.format(seat=seat) + ". Or close with --knowledge \"unchanged: <why>\".")
            if st is not None and base is not None and st == base:
                die(f"{a.id}: {seat}'s knowledge has not changed since it was assigned. Ask the seat to record what "
                    "it learned (`kn.py add|update|supersede|retire`, then `render`), or close with "
                    "--knowledge \"unchanged: <why>\" (e.g. a quick query that taught nothing durable).")
        up = {"status": a.status}
        links = [x for x in (a.links or row.get("links", ""), f"kn: {a.knowledge}" if a.knowledge else "") if x]
        if a.links or a.knowledge:
            up["links"] = "; ".join(links)
        update_row(BOARD, "Assignments", a.id, up)
        if final and base is not None:
            loc["kn_at"].pop(a.id, None)
            write_atomic(LOCAL, json.dumps(loc, indent=1) + "\n")
    print(f"{a.id}: {a.status}")


def cmd_decision(a):
    with Lock():
        append_row(BOARD, "Decisions", [date.today().isoformat(), a.text, a.why, a.by])
    print("decision recorded")


def cmd_retro(a):
    with Lock():
        append_row(BOARD, "Retros", [a.after, a.slowed, a.wrong, a.change, a.status])
    print("retro recorded")


def cmd_outcome(a):
    r = subprocess.run([sys.executable, str(BIN / "metrics.py"), "add", "--json", a.json],
                       capture_output=True, text=True)
    sys.stdout.write(r.stdout)
    sys.stderr.write(r.stderr)
    sys.exit(r.returncode)


def cmd_risk(a):
    with Lock():
        if a.action == "add":
            if not (a.risk and a.owner and a.trigger):
                die("risk add needs --risk, --owner and --trigger")
            rid = next_id(RISKS, "Risks", "R")
            append_row(RISKS, "Risks", [rid, a.risk, a.area or "", a.source or date.today().isoformat(),
                                        a.owner, a.status or "open", a.trigger])
            print(rid)
        else:
            if not a.id or not a.status:
                die("risk update needs R-<nnn> and --status")
            update_row(RISKS, "Risks", a.id, {"status": a.status})
            print(f"{a.id}: {a.status}")


def cmd_open(a):
    d, p = WORK[a.kind]
    tdir = TEAM / d
    tpl = tdir / "TEMPLATE.md"
    if not tpl.exists():
        die(f"no {tpl.relative_to(ROOT)} (the {cfg()['team'].get('profile', '?')} profile has no {a.kind}s)")
    if a.seat not in seats():
        die(f"unknown seat '{a.seat}'")
    with Lock():
        nums = [int(m.group(1)) for f in tdir.glob(f"{p}-*.md") for m in [re.match(rf"{p}-(\d+)\.md$", f.name)] if m]
        wid = f"{p}-{(max(nums) + 1 if nums else 1):03d}"
        body = tpl.read_text().splitlines()
        body[0] = f"# {wid}: {a.title}"
        text = "\n".join(body) + "\n"
        write_atomic(tdir / f"{wid}.md", text)
        append_row(BOARD, "Open work files", [wid, a.kind, a.seat, a.title, "open", date.today().isoformat()])
    print(f"{wid} -> {(tdir / f'{wid}.md').relative_to(ROOT)}")


# ---------- kickoff ----------
def fmt(v):
    if v is None or v == "" or v == [] or v == {}:
        return "none"
    if isinstance(v, list):
        return ", ".join(f"`{x}`" for x in v)
    if isinstance(v, dict):
        return ", ".join(f"`{k}` at `{p}`" for k, p in v.items())
    return str(v)


def kickoff_values(name, assignment):
    c = cfg()
    t, loc, m = c.get("team", {}), local(), machine()
    vals = {"team": t.get("name"), "context_root": m["context_root"],
            "profile": t.get("profile", "dev"), "worktree_root": m["worktree_root"],
            "ops_prefix": t.get("ops_prefix") or "team-ops-", "report_max_lines": t.get("report_max_lines", 10),
            "supervisor_session_id": loc.get("supervisor") or "(not recorded yet)",
            "assignment_id": assignment or "A-<nnn>", "prompt_split": PROMPT_SPLIT,
            "prompt_end": PROMPT_END}
    all_seats = seats()
    vals["review_repos"] = sorted({r for s in all_seats.values() for r in s.get("review_repos") or s.get("repos") or []})
    vals["seat_list"] = ", ".join(f"{n} ({s.get('role', 'repo')}, {s.get('staffing', 'active')})"
                                  for n, s in all_seats.items())
    if name != "supervisor":
        s = all_seats.get(name) or die(f"unknown seat '{name}'")
        srcs = (loc.get("sources") or {}).get(name) or []
        hv = loc.get("harvest") or {}
        done = [x for x in srcs if (hv.get(x) or {}).get("state") == "imported"]
        todo = [x for x in srcs if x not in done]
        offline = hd().host(c) in ("pi", "claude")  # no capsule harvest: seats read threads with `team.py transcript`
        # Pi ids are UUIDv7: their first 8 characters are only the minute they started, so Pi kickoffs show them whole;
        # claude shows them whole too, because `team.py transcript` takes a full session id
        cut = (lambda x: x) if offline else (lambda x: x[:8])
        short = lambda xs: ", ".join(f"`{cut(x)}`" for x in xs)
        kj = TEAM / "seats" / name / "knowledge.jsonl"
        have = sum(1 for l in kj.read_text().splitlines() if l.strip()) if kj.exists() else 0
        if not srcs and have:
            note = (f"It already holds {have} item(s) from the team (committed with `.team/`): read your "
                    "`knowledge.md` first and treat it as your starting point.")
        elif not srcs:
            note = "No threads are linked to you; it starts empty."
        elif not todo:
            note = (f"Items harvested from threads {short(done)} are in it as `observed`, with full text in "
                    f"`.team/out/harvest/{name}-*.md`.")
        elif not done and offline:
            note = (f"It starts empty: threads {short(todo)} are linked to you; capsule harvest is Copilot-only "
                    "in v1, so your offline harvest in onboarding (`python3 .team/bin/team.py transcript <id>`) "
                    "is how it fills.")
        elif not done:
            note = (f"It starts empty: threads {short(todo)} are linked to you but no capsule harvest of them "
                    "was imported (capsule is not installed, or the harvest has not finished). Your offline "
                    "harvest in onboarding is how it fills.")
        else:
            note = (f"Items harvested from threads {short(done)} are in it as `observed` (full text in "
                    f"`.team/out/harvest/{name}-*.md`); threads {short(todo)} were not harvested, so your "
                    "offline harvest covers them.")
        if srcs:
            note += " The threads stay as consult-only archives; ask the supervisor before waking one."
        vals.update({"seat": name, "harvest_note": note, "role": s.get("role", "repo"), "service": s.get("service") or name,
                     "repos": s.get("repos"), "repo_paths": m["repo_paths"].get(name), "skills": s.get("skills"),
                     "owns": s.get("owns"), "sources": [cut(x) for x in srcs],
                     "offline_sources": [cut(x) for x in (loc.get("offline_sources") or {}).get(name) or srcs],
                     "review_repos": s.get("review_repos") or vals["review_repos"]})
    return vals


def render_kickoff(name, assignment=None):
    if name == "supervisor":
        tpl = "supervisor.md"
    else:
        s = seats().get(name) or die(f"unknown seat '{name}'")
        tpl = KICKOFF_BY_ROLE.get(s.get("role", "repo"), "seat.md")
    path = TEAM / "kickoff" / tpl
    if not path.exists():
        die(f"no kickoff template {path.relative_to(ROOT)}")
    vals = kickoff_values(name, assignment)
    text = path.read_text()
    missing = sorted({k for k in re.findall(r"\{\{(\w+)\}\}", text) if k not in vals})
    if missing:
        die(f"{path.name}: unknown placeholder(s) {missing}")
    text = re.sub(r"\{\{(\w+)\}\}", lambda m: fmt(vals[m.group(1)]), text)
    if name != "supervisor":  # lets a seat that was handed a command instead of this text notice the mix-up
        text += f"\n(Team home: `{TEAM}`. Rendered by the supervisor; if your cwd's `.team/` differs, use this one.)\n"
    return text


# claude kickoffs mark where the card (identity and rules, appended to the system prompt) ends and the first prompt
# (onboarding) begins with {{prompt_split}} (inside a {{#claude}} block, so other hosts never see it); every prompt the
# team injects starts with a marker line, so the human-input reader can leave it out (design §7.5, §8)
PROMPT_SPLIT = "\x00team-prompt-split\x00"
PROMPT_END = "\x00team-prompt-end\x00"  # {{prompt_end}}: standing rules after the onboarding go back into the card
MARKER = "[team prompt: {kind} {assignment}]"
RESUME = """Resume (assignment {assignment}): you take over the {seat} seat from its earlier session. Your knowledge, card
and the board carry over; the earlier conversation does not.
1. Read `.team/protocol.md`, `.team/seats/{seat}/knowledge.md`, and, if they exist, your card `.team/cards/{seat}.md`
   and the hand-off `.team/out/{assignment}-handoff-{seat}.md`.
2. Run `python3 .team/bin/team.py status` for your open assignments. Don't redo onboarding or a harvest.
3. Report to the supervisor (header `[assignment: {assignment}]`): what you picked up and what is missing. Then wait
   for a protocol envelope.
"""


def kickoff_parts(name, assignment=None, resume=False):
    """(card, prompt, marker): the rendered kickoff split at {{prompt_split}}. A template without the split (other hosts)
    is all prompt. resume: the prompt is the resume steps instead of onboarding. The marker is set on claude only."""
    if resume and name == "supervisor":
        die("kickoff --resume is for a seat (a reseat replaces a seat's session); not for the supervisor")
    text = render_kickoff(name, assignment)
    card, sep, prompt = text.partition(PROMPT_SPLIT)
    if not sep:  # no split (another host, or a claude team scaffolded before it): all prompt
        if resume:
            die("kickoff --resume needs a kickoff template with a card/prompt split ({{prompt_split}}, a claude team's); "
                f"{TEAM / 'kickoff'} has none")
        card, prompt = "", text.replace(PROMPT_END + "\n", "").replace(PROMPT_END, "")
    prompt, end, standing = prompt.partition(PROMPT_END)
    if end:  # rules that must survive compaction belong to the card, after the identity
        card = card.rstrip("\n") + "\n\n" + standing.lstrip("\n")
    footer = ""
    if sep and name != "supervisor" and prompt.endswith(")\n") and "\n(Team home: `" in prompt:
        prompt, _, rest = prompt.rpartition("\n(Team home: `")
        footer = "\n(Team home: `" + rest  # the footer names the team home: it belongs with the identity
        prompt += "\n"
    card = card.rstrip("\n") + "\n" + footer if card or footer else ""
    for mark in (PROMPT_SPLIT, PROMPT_END):  # a template with a second mark: never hand NULs to runtime's argv
        card, prompt = card.replace(mark, ""), prompt.replace(mark, "")
    if resume:
        prompt = RESUME.format(assignment=assignment or "A-<nnn>", seat=name)
    marker = None
    if hd().host(cfg()) == "claude":
        marker = MARKER.format(kind="resume" if resume else "kickoff", assignment=assignment or "A-<nnn>")
        prompt = marker + "\n" + prompt.lstrip("\n")
    return card, prompt, marker


def cmd_kickoff(a):
    if a.json and not a.split:
        die("kickoff --json needs --split")
    if a.split:
        card, prompt, marker = kickoff_parts(a.name, a.assignment, a.resume)
        if a.json:
            print(json.dumps({"card": card, "prompt": prompt, "marker": marker}))
        else:
            sys.stdout.write(card + "\n" + prompt)
        return
    if a.resume or hd().host(cfg()) == "claude":
        card, prompt, _ = kickoff_parts(a.name, a.assignment, a.resume)
        prompt_first, _, rest = prompt.partition("\n")  # the marker line stays first: the reader keys on it
        sys.stdout.write((prompt_first + "\n" if prompt.startswith("[team prompt:") else "")
                         + card + ("\n" if card else "")
                         + (rest if prompt.startswith("[team prompt:") else prompt))
        return
    text = render_kickoff(a.name, a.assignment)
    for mark in (PROMPT_SPLIT, PROMPT_END):
        text = text.replace(mark + "\n", "").replace(mark, "")
    sys.stdout.write(text)


MODEL_KEYS = {"default", "supervisor", "repo", "service", "reviewer", "ops", "access", "presenter"}


def seat_model(name):
    """The model a new session for this role should use; "" = the app's default."""
    models = cfg().get("models") or {}
    if name == "supervisor":
        return models.get("supervisor") or models.get("default") or ""
    s = seats().get(name) or die(f"unknown seat '{name}'")
    return s.get("model") or models.get(s.get("role", "repo")) or models.get("default") or ""


def cmd_model(a):
    print(seat_model(a.name))


def session_context(sid, state_dir=None):
    """{tokens, at} of a session's last model call (input tokens, cache reads included: the context it sent),
    read from the tail of session-state/<id>/events.jsonl. None when unknown."""
    root = state_dir or os.environ.get("TEAM_SESSION_STATE") or Path.home() / ".copilot" / "session-state"
    p = Path(root) / sid / "events.jsonl"
    try:
        f = open(p, "rb")
    except FileNotFoundError:
        return None
    except OSError as e:
        print(f"warn: could not read context for {sid[:8]}: {e}", file=sys.stderr)
        return None
    with f:
        f.seek(0, os.SEEK_END)
        size = end = f.tell()
        tail = b""
        while end > 0:
            start = max(0, end - (1 << 20))
            f.seek(start)
            tail = f.read(end - start) + tail
            end = start
            lines = tail.split(b"\n")
            if end > 0:
                tail, lines = lines[0], lines[1:]  # the first piece may be a partial line
            for line in reversed(lines):
                if b'"session.usage_record"' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(e, dict) or e.get("type") != "session.usage_record":
                    continue
                data = e.get("data")
                u = data.get("usage") if isinstance(data, dict) else None
                if isinstance(u, dict) and type(u.get("inputTokens")) is int and u["inputTokens"] >= 0:
                    usage = u.get("copilotUsage")
                    details = usage.get("tokenDetails") if isinstance(usage, dict) else None
                    rate = next((d["costPerBatch"] / d["batchSize"] for d in
                                 (details if isinstance(details, list) else [])
                                 if isinstance(d, dict) and d.get("tokenType") == "cache_write"
                                 and isinstance(d.get("batchSize"), (int, float)) and d["batchSize"] > 0
                                 and isinstance(d.get("costPerBatch"), (int, float)) and d["costPerBatch"] >= 0), None)
                    model = u.get("model") if isinstance(u.get("model"), str) else None
                    return {"tokens": u["inputTokens"], "at": e.get("timestamp"), "model": model,
                            "cache_expires_at": u.get("cacheExpiresAt"),
                            "write_per_m": rate * 1e6 / 1e9 if rate is not None else
                            CACHE_WRITE_BY_MODEL.get(model)}
            if end > 0 and size - end > (8 << 20):
                return None  # no usage record in the last ~8 MB
    return None


def now_utc():
    t = os.environ.get("TEAM_NOW")
    if t:
        return _ts(t) or die("TEAM_NOW must be an ISO timestamp")
    return datetime.now(timezone.utc)


def _ts(s):
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def cache_state(ctx, now=None):
    """Estimate idle time, cache state and cache-rewrite credits from the latest recorded call."""
    now = now or now_utc()
    last = _ts(ctx.get("at"))
    exp = _ts(ctx.get("cache_expires_at")) or (last + timedelta(seconds=CACHE_TTL_S) if last else None)
    ctx["idle_min"] = round((now - last).total_seconds() / 60) if last else None
    ctx["warm"] = now < exp if exp else None
    rate = ctx.get("write_per_m")
    ctx["cold_call_credits"] = round(ctx["tokens"] * rate / 1e6) if rate is not None else None
    return ctx


def team_session_ids(loc=None):
    loc = loc if loc is not None else local()
    out = {}
    if loc.get("supervisor"):
        out["supervisor"] = loc["supervisor"]
    for n, sid in (loc.get("seats") or {}).items():
        if isinstance(sid, str) and sid:
            out[n] = sid
    return out


def cmd_context(a):
    """Monitoring only: how big each team session's context is and what its next call costs. A cold session (prompt
    cache expired, about 5 minutes after its last call) rewrites its whole context on the next call."""
    if hd().host(cfg()) == "pi":
        return cmd_context_pi(a)
    if hd().host(cfg()) == "claude":
        return cmd_context_claude(a)
    rows, now = [], now_utc()
    for name, sid in team_session_ids().items():
        ctx = session_context(sid)
        if ctx:
            cache_state(ctx, now)
        rows.append({"name": name, "session": sid, "tokens": ctx["tokens"] if ctx else None,
                     "at": ctx["at"] if ctx else None, "idle_min": ctx["idle_min"] if ctx else None,
                     "warm": ctx["warm"] if ctx else None,
                     "cold_call_credits": ctx["cold_call_credits"] if ctx else None,
                     "model": ctx.get("model") if ctx else None})
    if a.json:
        print(json.dumps({"sessions": rows}, indent=1))
        return
    for r in sorted(rows, key=lambda r: -(r["tokens"] or 0)):
        if r["tokens"] is None:
            print(f"  {r['name']:<22} {r['session'][:8]}  unknown")
            continue
        idle = f"idle {r['idle_min']}m" if r["idle_min"] is not None else "idle ?"
        cost = f"~{r['cold_call_credits']} credits" if r["cold_call_credits"] is not None else "unknown cost"
        state = "warm" if r["warm"] else ("cache unknown" if r["warm"] is None else f"cold, next call {cost}")
        print(f"  {r['name']:<22} {r['session'][:8]}  {r['tokens'] // 1000:>4}k  {idle:<10} {state}"
              f"{'  ' + r['model'] if r['model'] else ''}")


PI_CONTEXT_NOTE = ("size only, cache n/a: Pi's usage-only context size (the last answer's tokens; unknown after a "
                   "compaction or a context edit until the next answer); no prompt-cache estimate on Pi")


def cmd_context_pi(a):
    """cmd_context for Pi teams: each member's context size from its session file (contract ext--core §1.4)."""
    p, rows, now = hd().pi_paths(local=local()), [], now_utc()
    for name, sid in team_session_ids().items():
        f = hd().pi_member_file(p, sid)
        ctx = hd().pi_context(hd().pi_read(f)[1]) if f else {"tokens": None, "at": None, "model": None}
        last = _ts(ctx["at"]) if ctx["at"] else None
        rows.append({"name": name, "session": sid, "tokens": ctx["tokens"], "at": ctx["at"],
                     "idle_min": round((now - last).total_seconds() / 60) if last else None, "warm": None,
                     "cold_call_credits": None, "model": ctx["model"], "file": f})
    if a.json:
        print(json.dumps({"sessions": rows, "note": PI_CONTEXT_NOTE}, indent=1))
        return
    for r in sorted(rows, key=lambda r: -(r["tokens"] or 0)):
        if r["tokens"] is None:
            why = "no session file yet" if not r["file"] else "no answer yet, or none since a compaction or context edit"
            print(f"  {r['name']:<22} {r['session'][:8]}  unknown ({why})")
            continue
        idle = f"idle {r['idle_min']}m" if r["idle_min"] is not None else "idle ?"
        print(f"  {r['name']:<22} {r['session'][:8]}  {r['tokens'] // 1000:>4}k  {idle:<10}"
              f"{'  ' + r['model'] if r['model'] else ''}")
    print(PI_CONTEXT_NOTE)


CLAUDE_CONTEXT_NOTE = ("Claude Code: the size is the last answer's context (or the last compaction's); the cache stays "
                       "warm about 5 minutes after it, and a cold call writes the whole context again (counted in tokens)")


def cmd_context_claude(a):
    """cmd_context for claude teams: each member's context size, idle time, cache state and compactions, from its
    transcript (design §8)."""
    rows, now = [], now_utc()
    for name, sid in team_session_ids().items():
        f = hd().claude_find_file(sid)
        ctx = hd().claude_context(hd().claude_read(f)) if f else {"tokens": None, "at": None, "model": None, "compactions": 0}
        last = _ts(ctx["at"]) if ctx["at"] else None
        warm = (now - last).total_seconds() <= hd().CLAUDE_CACHE_TTL_S if last else None
        rows.append({"name": name, "session": sid, "tokens": ctx["tokens"], "at": ctx["at"],
                     "idle_min": round((now - last).total_seconds() / 60) if last else None, "warm": warm,
                     "cold_call_tokens": ctx["tokens"] if warm is False else None, "compactions": ctx["compactions"],
                     "model": ctx["model"], "file": f})
    if a.json:
        print(json.dumps({"sessions": rows, "note": CLAUDE_CONTEXT_NOTE}, indent=1))
        return
    for r in sorted(rows, key=lambda r: -(r["tokens"] or 0)):
        if r["tokens"] is None:
            print(f"  {r['name']:<22} {r['session'][:8]}  unknown ({'no transcript yet' if not r['file'] else 'no answer yet'})")
            continue
        state = "warm" if r["warm"] else f"cold, next call writes ~{r['tokens'] // 1000}k tokens"
        print(f"  {r['name']:<22} {r['session'][:8]}  {r['tokens'] // 1000:>4}k  idle {r['idle_min']}m  {state}"
              f"  {r['compactions']} compaction(s){'  ' + r['model'] if r['model'] else ''}")
    print(CLAUDE_CONTEXT_NOTE)


def copilot_turns(path):
    """[{role, text, at}] from a Copilot session's events.jsonl: user and assistant messages; a message another
    session sent (a cross-session message, or one with an agent source) is role "team"."""
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"user.message"' not in line and '"assistant.message"' not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            d = e.get("data") if isinstance(e, dict) and isinstance(e.get("data"), dict) else {}
            if e.get("type") == "assistant.message":
                role = "assistant"
            elif e.get("type") == "user.message":
                role = "team" if d.get("source") or "cross_session_message" in (d.get("transformedContent") or "") \
                    else "user"
            else:
                continue
            out.append({"role": role, "text": str(d.get("content") or ""), "at": e.get("timestamp")})
    return out


def cmd_transcript(a):
    """A session as user/assistant text, for a seat's offline harvest of a linked thread. Read-only: a Pi file is
    read as text (never through Pi), a torn last line is skipped. A file path works for any host."""
    host = hd().host(cfg())
    pi = host == "pi"
    path = Path(a.session).expanduser()
    if not path.is_file():
        if not SID_RE.match(a.session):
            die(f"transcript: {a.session} is neither a file nor a session id")
        if pi:
            path = hd().pi_find_file(hd().pi_paths(local=local()), a.session)
            path = Path(path) if path else die(f"transcript: no Pi session {a.session} on this machine "
                                                 "(team.py paths shows where it looks)")
        elif host == "claude":
            path = hd().claude_find_file(a.session)
            path = Path(path) if path else die(f"transcript: no Claude Code session {a.session} on this machine "
                                                 f"(looked in {hd().claude_projects_dir()})")
        else:
            root = Path(os.environ.get("TEAM_SESSION_STATE") or Path.home() / ".copilot" / "session-state")
            path = root / a.session / "events.jsonl"
            if not path.is_file():
                die(f"transcript: no {path}")
    try:
        with open(path, "rb") as f:
            first = f.readline().decode("utf-8", errors="replace").lstrip("\ufeff")
        try:
            kind = json.loads(first).get("type")
        except (ValueError, AttributeError):
            kind = None
        is_pi = kind == "session"
        # a Claude Code entry's type is a plain word (user, summary, permission-mode…); a Copilot event's is dotted
        claude = isinstance(kind, str) and not is_pi and "." not in kind and path.name != "events.jsonl"
        if claude and hasattr(hd(), "claude_read"):  # a Claude Code transcript
            entries = hd().claude_read(path)
            meta = {"id": path.stem, "name": hd().claude_name(entries), "host": "claude",
                    "cwd": next((e.get("cwd") for e in entries if isinstance(e.get("cwd"), str)), None)}
            turns = hd().claude_turns(entries)
        elif is_pi:
            header, entries = hd().pi_read(path)
            if header is None:  # Pi writes a new file line by line: the header may not be complete yet
                die(f"transcript: {path} has no complete Pi session header yet")
            meta = {"id": header.get("id"), "name": hd().pi_name(entries), "cwd": header.get("cwd"), "host": "pi"}
            turns = hd().pi_turns(entries, a.all_branches)
        else:
            meta = {"id": path.parent.name, "name": None, "cwd": None, "host": "copilot"}
            turns = copilot_turns(path)
    except OSError as e:
        die(f"transcript: {e}")
    if a.json:
        print(json.dumps({**meta, "file": str(path), "turns": turns}, indent=1, ensure_ascii=False))
        return
    print(f"# {meta['id']}" + (f" · {meta['name']}" if meta["name"] else "") + (f" · cwd {meta['cwd']}" if meta["cwd"] else "")
          + f" · {path}" + (" · all branches" if a.all_branches else ""))
    for t in turns:
        print(f"\n[{(t.get('at') or '')[:16].replace('T', ' ')}] {t['role']}")
        print("\n".join("  " + l for l in (t["text"] or "").splitlines()) or "  (empty)")


def cmd_context_project(a):
    with Lock():
        loc = local()
        loc["context_project_id"] = a.project_id
        write_atomic(LOCAL, json.dumps(loc, indent=1) + "\n")
    print(f"context project -> {a.project_id}")


def cmd_staff(a):
    if not SID_RE.fullmatch(a.session):  # fullmatch: an id with a trailing newline must not pass the guards below
        die("--session must be a full session id")
    host = hd().host(cfg())
    pi, claude = host == "pi", host == "claude"
    job, launched, reseat = getattr(a, "job", None), getattr(a, "launched_at", None), getattr(a, "reseat", False)
    if not claude and (job is not None or launched is not None or reseat):
        die('--job, --launched-at and --reseat are for a team with host = "claude"')
    if claude:
        if job is not None and not JOB_RE.fullmatch(job):
            die("--job must be the 8 hex digits of a `claude agents --json --all` row's id")
        if launched is not None and not stamp_ok(launched):
            die("--launched-at must be a UTC time like 2026-11-27T21:40:00Z")
        if reseat and getattr(a, "replace", False):
            die("pass --replace (a repair: same generation) or --reseat (a new generation), not both")
        if reseat and (job is None or launched is None):
            die("--reseat needs --job and --launched-at of the new job")
    with Lock():
        loc = local()
        linked = next((s for s, ids in (loc.get("sources") or {}).items() if a.session in ids), None)
        if linked:
            die(f"{a.session[:8]} is linked to {linked} as a thread to harvest; `team.py unlink {linked} "
                f"--session {a.session}` first if it should become a team session")
        if a.name != "supervisor" and a.name not in seats():
            die(f"unknown seat '{a.name}'")
        previous = loc.get("supervisor") if a.name == "supervisor" else (loc.get("seats") or {}).get(a.name)
        if pi:  # a Pi member's session id names its session file: never two members on one file, never a silent swap
            reused = next((s for s, sid in (loc.get("reuse") or {}).items() if sid == a.session), None)
            if reused:
                die(f"{a.session} is the original thread {reused!r} reuses; staff the member with the id of its "
                    "fork (the original thread is never a member's file)")
            held = {"supervisor": loc.get("supervisor"), **(loc.get("seats") or {})}
            other = next((m for m, sid in held.items() if sid == a.session and m != a.name), None)
            if other:
                die(f"{a.session} is already the session of {other!r}; two members can't share one session file")
            if previous and previous != a.session and not getattr(a, "replace", False):
                die(f"{a.name} already has session {previous!r}; pass --replace to staff it with {a.session} "
                    "(the old session file stays as it is)")
        record = staff_claude(loc, a.name, a.session, previous, job, launched, reseat,
                              getattr(a, "replace", False)) if claude else None
        if a.name == "supervisor":
            loc["supervisor"] = a.session
        else:
            loc.setdefault("seats", {})[a.name] = a.session
        write_atomic(LOCAL, json.dumps(loc, indent=1) + "\n")
    if getattr(a, "json", False):
        print(json.dumps({"member": a.name, "session": a.session, "previous": previous, "changed": previous != a.session,
                          **({"record": record} if claude else {})}))
    else:
        print(f"{a.name} -> {a.session}" + (f" (job {record['job_id']}, generation {record['generation']})"
                                            if claude and record.get("job_id") else ""))


# ---------- claude members (team.local.json members.<m>; design §5) ----------
JOB_RE = re.compile(r"[0-9a-f]{8}")
STAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")  # C0, DEL and C1
ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
UUID_ANY = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")  # cmux's UUIDs
MEMBER_KEYS = ("name", "session_id", "job_id", "launched_at", "generation", "previous_sessions", "cmux_workspace_id")
SET_BY = {"session_id": "team.py staff --session", "job_id": "team.py staff --job",
          "launched_at": "team.py staff --launched-at", "generation": "team.py staff --reseat",
          "previous_sessions": "team.py staff --reseat|--replace", "name": "core (derived at the first staff)"}


def stamp_ok(v):
    return isinstance(v, str) and bool(STAMP_RE.fullmatch(v)) and _ts(v) is not None


def stamp_now():
    return now_utc().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mirror_session(loc, m):
    return loc.get("supervisor") if m == "supervisor" else (loc.get("seats") or {}).get(m)


def members_of(loc):
    """team.local.json members, or a clean stop when a hand edit broke its shape (`team.py check` names it too)."""
    members = loc.get("members")
    if members is None:
        return {}
    if not isinstance(members, dict):
        die("team.local.json members must be an object; fix it by hand (see `team.py check`)")
    for n, r in members.items():
        if not isinstance(r, dict):
            die(f"team.local.json members.{n} must be an object; fix it by hand (see `team.py check`)")
        if not isinstance(r.get("previous_sessions", []), list):
            die(f"team.local.json members.{n}.previous_sessions must be a list; fix it by hand (see `team.py check`)")
    return members


def sessions_of(rec):
    """A record's session ids: the current one and every earlier generation's."""
    prev = rec.get("previous_sessions") if isinstance(rec.get("previous_sessions"), list) else []
    return [x for x in [rec.get("session_id"), *(p.get("session_id") for p in prev if isinstance(p, dict))] if x]


def staff_claude(loc, m, sid, previous, job, launched, reseat, replace):
    """Record a claude member's ids in loc (under the caller's lock); returns the member view."""
    members = members_of(loc)
    loc["members"] = members
    rec = dict(members.get(m) or {})
    others = {n: r for n, r in members.items() if n != m}
    for n in ["supervisor", *seats()]:  # a mirror without a record still holds its session
        if n != m and n not in others and isinstance(mirror_session(loc, n), str):
            others[n] = {"session_id": mirror_session(loc, n)}
    for n, r in others.items():
        if sid in sessions_of(r):
            die(f"{sid} is already a session of {n!r}; two members can't share one session")
        if job is not None and job == r.get("job_id"):
            die(f"job {job} is already the job of {n!r}; two members can't share one job")
    current = rec.get("session_id") or (previous if isinstance(previous, str) else None)
    gen = rec.get("generation") if isinstance(rec.get("generation"), int) and rec.get("generation") >= 1 else 1
    back = next((p for p in rec.get("previous_sessions") or [] if isinstance(p, dict) and p.get("session_id") == sid), None)
    if back and not (replace and back.get("replaced") and back.get("generation") == gen):
        die(f"{sid} is an earlier generation of {m!r}; a reseat needs a new session")
    if back:  # a repair back to the session an earlier repair replaced: it is current again, not previous
        rec["previous_sessions"] = [p for p in rec["previous_sessions"] if p is not back]
    if reseat and not current:
        die(f"{m} has no session to reseat; staff it first")
    if current and current != sid and not (replace or reseat):
        die(f"{m} already has session {current!r}; pass --reseat (a new generation) or --replace (a repair) "
            f"to staff it with {sid}")
    if reseat and current == sid:
        die(f"{m} already has session {sid}; a reseat needs the new job's session")
    if not rec.get("name"):
        rec["name"] = hd().claude_member_name((cfg().get("team") or {}).get("name"), m)
    if reseat:
        rec["previous_sessions"] = [*(rec.get("previous_sessions") or []),
                                    {"session_id": current, "generation": gen, "until": stamp_now()}]
        gen += 1
    if current and current != sid and not reseat:  # --replace: a repair (adopt a copy), generation stays
        # the replaced session did this member's work, and the copy holds only copies of it: keep it for metrics
        rec["previous_sessions"] = [*(rec.get("previous_sessions") or []),
                                    {"session_id": current, "generation": gen, "until": stamp_now(), "replaced": True}]
        rec.pop("job_id", None)
        rec.pop("launched_at", None)
    rec.update(session_id=sid, generation=gen)
    if job is not None:
        rec["job_id"] = job
    if launched is not None:
        rec["launched_at"] = launched
    members[m] = {k: rec[k] for k in MEMBER_KEYS if k in rec}
    return member_view(loc, m)


def member_view(loc, m):
    """members.<m> as runtime and cmux read it: every key present, synthesized from the seats/supervisor mirror for
    a member recorded before `members` existed, with in_team (false once the seat left team.toml)."""
    rec = dict(members_of(loc).get(m) or {})
    sid = mirror_session(loc, m)
    if not rec and isinstance(sid, str) and sid:
        rec = {"session_id": sid, "generation": 1}
    out = {"name": rec.get("name") or hd().claude_member_name((cfg().get("team") or {}).get("name"), m),
           "session_id": rec.get("session_id"), "job_id": rec.get("job_id"), "launched_at": rec.get("launched_at"),
           "generation": rec.get("generation"), "previous_sessions": list(rec.get("previous_sessions") or []),
           "cmux_workspace_id": rec.get("cmux_workspace_id"), "in_team": m == "supervisor" or m in seats()}
    return out


def member_problems(loc):
    """(errors, warnings) for a claude team's members (team.py check)."""
    errs, warns = [], []
    members = loc.get("members")
    if members is not None and not isinstance(members, dict):
        return ["team.local.json members must be an object"], []
    members = members or {}
    for n in sorted({"supervisor", *seats(), *members}):
        rec, sid = members.get(n), mirror_session(loc, n)
        if isinstance(sid, list):
            errs.append(f"team.local.json {'supervisor' if n == 'supervisor' else 'seats.' + n}: a claude member has "
                        "one session id, not a list")
            continue
        if rec is None:
            if sid:
                warns.append(f"team.local.json members.{n} is missing (seats mirror only); the next `team.py staff` "
                             "records it")
            continue
        if not isinstance(rec, dict):
            errs.append(f"team.local.json members.{n} must be an object")
            continue
        if rec.get("session_id") != sid:
            errs.append(f"team.local.json members.{n}.session_id {rec.get('session_id')!r} doesn't match the mirror "
                        f"{sid!r}")
        for k, ok in (("session_id", lambda v: isinstance(v, str) and SID_RE.fullmatch(v)),
                      ("job_id", lambda v: isinstance(v, str) and JOB_RE.fullmatch(v)),
                      ("launched_at", stamp_ok),
                      ("generation", lambda v: type(v) is int and v >= 1),
                      ("cmux_workspace_id", lambda v: isinstance(v, str) and UUID_ANY.fullmatch(v))):
            if k in rec and rec[k] is not None and not ok(rec[k]):
                errs.append(f"team.local.json members.{n}.{k}: {rec[k]!r} is not valid")
        unknown = sorted(set(rec) - set(MEMBER_KEYS))
        if unknown:
            errs.append(f"team.local.json members.{n}: unknown key(s) {unknown}")
        prev = rec.get("previous_sessions", [])
        if not isinstance(prev, list) or not all(
                isinstance(p, dict) and isinstance(p.get("session_id"), str) and SID_RE.fullmatch(p["session_id"])
                and type(p.get("generation")) is int and p["generation"] >= 1 and stamp_ok(p.get("until"))
                for p in prev):
            errs.append(f"team.local.json members.{n}.previous_sessions must be a list of "
                        "{session_id, generation, until[, replaced]}")
    seen = {}
    for n, r in members.items():
        for v in dict.fromkeys(sessions_of(r) if isinstance(r, dict) else []):
            if v in seen and seen[v] != n:
                errs.append(f"team.local.json members {seen[v]!r} and {n!r} share session {v}")
            seen.setdefault(v, n)
    seen = {}
    for n, r in members.items():
        v = r.get("job_id") if isinstance(r, dict) else None
        if v:
            if v in seen:
                errs.append(f"team.local.json members {seen[v]!r} and {n!r} share job_id {v}")
            seen[v] = n
    g = (loc.get("cmux") or {}).get("group_id") if isinstance(loc.get("cmux"), dict) else None
    if g is not None and not (isinstance(g, str) and UUID_ANY.fullmatch(g)):
        errs.append(f"team.local.json cmux.group_id: {g!r} is not a UUID")
    return errs, warns


def _kv(spec):
    k, sep, v = spec.partition("=")
    if not sep or not k:
        die(f"--set takes KEY=VALUE (got {spec!r})")
    if CONTROL_RE.search(v):
        die(f"--set {k}: control characters are not allowed")
    return k, v


def cmd_member(a):
    """claude: read the member records, or set the fields cmux owns (design §5, §7.6)."""
    if hd().host(cfg()) != "claude":
        die('member is for a team with host = "claude" (team.toml [team] host)')
    if a.team and a.name:
        die("pass a member or --team, not both")
    sets, unsets = [_kv(x) for x in a.set or []], a.unset or []
    allowed = ("group_id",) if a.team else ("cmux_workspace_id",)
    for k in [k for k, _ in sets] + unsets:
        if k not in allowed:
            owner = SET_BY.get(k)
            die(f"{k} is written by {owner}, not `team.py member`" if owner else
                f"`team.py member {'--team' if a.team else '<member>'}` sets only {', '.join(allowed)} (got {k!r})")
    for k, v in sets:
        if not UUID_ANY.fullmatch(v):
            die(f"{k} must be a UUID (got {v!r})")
    if a.name and a.name != "supervisor" and a.name not in seats() and (sets or unsets):
        die(f"unknown member '{a.name}'")
    if sets or unsets:
        if not (a.name or a.team):
            die("--set/--unset need a member or --team")
        with Lock():
            loc = local()
            if a.team:
                grp = loc.get("cmux") if isinstance(loc.get("cmux"), dict) else {}
                for k, v in sets:
                    grp[k] = v
                for k in unsets:
                    grp.pop(k, None)
                loc["cmux"] = grp
            else:
                members = members_of(loc)
                loc["members"] = members
                rec = dict(members.get(a.name) or {})
                if not rec:  # first touch: keep what the mirror records
                    view = member_view(loc, a.name)
                    rec = {k: view[k] for k in ("name", "session_id", "generation") if view[k] is not None}
                for k, v in sets:
                    rec[k] = v
                for k in unsets:
                    rec.pop(k, None)
                members[a.name] = {k: rec[k] for k in MEMBER_KEYS if k in rec}
            write_atomic(LOCAL, json.dumps(loc, indent=1) + "\n")
    loc = local()
    if a.team:
        out = {"cmux": loc.get("cmux") if isinstance(loc.get("cmux"), dict) else {}}
    elif a.name:
        if a.name != "supervisor" and a.name not in seats() and a.name not in members_of(loc):
            die(f"unknown member '{a.name}'")
        out = member_view(loc, a.name)
    else:
        names = ["supervisor", *seats(), *sorted(set(members_of(loc)) - {"supervisor", *seats()})]
        out = {"version": 1, "members": {n: member_view(loc, n) for n in names},
               "cmux": loc.get("cmux") if isinstance(loc.get("cmux"), dict) else {}}
    if a.json:
        print(json.dumps(out, indent=1))
    elif a.team:
        print(f"cmux group: {out['cmux'].get('group_id') or '-'}")
    else:
        for n, v in (out["members"].items() if not a.name else [(a.name, out)]):
            print(f"{n:<22} {v['name']:<32} {(v['session_id'] or '-')[:8]:<8} job {v['job_id'] or '-':<8} "
                  f"gen {v['generation'] or '-'}{'' if v['in_team'] else '  (not in team.toml)'}")


def _unique_keys(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError(f"duplicate key(s) {sorted({k for k in keys if keys.count(k) > 1})}")
    return dict(pairs)


def cmd_trust(a):
    """The human's answer to Pi's project trust (team.local.json pi_trust; the Pi extension asks the human, finds
    the gated resources and computes the digest). Without --set: print it (`null` with --json when unanswered)."""
    root = machine()["context_root"]
    if a.set is None:
        v = local().get("pi_trust")
        errs = [] if v is None else hd().trust_errors(v, root) if hasattr(hd(), "trust_errors") else [NO_HOSTDATA]
        if a.json:
            print(json.dumps(v, indent=1))
        elif v is None:
            print("pi_trust: not answered (members start without the project's gated Pi resources)")
        elif not errs:
            print(f"pi_trust: {'approved' if v['approve'] else 'declined'} at {v['at']} for {v['root']}\n"
                  f"  resources: {', '.join(v['resources']) or 'none'}\n"
                  f"  ancestor resources: {', '.join(v['ancestor_resources']) or 'none'}\n  digest: {v['digest']}")
        for e in errs:
            print(f"error: {e}", file=sys.stderr)
        sys.exit(1 if errs else 0)
    if hd().host(cfg()) != "pi":
        die('trust --set is for a team with host = "pi" (team.toml [team] host)')
    try:
        value = json.loads(a.set, object_pairs_hook=_unique_keys)
    except ValueError as e:
        die(f"trust --set: not valid JSON ({e})")
    errs = hd().trust_errors(value, root)
    if errs:
        die("trust --set: " + "; ".join(errs))
    with Lock():
        loc = local()
        loc["pi_trust"] = value
        write_atomic(LOCAL, json.dumps(loc, indent=1) + "\n")
    print(json.dumps(value, indent=1) if a.json else
          f"pi_trust: {'approved' if value['approve'] else 'declined'} ({len(value['resources'])} resource(s), "
          f"{len(value['ancestor_resources'])} ancestor resource(s))")


def cmd_link(a):
    """Link existing threads to a seat after the team was made: they become harvest sources for it. One
    thread belongs to one seat; a seat's own session can't be its source."""
    if a.name not in seats():
        die(f"unknown seat '{a.name}'")
    for sid in a.session:
        if not SID_RE.match(sid):
            die(f"'{sid}' is not a full session id")
    with Lock():
        loc = local()
        src = loc.setdefault("sources", {})
        staffed = set((loc.get("seats") or {}).values()) | {loc.get("supervisor")}
        for sid in a.session:
            other = next((s for s, ids in src.items() if sid in ids and s != a.name), None)
            if other:
                die(f"{sid[:8]} is already linked to {other}; unlink it there first")
            if sid in staffed:
                die(f"{sid[:8]} is a team session (a seat or the supervisor), not a thread to harvest")
        mine = src.setdefault(a.name, [])
        added = list(dict.fromkeys(s for s in a.session if s not in mine))
        mine.extend(added)
        write_atomic(LOCAL, json.dumps(loc, indent=1) + "\n")
    print(f"{a.name}: linked {len(added)} thread(s) ({', '.join(s[:8] for s in added) or 'none new'}); "
          f"next: team.py harvest start --session <id> (or harvest start for all)")


def cmd_unlink(a):
    with Lock():
        loc = local()
        mine = (loc.get("sources") or {}).get(a.name) or []
        if a.session not in mine:
            die(f"{a.session[:8]} is not linked to {a.name}")
        mine.remove(a.session)
        if not mine:
            loc["sources"].pop(a.name)
        write_atomic(LOCAL, json.dumps(loc, indent=1) + "\n")
    print(f"{a.name}: unlinked {a.session[:8]} (items already imported stay in the store)")


# ---------- harvest (capsule CLI, optional) ----------
_ALIVE = {}  # path -> runs (a probe per path, so a changed CAPSULE_CLI is honoured)


def capsule_cli():
    """The capsule CLI, or None. A bin link left behind by an uninstalled capsule points at a missing
    script (bash exits 127); that counts as not installed."""
    found = None
    for c in (os.environ.get("CAPSULE_CLI"), (cfg().get("toolkit") or {}).get("capsule_cli"),
              str(Path.home() / ".copilot/capsule/bin/capsule"), str(Path.home() / ".claude/capsule/bin/capsule")):
        if c and Path(c).is_file():
            if c not in _ALIVE:
                try:
                    rc = subprocess.run(["bash", c, "version"], capture_output=True, text=True, timeout=20).returncode
                except (OSError, subprocess.TimeoutExpired):
                    rc = 127
                _ALIVE[c] = rc != 127
            found = c if _ALIVE[c] else None
            break
    return found


NO_CAPSULE = ("capsule is not installed: linked threads are not harvested by capsule; each seat reads its "
              "linked threads itself during onboarding (offline harvest). Install capsule 0.20+ to use "
              "`team.py harvest`.")


def capsule(*args, stdout=None):
    cli = capsule_cli()
    if not cli:
        die("capsule CLI not found (set CAPSULE_CLI); seats fall back to their own offline harvest")
    return subprocess.run(["bash", cli, *args], text=True, capture_output=stdout is None, stdout=stdout,
                          stderr=subprocess.PIPE if stdout is not None else None)


def harvest_status(sid):
    """capsule `harvest status --json` (capsule 0.20+) -> (state, status dict). States: running, done,
    paused, failed (rerunnable: stale lock, interrupted, failed, rejected), pending (never run)."""
    r = capsule("harvest", "status", "--session", sid, "--json")
    try:
        d = json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 else None
    except (ValueError, IndexError):
        d = None
    if d is None:
        return "failed", {"error": (r.stderr or r.stdout).strip()[-300:] or "harvest status failed"}
    lr = d.get("last_run") or {}
    out = lr.get("outcome")
    if d.get("running"):
        state = "running"
    elif d.get("stale_lock") or out in ("interrupted", "failed", "rejected"):
        state = "failed"
    elif out == "paused":
        state = "paused"
    elif out == "complete":
        state = "done"
    else:
        state = "pending" if not d.get("records_total") else "done"
    return state, d


def harvest_estimate(sid, model=None):
    r = capsule("harvest", "estimate", "--session", sid, "--json", *(["--model", model] if model else []))
    try:
        return json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 else None
    except (ValueError, IndexError):
        return None


def harvest_targets(loc, only):
    """(seat, sid) per linked thread. A thread is imported once, into its first seat; --route sends its
    items to other seats by entity, and the dedup key (thread, record) is team-wide."""
    out, seen = [], {}
    for seat, sids in (loc.get("sources") or {}).items():
        for sid in sids:
            if only and not sid.startswith(only):
                continue
            if sid in seen:
                print(f"{sid[:8]}: also linked to {seat}; imported once, into {seen[sid]} (routing covers {seat})")
                continue
            seen[sid] = seat
            out.append((seat, sid))
    return out


def cmd_harvest(a):
    """start: (re)run capsule harvest for threads with unharvested turns. status: show state.
    import: export --all into the seats (new items, plus corrections for walk-backs); re-importing
    after the harvest moved on adds only what is new."""
    loc = local()
    targets = harvest_targets(loc, a.session)
    if not targets:
        print("no linked source threads in team.local.json")
        return
    pi = hd().host(cfg()) == "pi"
    if pi or not capsule_cli():
        print(hd().COPILOT_ONLY_HARVEST if pi else NO_CAPSULE)
        sys.exit(0 if a.action == "status" else 1)
    hv = {sid: dict((loc.get("harvest") or {}).get(sid) or {"seat": seat, "state": "pending"}) for seat, sid in targets}
    for seat, sid in targets:
        st = hv[sid]
        state, d = harvest_status(sid)
        if a.action == "start":
            if state == "running":
                st["state"] = "running"
                print(f"{sid[:8]} ({seat}): running, not restarted")
                continue
            est = harvest_estimate(sid, a.model)
            if est is None:
                st["state"] = "failed"
                print(f"{sid[:8]} ({seat}): cannot estimate (no transcript here, or capsule < 0.19)")
                continue
            if not est.get("windows"):
                if st.get("state") != "imported" or d.get("harvested_through") != st.get("imported_through"):
                    st["state"] = state if state != "pending" else "done"
                print(f"{sid[:8]} ({seat}): up to date, nothing new to harvest ({st['state']})")
                continue
            r = capsule("harvest", "--session", sid, *(["--model", a.model] if a.model else []))
            out = (r.stdout or r.stderr).strip()
            print(f"{sid[:8]} ({seat}): {out.splitlines()[0] if out else 'no output'}")
            st["state"] = "failed" if r.returncode else ("done" if "nothing new" in r.stdout else "running")
        elif a.action == "status":
            if not (st.get("state") == "imported" and state == "done"
                    and d.get("harvested_through") == st.get("imported_through")):
                st["state"] = state
            lr = d.get("last_run") or {}
            print(f"{sid[:8]} ({seat}): {st['state']} · {d.get('records_active', '?')} active / "
                  f"{d.get('records_total', '?')} records, through {d.get('harvested_through') or 'none'}"
                  + (f" · last run {lr.get('outcome')}" + (f": {lr['error']}" if lr.get("error") else "") if lr else "")
                  + (f" · {d['error']}" if d.get("error") else ""))
        else:  # import
            if state == "running" and not a.force:
                st["state"] = "running"
                print(f"{sid[:8]} ({seat}): harvest running; import after it finishes (or --force: imports what "
                      "is harvested so far; a later import adds the rest)")
                continue
            if state not in ("done", "running") and not a.force:
                st["state"] = state
                print(f"{sid[:8]} ({seat}): harvest {state}; import after it finishes (or --force: imports what "
                      "is harvested so far; a later import adds the rest)")
                continue
            if st.get("state") == "imported" and d.get("harvested_through") == st.get("imported_through") and not a.force:
                print(f"{sid[:8]} ({seat}): already imported through {st.get('imported_through')} "
                      f"({st.get('items', '?')} items); --force to re-run")
                continue
            exp = capsule("harvest", "export", "--session", sid, "--all")  # --all: walk-backs must be visible
            if exp.returncode:
                print(f"{sid[:8]} ({seat}): export failed: {exp.stderr.strip()[:200]}")
                st["state"] = "failed"
                continue
            (TEAM / "seats" / seat).mkdir(parents=True, exist_ok=True)  # dormant/reviewer seats get a store on first import
            conv = subprocess.run([sys.executable, str(BIN / "capsule2kn.py"), "--seat", seat, "--harvest", "-",
                                   "--thread", sid, "--route", *(["--all"] if a.all else [])],
                                  input=exp.stdout, capture_output=True, text=True)
            sys.stdout.write(conv.stdout)
            if conv.returncode:
                sys.stderr.write(conv.stderr)
                st["state"] = "failed"
                continue
            m = re.search(r"(\d+) new item\(s\)", conv.stdout)
            st.update(state="imported", items=(st.get("items") or 0) + (int(m.group(1)) if m else 0),
                      imported_through=d.get("harvested_through"), imported_at=date.today().isoformat())
    with Lock():
        cur = local()
        cur["harvest"] = {**(cur.get("harvest") or {}), **hv}
        write_atomic(LOCAL, json.dumps(cur, indent=1) + "\n")


# ---------- status / check ----------
def cmd_status(a):
    c, loc = cfg(), local()
    lines = BOARD.read_text().splitlines() if BOARD.exists() else []
    open_rows, every = [], []
    if lines:
        rows = table_rows(lines, "Assignments")
        head = [h.lower() for h in split_row(lines[rows[0]])]
        for i in rows[2:]:
            r = split_row(lines[i])
            every.append(r)
            if len(r) >= 5 and not r[4].lower().startswith(("done", "closed", "cancelled")):
                open_rows.append(r)
    if getattr(a, "json", False):  # board rows for runtime's `team status --json` (design §7.1)
        pick = every if a.all else open_rows
        print(json.dumps({"version": 1, "team": c["team"].get("name"),
                          "assignments": [{h: (r[j] if j < len(r) else "") for j, h in enumerate(head)} for r in pick]},
                         indent=1))
        return
    print(f"team {c['team'].get('name')} ({c['team'].get('profile', 'dev')}) at {ROOT}")
    print(f"supervisor: {loc.get('supervisor') or 'not recorded'}")
    for n, s in seats().items():
        sid = (loc.get("seats") or {}).get(n)
        print(f"  {n:<22} {s.get('role', 'repo'):<9} {s.get('staffing', 'active'):<8} {sid[:8] if sid else '-':<8} "
              f"{seat_model(n) or '(app default)'}")
    print(f"open assignments: {len(open_rows)}")
    for r in open_rows:
        print(f"  {r[0]} {r[2]}: {r[3][:80]} [{r[4]}]")
    hv = loc.get("harvest") or {}
    if hv:
        print("harvest: " + ", ".join(f"{k[:8]} {v.get('state')}" for k, v in hv.items()))


def check_toml(c):
    errs = []
    t = c.get("team") or {}
    if not t.get("name"):
        errs.append("[team].name missing")
    if t.get("sharing") == "shared":
        # a committed team.toml must work on every teammate's machine
        for k in ("context_root", "worktree_root"):
            if t.get(k):
                errs.append(f"[team].{k}: a shared team.toml holds no machine paths; use team.local.json paths")
        for s in c.get("seat", []):
            for k in ("repo_paths", "project_id"):
                if s.get(k):
                    errs.append(f"seat {s.get('name')}: {k} is per machine; a shared team keeps it in team.local.json")
    for k, v in (c.get("models") or {}).items():
        if k not in MODEL_KEYS:
            errs.append(f"[models].{k}: unknown key (use {', '.join(sorted(MODEL_KEYS))})")
        elif not isinstance(v, str):
            errs.append(f"[models].{k} must be a model id string")
    for s in c.get("seat", []):
        if "model" in s and not isinstance(s["model"], str):
            errs.append(f"seat {s.get('name')}: model must be a model id string")
    if t.get("profile", "dev") not in PROFILES:
        errs.append(f"[team].profile must be one of {sorted(PROFILES)}")
    names, prefixes = set(), set()
    for s in c.get("seat", []):
        n = s.get("name", "")
        if not re.match(r"^[a-z][a-z0-9-]{1,40}$", n):
            errs.append(f"seat name '{n}' must be lowercase kebab-case")
        if n in names:
            errs.append(f"duplicate seat '{n}'")
        names.add(n)
        p = s.get("prefix")
        if p is not None:
            if not re.match(r"^[A-Z]{2,5}$", p):
                errs.append(f"seat {n}: prefix '{p}' must be 2-5 capital letters")
            if p in prefixes:
                errs.append(f"seat {n}: duplicate prefix '{p}'")
            prefixes.add(p)
        if s.get("role", "repo") not in ROLES:
            errs.append(f"seat {n}: role must be one of {sorted(ROLES)}")
        if s.get("staffing", "active") not in STAFFING:
            errs.append(f"seat {n}: staffing must be one of {sorted(STAFFING)}")
        for k, v in s.items():
            if isinstance(v, str) and re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}", v):
                errs.append(f"seat {n}: {k} looks like an id; ids belong in team.local.json")
    for s in c.get("seat", []):
        r = s.get("routed_to")
        if r and r not in names:
            errs.append(f"seat {s.get('name')}: routed_to '{r}' is not a seat")
    for k, v in ((c.get("routing") or {}).get("kinds") or {}).items():
        if v not in names:
            errs.append(f"[routing].kinds.{k} -> '{v}' is not a seat")
    due = (c.get("routing") or {}).get("due")
    if due and due not in names:
        errs.append(f"[routing].due -> '{due}' is not a seat")
    for s in c.get("seat", []):
        o = s.get("owns")
        if o is not None and not isinstance(o, list):
            errs.append(f"seat {s.get('name')}: owns must be a list of globs")
        else:
            errs += owns_errors(s.get("name"), o)
    he = hd().host_error(c)
    if he:
        errs.append(he)
    pi = c.get("pi")  # Pi extension thresholds; other keys in the table are the extension's business
    if pi is not None and not isinstance(pi, dict):
        errs.append("[pi] must be a table")
    for k in ("stall_minutes", "hung_minutes"):
        v = (pi if isinstance(pi, dict) else {}).get(k)
        if v is not None and not (type(v) is int and v > 0):
            errs.append(f"[pi].{k} must be a positive whole number of minutes (got {v!r})")
    cl = c.get("claude")  # read by claude-team's runtime (design §5); other keys are its business
    if cl is not None and not isinstance(cl, dict):
        errs.append("[claude] must be a table")
    cl = cl if isinstance(cl, dict) else {}
    if "provider_check" in cl and cl["provider_check"] not in ("firstParty", "bedrock", "any"):
        errs.append(f"[claude].provider_check must be firstParty, bedrock or any (got {cl['provider_check']!r})")
    if "permission_mode" in cl and not (isinstance(cl["permission_mode"], str) and cl["permission_mode"]):
        errs.append("[claude].permission_mode must be a mode name")
    ep = cl.get("env_pass")
    if ep is not None and not (isinstance(ep, list) and all(isinstance(x, str) and ENV_NAME_RE.fullmatch(x) for x in ep)):
        errs.append("[claude].env_pass must be a list of environment variable names")
    return errs


def cmd_check(a):
    c = cfg()
    errs, warns = check_toml(c), []
    pc = c.get("protocol") or {}
    target, cap = int(pc.get("core_target_lines", 50)), int(pc.get("core_max_lines", 60))
    proto = TEAM / "protocol.md"
    if proto.exists():
        n = len(proto.read_text().splitlines())
        if n > cap:
            errs.append(f"protocol.md is {n} lines, over the cap of {cap}: move detail to protocol-ref.md")
        elif n > target:
            warns.append(f"protocol.md is {n} lines (target {target})")
        print(f"protocol.md: {n} lines (target {target}, cap {cap})")
    else:
        errs.append("no protocol.md")
    for path, heads in ((BOARD, ("Assignments", "Open work files", "Decisions", "Retros")), (RISKS, ("Risks",))):
        if not path.exists():
            errs.append(f"no {path.name}")
            continue
        lines = path.read_text().splitlines()
        for h in heads:
            try:
                rows = table_rows(lines, h)
                width = len(split_row(lines[rows[0]]))
                for i in rows[2:]:
                    if len(split_row(lines[i])) != width:
                        errs.append(f"{path.name} '## {h}' line {i + 1}: {len(split_row(lines[i]))} cells, header has {width}")
            except SystemExit as e:
                errs.append(f"{path.name}: {e}")
    for n, s in seats().items():
        if kn_state(n) == "md-only":
            warns.append(f"seat {n} " + MD_ONLY.format(seat=n))
        if (s.get("role") == "reviewer" and (TEAM / "review" / "knowledge.md").is_file()
                and not (TEAM / "seats" / n / "knowledge.jsonl").is_file()):
            warns.append(f"reviewer {n}: .team/review/knowledge.md is no longer read (reviewer knowledge moved to kn.py); "
                         f"move it: `python3 .team/bin/kn.py import-md --seat {n} --source .team/review/knowledge.md`")
        if s.get("staffing", "active") == "dormant":
            continue
        try:
            render_kickoff(n)
        except SystemExit as e:
            errs.append(f"kickoff for {n}: {e}")
    try:
        render_kickoff("supervisor")
    except SystemExit as e:
        errs.append(f"supervisor kickoff: {e}")
    if LOCAL.exists():
        loc = local()
        claude = hd().host(c) == "claude"
        for k, v in [("supervisor", loc.get("supervisor"))] + list((loc.get("seats") or {}).items()):
            if claude and isinstance(v, list):
                continue  # member_problems reports it
            if v and not SID_RE.match(v):
                errs.append(f"team.local.json {k}: '{v}' is not a session id")
        if claude:
            e, w = member_problems(loc)
            errs, warns = errs + e, warns + w
        if loc.get("pi_trust") is not None and hasattr(hd(), "trust_errors"):
            errs += [f"team.local.json {e}" for e in hd().trust_errors(loc["pi_trust"], machine()["context_root"])]
    for w in warns:
        print(f"warn: {w}")
    for e in errs:
        print(f"error: {e}")
    print(f"check: {len(errs)} error(s), {len(warns)} warning(s)")
    sys.exit(1 if errs else 0)


def git(*args, cwd=None):
    r = subprocess.run(["git", *args], capture_output=True, text=True, cwd=str(cwd or ROOT))
    return r.returncode, (r.stdout + r.stderr).strip()


def _shared_repo():
    """(repo top, .team path relative to it, origin's default branch) for a shared team; fetches origin."""
    if (cfg().get("team") or {}).get("sharing") != "shared":
        die('this is for a shared team (team.toml sharing = "shared")')
    rc, top = git("rev-parse", "--show-toplevel")
    if rc:
        die(f"not in a git repo: {top}")
    rel = os.path.relpath(TEAM.resolve(), Path(top).resolve())
    rc, out = git("fetch", "-q", "origin", cwd=top)
    if rc:
        die(f"git fetch origin failed, so teammates' changes can't be checked: {out}")
    rc, head = git("symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=top)
    if rc:
        die("origin's default branch is unknown here: run `git remote set-head origin -a`, then retry")
    return top, rel, head


GITIGNORE_FIX = "!/.team/seats/*/"


def gitignore_fix(gi_rel, rel):
    """The line that re-includes seat folders, for the .gitignore at repo path `gi_rel` and a team at `rel`."""
    d = os.path.dirname(gi_rel)
    sub_ = os.path.relpath(rel, d) if d else rel
    return f"!/{sub_}/seats/*/"


def hidden_seats(top, rel):
    """{seat: .gitignore path} for seat folders a committed .gitignore hides (a context repo, or a group folder in
    example/monorepo, ignores its sub repo names at any depth, which also catches .team/seats/<repo>/).
    Personal excludes in .git/info/exclude don't count."""
    out = {}
    for n in seats():
        r = subprocess.run(["git", "check-ignore", "-v", f"{rel}/seats/{n}/knowledge.jsonl"], capture_output=True,
                           text=True, cwd=top)
        src = r.stdout.split(":", 1)[0]
        if r.returncode == 0 and "info/exclude" not in src:
            out[n] = os.path.relpath(os.path.join(top, src), top) if not os.path.isabs(src) else os.path.relpath(src, top)
    return out


def ignore_files(rel):
    """The .gitignore files from the repo root down to the team's folder (where a seat fix can live)."""
    parts = Path(rel).parent.parts
    return [str(Path(*parts[:i], ".gitignore")) if i else ".gitignore" for i in range(len(parts) + 1)]


def _blob(top, ref, path):
    r = subprocess.run(["git", "show", f"{ref}:{path}"], capture_output=True, cwd=top)
    return r.stdout if r.returncode == 0 else None


def _local(top, path):
    p = Path(top) / path
    return p.read_bytes() if p.is_file() else None


def _changed(top, rel):
    """[(kind D|M, path)] for shared files under .team/ that differ from HEAD (excluded personal files are not
    listed). -z output: renames give the new path then the old one."""
    raw = subprocess.run(["git", "status", "--porcelain", "-z", "--untracked-files=all", "--", rel],
                         capture_output=True, text=True, cwd=top).stdout.split("\0")
    out, i = [], 0
    while i < len(raw):
        ent = raw[i]
        i += 1
        if len(ent) < 4:
            continue
        code, path = ent[:2], ent[3:]
        if "R" in code or "C" in code:
            old = raw[i]
            i += 1
            if "R" in code:
                out.append(("D", old))
        out.append(("D" if "D" in code else "M", path))
    return out


def cmd_share(a):
    """Copy the changed shared files under .team/ onto a fresh branch off origin's default branch, in a worktree,
    commit and push. The live checkout is never switched. A file the default branch already has with the same
    content is skipped; one a teammate changed there too is a conflict (run `team.py sync`, merge by hand)."""
    top, rel, base = _shared_repo()
    hidden = hidden_seats(top, rel)
    if hidden:
        fixes = sorted({(gi, gitignore_fix(gi, rel)) for gi in hidden.values()})
        die(f"a committed .gitignore hides seat folders {', '.join(hidden)} (a sub repo name ignored at any depth). "
            "Add " + "; ".join(f"`{line}` at the end of {gi}" for gi, line in fixes) +
            " (it goes into this share's PR) so their knowledge is shared")
    upstream = set(git("diff", "--name-only", "HEAD", base, "--", rel, cwd=top)[1].splitlines())
    todo, conflicts = [], []
    for kind, path in _changed(top, rel):
        mine, theirs = _local(top, path), _blob(top, base, path)
        if mine == theirs:
            continue
        if path in upstream:
            conflicts.append(path)
        todo.append((kind, path))
    if conflicts:
        die(f"{base} changed these since your checkout, and so did you: {', '.join(conflicts)}. Run `team.py sync`, "
            "then merge your change into the file by hand and share again")
    if not todo:
        print(f"nothing to share: {base} already has every shared file under {rel}/")
        return
    # a .gitignore never travels as a whole: only the seat-folder fix line, applied to the base version, and only
    # when this checkout has it and the base does not (personal ignore edits stay local). The repo root and every
    # folder down to the team (a group folder in a monorepo has its own .gitignore) are checked.
    gi_fixes = {}
    for gi in ignore_files(rel):
        line = gitignore_fix(gi, rel)
        mine_gi, base_gi = _local(top, gi), _blob(top, base, gi)
        has = lambda b: b is not None and line in b.decode("utf-8", "replace").splitlines()
        if has(mine_gi) and not has(base_gi):
            text = (base_gi or b"").decode("utf-8", "replace")
            gi_fixes[gi] = text + ("" if not text or text.endswith("\n") else "\n") + \
                f"# shared team (.team/): seat folders are named after sub repos; keep them tracked\n{line}\n"
    for kind, path in todo:
        print(f"  {'delete' if kind == 'D' else 'share '} {path}")
    for gi in gi_fixes:
        print(f"  add    {gitignore_fix(gi, rel)} to {gi} (only that line; other local edits stay local)")
    if a.dry_run:
        print(f"dry run: {len(todo)} file(s) would go on a branch off {base}")
        return
    branch = f"team/share-{date.today().isoformat()}-{os.getpid() % 10000:04d}"
    wt = Path(machine()["worktree_root"]) / "supervisor" / branch.replace("/", "-")
    rc, out = git("worktree", "add", "-q", str(wt), "-b", branch, base, cwd=top)
    if rc:
        die(f"git worktree add: {out}")
    for kind, path in todo:
        dst = wt / path
        if kind == "D":
            if dst.exists():
                dst.unlink()
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(top) / path, dst)
    extra = []
    for gi, text in gi_fixes.items():
        (wt / gi).parent.mkdir(parents=True, exist_ok=True)
        (wt / gi).write_text(text)
        extra.append(gi)
    rc, out = git("add", "-A", "--", rel, *extra, cwd=wt)
    if rc:
        die(f"git add: {out}")
    staged = set(git("diff", "--cached", "--name-only", "--no-renames", cwd=wt)[1].splitlines())
    missing = [p for _k, p in todo if p not in staged]
    if missing:
        die(f"not staged on the share branch (ignored there?): {', '.join(missing)}. Nothing was committed; "
            f"check the repo's .gitignore and remove the worktree {wt}")
    name = (cfg().get("team") or {}).get("name", "team")
    rc, out = git("commit", "-q", "-m", f"team: share {name} knowledge and rules ({len(todo)} file(s))", cwd=wt)
    if rc:
        die(f"git commit: {out}")
    print(f"committed on {branch} in {wt}" + (" (with the repo .gitignore change)" if extra else ""))
    if a.no_push:
        return
    rc, out = git("push", "-q", "-u", "origin", branch, cwd=wt)
    if rc:
        die(f"git push: {out}")
    print(f"pushed {branch}; open a draft PR from {wt}: gh pr create --draft --fill. After it merges, "
          "`team.py sync` brings this checkout up to date; remove the worktree then.")


def cmd_sync(a):
    """Bring the live checkout's .team/ up to the default branch: a local file that already equals the incoming
    version (it was shared) is set aside so the pull can write it; a file with unshared edits that the default
    branch also changed is a conflict and stops everything. Then fast-forwards when this branch tracks it."""
    top, rel, base = _shared_repo()
    incoming = [p for p in git("diff", "--name-only", "HEAD", base, "--", rel, cwd=top)[1].splitlines() if p]
    plan, conflicts = [], []
    for path in incoming:
        mine, head, theirs = _local(top, path), _blob(top, "HEAD", path), _blob(top, base, path)
        if mine == head:
            continue
        if mine == theirs:
            plan.append((path, head is not None))
        else:
            conflicts.append(path)
    if conflicts:
        die(f"unshared edits to files {base} also changed: {', '.join(conflicts)}. Merge each by hand "
            f"(compare with `git show {base}:<path>`), share, then sync again")
    for path, tracked in plan:
        if a.dry_run:
            print(f"  would set aside {path} (same as {base})")
        else:
            git("reset", "-q", "--", path, cwd=top)  # unstage first: a staged add or rename blocks the merge too
            if tracked:
                git("checkout", "HEAD", "--", path, cwd=top)
            elif (Path(top) / path).exists():
                (Path(top) / path).unlink()
    if a.dry_run:
        print(f"dry run: {len(incoming)} incoming file(s) under {rel}/")
        return
    rc, up = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", cwd=top)
    if not rc and up == base:
        rc, out = git("merge", "--ff-only", "-q", base, cwd=top)
        print(f"fast-forwarded to {base}" if not rc else f"git merge --ff-only: {out}")
        if rc:
            sys.exit(1)
    else:
        print(f"{len(plan)} file(s) set aside; this branch does not track {base}: merge or rebase it yourself")


def cmd_owner(a):
    """Which seats own each path (`-` reads paths from stdin, e.g. `git diff --name-only origin/main | team.py
    owner --seat core -`). With --seat: list the paths outside that seat's owns (reports list them).
    Exit 0: done (with --seat: every path is inside); 1: with --seat, some path is outside; 2: usage error.
    --json prints {path: [seats]}, or with --seat {"seat", "owners", "outside"}."""
    paths = [l.strip() for l in sys.stdin.read().splitlines() if l.strip()] if a.paths == ["-"] else a.paths
    ss = seats()
    if a.seat and a.seat not in ss:
        print(f"team: unknown seat '{a.seat}' (team.toml)", file=sys.stderr)
        sys.exit(2)
    found = {p: owners(p, ss) for p in paths}
    outside = [p for p in paths if not owns_match(p, ss[a.seat].get("owns"))] if a.seat else []
    if a.json:
        print(json.dumps({"seat": a.seat, "owners": found, "outside": outside} if a.seat else found, indent=1))
    elif not a.seat:
        for p, o in found.items():
            print(f"{p}\t{', '.join(o) or '-'}")
    elif outside:
        print(f"{len(outside)} path(s) outside {a.seat}'s owns:")
        for p in outside:
            print(f"  {p}\t{', '.join(found[p]) or '-'}")
    if outside:
        sys.exit(1)


def cmd_worktree(a):
    """The task worktree for an assignment: <worktree_root>/<seat>/<repo>-<A-id> on branch team/<A-id> (or
    team/<slug> with --branch, for a public repo: A-ids stay in .team/), from a fresh origin/<default>. PR work
    happens there only: the app links (and renames a session after) any PR whose head branch the session's own
    checkout has, so that checkout never switches to a team/ branch."""
    slug = getattr(a, "branch", None)
    if slug is not None:
        if re.search(r"a[-_.]*\d{3}", slug, re.I):  # fails closed: `data-123` is refused too
            die(f"--branch: '{slug}' carries an assignment id; a public branch name describes the change instead")
        if (not BRANCH_SLUG_RE.fullmatch(slug) or ".." in slug or slug.endswith((".", ".lock"))
                or git("check-ref-format", "--branch", slug)[0]):
            die(f"--branch: '{slug}' must be lowercase letters, digits, '.', '_' or '-', and a valid git branch "
                "(no '..', no trailing '.' or '.lock'; e.g. login-fix)")
    seat = a.seat or get_row(BOARD, "Assignments", a.id).get("seat", "")
    if seat not in seats():
        die(f"{a.id}: seat '{seat}' is not in team.toml; pass --seat")
    m = machine()
    rp = m["repo_paths"].get(seat) or {}
    if a.repo:
        if a.repo not in rp:
            die(f"{seat} has no checkout of '{a.repo}' (known: {', '.join(rp) or 'none'}); see `team.py paths`")
        repo = a.repo
    elif len(rp) == 1:
        repo = next(iter(rp))
    else:
        die(f"{seat} has {len(rp)} repo checkouts ({', '.join(rp) or 'none'}); pass --repo")
    src, branch = rp[repo], f"team/{slug or a.id}"
    path = os.path.join(m["worktree_root"], seat, f"{repo}-{a.id}")
    if os.path.isdir(path):
        rc, cur = git("rev-parse", "--abbrev-ref", "HEAD", cwd=path)
        ok = cur == branch if slug else cur.startswith("team/")  # a re-run without --branch takes its team/ branch
        if rc or not ok:
            die(f"{path} exists but is not on {branch} ({cur}); move it away first")
        print(path)
        return
    rc, out = git("fetch", "-q", "origin", cwd=src)
    if rc:
        print(f"warn: git fetch in {src} failed; branching from the last fetched origin: {out}", file=sys.stderr)
    rc, head = git("rev-parse", "--abbrev-ref", "origin/HEAD", cwd=src)
    base = head if not rc and head.startswith("origin/") else next(
        (b for b in ("origin/main", "origin/master") if git("rev-parse", "-q", "--verify", b, cwd=src)[0] == 0), None)
    if not base:
        die(f"{src}: no origin default branch (origin/HEAD, main or master)")
    exists = git("rev-parse", "-q", "--verify", f"refs/heads/{branch}", cwd=src)[0] == 0
    if exists:
        die(f"{branch} already exists outside the expected worktree {path}; it may belong to another team. "
            "Use a repository-unique assignment id or explicitly recover the original worktree; "
            "the helper will not reuse an unowned branch")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    args = ["worktree", "add", path, "-b", branch, base]
    rc, out = git(*args, cwd=src)
    if rc:
        die(f"git {' '.join(args)}: {out}")
    print(path)
    print(f"branch {branch} from {base}. Commit, push and `gh pr create --draft` from this folder; never check "
          f"{branch} out in your session's own checkout (the app would rename the session to the PR title).",
          file=sys.stderr)


def cmd_paths(a):
    host = hd().host(cfg())
    if getattr(a, "set", None) or getattr(a, "unset", None):
        set_paths(a, host)
    m = machine()
    if host == "pi":
        p = hd().pi_paths(local=local())
        m.update(pi_agent_dir=p["agent_dir"], pi_session_dir=p["session_dir"], pi_session_roots=p["session_roots"])
    if host == "claude":  # the shim's lookup (design §7.1); runtime reads it for --plugin-dir
        m["claude_team_plugin"] = hd().claude_team_plugin(local=local(), root=m["context_root"])
    if a.json:
        print(json.dumps(m, indent=1))
        return
    print(f"context root:  {m['context_root']}")
    print(f"worktree root: {m['worktree_root']}")
    for n, rp in m["repo_paths"].items():
        if rp:
            print(f"  {n}: " + ", ".join(f"{r} at {p}" for r, p in rp.items()))
    if "claude_team_plugin" in m:
        cp = m["claude_team_plugin"]
        en = {True: "enabled", False: "disabled", None: "enabled n/a"}[cp["enabled"]]
        print(f"{hd().CLAUDE_PLUGIN + ':':<15}{cp['root'] or '(not found)'} ({cp['source']}, {en})")
    if "pi_agent_dir" in m:
        print(f"pi agent dir:  {m['pi_agent_dir']}")
        print(f"pi sessions:   {m['pi_session_dir'] or '(not set: ' + hd().MISSING_SESSION_DIR + ')'}")
        print(f"pi roots:      {', '.join(m['pi_session_roots']) or '(none)'}")


PATH_SET_KEYS = {"claude_team_plugin": "claude"}  # key -> the host it is for


def set_paths(a, host):
    """`paths --set KEY=VALUE` / `--unset KEY`: this machine's team.local.json `paths`, under the lock. Today only
    claude_team_plugin, a dev checkout of the team plugin (design §5, §7.1)."""
    sets, unsets = [_kv(x) for x in a.set or []], list(a.unset or [])
    for k in [k for k, _ in sets] + unsets:
        if k not in PATH_SET_KEYS:
            die(f"paths --set/--unset takes {', '.join(PATH_SET_KEYS)} (got {k!r})")
        if PATH_SET_KEYS[k] != host:
            die(f'{k} is for a team with host = "{PATH_SET_KEYS[k]}"')
    vals = {}
    for k, v in sets:
        d = os.path.realpath(os.path.expanduser(v))
        if not os.path.isfile(os.path.join(d, "bin", "team")):
            die(f"{k}: {d} has no bin/team (not a {hd().CLAUDE_PLUGIN} plugin checkout)")
        vals[k] = d
    with Lock():
        loc = local()
        paths = loc.get("paths") if isinstance(loc.get("paths"), dict) else {}
        paths.update(vals)
        for k in unsets:
            paths.pop(k, None)
        loc["paths"] = paths
        write_atomic(LOCAL, json.dumps(loc, indent=1) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("assign"); p.add_argument("--type", required=True,
        choices=["consult", "task", "review", "incident", "request", "maintenance", "contract-change", "fyi"])
    p.add_argument("--seat", required=True); p.add_argument("--summary", required=True); p.add_argument("--links")
    p.add_argument("--key"); p.set_defaults(fn=cmd_assign)
    p = sub.add_parser("close"); p.add_argument("id"); p.add_argument("--status", required=True)
    p.add_argument("--links"); p.add_argument("--knowledge", metavar="'updated' | 'unchanged: <why>'")
    p.set_defaults(fn=cmd_close)
    p = sub.add_parser("decision"); p.add_argument("--text", required=True); p.add_argument("--why", required=True)
    p.add_argument("--by", default="supervisor"); p.set_defaults(fn=cmd_decision)
    p = sub.add_parser("retro")
    for f in ("after", "slowed", "wrong", "change"):
        p.add_argument(f"--{f}", required=True)
    p.add_argument("--status", default="proposed"); p.set_defaults(fn=cmd_retro)
    p = sub.add_parser("outcome"); p.add_argument("--json", required=True); p.set_defaults(fn=cmd_outcome)
    p = sub.add_parser("risk"); p.add_argument("action", choices=["add", "update"]); p.add_argument("id", nargs="?")
    for f in ("risk", "area", "source", "owner", "trigger", "status"):
        p.add_argument(f"--{f}")
    p.set_defaults(fn=cmd_risk)
    p = sub.add_parser("open"); p.add_argument("kind", choices=sorted(WORK)); p.add_argument("--seat", required=True)
    p.add_argument("--title", required=True); p.set_defaults(fn=cmd_open)
    p = sub.add_parser("kickoff"); p.add_argument("name"); p.add_argument("--assignment")
    p.add_argument("--split", action="store_true"); p.add_argument("--resume", action="store_true")
    p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_kickoff)
    p = sub.add_parser("context"); p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_context)
    p = sub.add_parser("transcript"); p.add_argument("session"); p.add_argument("--all-branches", action="store_true")
    p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_transcript)
    p = sub.add_parser("model"); p.add_argument("name"); p.set_defaults(fn=cmd_model)
    p = sub.add_parser("staff"); p.add_argument("name"); p.add_argument("--session", required=True)
    p.add_argument("--replace", action="store_true"); p.add_argument("--json", action="store_true")
    p.add_argument("--job"); p.add_argument("--launched-at"); p.add_argument("--reseat", action="store_true")
    p.set_defaults(fn=cmd_staff)
    p = sub.add_parser("member"); p.add_argument("name", nargs="?"); p.add_argument("--team", action="store_true")
    p.add_argument("--set", action="append", metavar="KEY=VALUE"); p.add_argument("--unset", action="append", metavar="KEY")
    p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_member)
    p = sub.add_parser("trust"); p.add_argument("--set", metavar="JSON"); p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_trust)
    p = sub.add_parser("link"); p.add_argument("name"); p.add_argument("--session", action="append", required=True)
    p.set_defaults(fn=cmd_link)
    p = sub.add_parser("unlink"); p.add_argument("name"); p.add_argument("--session", required=True)
    p.set_defaults(fn=cmd_unlink)
    p = sub.add_parser("context-project", help="record the app project of the context root (team.local.json)")
    p.add_argument("project_id"); p.set_defaults(fn=cmd_context_project)
    p = sub.add_parser("harvest"); p.add_argument("action", choices=["start", "status", "import"])
    p.add_argument("--session", help="only this thread (id or prefix)"); p.add_argument("--model")
    p.add_argument("--all", action="store_true",
                   help="import: also keep never-imported obsolete records as superseded history")
    p.add_argument("--force", action="store_true"); p.set_defaults(fn=cmd_harvest)
    p = sub.add_parser("status"); p.add_argument("--json", action="store_true"); p.add_argument("--all", action="store_true")
    p.set_defaults(fn=cmd_status)
    p = sub.add_parser("check"); p.set_defaults(fn=cmd_check)
    p = sub.add_parser("paths"); p.add_argument("--json", action="store_true")
    p.add_argument("--set", action="append", metavar="KEY=VALUE"); p.add_argument("--unset", action="append", metavar="KEY")
    p.set_defaults(fn=cmd_paths)
    p = sub.add_parser("owner"); p.add_argument("paths", nargs="+", metavar="PATH")
    p.add_argument("--seat"); p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_owner)
    p = sub.add_parser("worktree"); p.add_argument("id"); p.add_argument("--repo"); p.add_argument("--seat")
    p.add_argument("--branch", metavar="SLUG", help="branch team/<slug> instead of team/<A-id> (a public repo)")
    p.set_defaults(fn=cmd_worktree)
    p = sub.add_parser("share"); p.add_argument("--dry-run", action="store_true"); p.add_argument("--no-push", action="store_true")
    p.set_defaults(fn=cmd_share)
    p = sub.add_parser("sync"); p.add_argument("--dry-run", action="store_true"); p.set_defaults(fn=cmd_sync)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
