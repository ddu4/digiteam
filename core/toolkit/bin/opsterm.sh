#!/usr/bin/env bash
# opsterm.sh: shared ops terminal for the team (tmux sessions driven by agents, watched by the human).
#
# Sessions are named <ops_prefix><context>, where <context> is a kubectl context name (lowercase letters,
# digits and '-'; rename others with `kubectl config rename-context`). One window per incident/request/
# maintenance (I-xxx, Q-xxx, M-xxx) plus "main". Use context "azure" for az CLI work. This script only ever
# touches tmux sessions whose name starts with that prefix. Pods are found by the label app=<app>.
#
#   opsterm.sh start   <context>                         create or reuse session (window "main")
#   opsterm.sh window  <context> <window>                create or reuse a window (e.g. I-001)
#   opsterm.sh auth    <context> <namespace> <app> [win] [--timeout S] read-only pod probe (default 30 s)
#   opsterm.sh run     <context> <window> "<cmd>" [--timeout S] [--lines N] [--approved "<who, when>"]
#   opsterm.sh logs    <context> <window> <namespace> <app> [pod] [--grep RE] [--tail N] [-- kubectl args]
#                                                        kubectl logs of the pod, or of every app=<app> pod
#   opsterm.sh pod     <context> <window> <namespace> <app> [pod]   kubectl exec -it ... -- bash
#                                                        (no pod: the first running app=<app> pod)
#   opsterm.sh exitpod <context> <window>                leave the pod shell, keep the session
#   opsterm.sh reset   <context> <window>                Ctrl-C a stuck command and clear the busy state
#   opsterm.sh capture <context> [window] [lines]        print the pane
#   opsterm.sh azauth  [window]                          read-only `az account show` probe in <prefix>azure
#   opsterm.sh attach-cmd <context>                      print the command for a terminal canvas
#   opsterm.sh human <helper> <context> [window] [args]  print the line the HUMAN types to run a human-only
#                                                        helper ([ops] human_only_helpers) in that window
#   opsterm.sh status                                    team-ops sessions + recorded auth state
#   opsterm.sh stop    <context>                         kill the team-ops session (human request only)
#   opsterm.sh classify "<cmd>"                          print the gate verdict SECRET, MUTATE or ok (no tmux)
#   opsterm.sh classify --batch < cases                  WANT|cmd lines in, one got|want|cmd line out per case
#
# auth/azauth record their result in team.local.json under team.py's lock (.team/.lock, mkdir + pid; a dead
# owner's lock is reclaimed, a live one is waited for up to 15 s).
#
# Exit codes: 0 ok · 1 error · 2 refused by the safety gate · 3 window busy (nothing sent)
#             10 needs human (auth / prompt; nothing typed into the prompt) · 124 timeout
# A progress line shows the pane's last line every OPSTERM_HEARTBEAT seconds (default 10; 0 = off).
#
# Safety (see .team/protocol-ref.md "Incidents"): read-only by default. Mutating commands are refused
# unless --approved names the human approval for this one command. Secret reads (env, printenv, set or
# declare at any command position, incl. after --, sudo/xargs/time/..., sh -c and eval; secret mounts,
# identity certs, token stores, secret helpers, `kubectl get secret -o yaml|json|...`, `kubectl config view
# --raw`, CLI access tokens) are always refused. A helper's `path` output may only feed a `--file`
# argument; piping, redirecting or substituting it anywhere else is a secret read. The gate is a backstop,
# not the control: the human approval rule applies to every command whether or not the regex catches it.
# The gate matches commands, not prose: MUTATE and the redirect check ignore the contents of quoted
# strings that contain whitespace (`observe agent "why did the deploy fail"` is ok), but $(...) and `...`
# inside double quotes count, and a command that hands a string to a shell or interpreter (bash -c, sh -c,
# ssh, eval, watch, tmux, python, awk, ...) is matched in full. `deploy` after a kubectl read verb (get,
# describe, logs, top, rollout status|history) is a resource name, not the deploy command. kubectl global
# options before the verb (-n -s -v, --namespace --context --kubeconfig --cluster --user --server
# --request-timeout) and git global options (-C -c --git-dir --work-tree --no-pager ...) are skipped to
# find the verb; any other option there counts as MUTATE. Escaped or path-qualified commands (\rm,
# /bin/rm) count as the command. Redirect targets must be under /tmp or $TMPDIR and must not contain `..`.
# SECRET always sees the full text. `classify` (one command or --batch) is the same check `run` uses. After
# any gate edit run .team/bin/test-opsterm-gate.sh (team cases: .team/bin/gate-cases.local, WANT|command).
#
# Configuration: .team/team.toml, read once per call with python3 >= 3.11 (tomllib). A team.toml that
# cannot be read stops opsterm (fail closed). Every key is optional. List keys add to the built-in
# defaults, so team.toml can only tighten the gate.
#   [team] ops_prefix             tmux session prefix (fallback [ops] prefix; default "team-ops-")
#   [ops]  secret_helpers         helper script basenames that guard secrets; every *-token.sh counts too.
#                                 `source X` / `. X` of a secret helper -> SECRET
#   [ops]  helper_mutating_verbs  `<secret helper> <verb>` -> MUTATE
#                                 (built in: new rotate create delete set revoke)
#   [ops]  human_only_helpers     any agent mention, run, `source X` or `. X` of these -> SECRET (default none)
#   [ops]  secret_paths           path fragments agents never read (built in: token_ /tokens/): cat, cp, grep,
#                                 echo, jq, ... of them, `< path`, `$(<path)`, or of `$(<secret helper> path ..)`
#                                 -> SECRET
#   [ops]  secret_env             env var names: echo/printf of $NAME or ${NAME}, or NAME= -> SECRET (default none)
#   [ops]  extra_mutate_re        raw ERE (string or list of strings) added as MUTATE alternatives
#   [ops]  extra_secret_re        raw ERE (string or list of strings) added as SECRET alternatives
set -euo pipefail

TEAM_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCAL_JSON="$TEAM_DIR/team.local.json"
INCIDENTS="$TEAM_DIR/incidents"
WORKLOGS=("$TEAM_DIR/incidents" "$TEAM_DIR/requests" "$TEAM_DIR/maintenance")
# No pagers in team windows: a pager blocks the done marker and Ctrl-C does not close it.
NOPAGER=(-e PAGER=cat -e GH_PAGER=cat -e GIT_PAGER=cat -e MANPAGER=cat -e LESS=-FRX -e SYSTEMD_PAGER=cat)

die() { echo "opsterm: $*" >&2; exit 1; }

case "${1:-}" in ""|-h|--help|help) sed -n '2,/^set -euo pipefail/{ /^set -euo pipefail/!p; }' "$0"; exit 0 ;; esac

PY=python3
newer_py() {
  local c
  for c in python3.14 python3.13 python3.12 python3.11 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import tomllib' 2>/dev/null; then echo "$c"; return 0; fi
  done
  return 1
}

load_cfg() {  # one tomllib read of team.toml; prints PREFIX and CFG_* as shell assignments (shlex-quoted)
  "${PY:-python3}" - "$TEAM_DIR/team.toml" <<'PY'
import os, re, shlex, sys

def fail(msg):
    sys.exit(f"opsterm: team.toml: {msg}")

path, data = sys.argv[1], {}
if os.path.exists(path):
    try:
        import tomllib
    except ImportError:
        print(f"opsterm: python3 {sys.version.split()[0]} has no tomllib", file=sys.stderr)
        sys.exit(3)
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        fail(f"{path}: {e}")
team, ops = data.get("team", {}), data.get("ops", {})
if not isinstance(team, dict) or not isinstance(ops, dict):
    fail("[team] and [ops] must be tables")
prefix = team.get("ops_prefix", ops.get("prefix", "team-ops-"))
if not isinstance(prefix, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", prefix):
    fail(f"ops_prefix must be letters, digits, '_' or '-' (got {prefix!r})")

def strs(key, default=(), pattern=None, what="non-empty strings"):
    v = ops.get(key, [])
    if isinstance(v, str) and key.startswith("extra_"):
        v = [v] if v else []
    if not isinstance(v, list) or not all(isinstance(x, str) and x and "\n" not in x for x in v):
        fail(f"[ops] {key} must be a list of {what}")
    bad = [x for x in v if pattern and not re.fullmatch(pattern, x)]
    if bad:
        fail(f"[ops] {key}: invalid {bad} (expected {what})")
    out = list(default)
    out += [x for x in v if x not in out]
    return out

def ere(s):  # literal text -> POSIX ERE
    return "".join("[]]" if c == "]" else "\\^" if c == "^" else "\\\\" if c == "\\"
                   else f"[{c}]" if c in ".[()*+?{}|$" else c for c in s)

def alt(items):
    return "|".join(ere(x) for x in items)

NAME = r"[A-Za-z0-9._+-]+"
cfg = {
    "PREFIX": prefix,
    "CFG_HELPERS": "|".join([ere(x) for x in strs("secret_helpers", (), NAME, "script basenames")]
                            + ["[A-Za-z0-9_-]+-token[.]sh"]),
    "CFG_HELPER_VERBS": alt(strs("helper_mutating_verbs",
                                 ("new", "rotate", "create", "delete", "set", "revoke"),
                                 r"[A-Za-z0-9][A-Za-z0-9_-]*", "verbs")),
    "CFG_HUMAN_ONLY": alt(strs("human_only_helpers", (), NAME, "script basenames")),
    "CFG_SECRET_PATHS": alt(strs("secret_paths", ("token_", "/tokens/"))),
    "CFG_SECRET_ENV": alt(strs("secret_env", (), r"[A-Za-z_][A-Za-z0-9_]*", "environment variable names")),
    "CFG_EXTRA_MUTATE": "|".join(f"({x})" for x in strs("extra_mutate_re", what="EREs")),
    "CFG_EXTRA_SECRET": "|".join(f"({x})" for x in strs("extra_secret_re", what="EREs")),
}
for k, v in cfg.items():
    print(f"{k}={shlex.quote(v)}")
PY
}
rc=0; CFG="$(load_cfg 2>/dev/null)" || rc=$?
if (( rc == 3 )); then
  PY=$(newer_py) || die "python3 has no tomllib and no Python 3.11+ is installed: brew install python@3.12"
  rc=0; CFG="$(load_cfg)" || rc=$?
elif (( rc != 0 )); then
  load_cfg >/dev/null || true
fi
(( rc == 0 )) || die "cannot load $TEAM_DIR/team.toml (see above); nothing done"
eval "$CFG"

AUTH_RE='az login|AADSTS[0-9]+|devicelogin|okta|login\.microsoftonline|https://[^ ]*(auth|login|sso|oauth)|open (the|this) (url|link)|browser|[Pp]assword( for [^ ]+)?:|[Pp]assphrase|kinit|passcode|verification code|2fa|[Mm]ulti-?factor|[Uu]nauthorized|token (has )?expired|re-?authenticat'

# Gate building blocks. L/R: word edges (a path component counts, so .../x-token.sh is a helper).
L='(^|[^A-Za-z0-9_.-])'
R='([^A-Za-z0-9_.-]|$)'
Q="[\"']?"                       # optional closing quote of a quoted helper path
H="($CFG_HELPERS)"               # secret helpers: [ops] secret_helpers + any *-token.sh
SEG='[^;&|]*'                    # the rest of one simple command
READERS='(cat|less|more|head|tail|bat|xxd|od|strings|base64|pbcopy|cp|mv|rsync|curl|echo|printf|grep|egrep|awk|sed|cut|tr|diff|tee|open|code|vi|vim|nano|python3?|node|ruby|perl|jq)'
SPATH="($CFG_SECRET_PATHS|"'([$][(]|`)[^)`]*'"$H$Q"'[[:space:]]+path)'   # secret path or $(<helper> path ...)
# Shells and interpreters that run a quoted string as code: when present, MUTATE sees the full text.
EVAL_RE='(^|[^A-Za-z0-9_.-])(bash|sh|zsh|dash|ksh|fish|su|eval|ssh|watch|tmux|screen|parallel|osascript|python[0-9.]*|node|ruby|perl|awk|gawk)([[:space:]]|$)'
# Command position: start of a command; after `--` or find -exec; after a wrapper (sudo, xargs, env, time, ...)
# and its options; or at the start of the string run by sh -c, eval, or ssh <host>.
WRAP='(sudo|doas|exec|nohup|xargs|command|builtin|time|nice|ionice|env|timeout|stdbuf|unbuffer|chroot|nsenter|watch|caffeinate)'
WARG='([[:space:]]+(-[A-Za-z]([[:space:]]+[^-[:space:];&|][^[:space:];&|]*)?|-[^[:space:];&|]*|[0-9][0-9.]*[smhd]?|[A-Za-z_][A-Za-z0-9_]*=[^[:space:];&|]*))*'
SHC='(bash|sh|zsh|dash|ksh|fish|su)([[:space:]]+-[A-Za-z]+)*[[:space:]]+-[A-Za-z]*c[[:space:]]+'
RSH='ssh([[:space:]]+-[A-Za-z]([[:space:]]+[^-[:space:];&|][^[:space:];&|]*)?)*[[:space:]]+[^-[:space:];&|][^[:space:];&|]*[[:space:]]+'
CMDPOS='(^|[;&|({`][[:space:]]*|[[:space:]]--[[:space:]]+|[[:space:]]-(exec|execdir|ok|okdir)[[:space:]]+|'"$L$WRAP$WARG"'[[:space:]]+|'"$L($SHC|eval[[:space:]]+|$RSH)"'["'"'"']?[[:space:]]*)'
BINPATH='(\\|\\?[A-Za-z0-9_.~${}/-]*/)'   # escaped (\rm) or path-qualified (/bin/rm) command name

METHOD='["'"'"']?([Pp][Oo][Ss][Tt]|[Pp][Uu][Tt]|[Pp][Aa][Tt][Cc][Hh]|[Dd][Ee][Ll][Ee][Tt][Ee])'   # any case
MUTW='(kubectl[[:space:]]+(delete|scale|rollout[[:space:]]+(restart|undo|pause|resume)|edit|apply|patch|replace|annotate|label|cordon|uncordon|drain|taint|create|expose|set|autoscale|cp|debug)|rm[[:space:]]|kill[[:space:]]|(pkill|killall|systemctl|reboot|shutdown|mysql[A-Za-z0-9_-]*|psql|redis-cli)([^./A-Za-z0-9_-]|$)|deploy([[:space:]]|$)|curl([[:space:]][^|;]*)?[[:space:]](-[A-Za-z]*X[[:space:]]*|--request([[:space:]]+|=))'"$METHOD"'|curl([[:space:]][^|;]*)?[[:space:]](-[A-Za-z]*[dFT]|--data[a-z-]*|--form[a-z-]*|--upload-file|--json)([[:space:]=]|$)|tee[[:space:]]|az[[:space:]][^|;&]*[[:space:]](create|delete|update|set|set-[a-z-]+|purge|recover|restore|import|assign|start|stop|restart|add|remove|regenerate|renew|rotate|lock|unlock|grant|revoke|approve|activate|deactivate|deploy|upload|invoke|swap|scale|backup|enable|disable)([[:space:]]|$)|az[[:space:]]([^|;&]*[[:space:]])?rest([[:space:]][^|;&]*)?[[:space:]](--method|-m)([[:space:]]+|=)'"$METHOD"'|terraform[[:space:]]+(apply|destroy|import)|git[[:space:]]+push|gh[[:space:]]+pr[[:space:]]+(merge|ready|review)|gh[[:space:]]+api([[:space:]][^|;&]*)?[[:space:]](-X[[:space:]]*|--method([[:space:]]+|=))'"$METHOD"'|gh[[:space:]]+api([[:space:]][^|;&]*)?[[:space:]](-[fF]|--field|--raw-field|--input)([[:space:]=]|$))'
MUTATE_RE='(^|[;&|(`][[:space:]]*|\s)'"$MUTW|$CMDPOS$BINPATH$MUTW"
MUTATE_RE+="|$L$H$Q[[:space:]]+($CFG_HELPER_VERBS)([[:space:];&|)]|\$)"
MUTATE_RE+="|${L}kubectl[[:space:]]+-|${L}git[[:space:]]+-"   # options KOPT_RE/GOPT_RE could not parse
if [[ -n "$CFG_EXTRA_MUTATE" ]]; then MUTATE_RE+="|$CFG_EXTRA_MUTATE"; fi

# kubectl get of secrets with an output that shows data: any -o/--output but wide|name, or --template
NWN='([^wn[:space:];&|][^[:space:];&|]*|w([^i[:space:];&|][^[:space:];&|]*|i([^d[:space:];&|][^[:space:];&|]*|d([^e[:space:];&|][^[:space:];&|]*|e[^[:space:];&|]+)?)?)?|n([^a[:space:];&|][^[:space:];&|]*|a([^m[:space:];&|][^[:space:];&|]*|m([^e[:space:];&|][^[:space:];&|]*|e[^[:space:];&|]+)?)?)?)'
KOUT="((-o|--output)[[:space:]=]*$NWN([[:space:]]|\$)|--template([[:space:]=]|\$))"
KGET="${L}kubectl([[:space:]]$SEG)?[[:space:]]get$SEG"
# Helper `path` output consumed by a pipe, a stdout redirect or a command substitution (but see FILEARG_RE)
PATHV="$L$H$Q[[:space:]]+path"
PARGS='([[:space:]][^;&|]*)?'

SECRET_RE="$CMDPOS$BINPATH?(env|printenv)([^A-Za-z0-9_./=-]|\$)"                   # environment dumps
SECRET_RE+="|$CMDPOS((set|export|declare|typeset)[[:space:]]*(\$|[;&|)'\"\`])|(declare|typeset)[[:space:]]+-[A-Za-z]*[px]|export[[:space:]]+-p)"
SECRET_RE+='|/var/run/secrets|/run/secrets|identity\.(cert|key)|\.pem\b|\.key\b|/proc/[0-9a-z]+/environ|az[[:space:]]+keyvault[[:space:]]+(secret|key|certificate)[[:space:]]+(show|download|backup)|--query[[:space:]=]+[^[:space:]]?value[^[:space:][]?([[:space:]]|$)|appsettings[[:space:]]+list|--show-values|list-keys|keys[[:space:]]+list|listKeys|listSecrets|list-secrets|show-secret|connection-string|--value[[:space:]=]|--password[[:space:]=]|apim[^|;&]*(subscription[^|;&]*(show|keys)|secret)|subscription-keys|primaryKey|secondaryKey'
SECRET_RE+="|$KGET[[:space:],/]secrets?([[:space:],/]$SEG)?[[:space:]]$KOUT|$KGET[[:space:]]$KOUT($SEG[[:space:],/])?secrets?([[:space:],/]|\$)"
SECRET_RE+="|${L}kubectl([[:space:]]$SEG)?[[:space:]]--raw[[:space:]=]$SEG/secrets"
SECRET_RE+="|${L}kubectl([[:space:]]$SEG)?[[:space:]]config([[:space:]]$SEG)?[[:space:]]--(raw|flatten)([^A-Za-z0-9_-]|\$)"
SECRET_RE+="|${L}az([[:space:]]$SEG)?[[:space:]]get-access-token([^A-Za-z0-9_-]|\$)|${L}gcloud([[:space:]]$SEG)?[[:space:]]print-(access|identity)-token"
SECRET_RE+="|${L}gh[[:space:]]+auth[[:space:]]+token([^A-Za-z0-9_-]|\$)|${L}gh[[:space:]]+auth[[:space:]]+status$SEG[[:space:]](--show-token|-t)([[:space:]]|\$)"
SECRET_RE+="|$L(source|[.])[[:space:]]+([^;&|]*[^A-Za-z0-9_.-])?$H$R"            # source/. of a secret helper
SECRET_RE+="|$L$READERS[[:space:]][^|;&]*$SPATH|<[[:space:]]*[^[:space:]|;&<>]*$SPATH"  # reads of secret paths
SECRET_RE+="|$PATHV$PARGS"'\|([^|]|$)'"|$PATHV$PARGS&>|$PATHV($PARGS[^2-9;&|])?>"   # path piped or redirected
SECRET_RE+='|([$<>][(]|`)[^)`]*'"$H$Q"'[[:space:]]+path'                            # path in $( ), <( ), ` `
if [[ -n "$CFG_HUMAN_ONLY" ]]; then SECRET_RE+="|$L($CFG_HUMAN_ONLY)$R"; fi
if [[ -n "$CFG_SECRET_ENV" ]]; then
  SECRET_RE+="|$L(echo|printf)[[:space:]][^|;&]*[\$][{]?($CFG_SECRET_ENV)([^A-Za-z0-9_]|\$)"
  SECRET_RE+="|(^|[^A-Za-z0-9_\$])($CFG_SECRET_ENV)[[:space:]]*="
fi
if [[ -n "$CFG_EXTRA_SECRET" ]]; then SECRET_RE+="|$CFG_EXTRA_SECRET"; fi
# `--file "$(<helper> path NAME)"` hands the token file to its consumer: the one use of `path` output that is
# not a secret read. Such arguments are replaced before the SECRET check (the command still needs MUTATE).
FILEARG_RE='--file([[:blank:]]+|=)["'"'"']?([$][(]|`)[[:blank:]]*[^[:space:];&|()`<>]*('"$CFG_HELPERS"')["'"'"']?[[:blank:]]+path([[:blank:]]+[^[:space:];&|()`$<>"'"'"']+)*[[:blank:]]*[)`]["'"'"']?'
# kubectl global options before the verb are dropped from the view, so the verb rules see `kubectl <verb>`.
# Known: -n -s -v (value separate, after =, or attached) and --namespace --context --kubeconfig --cluster
# --user --server --request-timeout (separate or =). Anything else between kubectl and the verb is
# unparseable: MUTATE (rule above).
KVAL='[^-[:space:];&|()`<>][^[:space:];&|()`<>]*'
KOPT='([[:blank:]]+(-[nsv]([[:blank:]]+'"$KVAL"'|='"$KVAL"'|[^-=[:space:];&|()`<>][^[:space:];&|()`<>]*)|--(namespace|context|kubeconfig|cluster|user|server|request-timeout)([[:blank:]]+'"$KVAL"'|='"$KVAL"')))'
KOPT_RE='(^|[^A-Za-z0-9_.-])(kubectl)('"$KOPT"'+)[[:blank:]]+('"$KVAL"')'
# git global options before the verb are dropped the same way (-C, -c, --git-dir, --work-tree, --no-pager, ...);
# any other option before the verb is unparseable: MUTATE.
GOPT='([[:blank:]]+(-[Cc][[:blank:]]+'"$KVAL"'|--(git-dir|work-tree|namespace|super-prefix|config-env)([[:blank:]]+'"$KVAL"'|='"$KVAL"')|--exec-path(='"$KVAL"')?|-[pPh]|--(paginate|no-pager|no-replace-objects|bare|literal-pathspecs|glob-pathspecs|noglob-pathspecs|icase-pathspecs|no-optional-locks|version|help|html-path|man-path|info-path)))'
GOPT_RE='(^|[^A-Za-z0-9_.-])git('"$GOPT"'+)([[:blank:]]+'"$KVAL"'|[[:blank:]]*($|[;&|)]))'
# kubectl reads name the Deployment resource `deploy`: there it is a resource, not the deploy command.
KREAD_RE='(^|[^A-Za-z0-9_.-])kubectl[[:blank:]]+(get|describe|logs|top|rollout[[:blank:]]+(status|history))([[:blank:]]+[^;&|`()[:space:]]+)*[[:blank:]]+deploy([[:space:]]|$)'
NL=$'\n'
BSNL=$'\\\n'                     # backslash-newline: a continued line is one command
RSEP=$'\036'                     # record separator between commands for blank_prose
QUOTES="[\"']"

SCRATCH="${TMPDIR:-/tmp}"; SCRATCH="${SCRATCH%/}/team-ops"

# The gate works on a list of commands with a fixed number of processes (one awk, three greps), so a batch
# of cases costs about as much as one. Each command's lines go into TXT; OWN maps a TXT line to its command.
add_lines() {  # add_lines <k> <text>: append text's lines to TXT, each owned by command k
  local rest="$2"
  while :; do
    TXT+="${rest%%"$NL"*}$NL"; OWN[${#OWN[@]}]=$1
    [[ "$rest" == *"$NL"* ]] || break
    rest=${rest#*"$NL"}
  done
}

gate_hits() {  # gate_hits <-i|-> <ERE>: sets HITS to the TXT line numbers that match; a broken ERE stops opsterm
  local out l rc=0
  if [[ "$1" == -i ]]; then out=$(LC_ALL=C grep -niE -e "$2" <<<"${TXT%"$NL"}") || rc=$?
  else out=$(LC_ALL=C grep -nE -e "$2" <<<"${TXT%"$NL"}") || rc=$?; fi
  (( rc < 2 )) || die "gate regex error (check [ops] extra_mutate_re / extra_secret_re in team.toml)"
  HITS=""
  if (( rc == 0 )); then
    while IFS= read -r l; do HITS+=" ${l%%:*}"; done <<<"$out"
  fi
}

blank_prose() {  # blank_prose "<cmd>RS<cmd>RS...": per command, drop the contents of quoted strings that contain
                 # whitespace (prose); the quotes stay, and so do $(...) and `...` inside double quotes (they run)
  printf '%s' "$1" | LC_ALL=C awk '
    BEGIN { RS = "\036"; ORS = "" }
    function close_q() { out = out ((buf ~ /[ \t\n]/) ? subs : buf); q = "" }
    {
      s = $0; n = length(s); out = ""; q = ""; esc = 0
      for (i = 1; i <= n; i++) {
        c = substr(s, i, 1)
        if (q == "") {
          if (esc) esc = 0
          else if (c == "\\") esc = 1
          else if (c == "\047") { q = (substr(out, length(out), 1) == "$") ? "a" : "s"; buf = ""; subs = "" }
          else if (c == "\"") { q = "d"; buf = ""; subs = ""; depth = 0; bt = 0 }
          out = out c; continue
        }
        if (q == "s") { if (c == "\047") { close_q(); out = out c } else buf = buf c; continue }
        if (q == "a") {
          if (esc) esc = 0; else if (c == "\\") esc = 1; else if (c == "\047") { close_q(); out = out c; continue }
          buf = buf c; continue
        }
        inner = (depth > 0 || bt)
        if (esc) { esc = 0; buf = buf c; if (inner) subs = subs c; continue }
        if (c == "\\") { esc = 1; buf = buf c; if (inner) subs = subs c; continue }
        if (depth > 0) {
          buf = buf c; subs = subs c
          if (c == "(") depth++; else if (c == ")" && --depth == 0) subs = subs " "
          continue
        }
        if (bt) { buf = buf c; subs = subs c; if (c == "`") { bt = 0; subs = subs " " }; continue }
        if (c == "$" && substr(s, i + 1, 1) == "(") { buf = buf "$("; subs = subs "$("; depth = 1; i++; continue }
        if (c == "`") { bt = 1; buf = buf c; subs = subs c; continue }
        if (c == "\"") { close_q(); out = out c; continue }
        buf = buf c
      }
      if (q != "") out = out buf      # unterminated quote: keep the text (fail closed)
      print out "\036"
    }'
}

gate_verdicts() {  # GATE_IN[] -> GATE_OUT[] (SECRET, MUTATE or ok) and GATE_VIEW[]. The one gate check behind
                   # classify, classify --batch and run. SECRET sees the full text (minus `--file "$(<helper>
                   # path ..)"` arguments); MUTATE and the redirect check see the view: prose blanked, plus (if
                   # a string is run as code) the full text with quotes turned into spaces, so `bash -c "kubectl
                   # delete ..."` is a command; kubectl/git global options before the verb dropped; kubectl
                   # reads' `deploy` resource renamed
  local k n b m i rec="" res
  local -a full secret quoted evald mutate
  GATE_OUT=() GATE_VIEW=()
  (( ${#GATE_IN[@]} > 0 )) || return 0
  TXT="" OWN=()
  for ((k = 0; k < ${#GATE_IN[@]}; k++)); do
    full[k]=${GATE_IN[k]//"$BSNL"/ }; full[k]=${full[k]//"$RSEP"/ }
    b=${full[k]}; i=0
    if [[ $b == *--file* ]]; then
      while [[ $b =~ $FILEARG_RE ]] && (( i++ < 32 )); do
        m=${BASH_REMATCH[0]}; b="${b%%"$m"*}--file=HELPER-PATH ${b#*"$m"}"
      done
    fi
    add_lines "$k" "$b"
  done
  gate_hits -i "$SECRET_RE"
  for n in $HITS; do secret[${OWN[$((n - 1))]}]=1; done

  for ((k = 0; k < ${#full[@]}; k++)); do
    GATE_VIEW[k]=${full[k]}
    case ${full[k]} in *\"*|*\'*) quoted[k]=1; rec+="${full[k]}$RSEP" ;; esac
  done
  if [[ -n "$rec" ]]; then
    res=$(blank_prose "$rec") || die "gate: awk failed"
    TXT="" OWN=()
    for ((k = 0; k < ${#full[@]}; k++)); do
      [[ -n "${quoted[k]-}" ]] || continue
      GATE_VIEW[k]=${res%%"$RSEP"*}; res=${res#*"$RSEP"}
      add_lines "$k" "${GATE_VIEW[k]}"
    done
    gate_hits - "$EVAL_RE"
    for n in $HITS; do
      k=${OWN[$((n - 1))]}
      [[ -n "${evald[k]-}" ]] && continue
      evald[k]=1; GATE_VIEW[k]+="$NL${full[k]//$QUOTES/ }"
    done
  fi

  TXT="" OWN=()
  for ((k = 0; k < ${#full[@]}; k++)); do
    b=${GATE_VIEW[k]}; i=0
    while [[ $b == *git* && $b =~ $GOPT_RE ]] && (( i++ < 32 )); do
      m=${BASH_REMATCH[0]}
      b="${b%%"$m"*}${BASH_REMATCH[1]}git${m#"${BASH_REMATCH[1]}git${BASH_REMATCH[2]}"}${b#*"$m"}"
    done
    i=0
    while [[ $b == *kubectl* && $b =~ $KOPT_RE ]] && (( i++ < 32 )); do
      m=${BASH_REMATCH[0]}
      b="${b%%"$m"*}${BASH_REMATCH[1]}${BASH_REMATCH[2]} ${m##*[[:blank:]]}${b#*"$m"}"
    done
    i=0
    while [[ $b == *deploy* && $b =~ $KREAD_RE ]] && (( i++ < 32 )); do
      m=${BASH_REMATCH[0]}
      b="${b%%"$m"*}${m%deploy*}deployment${m##*deploy}${b#*"$m"}"
    done
    GATE_VIEW[k]=$b; add_lines "$k" "$b"
  done
  gate_hits - "$MUTATE_RE"
  for n in $HITS; do mutate[${OWN[$((n - 1))]}]=1; done

  for ((k = 0; k < ${#full[@]}; k++)); do
    if [[ -n "${secret[k]-}" ]]; then GATE_OUT[k]=SECRET
    elif [[ -n "${mutate[k]-}" ]]; then GATE_OUT[k]=MUTATE
    else GATE_OUT[k]=ok; fi
  done
}

gate_one() {  # gate_one <cmd>: prints the verdict, a newline, then the view the redirect check uses
  GATE_IN=("$1"); gate_verdicts; printf '%s\n%s' "${GATE_OUT[0]}" "${GATE_VIEW[0]}"
}

classify() {  # classify <cmd>: prints SECRET, MUTATE or ok
              # classify --batch: WANT|cmd lines on stdin (blank and # lines skipped) -> one got|want|cmd line each
  local want cmd k
  if [[ "$1" != --batch ]]; then GATE_IN=("$1"); gate_verdicts; echo "${GATE_OUT[0]}"; return 0; fi
  local -a wants
  GATE_IN=()
  while IFS='|' read -r want cmd || [[ -n "$want" ]]; do
    want="${want//[[:space:]]/}"
    if [[ -z "$want" || "$want" == \#* ]]; then continue; fi
    wants[${#GATE_IN[@]}]=$want; GATE_IN[${#GATE_IN[@]}]="${cmd%$'\r'}"
  done
  gate_verdicts
  for ((k = 0; k < ${#GATE_IN[@]}; k++)); do printf '%s|%s|%s\n' "${GATE_OUT[k]}" "${wants[k]}" "${GATE_IN[k]}"; done
}

bad_redirect() {  # prints the first redirect target outside /tmp (or $TMPDIR); fd dups and /dev/null are fine;
                  # a target with `..` could climb out of /tmp, so it is refused
  local t
  while read -r t; do
    # `>|` writes even under noclobber; `>&word` writes to file `word` unless it is an fd number or `-`
    t="${t#>}"; t="${t#>}"; t="${t#|}"; case "$t" in "&"[0-9]|"&"[0-9][0-9]|"&-") continue ;; esac; t="${t#&}"; t="${t#"${t%%[![:space:]]*}"}"
    case "$t" in *..*) echo "$t"; return 0 ;; esac
    case "$t" in ""|/dev/null|/tmp/*|/private/tmp/*|"${TMPDIR:-/nonexistent}"*) ;; *) echo "$t"; return 0 ;; esac
  done < <(grep -oE '>>?[|&]?[[:space:]]*[^[:space:]|;&<>]*' <<<"$1" || true)
  return 1
}
sess() { [[ "$1" =~ ^[a-z0-9-]+$ ]] || die "bad context '$1'"; echo "${PREFIX}$1"; }
win_ok() { [[ "$1" =~ ^[A-Za-z0-9_-]+$ ]] || die "bad window '$1'"; }
k8s_ok() { [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "bad $2 '$1'"; }  # k8s_ok <name> <what>
have() { tmux has-session -t "=$1" 2>/dev/null; }

ensure_session() {
  local s; s=$(sess "$1")
  if ! have "$s"; then
    tmux new-session -d -s "$s" -n main -x 220 -y 50 "${NOPAGER[@]}"
    echo "created $s"
  fi
}

ensure_window() {
  local s; s=$(sess "$1"); win_ok "$2"
  ensure_session "$1" >/dev/null
  if ! tmux list-windows -t "=$s" -F '#W' | grep -qx "$2"; then
    tmux new-window -d -t "=$s" -n "$2" "${NOPAGER[@]}"
    echo "created window $s:$2"
  fi
}

log_cmd() {  # log_cmd <window> <context> <cmd> <result>: appends to incidents|requests|maintenance/<window>.md
  local f="" d
  for d in "${WORKLOGS[@]}"; do [[ -f "$d/$1.md" ]] && { f="$d/$1.md"; break; }; done
  [[ -n "$f" ]] || return 0
  grep -q '^## Command log' "$f" || printf '\n## Command log\n' >>"$f"
  printf -- '- %s `[%s]` `%s` → %s\n' "$(date '+%Y-%m-%d %H:%M:%S %Z')" "$2" "${3//\`/\'}" "$4" >>"$f"
}

LOCK_DIR="$TEAM_DIR/.lock"     # team.py's lock for bookkeeping writes (board, risks, team.local.json)

team_lock() {  # take team.py's lock: mkdir .team/.lock holding our pid. A lock whose pid is gone is reclaimed;
               # a live one is waited for, up to 15 s in 0.1 s steps.
  local pid i=0
  while ! mkdir "$LOCK_DIR" 2>/dev/null; do
    pid=$(cat "$LOCK_DIR/pid" 2>/dev/null || true)
    if [[ "$pid" =~ ^[0-9]+$ ]] && ! kill -0 "$pid" 2>/dev/null; then
      # reclaim under a second mkdir guard and re-check there (same protocol as team.py and kn.py), so two
      # waiters that saw the same dead pid cannot both take the lock
      if mkdir "$LOCK_DIR.reclaim" 2>/dev/null; then
        [[ "$(cat "$LOCK_DIR/pid" 2>/dev/null || true)" == "$pid" ]] && ! kill -0 "$pid" 2>/dev/null && rm -rf "$LOCK_DIR"
        rmdir "$LOCK_DIR.reclaim" 2>/dev/null || true
      else
        (( ++i > 150 )) && { echo "opsterm: $LOCK_DIR.reclaim is stuck; remove it if no team.py or opsterm is running" >&2; return 1; }
        sleep 0.1
      fi
      continue
    fi
    if (( ++i > 150 )); then
      echo "opsterm: $LOCK_DIR is held by pid ${pid:-?} for over 15 s; remove it if no team.py or opsterm is running" >&2
      return 1
    fi
    sleep 0.1
  done
  echo "$$" >"$LOCK_DIR/pid"
  trap 'rm -rf "$LOCK_DIR"' EXIT
  trap 'rm -rf "$LOCK_DIR"; exit 130' INT TERM HUP
}

team_unlock() { rm -rf "$LOCK_DIR"; trap - EXIT INT TERM HUP; }

record_auth() {  # record_auth <context> <state>: update ops_auth in team.local.json under team.py's lock
  local tmp rc=0
  team_lock || return 1
  tmp="$LOCK_DIR/team.local.json.tmp"  # inside the held lock: ignored, exclusive, and removed by the trap
  "${PY:-python3}" - "$LOCAL_JSON" "$tmp" "$1" "$2" <<'PY' || rc=$?
import json, sys, datetime, os
p, tmp, ctx, state = sys.argv[1:]
d = {}
if os.path.exists(p):
    with open(p) as f:
        d = json.load(f)
d.setdefault("ops_auth", {})[ctx] = {"state": state,
    "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}
with open(tmp, "w") as f:
    json.dump(d, f, indent=2)
PY
  if (( rc == 0 )); then mv -f "$tmp" "$LOCAL_JSON" || rc=$?; fi
  rm -f "$tmp"; team_unlock
  return "$rc"
}

at_prompt() {  # at_prompt <pane text>: is the current (last non-empty) line an auth/password prompt?
  local cur; cur=$(grep -v '^[[:space:]]*$' <<<"$1" | tail -1 || true)
  [[ "$cur" != *"__DONE_"* ]] && grep -qiE "$AUTH_RE" <<<"$cur"
}

capture() {  # capture <target> <lines>
  tmux capture-pane -t "$1" -p -J -S "-$2"
}

needs_human() {  # needs_human <context> <pane text>
  local s url; s=$(sess "$1")
  url=$(grep -oE 'https://[^ "<>]+' <<<"$2" | grep -iE 'okta|login|auth|sso|oauth|device' | tail -1 || true)
  echo "NEEDS_HUMAN: auth or prompt detected in $s"
  [[ -n "$url" ]] && echo "URL (system browser only; never the canvas browser): $url"
  echo "Terminal canvas command: tmux attach -t $s"
  echo "The human types any password or 2FA code in that terminal. Never send it with send-keys."
  record_auth "$1" "needs_human" || true
  exit 10
}

run_cmd() {  # run_cmd <context> <window> <cmd> <timeout> <lines> <approved>
  local ctx="$1" win="$2" cmd="$3" timeout="$4" lines="$5" approved="$6"
  local s; s=$(sess "$ctx"); win_ok "$win"
  local gate verdict view badr
  if ! gate=$(gate_one "$cmd"); then
    log_cmd "$win" "$ctx" "$cmd" "REFUSED (gate error)"
    echo "opsterm: refused: the safety gate failed (see above); nothing sent" >&2; exit 2
  fi
  verdict=${gate%%"$NL"*}; view=${gate#*"$NL"}
  if [[ "$verdict" == SECRET ]]; then
    log_cmd "$win" "$ctx" "$cmd" "REFUSED (secret read)"
    echo "opsterm: refused: command may read secrets or the environment" >&2; exit 2
  fi
  if badr=$(bad_redirect "$view"); then
    if [[ -z "$approved" ]]; then
      log_cmd "$win" "$ctx" "$cmd" "REFUSED (redirect to $badr)"
      echo "opsterm: refused: redirects may only write under /tmp (got '$badr'); or pass --approved" >&2; exit 2
    fi
  fi
  if [[ "$verdict" == MUTATE ]]; then
    if [[ -z "$approved" ]]; then
      log_cmd "$win" "$ctx" "$cmd" "REFUSED (mutating, no approval)"
      echo "opsterm: refused: mutating command needs --approved \"<human, time>\" for this one command" >&2; exit 2
    fi
  fi
  ensure_window "$ctx" "$win" >/dev/null
  local n="$(date +%s)$RANDOM" t="=$s:$win"
  # Never type into a window that is at a prompt or still running an earlier command:
  # keys sent there would land in a password prompt or a running program.
  local before last_n
  before=$(capture "$t" 3000)
  if at_prompt "$before"; then
    log_cmd "$win" "$ctx" "$cmd" "NOT SENT (window at auth prompt)"
    needs_human "$ctx" "$(tail -15 <<<"$before")"
  fi
  last_n=$(grep -oE '__DONE_[0-9]+_%s__' <<<"$before" | tail -1 | sed -E 's/__DONE_([0-9]+)_.*/\1/' || true)
  if [[ -n "$last_n" ]] && ! grep -qE "^__DONE_${last_n}_[0-9]+__$" <<<"$before"; then
    log_cmd "$win" "$ctx" "$cmd" "NOT SENT (window busy)"
    echo "opsterm: window $s:$win is still running an earlier command; capture it, or ask the human" >&2; exit 3
  fi
  local fg; fg=$(tmux display -p -t "$t" '#{pane_current_command}')
  case "$fg" in
    zsh|bash|sh|fish|dash|-zsh|-bash)
      # Local shell: run the command from a script file so quoting, ';' after URLs, and '%' survive.
      mkdir -p "$SCRATCH" && chmod 700 "$SCRATCH"
      local f="$SCRATCH/$n.sh"
      printf 'export PAGER=cat GH_PAGER=cat GIT_PAGER=cat MANPAGER=cat\n%s\n' "$cmd" >"$f"; chmod 600 "$f"
      tmux send-keys -t "$t" -l "bash $f; __rc=\$?; printf '\\n__DONE_${n}_%s__\\n' \"\$__rc\"; rm -f $f" ;;
    *)
      # Inside a pod shell (kubectl exec): the laptop file is not reachable, so type the command.
      tmux send-keys -t "$t" -l "PAGER=cat GH_PAGER=cat GIT_PAGER=cat; $cmd; __rc=\$?; printf '\\n__DONE_${n}_%s__\\n' \"\$__rc\"" ;;
  esac
  tmux send-keys -t "$t" Enter
  local waited=0 pane rc hb="${OPSTERM_HEARTBEAT:-10}" cur
  [[ "$hb" =~ ^[0-9]+$ ]] || hb=10
  while :; do
    sleep 1; waited=$((waited + 1))
    pane=$(capture "$t" 3000)
    if (( hb > 0 && waited % hb == 0 )); then
      cur=$(grep -v '^[[:space:]]*$' <<<"$pane" | tail -1 | cut -c1-160 || true)
      echo "opsterm: ${waited}s in $s:$win (attach: tmux attach -t $s); pane: $cur" >&2
    fi
    rc=$(grep -oE "^__DONE_${n}_[0-9]+__$" <<<"$pane" | tail -1 | sed -E 's/.*_([0-9]+)__$/\1/' || true)
    [[ -n "$rc" ]] && break
    if at_prompt "$pane"; then
      log_cmd "$win" "$ctx" "$cmd" "needs human (auth/prompt)${approved:+; approved: $approved}"
      needs_human "$ctx" "$(tail -15 <<<"$pane")"
    fi
    if (( waited >= timeout )); then
      log_cmd "$win" "$ctx" "$cmd" "timeout ${timeout}s${approved:+; approved: $approved}"
      echo "opsterm: timeout after ${timeout}s; last lines:" >&2; tail -20 <<<"$pane" >&2; exit 124
    fi
  done
  # Output = lines after the echoed command line, up to the done marker.
  awk -v m="__DONE_${n}_" -v e="__DONE_${n}_%s__" '
    index($0, e) { start = NR; buf = ""; next }
    start && index($0, m) == 1 { print buf; exit }
    start { buf = buf $0 "\n" }' <<<"$pane" | tail -n "$lines"
  log_cmd "$win" "$ctx" "$cmd" "exit $rc${approved:+; approved: $approved}"
  echo "[opsterm exit $rc]"
}

cmd="${1:-}"; shift || true
case "$cmd" in
  start)   [[ $# -eq 1 ]] || die "usage: start <context>"; ensure_session "$1"; echo "ready $(sess "$1")" ;;
  window)  [[ $# -eq 2 ]] || die "usage: window <context> <window>"; ensure_window "$1" "$2"; echo "ready $(sess "$1"):$2" ;;
  auth)
    [[ $# -ge 3 ]] || die "usage: auth <context> <namespace> <app> [window] [--timeout S]"
    ctx="$1" ns="$2" app="$3" win=main to=30; shift 3
    if [[ $# -gt 0 && "$1" != -* ]]; then win="$1"; shift; fi
    while [[ $# -gt 0 ]]; do
      case "$1" in --timeout) [[ $# -ge 2 && "$2" =~ ^[0-9]+$ ]] || die "--timeout needs whole seconds"; to="$2"; shift 2 ;; *) die "unknown flag $1" ;; esac
    done
    k8s_ok "$ns" namespace; k8s_ok "$app" app
    ensure_window "$ctx" "$win" >/dev/null
    rc=0; out=$(run_cmd "$ctx" "$win" "kubectl --context $ctx -n $ns get pods -l app=$app 2>&1" "$to" 20 "") || rc=$?
    echo "$out"
    (( rc == 0 )) || exit $rc
    if grep -q '\[opsterm exit 0\]' <<<"$out" && ! grep -qiE "$AUTH_RE|error|forbidden" <<<"$out"; then
      record_auth "$ctx" "ok"; echo "AUTH_OK $ctx (recorded in team.local.json)"
    else
      record_auth "$ctx" "failed"; echo "AUTH_FAILED $ctx: inspect the pane (opsterm capture $ctx $win)"; exit 1
    fi ;;
  run)
    [[ $# -ge 3 ]] || die "usage: run <context> <window> \"<cmd>\" [--timeout S] [--lines N] [--approved \"<who, when>\"]"
    ctx="$1" win="$2" c="$3"; shift 3; to=120 ln=80 ap=""
    while [[ $# -gt 0 ]]; do
      case "$1" in --timeout) to="$2"; shift 2 ;; --lines) ln="$2"; shift 2 ;; --approved) ap="$2"; shift 2 ;; *) die "unknown flag $1" ;; esac
    done
    run_cmd "$ctx" "$win" "$c" "$to" "$ln" "$ap" ;;
  logs)
    [[ $# -ge 4 ]] || die "usage: logs <context> <window> <namespace> <app> [pod] [--grep RE] [--tail N] [-- extra kubectl args]"
    ctx="$1" win="$2" ns="$3" app="$4" pod=""; shift 4
    if [[ $# -gt 0 && "$1" != -* ]]; then pod="$1"; shift; fi
    k8s_ok "$ns" namespace; k8s_ok "$app" app; [[ -z "$pod" ]] || k8s_ok "$pod" pod
    re="" tl=200 extra=""
    while [[ $# -gt 0 ]]; do
      case "$1" in --grep) re="$2"; shift 2 ;; --tail) tl="$2"; shift 2 ;; --) shift; extra="$*"; break ;; *) die "unknown flag $1" ;; esac
    done
    sel="$pod"; [[ -n "$sel" ]] || sel="-l app=$app --prefix --tail=-1"  # a selector alone tails 10 lines per pod
    c="kubectl --context $ctx -n $ns logs $sel ${extra} 2>&1"
    [[ -n "$re" ]] && c="$c | grep -E $(printf '%q' "$re")"
    run_cmd "$ctx" "$win" "$c | tail -n $tl" 180 "$tl" "" ;;
  pod)
    [[ $# -ge 4 ]] || die "usage: pod <context> <window> <namespace> <app> [pod-name]"
    ctx="$1" win="$2" ns="$3" app="$4" pod="${5:-}"
    k8s_ok "$ns" namespace; k8s_ok "$app" app; [[ -z "$pod" ]] || k8s_ok "$pod" pod
    ensure_window "$ctx" "$win" >/dev/null
    t="=$(sess "$ctx"):$win"
    k="kubectl --context $ctx -n $ns"
    sel="$pod"; [[ -n "$sel" ]] || sel="\"\$($k get pods -l app=$app --field-selector=status.phase=Running -o name | head -1)\""
    tmux send-keys -t "$t" -l "$k exec -it $sel -- bash"
    tmux send-keys -t "$t" Enter
    log_cmd "$win" "$ctx" "$k exec -it $sel -- bash" "entered pod shell"
    sleep 4; pane=$(capture "$t" 30)
    # pod shells keep the window "busy" by design; run_cmd's busy check only tracks opsterm markers
    if at_prompt "$pane"; then needs_human "$ctx" "$pane"; fi
    tail -5 <<<"$pane"; echo "[opsterm: in pod shell; use run for commands, exitpod when done]" ;;
  reset)
    [[ $# -eq 2 ]] || die "usage: reset <context> <window>"
    t="=$(sess "$1"):$2"
    case "$(tmux display -p -t "$t" '#{pane_current_command}')" in
      less|more|most|man|gh|git) tmux send-keys -t "$t" q; sleep 1 ;;
    esac
    tmux send-keys -t "$t" C-c; sleep 1
    pane=$(capture "$t" 3000)
    ln=$(grep -oE '__DONE_[0-9]+_%s__' <<<"$pane" | tail -1 | sed -E 's/__DONE_([0-9]+)_.*/\1/' || true)
    [[ -n "$ln" ]] && { tmux send-keys -t "$t" -l "echo __DONE_${ln}_130__"; tmux send-keys -t "$t" Enter; }
    [[ -n "$ln" ]] && rm -f "$SCRATCH/$ln.sh"
    log_cmd "$2" "$1" "(Ctrl-C reset)" "interrupted"; echo "reset $(sess "$1"):$2" ;;
  exitpod)
    [[ $# -eq 2 ]] || die "usage: exitpod <context> <window>"
    tmux send-keys -t "=$(sess "$1"):$2" -l "exit"; tmux send-keys -t "=$(sess "$1"):$2" Enter
    log_cmd "$2" "$1" "exit" "left pod shell"; echo "left pod shell in $(sess "$1"):$2" ;;
  capture)
    [[ $# -ge 1 ]] || die "usage: capture <context> [window] [lines]"
    capture "=$(sess "$1"):${2:-main}" "${3:-60}" ;;
  azauth)
    # Read-only Azure login probe. On failure the HUMAN runs `az login` in the attached terminal
    # (system browser for the Microsoft/Okta page; never the canvas browser).
    win="${1:-main}"; ensure_window azure "$win" >/dev/null
    rc=0; out=$(run_cmd azure "$win" "az account show --query '{user:user.name, sub:name}' -o tsv 2>&1 | tail -3" 60 10 "") || rc=$?
    echo "$out"
    (( rc == 0 )) || exit $rc
    if grep -q '\[opsterm exit 0\]' <<<"$out" && ! grep -qiE "$AUTH_RE|error" <<<"$out"; then
      record_auth azure "ok"; echo "AUTH_OK azure (recorded in team.local.json)"
    else
      record_auth azure "needs_human"
      echo "NEEDS_HUMAN: open a terminal canvas with: tmux attach -t $(sess azure)"
      echo "The human runs: az login   (PIM elevation first if the subscription needs it)"; exit 10
    fi ;;
  attach-cmd) [[ $# -eq 1 ]] || die "usage: attach-cmd <context>"; echo "tmux attach -t $(sess "$1")" ;;
  human)
    # A helper that fetches a credential into the human's shell (e.g. a token exported for later GETs). The
    # agent never runs it: the gate refuses any mention of it. This only prints what the human types.
    [[ $# -ge 2 ]] || die "usage: human <helper> <context> [window] [args...]"
    hh="$1"; hf="$2"; hw="${3:-main}"; shift 2; [[ $# -gt 0 ]] && shift
    [[ -n "$CFG_HUMAN_ONLY" && "$hh" =~ ^($CFG_HUMAN_ONLY)$ ]] || die "'$hh' is not in team.toml [ops] human_only_helpers"
    [[ -f "$TEAM_DIR/bin/$hh" ]] || die "no $TEAM_DIR/bin/$hh"
    win_ok "$hw"; sess "$hf" >/dev/null
    echo "Human: in a terminal, 'tmux attach -t $(sess "$hf")', go to window $hw and type:"
    printf '  source %q %q' "$TEAM_DIR/bin/$hh" "$hf"; if (($#)); then printf ' %q' "$@"; fi; printf '\n'
    echo "Then reply with what it printed (it shows only a status, never the value). When done, unset what it exported." ;;
  status)
    tmux list-sessions -F '#S #{session_windows} windows, attached=#{session_attached}' 2>/dev/null | grep "^${PREFIX}" || echo "no team-ops sessions"
    python3 -c "import json,sys; d=json.load(open(sys.argv[1])); [print(f'auth {k}: {v[\"state\"]} at {v[\"at\"]}') for k,v in d.get('ops_auth',{}).items()]" "$LOCAL_JSON" 2>/dev/null || true ;;
  stop)
    [[ $# -eq 1 ]] || die "usage: stop <context>"; s=$(sess "$1")
    have "$s" && tmux kill-session -t "=$s" && echo "stopped $s" || echo "no $s" ;;
  classify) [[ $# -eq 1 ]] || die "usage: classify \"<cmd>\"  |  classify --batch < cases"; classify "$1" ;;
  *) die "unknown command '$cmd' (try help)" ;;
esac
