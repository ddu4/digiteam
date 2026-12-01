#!/usr/bin/env python3
"""seatmap.py: the context map of a folder and the seat proposal built from it (design §8.1 "Seat suggestion").

`map_folder()` is deterministic and read-only. It finds areas (top-level directories, one level deeper for a
directory over the seat budget), docs and their headings, coupling between areas (shared commits), your activity,
external knowledge (checkouts and systems the docs are about) and the plan (a design doc's milestones table).
`propose()` pre-clusters the map into seats by the proposal rules: budget, cohesion, distinct knowledge, timing,
profile seats. Each seat gets `owns`, starting knowledge, a `why` that cites the map's numbers, and the contracts
between seats. The agent in /team create presents the proposal; the human edits it before applying.
Sizes are tokens, estimated as bytes / 4.
"""
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import draft as D
import preflight as PF

SEAT_BUDGET = 60_000  # tokens: about 30% of a 200k window, the rest left for work
COUPLED = 0.3  # areas that change together this often (shared / either) stay in one seat
EXTERNAL_MIN = 10_000  # tokens of material before an external system may get its own seat
MIN_AREA = SEAT_BUDGET // 10  # an area smaller than this joins the seat it changes with most
COMMITS = 300
ACTIVITY_DAYS = 90
SKIP_DIRS = {".git", ".team", ".cmux", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".pytest_cache",
             ".mypy_cache", ".tox", ".next", "target", ".idea", ".vscode"}
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs"}
DOC_DIRS = {"docs", "doc"}
GENERIC = {"lib", "src", "pkg", "packages", "internal", "app", "apps", "cmd", "source"}
SERVICE_FILES = ("Dockerfile", "docker-compose.yml", "docker-compose.yaml", "compose.yaml", "Procfile", "fly.toml",
                 "app.yaml", "serverless.yml", "Chart.yaml")
TEXT_EXT = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".rb", ".sh", ".md",
            ".toml", ".json", ".yaml", ".yml", ".html", ".css", ".c", ".h", ".cpp", ".swift", ".cs", ".php", ".sql"}
LANG = {".py": "Python", ".js": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript", ".ts": "TypeScript",
        ".tsx": "TypeScript", ".jsx": "JavaScript", ".go": "Go", ".rs": "Rust", ".java": "Java", ".kt": "Kotlin",
        ".rb": "Ruby", ".sh": "Shell", ".md": "Markdown", ".html": "HTML", ".css": "CSS", ".c": "C", ".h": "C",
        ".cpp": "C++", ".swift": "Swift", ".cs": "C#", ".php": "PHP", ".sql": "SQL", ".toml": "TOML",
        ".json": "JSON", ".yaml": "YAML", ".yml": "YAML"}
LOCKFILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock", "poetry.lock", "go.sum", "uv.lock",
             "Gemfile.lock", "composer.lock", "Pipfile.lock", "bun.lockb", "npm-shrinkwrap.json"}
KNOWLEDGE_DIRS = {"research", "reference", "references", "external"}
PATH_RE = re.compile(r"(?<![\w/.-])(~/[\w.-]+(?:/[\w.-]+)*|/(?:Users|home)/[\w.-]+(?:/[\w.-]+)+)")


def tok(n):
    return int(n) // 4


def _is_test(rel):
    parts = rel.split("/")
    base = parts[-1]
    return (any(p in TEST_DIRS for p in parts[:-1]) or base.startswith("test_") or base.endswith("_test.py")
            or re.search(r"\.(test|spec)\.[cm]?[jt]sx?$", base) is not None or base.endswith("_test.go"))


def _skip(rel):
    parts = rel.split("/")
    return any(p in SKIP_DIRS for p in parts[:-1]) or parts[0] in SKIP_DIRS


def files_of(folder):
    """[(relpath, bytes)] of the folder: git's tracked files when it is a repo, else a walk (generated dirs skipped)."""
    rc, out = PF.git(folder, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    names = [n for n in out.split("\0") if n] if rc == 0 and out else None
    if names is None:
        names = []
        for d, dirs, fs in os.walk(folder):
            dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
            rel = os.path.relpath(d, folder)
            names += [f if rel == "." else f"{rel}/{f}" for f in fs]
    out = []
    for n in sorted(set(names)):
        if _skip(n) or os.path.basename(n) in LOCKFILES:
            continue
        p = os.path.join(folder, n)
        try:
            st = os.stat(p)
        except OSError:
            continue
        if os.path.isfile(p) and _text(p, n):
            out.append((n, st.st_size))
    return out


def _text(path, rel):
    """Source and docs count, assets don't: a known text extension, else no NUL byte in the first 1 KB."""
    if os.path.splitext(rel)[1].lower() in TEXT_EXT:
        return True
    try:
        with open(path, "rb") as f:
            return b"\0" not in f.read(1024)
    except OSError:
        return False


def _area_path(rel, roots):
    """The area a file belongs to: the longest area path that is a prefix of it."""
    best = None
    for r in roots:
        if r == "." or rel == r or rel.startswith(r + "/"):
            if best is None or (r != "." and (best == "." or len(r) > len(best))):
                best = r
    return best


def _descend(top, files):
    """A directory holding a single subdirectory and no files is named by that subdirectory (lib → lib/pkg)."""
    path = top
    while True:
        inner = [f[len(path) + 1:] for f, _ in files if f.startswith(path + "/")]
        if not inner or any("/" not in x for x in inner):
            return path
        subs = {x.split("/")[0] for x in inner}
        if len(subs) != 1:
            return path
        path = f"{path}/{subs.pop()}"


def _summ(path, fs, kind):
    code = sum(tok(b) for f, b in fs if not _is_test(f))
    tests = sum(tok(b) for f, b in fs if _is_test(f))
    langs = Counter(LANG.get(os.path.splitext(f)[1]) for f, _ in fs if LANG.get(os.path.splitext(f)[1]))
    tdirs = sorted({"/".join(f.split("/")[:i + 1]) for f, _ in fs for i, p in enumerate(f.split("/")[:-1])
                    if p in TEST_DIRS})
    tdirs = [d for d in tdirs if not any(d.startswith(o + "/") for o in tdirs)]
    if kind == "code" and fs and tests and not code:
        kind = "tests"
    return {"path": path, "kind": kind, "files": len(fs), "tokens": code + tests, "code_tokens": code,
            "test_tokens": tests, "languages": [lang for lang, _ in langs.most_common(3)], "test_dirs": tdirs}


def areas_of(files, budget=SEAT_BUDGET):
    """Top-level directories (root files are area "."), one level further for a directory whose code exceeds the
    budget. A docs/ directory of markdown is kind "docs"; a directory of tests only is kind "tests"."""
    tops = sorted({f.split("/")[0] for f, _ in files if "/" in f})
    out = []
    root = [(f, b) for f, b in files if "/" not in f]
    if root:
        out.append(_summ(".", root, "root"))
    for t in tops:
        fs = [(f, b) for f, b in files if f.startswith(t + "/")]
        kind = "docs" if t in DOC_DIRS and all(f.endswith((".md", ".png", ".svg", ".jpg", ".gif")) for f, _ in fs) \
            else "code"
        path = _descend(t, fs)
        a = _summ(path, fs, kind)
        if kind != "docs" and a["code_tokens"] > budget:
            subs = sorted({f[len(path) + 1:].split("/")[0] for f, _ in fs if "/" in f[len(path) + 1:]})
            direct = [(f, b) for f, b in fs if "/" not in f[len(path) + 1:]]
            parts = [_summ(f"{path}/{s}", [(f, b) for f, b in fs if f.startswith(f"{path}/{s}/")], "code")
                     for s in subs]
            if direct:
                parts.append(_summ(f"{path}/.", direct, "code"))
            if len(subs) < 2:  # nothing to divide: one directory of files stays one area
                out.append(a)
                continue
            for p in parts:
                p["parent"] = path
            out += parts
        else:
            out.append(a)
    return out


def _headings(text):
    """## sections of a markdown doc: [{title, tokens, text}] (the text is dropped from the map's output)."""
    secs, cur = [], {"title": "(top)", "lines": []}
    for line in text.split("\n"):
        m = re.match(r"^#{2,3} (.+)$", line)
        if m:
            secs.append(cur)
            cur = {"title": m.group(1).strip(), "lines": []}
        cur["lines"].append(line)
    secs.append(cur)
    return [{"title": s["title"], "text": "\n".join(s["lines"]), "tokens": tok(len("\n".join(s["lines"]).encode()))}
            for s in secs if s["lines"] and (s["title"] != "(top)" or "".join(s["lines"]).strip())]


def _mentions(text, areas):
    """How often a text names each area by path: `lib/pkg`, `core/`, `` `bin` `` (a bare word is no path). A split
    directory's own name counts for its `<dir>/.` area, else for its largest part."""
    def count(p, bare=False):
        """`bare`: the directory itself (`core/`, `` `core` ``), not a path inside it (core/scripts/x.py)."""
        p = re.escape(p)
        if bare:
            pat = rf"(?<![\w./-]){p}/(?![\w.-])|`{p}/?`"
        else:
            pat = rf"(?<![\w./-]){p}(?![\w-])" if "/" in p else rf"(?<![\w./-]){p}/|`{p}`"
        return len(re.findall(pat, text))

    out = {}
    paths = {a["path"] for a in areas}
    for a in areas:
        if a["path"] == "." or a["kind"] == "docs":
            continue
        split = a["path"].endswith("/.")
        n = count(a["path"][:-2] if split else a["path"], bare=split)
        if n:
            out[a["path"]] = n
    for par in sorted({a["parent"] for a in areas if a.get("parent")} - {p[:-2] for p in paths if p.endswith("/.")}):
        n = count(par, bare=True)
        if n:
            big = max((a for a in areas if a.get("parent") == par), key=lambda a: (a["tokens"], a["path"]))["path"]
            out[big] = out.get(big, 0) + n
    return out


def _read(path, limit=2_000_000):
    try:
        with open(path, "rb") as f:
            return f.read(limit).decode("utf-8", errors="replace")
    except OSError:
        return ""


def docs_of(folder, files, areas, refs=()):
    """Design and research documents: markdown under docs/ and at the root, plus --ref files."""
    paths = [f for f, _ in files if f.endswith(".md") and ("/" not in f or f.split("/")[0] in DOC_DIRS)]
    out = []
    for rel in paths + [r for r in refs if os.path.isfile(r)]:
        full = rel if os.path.isabs(rel) else os.path.join(folder, rel)
        text = _read(full)
        secs = _headings(text)
        out.append({"path": rel if not os.path.isabs(rel) else _home(rel), "abs": full, "ref": os.path.isabs(rel),
                    "tokens": tok(len(text.encode())), "headings": secs, "names": _mentions(text, areas)})
    return out


def _home(p):
    h = os.path.expanduser("~")
    return "~" + p[len(h):] if p == h or p.startswith(h + os.sep) else p


def _repo_root(path):
    rc, out = PF.git(path, "rev-parse", "--git-common-dir")
    if rc != 0 or not out:
        return None
    d = out if os.path.isabs(out) else os.path.join(path, out)
    return os.path.realpath(d)


def checkouts_named(folder, docs, refs=()):
    """Other checkouts the docs reference (`~/x/y`, absolute paths) that exist on this machine, plus --ref dirs:
    {name: {path, tokens}}. The folder itself, paths inside it and worktrees of its repo are left out."""
    me, mine = os.path.realpath(folder), _repo_root(folder)
    seen = {}
    cands = [m for d in docs for s in d["headings"] for m in PATH_RE.findall(s["text"])]
    cands += [r for r in refs if os.path.isdir(r)]
    for c in cands:
        p = os.path.expanduser(c.rstrip("/.,"))
        while p and not os.path.isdir(p):
            p = os.path.dirname(p)
        if not p or p in ("/", os.path.expanduser("~")):
            continue
        rp = os.path.realpath(p)
        if rp == me or rp.startswith(me + os.sep) or me.startswith(rp + os.sep):
            continue
        top = _repo_toplevel(rp)
        if not top:
            continue
        if mine and _repo_root(top) == mine:
            continue  # a worktree of this repo
        name = os.path.basename(top)
        seen.setdefault(name, {"path": _home(top), "abs": top})
    for name, c in seen.items():
        n = sum(b for _, b in files_of(c["abs"])[:5000])
        c["tokens"] = tok(n)
    return seen


def _repo_toplevel(p):
    rc, out = PF.git(p, "rev-parse", "--show-toplevel")
    return os.path.realpath(out) if rc == 0 and out else None


def _variants(name):
    """Words a doc or milestone uses for a system: claude-code → claude-code, claude code, claude_code."""
    base = name.lower()
    return {base, base.replace("-", " "), base.replace("-", "_")}


def _count_words(text, name):
    t = text.lower()
    return sum(len(re.findall(rf"(?<![\w-]){re.escape(v)}(?![\w-])", t)) for v in _variants(name))


def plan_of(docs, areas, systems):
    """The milestones table of the first doc that has one: [{id, text, doc, areas, systems}]."""
    for d in docs:
        for s in d["headings"]:
            if "milestone" not in s["title"].lower():
                continue
            rows = []
            for line in s["text"].split("\n"):
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if len(cells) < 2 or not re.match(r"^[A-Z]?\d+[a-z]?$|^M\d+\w*$", cells[0]):
                    continue
                text = " | ".join(cells[1:])
                rows.append({"id": cells[0], "text": text, "doc": d["path"],
                             "areas": sorted(_mentions(text, areas)),
                             "systems": sorted(n for n in systems if _count_words(text, n))})
            if rows:
                return rows
    return []


def systems_of(docs, areas, checkouts, plan_docs=()):
    """External systems: research docs grouped by the checkout they're about (pi-host, pi-durable → pi), else one
    system per doc. A doc whose name holds an area's name (team-core → core) is that area's knowledge instead.
    {name: {docs: [path], tokens, checkout}}"""
    area_names = {a["path"].split("/")[0] for a in areas if a["kind"] in ("code", "tests") and a["path"] != "."}
    out = {}
    for d in docs:
        if d["path"] in plan_docs or not (d["ref"] or KNOWLEDGE_DIRS & set(d["path"].split("/")[:-1])):
            continue  # the design doc, READMEs and guides are about the folder itself
        stem = os.path.splitext(os.path.basename(d["path"]))[0].lower()
        parts = stem.split("-")
        key = next((c for c in sorted(checkouts, key=len, reverse=True) if stem == c or stem.startswith(c + "-")), None)
        if key is None and any(p in area_names for p in parts):
            continue
        key = key or stem
        s = out.setdefault(key, {"docs": [], "tokens": 0, "checkout": None})
        s["docs"].append(d["path"])
        s["tokens"] += d["tokens"]
    for name, c in checkouts.items():
        if name in out:
            out[name]["checkout"] = c["path"]
    return out


def commits_of(folder, n=COMMITS, since=None, author=None):
    """[[relpath, …]] for the last n non-merge commits (newest first)."""
    args = ["log", f"-n{n}", "--no-merges", "--name-only", "--format=%x00"]
    if since:
        args.append(f"--since={since}")
    if author:
        args.append(f"--author={author}")
    rc, out = PF.git(folder, *args, "--", ".")
    if rc != 0:
        return []
    rc2, prefix = PF.git(folder, "rev-parse", "--show-prefix")
    pre = prefix.strip() if rc2 == 0 else ""
    res = []
    for chunk in out.split("\0")[1:]:
        fs = [x.strip() for x in chunk.strip().split("\n") if x.strip()]
        res.append([f[len(pre):] if pre and f.startswith(pre) else f for f in fs])
    return res


def coupling_of(commits, areas):
    """Per pair of areas: commits that changed both / commits that changed either (docs and their commits apart)."""
    roots = [a["path"][:-2] if a["path"].endswith("/.") else a["path"] for a in areas]
    by_root = {(a["path"][:-2] if a["path"].endswith("/.") else a["path"]): a["path"] for a in areas
               if a["kind"] != "docs"}
    touched = []
    for fs in commits:
        s = set()
        for f in fs:
            r = _area_path(f, [r for r in roots if r != "."] + ["."])
            if r is None:
                continue
            path = by_root.get(r)
            if r != "." and path and path.endswith("/.") and "/" in f[len(r) + 1:]:
                continue  # a file in a split area's subdir that is no longer there
            if path:
                s.add(path)
        if s:
            touched.append(s)
    per = Counter(a for s in touched for a in s)
    pairs = Counter((x, y) for s in touched for x in s for y in s if x < y)
    return {"commits": len(commits), "per_area": dict(sorted(per.items())), "sets": [sorted(s) for s in touched if len(s) > 1],
            "pairs": [{"a": x, "b": y, "both": n, "either": per[x] + per[y] - n,
                       "coupling": round(n / (per[x] + per[y] - n), 2)} for (x, y), n in sorted(pairs.items())]}


def activity_of(folder, areas, sessions=(), now=None, days=ACTIVITY_DAYS):
    """Your commits (git user.email) and the sessions whose cwd is in each area, over `days`."""
    now = now or datetime.now(timezone.utc)
    email = PF.git(folder, "config", "user.email")[1].strip()
    mine = commits_of(folder, n=5000, since=f"{days}.days", author=email) if email else []
    paths = [a["path"] for a in areas if a["kind"] != "docs"]
    roots = {(a["path"][:-2] if a["path"].endswith("/.") else a["path"]): a["path"] for a in areas}
    out = {p: {"my_commits": 0, "sessions": 0} for p in paths}
    sets = []
    for fs in mine:
        hit = {roots.get(_area_path(f, list(roots))) for f in fs} & set(out)
        for p in hit:
            out[p]["my_commits"] += 1
        if hit:
            sets.append(sorted(hit))
    base = os.path.realpath(folder)
    cut = now - timedelta(days=days)
    for s in sessions:
        cwd = os.path.realpath(s.get("cwd") or "") if s.get("cwd") else ""
        if not cwd or not (cwd == base or cwd.startswith(base + os.sep)):
            continue
        la = _ts(s.get("last_activity"))
        if la and la < cut:
            continue
        rel = os.path.relpath(cwd, base)
        p = roots.get(_area_path("" if rel == "." else rel + "/x", list(roots)) or ".")
        if p in out:
            out[p]["sessions"] += 1
    return {"days": days, "author": email or None, "areas": out, "my_commit_sets": sets}


def _ts(s):
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def uses_of(folder, files, areas, systems):
    """How often each code area's files name each system (its doc stem, e.g. cmux, claude-code / claude code)."""
    out = defaultdict(dict)
    if not systems:
        return {}
    roots = {(a["path"][:-2] if a["path"].endswith("/.") else a["path"]): a["path"] for a in areas}
    kinds = {a["path"]: a["kind"] for a in areas}
    word = {v: name for name in systems for v in _variants(name)}
    rx = re.compile(r"(?<![\w-])(" + "|".join(re.escape(v) for v in sorted(word, key=len, reverse=True)) + r")(?![\w-])")
    budget = 50_000_000  # bytes scanned at most
    for f, b in files:
        if os.path.splitext(f)[1] not in TEXT_EXT or b > 400_000 or budget <= 0:
            continue
        r = roots.get(_area_path(f, list(roots)))
        if not r or kinds.get(r) == "docs":
            continue
        budget -= b
        for v in rx.findall(_read(os.path.join(folder, f)).lower()):
            out[word[v]][r] = out[word[v]].get(r, 0) + 1
    return {k: dict(sorted(v.items())) for k, v in out.items()}


def map_folder(folder, refs=(), sessions=(), now=None, budget=SEAT_BUDGET):
    """The context map (design §8.1 step 1)."""
    folder = os.path.abspath(os.path.expanduser(folder))
    budget = budget or SEAT_BUDGET
    refs = [os.path.abspath(os.path.expanduser(r)) for r in refs]
    files = files_of(folder)
    areas = areas_of(files, budget)
    docs = docs_of(folder, files, areas, refs)
    checkouts = checkouts_named(folder, docs, refs)
    plan = plan_of(docs, areas, set(checkouts) | {os.path.splitext(os.path.basename(d["path"]))[0].lower()
                                                  for d in docs})
    plan_docs = {p["doc"] for p in plan}
    systems = systems_of(docs, areas, checkouts, plan_docs)
    for name, s in systems.items():
        s["milestones"] = [p["id"] for p in plan if _count_words(p["text"], name)]
    for p in plan:
        p["systems"] = sorted(n for n in systems if _count_words(p["text"], n))
    coupling = coupling_of(commits_of(folder), areas)
    uses = uses_of(folder, files, areas, systems)
    services = sorted(f for f, _ in files if os.path.basename(f) in SERVICE_FILES or f.startswith(("k8s/", "helm/",
                                                                                                    "deploy/")))
    rc, top = PF.git(folder, "rev-parse", "--show-toplevel")
    return {"version": VERSION, "folder": folder,
            "repo": os.path.basename(top.strip()) if rc == 0 and top else os.path.basename(folder),
            "budget": budget, "areas": areas,
            "docs": [{k: v for k, v in d.items() if k != "abs"} | {"headings": [{"title": h["title"], "tokens": h["tokens"]}
                                                                                for h in d["headings"]],
                                                                   "design_sections": _design_sections(d, areas)}
                     for d in docs],
            "coupling": coupling, "activity": activity_of(folder, areas, sessions, now),
            "external": {"checkouts": {k: {"path": v["path"], "tokens": v["tokens"]} for k, v in checkouts.items()},
                         "systems": systems, "uses": uses},
            "plan": plan, "services": services[:20]}


TERM_RE = re.compile(r"`([^`\n]{3,60})`")
CONTRACT_HINT = re.compile(r"\.(json|jsonl|toml|ya?ml)\b|--json|schema|\bCLI\b|\bverbs?\b|fields?\b", re.I)


def _design_sections(d, areas):
    """Per section of a doc: the areas it names, and the contract-like terms it uses (files, `--json`, schemas)."""
    out = []
    for h in d["headings"]:
        n = _mentions(h["text"], areas)
        if n:
            terms = list(dict.fromkeys(t for t in TERM_RE.findall(h["text"]) if CONTRACT_HINT.search(t)))[:8]
            out.append({"title": h["title"], "tokens": h["tokens"], "names": n, "terms": terms})
    return out


# ---------- proposal (design §8.1 step 2) ----------
VERSION = 1  # of the map and the proposal shape (the team-builder canvas reads it, design §8.1)
SEAT_FIELDS = ("name", "role", "repos", "repo_paths", "areas", "owns", "entities", "external", "staffing",
               "knowledge", "milestones", "tokens", "why")
MIN_SEAT = 10_000  # code tokens before an area stands as its own seat (a seat's own start costs about that much)
MIN_COMMITS = 3  # an area changed in fewer commits has no coupling evidence: it joins by shared commits or parent
FEW_COMMITS = 30  # a repo with less history (a squashed import: one commit touches every area) has no coupling
# evidence at all: seats split by size and docs, and say so
PROFILE_SEATS = ("supervisor", "reviewer", "ops", "access", "presenter")


def _k(n):
    return f"{n / 1000:.1f}k"


def _seat_name(paths, areas):
    """Named after its largest area: a split directory's name when the seat holds most of it, else the part's."""
    big = max(paths, key=lambda p: (areas[p]["code_tokens"], areas[p]["tokens"], p))
    a = areas[big]
    top = big.split("/")[0]
    par = a.get("parent")
    whole = sum(x["code_tokens"] for x in areas.values() if x.get("parent") == par) if par else 0
    held = sum(areas[p]["code_tokens"] for p in paths if areas[p].get("parent") == par) if par else 0
    if par and held * 2 >= whole:
        name = par.split("/")[-1]
    elif par:
        name = big.split("/")[-1]
    elif top in GENERIC and "/" in big:
        name = big.split("/")[-1]
    else:
        name = top
    name = re.sub(r"[^a-z0-9-]+", "-", name.lower().lstrip(".")).strip("-") or "main"
    return name + "-code" if name in PROFILE_SEATS else name


def _glob(path):
    if path == ".":
        return "./*"
    return path[:-2] + "/*" if path.endswith("/.") else path + "/**"


def propose(m, profile="dev", presenter=False, budget=None):
    """Seats for a folder from its map: {seats, contracts, flags, budget}. Rules (design §8.1): cohesion (areas with
    coupling >= COUPLED stay together), small areas join the seat they change with most, an external system with
    >= EXTERNAL_MIN tokens of material, >= 2 milestones and a checkout gets its own read-only seat (else its material
    goes to the seat that names it most), budget, timing, profile seats."""
    budget = budget or m.get("budget") or SEAT_BUDGET
    areas = {a["path"]: a for a in m["areas"] if a["kind"] != "docs"}
    per = m["coupling"]["per_area"]
    sets = [set(x) for x in m["coupling"].get("sets") or []]
    parent = {p: p for p in areas}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    n_commits = m["coupling"].get("commits", 0)
    few = bool(areas) and n_commits < FEW_COMMITS
    unknown = f"coupling unknown: {n_commits} commit(s) of history (under {FEW_COMMITS}); seats split by size and docs"
    if few:
        per, sets = {}, []  # no evidence: no cohesion, no shared-commit joins, no shared-commit contracts
    doc_names = [(d["path"], set(d.get("names") or {})) for d in m["docs"]]
    for pr in ([] if few else m["coupling"]["pairs"]):
        a, b = pr["a"], pr["b"]
        if a not in areas or b not in areas or "." in (a, b):
            continue
        if pr["coupling"] >= COUPLED and per.get(a, 0) >= MIN_COMMITS and per.get(b, 0) >= MIN_COMMITS:
            parent[find(a)] = find(b)
    groups = defaultdict(list)
    for p in areas:
        groups[find(p)].append(p)
    clusters = [sorted(v) for v in groups.values()]
    code = lambda ps: sum(areas[p]["code_tokens"] for p in ps)
    # a part of a split directory needs its own history (MIN_COMMITS) to stand apart from its siblings
    evident = lambda p: few or not areas[p].get("parent") or per.get(p, 0) >= MIN_COMMITS  # few: size alone
    stands = [c for c in clusters if code(c) >= MIN_SEAT and any(areas[p]["kind"] == "code" and evident(p) for p in c)]
    rest = [c for c in clusters if c not in stands]
    notes = defaultdict(list)
    if not stands:  # a small folder: one seat; an empty one: profile seats only
        stands, rest = ([sorted(areas)] if areas else []), []
    for c in sorted(rest, key=lambda c: (-code(c), c)):
        own = [p for p in c if p != "."] or c
        shared = {i: sum(1 for st in sets if st & set(own) and st & (set(t) - {"."})) for i, t in enumerate(stands)}
        best = max(shared, key=lambda i: (shared[i], code(stands[i])))
        if shared[best]:
            why = f"shares {shared[best]} commit(s) with it"
        else:
            par = {areas[p].get("parent") for p in own} - {None}
            by_par = {i: sum(areas[q]["code_tokens"] for q in t if areas[q].get("parent") in par) for i, t in enumerate(stands)}
            by_doc = {i: [d for d, names in doc_names if names & set(own) and names & set(t)] for i, t in enumerate(stands)}
            if par and max(by_par.values()):
                best = max(by_par, key=lambda i: (by_par[i], code(stands[i])))
                why = f"part of {sorted(par)[0]}/"
            elif few and any(by_doc.values()):
                best = min(by_doc, key=lambda i: (-len(by_doc[i]), code(stands[i]), sorted(stands[i])))  # areas break ties
                why = f"coupling unknown; a doc names both ({', '.join(by_doc[best][:2])})"
            elif few:  # keep seats under the budget: the smallest takes it
                best = min(range(len(stands)), key=lambda i: (code(stands[i]), sorted(stands[i])))  # not area order
                why = "coupling unknown, the smallest seat"
            else:
                best = max(range(len(stands)), key=lambda i: code(stands[i]))
                why = "no shared commits; the largest seat"
        for p in c:
            notes[best].append((p, why))
        stands[best] = sorted(stands[best] + c)
    docs = {d["path"]: d for d in m["docs"]}
    plan = m.get("plan") or []
    plan_docs = {r["doc"] for r in plan}
    systems = m["external"]["systems"]
    uses = m["external"].get("uses") or {}
    seats = []
    for i, ps in enumerate(stands):
        seats.append({"name": _seat_name(ps, areas), "areas": ps, "systems": [], "knowledge": [], "notes": notes[i]})
    names = Counter()
    for st in seats:
        names[st["name"]] += 1
        if names[st["name"]] > 1:
            st["name"] = f"{st['name']}-{names[st['name']]}"

    def doc_score(st, dpaths):
        return sum(docs[d]["names"].get(p, 0) for d in dpaths if d in docs for p in st["areas"])

    def use_density(st, name):
        size = sum(areas[p]["tokens"] for p in st["areas"]) or 1
        return sum((uses.get(name) or {}).get(p, 0) for p in st["areas"]) / size * 1000

    externals, unread = [], []
    for name, sy in sorted(systems.items()):
        ms = sy.get("milestones") or []
        if sy["tokens"] >= EXTERNAL_MIN and len(ms) >= 2 and sy.get("checkout"):
            externals.append((name, sy))
            continue
        if not seats:
            continue
        best = max(seats, key=lambda st: (doc_score(st, sy["docs"]), use_density(st, name), -seats.index(st)))
        if not doc_score(best, sy["docs"]) and not use_density(best, name):
            unread.append(f"{name} ({_k(sy['tokens'])} of docs: {', '.join(sy['docs'])}): no seat's code or docs name "
                          "it; reference only")
            continue
        reason = (f"its docs name this seat's areas {doc_score(best, sy['docs'])} times" if doc_score(best, sy["docs"])
                  else f"this seat's code names it most ({use_density(best, name):.2f} per 1k tokens)")
        best["systems"].append(name)
        best["knowledge"] += [{"path": d, "tokens": docs[d]["tokens"]} for d in sy["docs"] if d in docs]
        cause = ("under " + _k(EXTERNAL_MIN)) if sy["tokens"] < EXTERNAL_MIN else (
            f"{len(ms)} milestone(s)" if len(ms) < 2 else "no checkout to read")
        best.setdefault("why_sys", []).append(f"{name} ({_k(sy['tokens'])} of docs, {cause}) is read here: {reason}")
    sys_docs = {d for sy in systems.values() for d in sy["docs"]}
    for d in m["docs"]:  # an area's own research doc (team-core → core), and --ref docs about an area
        if d["path"] in sys_docs or d["path"] in plan_docs or ("/" not in d["path"] and not d.get("ref")):
            continue
        stem = os.path.splitext(os.path.basename(d["path"]))[0].lower().split("-")
        hit = [st for st in seats if st["name"] in stem or any(p.split("/")[0] in stem for p in st["areas"])]
        if hit:
            hit[0]["knowledge"].append({"path": d["path"], "tokens": d["tokens"]})
    design = [docs[x] for x in plan_docs if x in docs] or [d for d in m["docs"] if "design" in d["path"].lower()][:1]
    for st in seats:
        secs = sorted(((sum(s["names"].get(p, 0) for p in st["areas"]), s) for d in design
                       for s in d.get("design_sections") or []), key=lambda x: -x[0])
        secs = [(n, s) for n, s in secs if n][:3]
        if secs:
            st["knowledge"].append({"path": design[0]["path"], "sections": [s["title"] for _, s in secs],
                                    "tokens": sum(s["tokens"] for _, s in secs)})
    act = (m.get("activity") or {}).get("areas") or {}
    ids = [r["id"] for r in plan]

    def first_milestone(st):
        hits = [r["id"] for r in plan if set(r.get("areas") or []) & set(st["areas"])
                or set(r.get("systems") or []) & set(st["systems"])
                or re.search(rf"(?<![\w-]){re.escape(st['name'])}(?![\w-])", r["text"], re.I)]
        return hits[0] if hits else None

    out = []
    for st in seats:
        ps = st["areas"]
        c, t = code(ps), sum(areas[p]["test_tokens"] for p in ps)
        kn = sum(k["tokens"] for k in st["knowledge"])
        msets = (m.get("activity") or {}).get("my_commit_sets")
        mine = (sum(1 for x in msets if set(x) & set(ps)) if msets is not None  # each commit once per seat
                else max([(act.get(p) or {}).get("my_commits", 0) for p in ps] or [0]))
        sess = sum((act.get(p) or {}).get("sessions", 0) for p in ps)
        fm = first_milestone(st)
        why = [f"owns {', '.join(ps)}: {_k(c)} tokens of code" + (f" (+{_k(t)} of tests)" if t else "")]
        if few:
            why.append(unknown)
        inner = [pr for pr in ([] if few else m["coupling"]["pairs"]) if pr["a"] in ps and pr["b"] in ps and pr["coupling"] >= COUPLED
                 and "." not in (pr["a"], pr["b"]) and min(per.get(pr["a"], 0), per.get(pr["b"], 0)) >= MIN_COMMITS]
        if inner:
            top = max(inner, key=lambda pr: (pr["coupling"], pr["both"]))
            why.append(f"changes together: {top['a']} and {top['b']} coupling {top['coupling']} "
                       f"({top['both']} of {top['either']} commits)")
        why += [f"{p} joins: {r}" for p, r in st["notes"] if areas[p]["tokens"] >= 1000]
        why += st.get("why_sys", [])
        start = c + kn
        if start > budget:
            why.append(f"starting context {_k(start)} is over the {_k(budget)} budget, but its areas change together: "
                       "one seat that reads selectively (split only along a boundary you can write down as a contract)")
        else:
            why.append(f"starting context {_k(start)} of the {_k(budget)} budget")
        if (fm and ids.index(fm) <= 1) or mine >= MIN_COMMITS:
            staffing = "active"
        elif fm:
            staffing = "lazy"
        else:
            staffing = "dormant" if not mine and not sess else "lazy"
        why.append(f"{staffing}: first milestone {fm or 'none'}; your commits in {(m.get('activity') or {}).get('days', ACTIVITY_DAYS)}"
                   f" days: {mine}" + (f", sessions: {sess}" if sess else ""))
        out.append({"name": st["name"], "role": "repo", "repos": [m["repo"]], "areas": ps,
                    "owns": [_glob(p) for p in ps], "entities": sorted({st["name"], *(p.split("/")[-1].lstrip(".")
                                                                                      for p in ps if p not in (".",) and not p.endswith("/.")), *st["systems"]} - {""}),
                    "staffing": staffing, "knowledge": st["knowledge"], "milestones": [fm] if fm else [],
                    "tokens": {"code": c, "tests": t, "knowledge": kn, "start": start}, "why": why})
    taken = {s["name"] for s in out} | set(PROFILE_SEATS)
    for name, sy in externals:
        ms = sy["milestones"]
        sname = base = re.sub(r"[^a-z0-9-]+", "-", name)
        n = 1
        while sname in taken:
            n += 1
            sname = f"{base}-{n}"
        taken.add(sname)
        repo = os.path.basename(sy["checkout"].rstrip("/"))
        out.append({"name": sname, "role": "repo", "repos": [repo],
                    "repo_paths": {repo: os.path.expanduser(sy["checkout"])}, "areas": [], "owns": [],
                    "entities": [name], "external": True,
                    "staffing": "active" if ids and ids.index(ms[0]) <= 1 else "lazy",
                    "knowledge": [{"path": d, "tokens": docs[d]["tokens"]} for d in sy["docs"] if d in docs],
                    "milestones": ms, "tokens": {"code": 0, "tests": 0, "knowledge": sy["tokens"], "start": sy["tokens"]},
                    "why": [f"{name}: {_k(sy['tokens'])} of docs ({', '.join(sy['docs'])}) and {len(ms)} milestones "
                            f"({', '.join(ms)}) depend on it: its own seat, read-only on the checkout {sy['checkout']}"]})
    profile_seats = []
    if profile == "dev":
        profile_seats.append({"name": "reviewer", "role": "reviewer", "staffing": "active",
                              "why": ["dev profile: a reviewer for team PRs and design answers"]})
        if m.get("services"):
            profile_seats.append({"name": "ops", "role": "ops", "staffing": "lazy",
                                  "why": [f"running services ({', '.join(m['services'][:3])})"]})
    else:
        profile_seats += [{"name": "access", "role": "access", "staffing": "active", "why": ["profile default"]},
                          {"name": "reviewer", "role": "reviewer", "staffing": "active", "why": ["profile default"]}]
    if presenter:
        profile_seats.append({"name": "presenter", "role": "presenter", "staffing": "active", "why": ["you asked for one"]})
    for ps in profile_seats:
        ps["knowledge"] = [{"path": d["path"], "tokens": d["tokens"]} for d in design] if ps["role"] == "reviewer" else []
    contracts = []
    code_seats = [s for s in out if s["areas"]]
    for i, a in enumerate(code_seats):
        for b in code_seats[i + 1:]:
            shared = sum(1 for st in sets if st & set(a["areas"]) - {"."} and st & set(b["areas"]) - {"."})
            terms = [t for d in design for sec in d.get("design_sections") or []
                     if set(sec["names"]) & set(a["areas"]) and set(sec["names"]) & set(b["areas"]) for t in sec["terms"]]
            if shared or terms:
                contracts.append({"seats": [a["name"], b["name"]], "shared_commits": shared,
                                  "hints": list(dict.fromkeys(terms))[:6]})
    flags = [f"{s['name']}: over the {_k(budget)} budget ({_k(s['tokens']['start'])})" for s in out
             if s["tokens"]["start"] > budget] + unread
    if few:
        flags.append(f"{n_commits} commit(s) of history: coupling unknown, seats split by size and docs")
    seats_out = []
    for s in out + profile_seats:  # every seat has every field; its own team files too, as the draft defaults them
        s["owns"] = list(s.get("owns") or []) + D.default_owns(s, profile)
        kn = sum(k["tokens"] for k in s.get("knowledge") or [])
        defaults = {"repos": [], "repo_paths": {}, "areas": [], "entities": [], "external": False, "knowledge": [],
                    "milestones": [], "tokens": {"code": 0, "tests": 0, "knowledge": kn, "start": kn}}
        seats_out.append({k: s[k] if k in s else defaults[k] for k in SEAT_FIELDS})
    return {"version": VERSION, "seats": seats_out, "contracts": contracts, "flags": flags, "budget": budget}


def render_map(m):
    act = (m.get("activity") or {}).get("areas") or {}
    L = [f"folder: {m['folder']} (repo {m['repo']}); seat budget {_k(m['budget'])} tokens (bytes / 4)", "areas:"]
    for a in m["areas"]:
        ac = act.get(a["path"]) or {}
        L.append(f"  {a['path']:<28} {a['kind']:<6} {_k(a['code_tokens']):>7} code {_k(a['test_tokens']):>7} tests  "
                 f"{', '.join(a['languages']):<24} your commits {ac.get('my_commits', 0)}, sessions {ac.get('sessions', 0)}")
    L.append("docs:")
    for d in m["docs"]:
        named = ", ".join(f"{k} {v}" for k, v in sorted(d["names"].items(), key=lambda x: -x[1])[:5])
        L.append(f"  {d['path']:<40} {_k(d['tokens']):>7}  {len(d['headings'])} sections" + (f"; names {named}" if named else ""))
    c = m["coupling"]
    L.append(f"coupling (last {c['commits']} commits; changed both / changed either, >= {COUPLED}):"
             + (f" unknown, under {FEW_COMMITS} commits: the proposal ignores it" if c["commits"] < FEW_COMMITS else ""))
    L += [f"  {p['a']} ~ {p['b']}: {p['coupling']} ({p['both']} of {p['either']})" for p in c["pairs"]
          if p["coupling"] >= COUPLED and p["both"] >= 2] or ["  none"]
    ext = m["external"]
    L.append("external knowledge:")
    L += [f"  checkout {k}: {v['path']} ({_k(v['tokens'])})" for k, v in sorted(ext["checkouts"].items())]
    L += [f"  system {k}: {_k(v['tokens'])} of docs ({', '.join(v['docs'])}); milestones {', '.join(v.get('milestones') or []) or 'none'}"
          + (f"; checkout {v['checkout']}" if v.get("checkout") else "") for k, v in sorted(ext["systems"].items())]
    if m["plan"]:
        L.append(f"plan ({m['plan'][0]['doc']}):")
        L += [f"  {r['id']:<5} areas {', '.join(r['areas']) or '-'}; systems {', '.join(r['systems']) or '-'}" for r in m["plan"]]
    L.append(f"services: {', '.join(m['services']) or 'none'}")
    return "\n".join(L)


def render_proposal(r):
    L = []
    for s in r["seats"]:
        L.append(f"{s['name']:<14} {s['role']:<9} {s['staffing']:<8} owns {', '.join(s.get('owns') or []) or '-'}")
        L += [f"    why: {w}" for w in s["why"]]
        L += [f"    knowledge: {k['path']}" + (" " + "; ".join(f"§{t}" for t in k["sections"]) if k.get("sections") else "")
              + f" ({_k(k['tokens'])})" for k in s.get("knowledge") or []]
    L += [f"contract {' / '.join(c['seats'])}: {c['shared_commits']} shared commit(s)"
          + (f"; candidates {', '.join(c['hints'])}" if c["hints"] else "") for c in r["contracts"]]
    L += [f"flag: {f}" for f in r["flags"]]
    return "\n".join(L)
