"""`team` — the runtime CLI (runtime--core §2)."""
import argparse
import json
import os
import sys

from . import cmux, config, hooks, lifecycle
from . import status as status_mod
from .errors import OK, USAGE, TeamError
from .root import find_root

CMUX_VERBS = ("view", "watch")


def build_parser():
    p = argparse.ArgumentParser(prog="team", description="digiteam runtime: seats as Claude Code background sessions")
    p.add_argument("--root", help="the context root (the shim passes it; else found from CLAUDE_PROJECT_DIR or the cwd)")
    p.add_argument("--version", action="version", version=f"%(prog)s {config.plugin_version()}")
    sub = p.add_subparsers(dest="verb", metavar="verb", required=True)
    s = sub.add_parser("up", help="respawn stopped or failed members; --revive a removed one")
    s.add_argument("members", nargs="*")
    s.add_argument("--revive", action="store_true")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("down", help="stop members on purpose (a send won't wake them)")
    s.add_argument("members", nargs="*")
    s.add_argument("--rm", action="store_true")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("wake", help="respawn a stopped member so a send reaches it (the hook's verb)")
    s.add_argument("member")
    s.add_argument("--timeout", type=float, default=30.0)
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("status", help="members and open assignments")
    s.add_argument("--json", action="store_true")
    s.add_argument("--guard", action="store_true")
    s = sub.add_parser("staff", help="launch one member and record its ids")
    s.add_argument("member")
    s.add_argument("--assignment", required=True)
    s.add_argument("--adopt", metavar="JOB_ID")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("reseat", help="replace a seat's session with a fresh one that resumes from its knowledge")
    s.add_argument("member")
    s.add_argument("--yes", action="store_true", help="act (the supervisor, after the human approves); else the plan")
    s.add_argument("--assignment", help="A-<nnn> the resume prompt reports to (required with --yes)")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("compact", help="compact an idle member's conversation in place (same job, session and name)")
    s.add_argument("member")
    s.add_argument("--focus", help="what the summary must keep (one line)")
    s.add_argument("--timeout", type=float, default=lifecycle.COMPACT_TIMEOUT)
    s.add_argument("--cold", action="store_true", help="compact even when its prompt cache has expired (one uncached call)")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("doctor", help="versions, daemon env, provider, names, orphans")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("hook", help="the plugin's hooks (hooks/hooks.json); reads the hook input on stdin")
    s.add_argument("event", choices=hooks.EVENTS)
    cmux.add_parsers(sub)  # view, watch: the cmux view (design §7.6)
    return p


def _print_results(results, as_json):
    if as_json:
        print(json.dumps({"version": 1, "results": [r.as_json() for r in results]}, indent=1))
    else:
        for r in results:
            print(r.text())
    return lifecycle.exit_code(results)


def _status_fixture(path):
    """runtime--cmux §1.6: print a v1 fixture instead (a stub for cmux before M1)."""
    try:
        doc = json.loads(open(path).read())
    except (OSError, ValueError) as e:
        raise TeamError(f"CLAUDE_TEAM_STATUS_FIXTURE {path}: {e}", 4) from e
    problems = status_mod.validate(doc)
    if problems:
        raise TeamError(f"CLAUDE_TEAM_STATUS_FIXTURE {path}: " + "; ".join(problems), 4)
    print(json.dumps(doc, indent=1))
    return OK


def run(args):
    if args.verb == "hook":  # finds its own root (CLAUDE_PROJECT_DIR, then the input's cwd); silent outside a team
        return hooks.run(args.event, sys.stdin, sys.stdout)
    if args.verb == "status" and args.json and os.environ.get("CLAUDE_TEAM_STATUS_FIXTURE"):
        return _status_fixture(os.environ["CLAUDE_TEAM_STATUS_FIXTURE"])
    root = find_root(args.root, cwd=os.getcwd(), project_dir=os.environ.get("CLAUDE_PROJECT_DIR"))
    if args.verb in CMUX_VERBS:
        return cmux.run(args, root)
    ctx = lifecycle.make_ctx(root)
    if args.verb == "status":
        doc = lifecycle.status_doc(ctx, guard=args.guard)
        print(status_mod.dumps(doc) if args.json else status_mod.render_text(doc))
        return OK
    if args.verb == "doctor":
        checks = lifecycle.doctor(ctx)
        if args.json:
            print(json.dumps({"version": 1, "checks": checks}, indent=1))
        else:
            for c in checks:
                print(f"{c['level']:<5} {c['check']}: {c['detail']}")
        return 1 if any(c["level"] == "fail" for c in checks) else OK
    if args.verb == "wake":
        r = lifecycle.wake(ctx, args.member, timeout=args.timeout)
        print(json.dumps({"version": 1, **r.as_json()}) if args.json else r.detail)
        return r.code
    if args.verb == "up":
        return _print_results(lifecycle.up(ctx, args.members, revive=args.revive), args.json)
    if args.verb == "down":
        return _print_results(lifecycle.down(ctx, args.members, rm=args.rm), args.json)
    if args.verb == "staff":
        return _print_results(lifecycle.staff(ctx, args.member, args.assignment, adopt=args.adopt), args.json)
    if args.verb in ("reseat", "compact"):
        r = (lifecycle.reseat(ctx, args.member, assignment=args.assignment, yes=args.yes) if args.verb == "reseat"
             else lifecycle.compact(ctx, args.member, focus=args.focus, timeout=args.timeout, cold=args.cold))
        print(json.dumps({"version": 1, **r.as_json()}) if args.json else r.text())
        return r.code
    raise TeamError(f"unknown verb {args.verb}", USAGE)


def main(argv=None):
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else USAGE
    try:
        return run(args)
    except TeamError as e:
        print(f"team: {e}", file=sys.stderr)
        return e.code
