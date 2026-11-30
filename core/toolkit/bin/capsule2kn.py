#!/usr/bin/env python3
"""capsule2kn.py: import thread knowledge from capsule into seat knowledge stores (kn.py).

Two sources, same output:

  capsule2kn.py --seat S --harvest FILE|- --thread SID [--route] [--all] [--dry-run]
      A `capsule harvest export --all --session SID` JSONL file (uncapped, recall-oriented). Preferred.
  capsule2kn.py --seat S --session SID [--session SID ...] [--route] [--skip-tasks] [--dry-run]
      A thread's capsule (<capsule-home>/<SID>/capsule.json), ACTIVE items only. Small and capped.

--seat is the seat the thread is linked to: everything lands there unless --route sends it elsewhere.
--route uses team.toml: `[routing] kinds = {secret_ref = "access"}` and `[routing] due = "access"`
send by kind or by having a due date; `[[seat]] entities = [...]` (plus the seat's repos, and its name
for repo/service seats) are matched against `service:`/`resource:` tags and statement words; a unique
best match wins, a tie stays on --seat. Dormant seats without a store follow `routed_to`.

Mapping:
- kind: harvest `subkind` wins when kn knows it (runbook, resource, contact, gotcha, secret_ref;
  command -> runbook); else the record kind; capsule `active_task` -> fact (reference, task-snapshot).
- confidence: `verified` -> `observed` (kn `verified` needs code/pr evidence with a sha); others kept.
- `observed_at` -> `as_of`; `due` kept; tags kept + harvest, thread:<sid8>, h:<id> (or cap:<id>).
- statement > 200 chars is cut at a word boundary (tag harvest-truncated); the full statement and any
  `detail` are appended to .team/out/harvest/<seat>-<sid8>.md (after the add succeeds), which is cited.
- citations: turn -> turn "<sid8> <timestamp>"; checkpoint N -> doc session:<sid8>/checkpoints/NNN-<slug>.md
  (span kept); GitHub PR URL -> pr owner/repo#n; `#123` -> pr <seat repo>#123 when the seat has one repo,
  else human; Jira URL/key -> jira; other URL/file -> doc; note -> human.
Walk-backs: export with --all so obsolete records are visible. A record imported earlier as active and now
obsolete is corrected: superseded by its successor when both sit in one seat, else retired with the
thread's reason and date. Never-imported obsolete records are skipped, or with --all kept as superseded
history when their successor lands in the same seat in the same run.
Idempotent: an item whose (thread:<sid8>, h:<id>|cap:<id>) tags already exist in any seat is skipped.
Secrets: every seat's text and items are scanned before anything is written; kn.py scans again on add.
"""
import argparse, json, os, re, subprocess, sys, tempfile
from datetime import date, datetime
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
KN = TEAM / "bin" / "kn.py"
OUT = TEAM / "out" / "harvest"
sys.path.insert(0, str(TEAM / "bin"))
import kn  # noqa: E402  (reuse KIND3, find_leaks, load, paths, team_cfg)

MAX = kn.MAX_STATEMENT
PR_URL = re.compile(r"https?://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
JIRA_URL = re.compile(r"https?://[\w.-]*(?:atlassian\.net|jira[\w.-]*)/\S*?([A-Z][A-Z0-9]+-\d+)")
JIRA_KEY = re.compile(r"^([A-Z][A-Z0-9]+-\d+)$")
SUBKIND_MAP = {"runbook": "runbook", "command": "runbook", "resource": "resource", "contact": "contact",
               "gotcha": "gotcha", "secret_ref": "secret_ref"}
ROLE_SEATS = {"reviewer", "ops", "access", "presenter"}


def capsule_home():
    return Path(os.environ.get("CAPSULE_HOME") or Path.home() / ".copilot" / "capsule")


# ---------- citations ----------
TURN_TS = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)")
CP_NUM = re.compile(r"^checkpoints?[\s/]+(\d+)", re.I)
PR_NUM = re.compile(r"^#(\d+)$")


def session_state():
    return Path(os.environ.get("HOME") or Path.home()) / ".copilot" / "session-state"


def checkpoint_ref(thread, num):
    """checkpoints/005-<slug>.md when the file exists on this machine, else checkpoints/005."""
    n = f"{int(num):03d}"
    hits = sorted((session_state() / thread / "checkpoints").glob(f"{n}-*.md")) if len(thread) > 8 else []
    return f"checkpoints/{hits[0].name}" if hits else f"checkpoints/{n}"


def map_cite(c, sid, repo=None):
    """Capsule citation -> kn citation. `sid` is the thread the record came from; a citation's own
    `thread` (stamped by capsule merge) wins. `repo` names the PR repo for bare `#123` refs."""
    if not isinstance(c, dict):
        c = {"ref": str(c)}
    ref = str(c.get("ref", "")).strip()
    t = c.get("type")
    thread = str(c.get("thread") or sid)
    t8 = thread[:8]
    m = PR_URL.search(ref)
    if m:
        return {"type": "pr", "ref": f"{m.group(1)}/{m.group(2)}#{m.group(3)}"}
    m = PR_NUM.match(ref)
    if m:  # capsule types `#2453` as a ticket; it is a GitHub PR or issue number
        return {"type": "pr", "ref": f"{repo}#{m.group(1)}"} if repo else {"type": "human", "ref": f"PR or issue {ref} (repo unknown)"}
    m = JIRA_URL.search(ref) or JIRA_KEY.match(ref)
    if m:
        return {"type": "jira", "ref": m.group(1)}
    if t == "ticket":
        return {"type": "human", "ref": f"ticket {ref}"}
    if t == "turn" or ref.startswith("turn"):
        m = TURN_TS.search(ref)
        stamp = f"{m.group(1)}T{m.group(2)}" if m else ref.removeprefix("turn").strip(" :")
        return {"type": "turn", "ref": f"{t8} {stamp}"}  # same shape as hand-built stores: "<id8> <timestamp>"
    m = CP_NUM.match(ref)
    if t == "checkpoint" or m:
        num = m.group(1) if m else re.sub(r"\D", "", ref) or "0"
        out = {"type": "doc", "ref": f"session:{t8}/{checkpoint_ref(thread, num)}"}
        if c.get("span"):
            out["span"] = str(c["span"])
        return out
    if t == "note":
        return {"type": "human", "ref": ref or "note"}
    if t in ("code", "pr", "doc", "jira", "human"):
        return {"type": t, "ref": ref}
    if t == "file" and c.get("thread"):
        return {"type": "doc", "ref": f"session:{t8}/{ref}"}
    return {"type": "doc", "ref": ref or f"session:{t8}"}


def cut(s):
    s = " ".join(str(s).split())
    if len(s) <= MAX:
        return s, False
    head = s[: MAX - 2]
    sp = head.rfind(" ")
    return (head[:sp] if sp > MAX // 2 else head).rstrip(" ,;:") + " …", True


def existing_index():
    """{(thread:<sid8>, h:<id>|cap:<id>): (seat, item id, status)} for items already imported into any
    seat (live or archive)."""
    idx = {}
    for seat in kn.jsonl_seats():
        jl, ar, _ = kn.paths(seat)
        for it in kn.load(jl) + kn.load(ar):
            tags = set(it.get("tags") or [])
            th = next((t for t in tags if t.startswith("thread:")), None)
            for t in tags:
                if th and (t.startswith("cap:") or t.startswith("h:")):
                    idx[(th, t)] = (seat, it["id"], it.get("status"))
    return idx


# ---------- routing ----------
def _words(s):
    return set(re.findall(r"[a-z0-9][a-z0-9_.-]*[a-z0-9]", s.lower()))


class Router:
    def __init__(self, default, enabled):
        cfg = kn.team_cfg()
        self.default, self.enabled = default, enabled
        self.have = set(kn.jsonl_seats()) | {p.name for p in kn.SEATS.glob("*") if p.is_dir()}
        r = cfg.get("routing") or {}
        self.kinds = dict(r.get("kinds") or {})
        self.due = r.get("due")
        self.seats = {s["name"]: s for s in cfg.get("seat", []) if s.get("name")}
        self.entities = {}
        for name, s in self.seats.items():
            ents = {e.lower() for e in s.get("entities") or []}
            ents |= {x.lower() for x in s.get("repos") or []}
            if s.get("role", "repo") not in ROLE_SEATS and name not in ROLE_SEATS and len(name) >= 4:
                ents.add(name.lower())
            if ents:
                self.entities[name] = ents

    def resolve(self, seat):
        """A seat without a store follows routed_to (dormant seats); else the default seat."""
        seen = set()
        while seat and seat not in self.have and seat not in seen:
            seen.add(seat)
            seat = (self.seats.get(seat) or {}).get("routed_to")
        return seat if seat in self.have else self.default

    def route(self, item, text):
        if not self.enabled:
            return self.default, "linked"
        if item["kind"] in self.kinds:
            return self.resolve(self.kinds[item["kind"]]), f"kind:{item['kind']}"
        if item.get("due") and self.due:
            return self.resolve(self.due), "due"
        tagvals = {t.split(":", 1)[1].lower() for t in item.get("tags", [])
                   if t.split(":", 1)[0] in ("service", "resource", "repo") and ":" in t}
        words = _words(text)
        scores = {}
        for name, ents in self.entities.items():
            n = 2 * len(ents & tagvals) + len(ents & words)
            if n:
                scores[name] = n
        if scores:
            best = max(scores.values())
            top = [n for n, v in scores.items() if v == best]
            if len(top) == 1:
                return self.resolve(top[0]), f"entity:{top[0]}"
        return self.default, "linked"


# ---------- conversion ----------
def from_harvest(records, sid, repo=None):
    """Every active and obsolete record; plan() decides what an obsolete one does."""
    sid8 = sid[:8]
    out = []
    for r in records:
        st = r.get("status", "active")
        if st not in ("active", "obsolete"):
            continue
        hid = str(r.get("id", ""))
        kind = SUBKIND_MAP.get(r.get("subkind") or "", r.get("kind", "fact"))
        if kind not in kn.KIND3:
            kind = "fact"
        stmt, truncated = cut(r.get("statement", ""))
        tags = [t for t in (r.get("tags") or []) if isinstance(t, str)]
        tags += ["harvest", f"thread:{sid8}", f"h:{hid}"]
        if truncated:
            tags.append("harvest-truncated")
        it = {"kind": kind, "tier": "core", "status": "active", "statement": stmt,
              "citations": [map_cite(c, sid, repo) for c in (r.get("citations") or [])], "tags": tags}
        conf = r.get("confidence")
        if conf:
            it["confidence"] = "observed" if conf == "verified" else conf
        if r.get("observed_at"):
            it["as_of"] = str(r["observed_at"])[:10]
        if r.get("due"):
            it["due"] = str(r["due"])[:10]
        full = " ".join(str(r.get("statement", "")).split())
        detail = str(r.get("detail") or "").strip()
        meta = (f"- kind: {r.get('kind')}{'/' + r['subkind'] if r.get('subkind') else ''} · confidence: {conf}"
                f" · observed {r.get('observed_at') or '?'}" + (f" · due {r['due']}" if r.get("due") else "")
                + (f" · scope: {r['scope']}" if r.get("scope") else ""))
        out.append({"key": f"h:{hid}", "id": hid, "item": it, "needs_doc": truncated or bool(detail),
                    "md": [f"## {hid}", meta, "", full] + (["", detail] if detail else []) + [""],
                    "text": full + " " + detail, "obsolete": st == "obsolete",
                    "superseded_by": r.get("superseded_by"), "reason": r.get("obsolete_reason"),
                    "since": r.get("obsolete_since")})
    return out


def from_capsule(sid, skip_tasks, repo=None):
    d = capsule_home() / sid
    cj = d / "capsule.json"
    if not cj.exists():
        sys.exit(f"capsule2kn: no capsule for {sid} ({cj})")
    cap = json.loads(cj.read_text())
    sid8 = sid[:8]
    as_of = datetime.fromtimestamp(cj.stat().st_mtime).date().isoformat()
    out = []
    for ci in cap.get("items", []):
        if ci.get("status", "active") != "active":
            continue
        ckind = ci.get("kind", "fact")
        if ckind == "active_task" and skip_tasks:
            continue
        cid = ci.get("id", "")
        kind = SUBKIND_MAP.get(ci.get("subkind") or "", "fact" if ckind == "active_task" else ckind)
        if kind not in kn.KIND3:
            kind = "fact"
        stmt, truncated = cut(ci.get("statement", ""))
        tags = ["harvest", f"thread:{sid8}", f"cap:{cid}"]
        if truncated:
            tags.append("harvest-truncated")
        it = {"kind": kind, "tier": "reference" if ckind == "active_task" else "core", "status": "active",
              "statement": stmt, "citations": [map_cite(c, sid, repo) for c in (ci.get("citations") or [])],
              "tags": tags}
        conf = ci.get("confidence")
        if conf:
            it["confidence"] = "observed" if conf == "verified" else conf
        if ckind == "active_task":
            it["tags"].append("task-snapshot")
            it["as_of"] = as_of
        elif ci.get("observed_at"):
            it["as_of"] = str(ci["observed_at"])[:10]
        if ci.get("due"):
            it["due"] = str(ci["due"])[:10]
        for f in ("volatility", "rederive"):
            if ci.get(f) not in (None, ""):
                it[f] = str(ci[f])
        full = " ".join(str(ci.get("statement", "")).split())
        out.append({"key": f"cap:{cid}", "id": cid, "item": it, "needs_doc": truncated,
                    "md": [f"## {cid}", f"- kind: {ckind} · confidence: {conf}", "", full, ""],
                    "text": full, "obsolete": False, "superseded_by": None, "reason": None})
    return out, cap.get("thread_label") or sid8


def plan(entries, sid, router, index, include_obsolete=False):
    """Route new items, drop duplicates, wire supersedes within a seat, and collect corrections: records
    imported earlier as active that a later window marked obsolete (a walk-back in the thread).
    Returns ({seat: [entry]}, [correction], skipped counts)."""
    sid8 = sid[:8]
    skipped = {"dup": 0, "obsolete-unpaired": 0, "obsolete-new": 0}
    by_seat, corrections = {}, []
    for e in entries:
        hit = index.get((f"thread:{sid8}", e["key"]))
        if hit:
            if e["obsolete"] and hit[2] == "active":
                corrections.append({**e, "seat": hit[0], "target": hit[1]})
            else:
                skipped["dup"] += 1
            continue
        if e["obsolete"] and not include_obsolete:
            skipped["obsolete-new"] += 1  # never imported, and already walked back: nothing to keep
            continue
        e["seat"], e["why"] = router.route(e["item"], e["text"])
        by_seat.setdefault(e["seat"], []).append(e)
    for seat, lst in by_seat.items():
        live = {e["id"]: e for e in lst if not e["obsolete"]}
        keep = []
        for e in lst:
            if e["obsolete"]:
                succ = live.get(e["superseded_by"] or "")
                if not succ:
                    skipped["obsolete-unpaired"] += 1
                    continue
                e["item"]["_ref"] = e["id"]
                prev = succ["item"].get("supersedes")
                succ["item"]["supersedes"] = (prev if isinstance(prev, list) else [prev] if prev else []) + ["@" + e["id"]]
                e["item"]["tags"].append("harvest-obsolete")
            keep.append(e)
        by_seat[seat] = keep
    for lst in by_seat.values():
        for e in lst:
            sup = e["item"].get("supersedes")
            if isinstance(sup, list) and len(sup) == 1:
                e["item"]["supersedes"] = sup[0]
    return {s: l for s, l in by_seat.items() if l}, corrections, skipped


def apply_corrections(corrections, sid, dry_run, planned=None):
    """A walked-back record: supersede its kn item by the successor when both are in one seat, else
    retire it with the reason and date the thread gave. `planned` maps harvest id -> seat for the new
    items of this run, so a dry run previews the same action the real run takes."""
    if not corrections:
        return
    index = existing_index()
    sup = ret = 0
    for c in corrections:
        succ = index.get((f"thread:{sid[:8]}", f"h:{c['superseded_by']}")) if c.get("superseded_by") else None
        if succ is None and dry_run and c.get("superseded_by") in (planned or {}):
            succ = (planned[c["superseded_by"]], f"<new {c['superseded_by']}>", "active")
        since = str(c.get("since") or "")[:10]
        if succ and succ[0] == c["seat"] and succ[2] == "active":
            args = ["supersede", "--seat", c["seat"], "--id", c["target"], "--by", succ[1]]
            what = f"superseded by {succ[1]}"
            sup += 1
        else:
            reason = (c.get("reason") or "walked back later in the thread").strip()
            if succ:
                reason += f"; replaced by {succ[0]}:{succ[1]}"
            reason += f" [harvest {c['id']}, obsolete since {since or '?'}]"
            args = ["retire", "--seat", c["seat"], "--id", c["target"], "--reason", reason]
            if re.match(r"^\d{4}-\d{2}-\d{2}$", since):
                args += ["--at", since]
            what = "retired"
            ret += 1
        print(f"  correction {c['seat']}:{c['target']} ({c['id']}): {what}")
        if dry_run:
            continue
        r = subprocess.run([sys.executable, str(KN), *args, "--no-render"], capture_output=True, text=True)
        if r.returncode:
            sys.stderr.write(r.stderr)
            sys.exit(f"capsule2kn: correcting {c['seat']}:{c['target']} failed")
    if not dry_run:
        for seat in sorted({c["seat"] for c in corrections}):
            subprocess.run([sys.executable, str(KN), "render", "--seat", seat], capture_output=True, text=True)
    print(f"{sid[:8]}: {sup + ret} correction(s) from walk-backs: {sup} superseded, {ret} retired")


def prepare_seat(seat, sid, label, lst):
    """Items and out/harvest text for one seat. Secret scan happens here, for every seat, before any write."""
    sid8 = sid[:8]
    rel = f".team/out/harvest/{seat}-{sid8}.md"
    path = TEAM.parent / rel
    md = [] if path.exists() else [
        f"# Harvest: {label}", "",
        f"- thread: `{sid}` · imported into seat `{seat}`",
        "- Full text of imported records. Knowledge items cite this file when their statement was cut or "
        "the record carried detail.",
        "- Never paste secret values here; key/secret NAMES, URNs and vault names only.", ""]
    md.append(f"<!-- import {date.today().isoformat()}: {len(lst)} record(s) -->")
    items = []
    for e in lst:
        it = e["item"]
        if e["needs_doc"] or not it["citations"]:
            it["citations"].append({"type": "doc", "ref": f"{rel}#{e['id']}"})
        md += e["md"]
        items.append(it)
    text = "\n".join(md) + "\n"
    hits = kn.find_leaks(text) + kn.find_leaks(json.dumps(items, ensure_ascii=False))
    return {"seat": seat, "path": path, "text": text, "items": items, "hits": hits}


def write_seat(p, sid):
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
        f.write("".join(json.dumps(i, ensure_ascii=False) + "\n" for i in p["items"]))
        batch = f.name
    try:
        r = subprocess.run([sys.executable, str(KN), "add", "--seat", p["seat"], "--json", "@" + batch],
                           capture_output=True, text=True)
    finally:
        os.unlink(batch)
    sys.stdout.write(r.stdout)
    if r.returncode:
        sys.stderr.write(r.stderr)
        sys.exit(f"capsule2kn: kn.py add failed for {p['seat']} ({sid[:8]})")
    OUT.mkdir(parents=True, exist_ok=True)
    with open(p["path"], "a") as f:  # after a successful add, so a failed add never duplicates text;
        f.write(p["text"])           # append: items from earlier imports cite this file


def read_records(spec):
    text = sys.stdin.read() if spec == "-" else Path(spec).read_text()
    recs = []
    for n, line in enumerate(text.splitlines(), 1):
        if line.strip():
            try:
                recs.append(json.loads(line))
            except json.JSONDecodeError as e:
                sys.exit(f"capsule2kn: {spec}:{n}: not JSON ({e})")
    return recs


def run_one(entries, sid, label, a, router):
    routed, corrections, skipped = plan(entries, sid, router, existing_index(), getattr(a, "all", False))
    total = sum(len(v) for v in routed.values())
    parts = ", ".join(f"{s} {len(v)}" for s, v in sorted(routed.items())) or "none"
    print(f"{sid[:8]} '{label}': {total} new item(s) -> {parts}; {len(corrections)} walk-back(s); skipped {skipped}")
    if a.verbose:
        for s, lst in sorted(routed.items()):
            for e in lst:
                print(f"  {s:<16} {e['why']:<22} {e['id']}")
    prepared = [prepare_seat(seat, sid, label, lst) for seat, lst in sorted(routed.items())]
    bad = [(p["seat"], p["hits"][:3]) for p in prepared if p["hits"]]
    if bad:
        sys.exit(f"capsule2kn: POSSIBLE SECRET in {sid[:8]} harvest for {bad}; nothing written")
    if not a.dry_run:
        for p in prepared:
            write_seat(p, sid)
    planned = {e["id"]: seat for seat, lst in routed.items() for e in lst if not e["obsolete"]}
    apply_corrections(corrections, sid, a.dry_run, planned)


def seat_repo(seat):
    """The seat's only repo (for bare `#123` PR refs), else None."""
    for s in kn.team_cfg().get("seat", []):
        if s.get("name") == seat:
            repos = s.get("repos") or []
            return repos[0] if len(repos) == 1 else None
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seat", required=True, help="seat the thread is linked to (default destination)")
    ap.add_argument("--harvest", metavar="FILE|-", help="`capsule harvest export` JSONL")
    ap.add_argument("--thread", help="session id the harvest file came from (required with --harvest)")
    ap.add_argument("--session", action="append", help="capsule mode: thread whose capsule.json to import")
    ap.add_argument("--route", action="store_true", help="route items to other seats using team.toml")
    ap.add_argument("--all", action="store_true",
                    help="harvest mode: also keep never-imported obsolete records as superseded history "
                         "(walk-backs of already imported items are applied either way)")
    ap.add_argument("--skip-tasks", action="store_true", help="capsule mode: drop active_task items")
    ap.add_argument("--label", help="title for the out/harvest file (default: thread id)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true", help="print each item's seat and routing reason")
    a = ap.parse_args()
    if bool(a.harvest) == bool(a.session):
        ap.error("give exactly one of --harvest FILE or --session SID")
    kn.seat_dir(a.seat)
    router = Router(a.seat, a.route)
    if a.harvest:
        if not a.thread or not re.match(r"^[0-9a-f-]{8,}$", a.thread):
            ap.error("--harvest needs --thread <session id>")
        run_one(from_harvest(read_records(a.harvest), a.thread, seat_repo(a.seat)), a.thread,
                a.label or a.thread[:8], a, router)
        return
    for sid in a.session:
        entries, label = from_capsule(sid, a.skip_tasks, seat_repo(a.seat))
        run_one(entries, sid, a.label or label, a, router)


if __name__ == "__main__":
    main()
