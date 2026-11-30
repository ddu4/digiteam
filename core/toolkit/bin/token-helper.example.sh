#!/usr/bin/env bash
# token-helper.example.sh: example secret helper. It never prints a secret value.
#
#   <name>-token.sh new <name>     random token into <store>/<name>.token (file 0600); prints only the path
#   <name>-token.sh path <name>    print the token file path (hand it to the consumer: --file <path>)
#   <name>-token.sh list           token names + modification dates (no values)
#   <name>-token.sh check <name>   print token-ok if the token exists, is non-empty and private; fail otherwise
#
# Store: $TEAM_TOKEN_STORE or ~/.team-secrets/tokens (dir 0700, files 0600), outside every repo and session
# folder. No network calls. To use it for a service:
#   1. Copy it to .team/bin/<name>-token.sh. opsterm treats every *-token.sh as a secret helper; also list it
#      in team.toml [ops] secret_helpers (required if the name does not end in -token.sh). Service verbs you
#      add (e.g. one that hands the token to its consumer) must never print the value; add mutating ones to
#      [ops] helper_mutating_verbs and a WANT|command case for each verb to .team/bin/gate-cases.local.
#   2. Agents run it only through opsterm. Mutating verbs (new, rotate, ...) need the human's approval for
#      that one command:  opsterm.sh run <context> <window> "<helper> new <name>" --approved "<human, time>"
#      path, list and check are read-only. The gate refuses reading, copying, echoing or sourcing the
#      token files or the helper; a value never reaches an agent, a .team file or a chat.
set -euo pipefail
STORE="${TEAM_TOKEN_STORE:-$HOME/.team-secrets/tokens}"

die() { echo "token-helper: $*" >&2; exit 1; }
name_ok() { [[ "${1:-}" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$ ]] || die "bad token name '${1:-}'"; }
private() { local m; m=$(ls -ld "$1" | cut -c1-10); [[ "${m:4:6}" == "------" ]]; }
umask 077
mkdir -p "$STORE" && chmod 700 "$STORE"

cmd="${1:-}"; shift || true
case "$cmd" in
  new)
    name_ok "${1:-}"; f="$STORE/$1.token"
    [[ -e "$f" ]] && die "exists: $f (never overwrite a token)"
    # 32 random bytes as hex, written straight to the file; the value is never echoed
    { od -An -N32 -tx1 /dev/urandom | tr -d ' \n'; echo; } > "$f"
    chmod 600 "$f"; echo "$f" ;;
  path)
    name_ok "${1:-}"; f="$STORE/$1.token"; [[ -f "$f" ]] || die "no token for $1"; echo "$f" ;;
  list)
    for f in "$STORE"/*.token; do
      [[ -f "$f" ]] || continue
      printf '%s  %s\n' "$(date -r "$f" '+%Y-%m-%d %H:%M')" "$(basename "$f" .token)"
    done ;;
  check)
    name_ok "${1:-}"; f="$STORE/$1.token"
    [[ -f "$f" ]] || die "no token for $1"
    [[ -s "$f" ]] || die "empty token file for $1"
    private "$f" || die "token file for $1 is readable by others; chmod 600 $f"
    private "$STORE" || die "token store is open to others; chmod 700 $STORE"
    echo token-ok ;;
  ""|-h|--help|help) sed -n '2,19p' "$0" ;;
  *) die "unknown command '$cmd' (try help)" ;;
esac
