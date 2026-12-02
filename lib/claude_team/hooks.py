"""The plugin's hooks (design §7.2), run as `team hook <event>` from hooks/hooks.json with the hook input on stdin:

- `pre-send` (PreToolUse, SendMessage): when `to` names a member of this root's team, `wake` it; deny the send with
  wake's "NOT delivered" line unless wake succeeds (runtime--core §2.2 "wake by state");
- `post-send` (PostToolUse, SendMessage): append the send to `.team/run/mail.jsonl`;
- `session-start` (SessionStart, members only): the roster and open assignments as context, and a warning when the
  session's env holds terminal-control names;
- `pre-search` (PreToolUse, Bash): inside a team root, deny a recursive search of `/`, the home folder (or a folder
  above it) or one of macOS's privacy-protected home folders (protocol rule 12, design §7.4): a daemon started from
  a cmux terminal makes macOS ask for Photos, Music and App Data access "for cmux" when a seat walks them.

A hook runs in every session where the plugin is enabled, so outside a team it prints nothing and allows: no live
`.team/` above CLAUDE_PROJECT_DIR or the input's cwd, a team that isn't on the claude host, or a target that isn't a
member. The root never comes from a team environment variable (runtime--core §2.1).
"""
import json
import os
import pwd
import re
import shlex
import tomllib

from . import envguard, lifecycle
from .errors import OK, TeamError
from .root import find_root

EVENTS = ("pre-send", "post-send", "session-start", "pre-search")
LINE_MAX = 200


def read_input(stream):
    try:
        data = json.load(stream)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def team_ctx(inp, env, make_ctx=lifecycle.make_ctx):
    """The team this session belongs to, or None (not a team session, or not ours to act on)."""
    try:
        root = find_root(None, cwd=inp.get("cwd") or os.getcwd(), project_dir=env.get("CLAUDE_PROJECT_DIR"))
        ctx = make_ctx(root)
    except TeamError:
        return None
    ctx.caller_session = inp.get("session_id") or env.get("CLAUDE_CODE_SESSION_ID") or None
    return ctx


def _target(inp):
    if inp.get("tool_name") != "SendMessage":
        return None
    ti = inp.get("tool_input") if isinstance(inp.get("tool_input"), dict) else {}
    to = ti.get("to") or ti.get("recipient")
    return to.strip() if isinstance(to, str) and to.strip() else None


def member_named(ctx, records, name):
    """The member of this team whose recorded session name is `name` (names are opaque: never parsed)."""
    return next((m for m in ctx.team.members() if (records.get(m) or {}).get("name") == name), None)


def down_by_launch_record(ctx, name):
    """Without core: the member whose launch record names `name` and that has a down record → its refusal line."""
    for m in ctx.team.members():
        argv = (ctx.run.launch(m) or {}).get("argv") or []
        if "--name" in argv and argv[argv.index("--name") + 1:argv.index("--name") + 2] == [name]:
            down = ctx.run.down(m)
            if down:
                return lifecycle.held_line(m, down)
    return None


def deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def pre_send(inp, env, make_ctx=lifecycle.make_ctx):
    to = _target(inp)
    if not to:
        return None
    ctx = team_ctx(inp, env, make_ctx)
    if ctx is None:
        return None
    try:
        records = ctx.core.members()
    except TeamError as e:
        held = down_by_launch_record(ctx, to)  # runtime's own files still say who is down
        if held:
            return deny(held)
        return {"systemMessage": f"digiteam: can't read the team at {ctx.root} ({e}); the send to {to} was not "
                                 "checked: if that member is stopped it won't receive it (nothing queues)"}
    member = member_named(ctx, records, to)
    if member is None:
        return None
    try:
        r = lifecycle.wake(ctx, member, records=records)
    except TeamError as e:
        return deny(f"NOT delivered: {e}")
    return None if r.code == OK else deny(r.detail)


def _response(inp):
    resp = inp.get("tool_response")
    if isinstance(resp, str):
        try:
            resp = json.loads(resp)
        except ValueError:
            return {}
    return resp if isinstance(resp, dict) else {}


def first_line(ti):
    text = next((ti[k] for k in ("message", "content") if isinstance(ti.get(k), str) and ti[k].strip()), "")
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= LINE_MAX else line[:LINE_MAX - 1] + "…"


def post_send(inp, env, make_ctx=lifecycle.make_ctx):
    to = _target(inp)
    if not to:
        return None
    resp = _response(inp)
    if resp.get("success") is False:
        return None
    ctx = team_ctx(inp, env, make_ctx)
    if ctx is None:
        return None
    try:
        records = ctx.core.members()
    except TeamError:
        return None  # the log is best effort: the send already happened
    to_member = member_named(ctx, records, to)
    try:
        from_member = session_member(ctx, records)  # a fresh seat can send before `team staff` records it
    except TeamError:
        from_member = ctx.caller(records)
    if to_member is None and from_member is None:
        return None
    sender = from_member or (f"session:{ctx.caller_session}" if ctx.caller_session else "unknown")
    ctx.run.append_mail({"at": ctx.clock(), "from": sender, "to": to_member or to, "msg_id": resp.get("msg_id"),
                         "line": first_line(inp.get("tool_input") or {})})
    return None


def session_member(ctx, records):
    """The member this session runs as: by its recorded session id, else (a fresh launch that `team staff` hasn't
    recorded yet) by the name on its job's row."""
    m = ctx.caller(records)
    if m or not ctx.caller_session:
        return m
    row = next((r for r in ctx.claude.agents() if r.session_id == ctx.caller_session and r.background), None)
    return member_named(ctx, records, row.name) if row is not None else None


def roster(doc, me):
    lines = [f"digiteam: you are `{me}` of the team `{doc['team']}` (root {doc['root']}). Members; send with "
             "SendMessage to the name, even when ListAgents doesn't list it:"]
    for m in doc["members"]:
        if m["staffed"]:
            lines.append(f"- {m['member']}: `{m['name']}` ({m['state']})" + (" ← you" if m["member"] == me else ""))
    unstaffed = [m["member"] for m in doc["members"] if not m["staffed"]]
    if unstaffed:
        lines.append(f"Not staffed: {', '.join(unstaffed)}.")
    if doc["assignments"]:
        lines.append("Open assignments:")
        lines += [f"- {a.get('id', '')} {a.get('seat', '')}: {str(a.get('summary', ''))[:100]} [{a.get('status', '')}]"
                  for a in doc["assignments"][:20]]
    return "\n".join(lines)


def env_warning(env):
    names = sorted(n for n in env if envguard.is_terminal_control(n) or envguard.is_team_name(n))
    if not names:
        return None
    return (f"digiteam: this session's environment holds terminal-control or team names ({', '.join(names)}): the "
            "claude daemon was started from a terminal and hands them to every seat. Run `.team/bin/team doctor`; "
            "the fix is `team down`, `claude daemon stop --any`, then `team up`.")


def session_start(inp, env, make_ctx=lifecycle.make_ctx):
    ctx = team_ctx(inp, env, make_ctx)
    if ctx is None:
        return None
    try:
        records = ctx.core.members()
        me = session_member(ctx, records)
    except TeamError:
        return None
    if me is None:
        return None
    try:
        context = roster(lifecycle.status_doc(ctx), me)
    except TeamError as e:
        context = f"digiteam: you are `{me}` of the team `{ctx.team.name}`; the roster is unavailable ({e})."
    warning = env_warning(env)
    out = {"hookSpecificOutput": {"hookEventName": "SessionStart",
                                  "additionalContext": context + (f"\n\n{warning}" if warning else "")}}
    if warning:
        out["systemMessage"] = warning
    return out


# ---------- pre-search: no recursive search of /, ~ or $HOME (protocol rule 12) ----------

# macOS asks for privacy (TCC) access when a process walks these; under a daemon started from cmux it asks "for cmux".
PROTECTED = ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Movies", "Library", "Library/Containers",
             "Library/Group Containers", "Library/Mobile Documents")
WRAPPERS = {"sudo", "command", "builtin", "exec", "time", "nice", "nohup", "env", "caffeinate", "timeout", "xargs"}
WRAPPER_VALUES = {"sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-U"}, "env": {"-u", "-C", "-S"}, "nice": {"-n"},
                  "timeout": {"-s", "-k", "--signal", "--kill-after"},
                  "xargs": {"-n", "-I", "-J", "-L", "-P", "-R", "-S", "-s", "-d", "-E", "-a"}}
SHELLS = {"sh", "bash", "zsh", "dash"}
OPERATORS = set(";&|()")
REDIRECTS = {">", ">>", "<", "<<", "<<<", ">&", "<&", "&>", "&>>", ">|"}
# options whose value is the next word (so it isn't read as a path)
VALUE_OPTS = {
    "rg": {"-t", "-T", "-g", "-m", "-A", "-B", "-C", "-j", "-M", "-E", "--type", "--type-not", "--glob", "--iglob",
           "--max-count", "--max-depth", "--max-filesize", "--context", "--before-context", "--after-context",
           "--threads", "--encoding", "--sort", "--sortr", "--color", "--colors", "--replace", "-r"},
    "fd": {"-e", "-E", "-t", "-d", "-x", "-X", "-S", "-c", "-j", "--extension", "--exclude", "--type", "--max-depth",
           "--min-depth", "--exact-depth", "--exec", "--exec-batch", "--size", "--changed-within", "--changed-before",
           "--color", "--threads", "--owner", "--max-results", "--format"},
    "grep": {"-A", "-B", "-C", "-m", "-d", "-D", "--context", "--max-count", "--include", "--exclude",
             "--exclude-dir", "--color", "--colour", "--label", "--binary-files", "--devices", "--directories"},
    "du": {"-d", "-B", "-t", "--max-depth", "--block-size", "--threshold", "--exclude", "--time-style"},
    "ls": set(),
    "tree": {"-L", "-P", "-I", "-o", "-H", "-T", "--filelimit", "--timefmt", "--charset", "--sort"},
}
PATTERN_OPTS = {"rg": {"-e", "-f", "--regexp", "--file"}, "grep": {"-e", "-f", "--regexp", "--file"}}
PATH_OPTS = {"fd": {"--search-path", "--base-directory"}}
GREPS = {"grep", "egrep", "fgrep", "rgrep", "ggrep"}


HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
GLOB = set("*?[")


def _uncomment(line):
    """The line up to a `#` that starts a word outside quotes (`a#b` and `' #x'` are words, not comments)."""
    quote, prev = None, " "
    for i, c in enumerate(line):
        if quote:
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "#" and (prev.isspace() or prev in ";&|()"):
            return line[:i]
        prev = c
    return line


def _lines(command):
    """The command's lines without `#` comments and without heredoc bodies, which are data unless a shell reads
    them (`bash <<EOF`, `cat <<EOF | sh`)."""
    out, end, keep = [], None, False
    for line in (command or "").splitlines():
        if end is not None:
            if line.strip() == end:
                end = None
            elif keep:
                out.append(_uncomment(line))
            continue
        line = _uncomment(line)
        m = HEREDOC_RE.search(line)
        if m:
            end = m.group(2)
            keep = any(os.path.basename(w) in SHELLS for w in line.replace("|", " | ").split())
        out.append(line)
    return out


def _words(command):
    """Shell words with operators as their own words; a newline ends a command like `;`. Never raises: an
    unbalanced quote falls back to a plain split."""
    text = ";".join(_lines(command))
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=";&|()<>")
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:
        for op in ";|&()":
            text = text.replace(op, f" {op} ")
        return text.split()


def _segments(words):
    """Simple commands, and the operators between them as plain strings (so `(`/`)` can scope a `cd`)."""
    seg = []
    for w in words:
        if w and set(w) <= OPERATORS:
            if seg:
                yield seg
            seg = []
            yield from (c for c in w if c in "()")
        else:
            seg.append(w)
    if seg:
        yield seg


def _expand(word, home):
    for var in ("${HOME}", "$HOME"):
        if word == var or word.startswith(var + "/"):
            word = home + word[len(var):]
    if word == "~" or word.startswith("~/"):
        word = home + word[1:]
    return word


def _resolve(word, cwd, home):
    """The folder a path word names; for a glob, the folder it lists (`~/*` → the home folder). None when a
    variable or `~user` makes it unknowable."""
    word = _expand(word, home)
    if word.startswith("~"):
        user, _, rest = word[1:].partition("/")
        try:
            word = pwd.getpwnam(user).pw_dir + ("/" + rest if rest else "")
        except (KeyError, ValueError):
            return None
    if "$" in word or "`" in word:
        return None
    if GLOB & set(word):
        parts = word.split("/")
        word = "/".join(parts[:next(i for i, x in enumerate(parts) if GLOB & set(x))]) or ("/" if word.startswith("/") else ".")
    return os.path.normpath(word if os.path.isabs(word) else os.path.join(cwd or "/", word))


def is_broad(path, home):
    """`/`, the home folder or a folder above it, or a privacy-protected folder in it (exactly; inside one passes).
    macOS folders are case-insensitive, so the comparison is too."""
    if path is None:
        return False
    path = path.lower()
    home = os.path.normpath(home).lower() if home else None
    if path == "/":
        return True
    if home and (path == home or home.startswith(path.rstrip("/") + "/")):
        return True
    return bool(home) and path in {os.path.join(home, p).lower() for p in PROTECTED}


def _drop_redirects(seg):
    out, skip = [], False
    for i, w in enumerate(seg):
        if skip:
            skip = False
            continue
        if w in REDIRECTS:
            skip = True
            continue
        if w.isdigit() and seg[i + 1:i + 2] and seg[i + 1] in REDIRECTS:
            continue  # the fd of `2>/dev/null`
        out.append(w)
    return out


def _strip(seg):
    """Drop redirections, leading VAR=value words and wrappers (sudo, time, timeout, env, xargs, …) with their
    options."""
    out = _drop_redirects(seg)
    while out:
        head = os.path.basename(out[0])
        if "=" in out[0] and out[0].split("=", 1)[0].isidentifier():
            out.pop(0)
            continue
        if head not in WRAPPERS:
            break
        out.pop(0)
        takes = WRAPPER_VALUES.get(head, set())
        while out and out[0].startswith("-") and out[0] != "-":
            opt = out.pop(0)
            if opt in takes and out:
                out.pop(0)
        if head == "timeout" and out:
            out.pop(0)  # the duration
        if head == "nice" and out and out[0].lstrip("-").isdigit():
            out.pop(0)
    return out


def _shell_script(seg):
    """The script of `sh -c '…'` / `bash -lc "…"`, else None."""
    for i, a in enumerate(seg[1:], 1):
        if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
            return seg[i + 1] if i + 1 < len(seg) else None
    return None


def _shallow_find(args):
    """`find / -maxdepth 0|1` lists one folder's entries: not a walk."""
    return any(a == "-maxdepth" and args[i + 1:i + 2] in (["0"], ["1"]) for i, a in enumerate(args))
def _search_paths(tool, args):
    """The folders a search command walks (words, unresolved), [] when it doesn't recurse, None when it searches
    the cwd."""
    if tool in ("find", "bfs"):
        if _shallow_find(args):
            return []
        paths, i = [], 0
        while i < len(args) and args[i] in ("-H", "-L", "-P", "-E", "-X", "-s", "-x", "-d", "-O0", "-O1", "-O2", "-O3"):
            i += 1
        while i < len(args):
            a = args[i]
            if a == "-f" and i + 1 < len(args):
                paths.append(args[i + 1])
                i += 2
                continue
            if a.startswith("-") or a in ("(", "!", ")") or a.startswith("("):
                break
            paths.append(a)
            i += 1
        return paths or None
    key = "grep" if tool in GREPS else tool
    if key == "grep" and tool != "rgrep":
        rec = any(a in ("--recursive", "--dereference-recursive", "--directories=recurse")
                  or (a in ("-d", "--directories") and args[i + 1:i + 2] == ["recurse"])
                  or (a.startswith("-") and not a.startswith("--") and a not in ("-d",) and ("r" in a[1:] or "R" in a[1:]))
                  for i, a in enumerate(args))
        if not rec:
            return []
    if key == "tree" and any(a in ("-L", "--level") and args[i + 1:i + 2] in (["0"], ["1"]) for i, a in enumerate(args)):
        return []  # one level: a listing, not a walk
    if key == "ls":
        if not any(a == "--recursive" or (a.startswith("-") and not a.startswith("--") and "R" in a[1:]) for a in args):
            return []
    values, patterns, path_opts = VALUE_OPTS.get(key, set()), PATTERN_OPTS.get(key, set()), PATH_OPTS.get(key, set())
    positional, explicit, pattern_given, i = [], [], False, 0
    while i < len(args):
        a = args[i]
        if a == "--":
            positional += args[i + 1:]
            break
        opt = a.split("=", 1)[0]
        if opt in path_opts:
            explicit.append(a.split("=", 1)[1] if "=" in a else (args[i + 1] if i + 1 < len(args) else ""))
            i += 1 if "=" in a else 2
            continue
        if opt in patterns:
            pattern_given = True
            i += 1 if "=" in a or (len(a) > 2 and not a.startswith("--")) else 2
            continue
        if a in values:
            i += 2
            continue
        if a.startswith("-") and a != "-":
            i += 1
            continue
        positional.append(a)
        i += 1
    takes_pattern = key in ("rg", "grep", "fd") and not pattern_given
    if key == "rg" and any(a in ("--files", "--type-list") for a in args):
        takes_pattern = False
    paths = explicit + (positional[1:] if takes_pattern else positional)
    return paths or None


SEARCHERS = {"find", "bfs", "fd", "fdfind", "rg", "du", "ls", "tree", *GREPS}


def broad_searches(command, cwd, home):
    """[(tool, folder)] for each recursive search in a Bash command that walks a broad folder (see is_broad)."""
    found, cwd, stack, prev, dirs = [], cwd or "/", [], None, []
    for seg in _segments(_words(command or "")):
        if seg == "(":
            stack.append(cwd)
            continue
        if seg == ")":
            cwd = stack.pop() if stack else cwd
            continue
        seg = _strip(seg)
        if not seg:
            continue
        tool = os.path.basename(seg[0])
        if tool in ("cd", "pushd", "popd"):
            target = next((a for a in seg[1:] if a == "-" or not a.startswith("-")), None)
            if tool == "popd":
                new = dirs.pop() if dirs else cwd
            elif target == "-":
                new = prev or cwd
            else:
                new = _resolve(target or "~", cwd, home) or cwd
            if tool == "pushd":
                dirs.append(cwd)
            prev, cwd = cwd, new
            continue
        if tool == "eval":
            found += broad_searches(" ".join(seg[1:]), cwd, home)
            continue
        if tool in SHELLS:
            script = _shell_script(seg)
            if script:
                found += broad_searches(script, cwd, home)
            continue
        if tool not in SEARCHERS:
            continue
        tool = "fd" if tool == "fdfind" else tool
        paths = _search_paths(tool, seg[1:])
        for w in (["."] if paths is None else paths):
            p = _resolve(w, cwd, home)
            if is_broad(p, home):
                found.append((tool, p))
    return found


def _worktree_root(root):
    try:
        team = tomllib.loads((root / ".team" / "team.toml").read_text()).get("team") or {}
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return team.get("worktree_root")


def pre_search(inp, env, make_ctx=None):
    if inp.get("tool_name") != "Bash":
        return None
    ti = inp.get("tool_input") if isinstance(inp.get("tool_input"), dict) else {}
    command = ti.get("command")
    if not isinstance(command, str):
        return None
    home = env.get("HOME") or os.path.expanduser("~")
    cwd = inp.get("cwd") or os.getcwd()
    hits = broad_searches(command, cwd, home)
    if not hits:
        return None
    try:
        root = find_root(None, cwd=cwd, project_dir=env.get("CLAUDE_PROJECT_DIR"))
    except TeamError:
        return None  # not a team session: the rule is the team's
    where = [str(root), f"{root}/.team/"] + ([w] if (w := _worktree_root(root)) else [])
    what = ", ".join(f"`{t} {p}`" for t, p in dict.fromkeys(hits))
    return deny(f"Not run: {what} searches the whole disk or the home folder (protocol rule 12). Under a claude daemon "
                "started from cmux, macOS then asks for privacy access (Photos, Music, App Data) \"for cmux\". Search "
                f"inside the team's paths instead: {', '.join(where)}, or the repo paths in your card.")


HANDLERS = {"pre-send": pre_send, "post-send": post_send, "session-start": session_start, "pre-search": pre_search}


def run(event, stdin, stdout, env=None, make_ctx=lifecycle.make_ctx):
    """Always exit 0: a hook's decision travels in its JSON output. An internal error lets the tool run (a send to a
    live member must not depend on this hook) and tells the human."""
    env = dict(os.environ) if env is None else env
    inp = read_input(stdin)
    try:
        out = HANDLERS[event](inp, env, make_ctx)
    except Exception as e:  # noqa: BLE001 — never break the session over a hook bug
        out = {"systemMessage": f"digiteam hook {event}: internal error ({type(e).__name__}: {e}); not checked"}
    if out:
        stdout.write(json.dumps(out) + "\n")
    return OK
