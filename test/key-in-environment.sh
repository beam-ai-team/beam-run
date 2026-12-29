#!/bin/sh
# Beam Run passes the API key to other programs through the environment (to curl, in a private
# file). Every program it finds on PATH here is a recorder that notes its arguments, and the
# process list is read while a connection is open. Offline, in a scratch HOME, with an invented
# key, a fake Beam and stand-ins for uvx and npx.
# A program started by its full path (/usr/bin/curl) passes the recorders by, and a short one is
# gone before the process list is read. On Linux, strace sees those too. macOS has nothing like it
# that works without root, so there this test can't see them: CI's Ubuntu run is the one that does.
# shellcheck disable=SC2015,SC2016,SC2089,SC2090
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"; BEAM="$ROOT/beam/bin/beam"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/beam-key.XXXXXX")"; tmp="$(cd "$tmp" && pwd -P)"
FAKE_PID=""; MCP_PID=""
stop() { for pid in $FAKE_PID $MCP_PID; do kill "$pid" 2>/dev/null || :; done; rm -rf -- "$tmp"; }
trap stop EXIT; trap 'exit 130' HUP INT TERM
for name in $(env | sed -nE 's/^((BEAM|CLAUDE|CODEX|CURSOR)[A-Z_]*)=.*/\1/p'); do unset "$name"; done
unset API_ACCESS_TOKEN XDG_CONFIG_HOME
# Nothing leaves this computer: only loopback addresses are reached without this closed port.
http_proxy=http://127.0.0.1:1; https_proxy="$http_proxy"; no_proxy=127.0.0.1; export http_proxy https_proxy no_proxy
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy NO_PROXY
say() { printf '\n=== %s ===\n' "$1"; }
ok() { printf '  ok   %s\n' "$1"; }
fail() { printf 'FAIL: %s\n' "$1" >&2; for f in "$tmp/out" "$tmp/err"; do if [ -f "$f" ]; then sed 's/^/  | /' "$f" >&2; fi; done; exit 1; }

PY="$(command -v python3)"; CURL="$(command -v curl)"
HOME="$tmp/home"; export HOME; mkdir -p "$HOME/.cursor" "$tmp/fake" "$tmp/tools" "$tmp/python" "$tmp/uvx" "$tmp/npx"
printf '{"mcpServers":{}}\n' > "$HOME/.claude.json"
SEEN="$tmp/arguments"; GOT="$tmp/got"; ALL="$tmp/printed"; export SEEN GOT; : > "$SEEN"; : > "$ALL"
printf '%s' "-$$" > "$tmp/fake/keytag"  # another run's processes are not this one's
"$PY" "$ROOT/test/fake_beam.py" "$tmp/fake" 2> "$tmp/fake.log" & FAKE_PID=$!
n=0; while [ ! -s "$tmp/fake/port" ]; do n=$((n + 1)); [ "$n" -lt 100 ] || fail "the fake Beam did not start"; sleep 0.1; done
PORT="$(cat "$tmp/fake/port")"

# --- strace, on Linux: every program started, also by its full path --------------
TRACE=""; STARTED="$tmp/started"; : > "$STARTED"
if [ "$(uname -s)" = Linux ]; then
  if strace -o /dev/null true 2>/dev/null; then TRACE="$(command -v strace)"
  elif [ -n "${GITHUB_ACTIONS:-}" ]; then fail "CI's Ubuntu needs strace, to see programs started by their full path"; fi
fi

# --- recorders: note the arguments, then run the real program -------------------
recorder() {  # $1 = folder, $2 = name, $3 = the real program
  printf '#!/bin/sh\n{ printf "%%s" "%s"; for a in "$@"; do printf " [%%s]" "$a"; done; echo; } >> "$SEEN"\nexec "%s" "$@"\n' "$2" "$3" > "$1/$2"
  chmod +x "$1/$2"
}
for tool in awk basename cat chmod cksum cp cut date dirname env file find grep head hostname jq ln ls mkdir mktemp mv ps readlink rm sed sh sort tail tr uname uuidgen wc; do
  if real="$(PATH="/usr/bin:/bin:$PATH" command -v "$tool")"; then recorder "$tmp/tools" "$tool" "$real"; fi
done
recorder "$tmp/python" python3 "$PY"
# Every Beam address leads to the fake one, and the Discovery install to nothing.
cat > "$tmp/tools/to-fake" <<SH
#!/bin/sh
n=\$#
while [ "\$n" -gt 0 ]; do
  a="\$1"; shift
  case "\$a" in https://discovery.beam.ai/*) exit 7 ;; https://*) a="http://127.0.0.1:$PORT/\${a#https://}" ;; esac
  set -- "\$@" "\$a"; n=\$((n - 1))
done
exec "$CURL" --noproxy '*' "\$@"
SH
chmod +x "$tmp/tools/to-fake"; recorder "$tmp/tools" curl "$tmp/tools/to-fake"
for name in open xdg-open sleep; do printf '#!/bin/sh\nexit 0\n' > "$tmp/tools/$name"; chmod +x "$tmp/tools/$name"; done
# Claude Code's own command: says no, so that Beam writes the entry itself.
printf '#!/bin/sh\nexit 1\n' > "$tmp/tools/refuse"; chmod +x "$tmp/tools/refuse"; recorder "$tmp/tools" claude "$tmp/tools/refuse"

# --- stand-ins for the programs that connect without python3 --------------------
# Each does with its arguments and environment what the published program does, notes both and
# answers one message. mcp-proxy (started by uvx) makes the Authorization header from
# API_ACCESS_TOKEN. mcp-remote (started by npx) replaces ${NAME} in a header itself. npm does that
# too in the text after -c, and runs plain arguments through a shell in double quotes.
cat > "$tmp/bridge.py" <<'PYTHON'
import json, os, re, sys
name, args = os.path.basename(sys.argv[1]), sys.argv[2:]
fill = lambda text: re.sub(r"\$\{([^}]+)}", lambda m: os.environ.get(m[1], m[0]), text)
if name == "npx":
    assert args[0] == "-y" and re.fullmatch(r"--package=mcp-remote@\d+\.\d+\.\d+", args[1]), args
    call = fill(args[args.index("-c") + 1]) if "-c" in args else " ".join([args[1]] + [json.dumps(a) for a in args[2:]])
    os.execv("/bin/sh", ["sh", "-c", call])
headers = {}
if name == "uvx":
    assert re.fullmatch(r"mcp-proxy==\d+\.\d+\.\d+", args.pop(0)), args
if name in ("uvx", "mcp-proxy"):
    assert args[args.index("--transport") + 1] == "streamablehttp", args
    url, given = args[0], [args[i + 1:i + 3] for i, a in enumerate(args) if a == "-H"]
    headers = dict(given)
    if os.environ.get("API_ACCESS_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["API_ACCESS_TOKEN"]
else:
    url = args[0]
    for i, a in enumerate(args):
        if a == "--header":
            key, _, value = args[i + 1].partition(":")
            headers[key] = fill(value).strip()
with open(os.environ["GOT"], "w") as fh:
    json.dump({"program": name, "url": url, "authorization": headers.get("Authorization")}, fh)
for line in sys.stdin:
    print(json.dumps({"jsonrpc": "2.0", "id": json.loads(line)["id"], "result": {}}), flush=True)
PYTHON
stand_in() {
  printf '#!/bin/sh\nexec "%s" -I "%s" "%s" "$@"\n' "$PY" "$tmp/bridge.py" "$1" > "$1.run"; chmod +x "$1.run"
  recorder "$(dirname "$1")" "$(basename "$1")" "$1.run"
}
stand_in "$tmp/uvx/uvx"; stand_in "$tmp/npx/npx"; stand_in "$tmp/npx/mcp-remote"

WITH="$tmp/python:$tmp/tools"; WITHOUT="$tmp/tools"
run() {
  path="$1"; shift; set -- env PATH="$path" BEAM_SESSION_ID=key-test "$@"
  if [ -n "$TRACE" ]; then set -- "$TRACE" -f -qq -A -xx -s 65535 -e trace=execve -o "$STARTED" "$@"; fi
  "$@"
}
b() {  # $1 = PATH, then beam's arguments. Sets rc; keeps what it printed.
  path="$1"; shift
  if run "$path" /bin/sh "$BEAM" "$@" > "$tmp/out" 2> "$tmp/err" < "${INPUT:-/dev/null}"; then rc=0; else rc=$?; fi
  cat "$tmp/out" "$tmp/err" >> "$ALL"
}
strace_saw() {  # $1 = a text in an argument. strace writes every text in hex (-xx).
  [ -n "$TRACE" ] && grep -qF -- "$(printf '%s' "$1" | od -An -v -tx1 | tr -d ' \n' | sed 's/../\\x&/g')" "$STARTED"
}
no_key() {  # $1 = what ran, $2 = the key, or the short-lived token
  if grep -qF -- "$2" "$SEEN"; then grep -F -- "$2" "$SEEN" | cut -d' ' -f1 | sort -u >&2; fail "$1: the key is in an argument of the programs above"; fi
  if strace_saw "$2"; then fail "$1: strace saw the key in an argument"; fi
  if grep -qF -- "$2" "$ALL"; then fail "$1: the key was printed"; fi
  # The saved sign-in is the one file that holds the key.
  files="$(grep -rlF -- "$2" "$HOME/.config" "$HOME/.local" "$HOME/.cursor" "$HOME/.claude.json" 2>/dev/null | grep -vxF "$HOME/.config/beam/instances/app")" || :
  [ -z "$files" ] || fail "$1: the key is in $files"
}

if [ -n "$TRACE" ]; then
  run "$WITHOUT" /bin/sh -c '/bin/echo "seen-$((6 * 7))"' > /dev/null
  strace_saw seen-42 && ! grep -qF seen-42 "$SEEN" || fail "strace did not see a program started by its full path"
  ok "strace sees programs started by their full path"
else printf '  --   programs started by their full path are not seen here, only on Linux with strace\n'; fi

say "signing in and using Beam"
connect() { b "$WITH" login https://app.beam.ai/ws-api.beamstudio.ai/agents --app-url https://app.beam.ai; }
# strace would wait for the sign-in listener, and there is no key before it is done.
trace="$TRACE"; TRACE=""; connect; TRACE="$trace"; [ "$rc" -eq 0 ] || fail "beam login: exit $rc"
url="$(sed -n 's/^Connect Beam: https/http/p' "$tmp/err" | sed "s#^http://#http://127.0.0.1:$PORT/#")"
"$CURL" -sL --noproxy '*' -o /dev/null "$url"
b "$WITH" login --wait; [ "$rc" -eq 0 ] && grep -q '"status":"connected"' "$tmp/out" || fail "beam login --wait: exit $rc"
KEY="$(sed -n 's/^BEAM_API_KEY=//p' "$HOME/.config/beam/instances/app")"; [ -n "$KEY" ] || fail "no key was saved"
grep -q '^curl .*\[-K\]' "$SEEN" || fail "the recorder saw no call to Beam"
ok "browser sign-in, and what login writes into the hosts' settings"
for args in whoami "workspace list" "checkout app" "agents list" "agents delete a --confirm a" "tasks get t" "mcp check" doctor register "register auto" setup "agent-builder models" "login --replace --paste"; do
  # shellcheck disable=SC2086  # words of one command
  b "$WITH" $args
done
printf 'x' > "$tmp/file"; b "$WITH" agents transcribe "$tmp/file"
TOKEN="jwt-api.beamstudio.ai-$$"; sent="$(grep -c '^curl .*\[DELETE\].*/agent/a\]' "$SEEN")" || fail "nothing was sent with the short-lived token"
grep -q '^python3 .*beam\.py' "$SEEN" || fail "the agent builder did not run"
grep -q '^claude \[mcp\] \[add\]' "$SEEN" || fail "register did not ask Claude Code"
no_key "with python3" "$KEY"; no_key "with python3" "$TOKEN"
for args in whoami "agents list" "agents delete a --confirm a" "mcp check" doctor register setup; do
  # shellcheck disable=SC2086
  b "$WITHOUT" $args
done
no_key "without python3" "$KEY"; no_key "without python3" "$TOKEN"
[ "$(grep -c '^curl .*\[DELETE\].*/agent/a\]' "$SEEN")" -gt "$sent" ] || fail "nothing was sent with the short-lived token, without python3"
ok "every command, with and without python3"
for file in "$HOME/.claude.json" "$HOME/.cursor/mcp.json"; do
  grep -q '"beam"' "$file" || fail "no beam entry in $file"
  if grep -qF -- "$KEY" "$file"; then fail "the key is in $file"; fi
done
[ ! -d "$HOME/.codex" ] || fail "register wrote into Codex's folder"
ok "the hosts' entries hold no key"

# --- beam mcp, looked at while it runs ------------------------------------------
connection() {  # $1 = what, $2 = PATH, $3 = who answers, $4 = the key, rest = the command
  what="$1"; path="$2"; who="$3"; want="$4"; shift 4; rm -f "$GOT" "$tmp/in"; mkfifo "$tmp/in"; : > "$tmp/out"
  run "$path" "$@" mcp < "$tmp/in" > "$tmp/out" 2> "$tmp/err" & MCP_PID=$!
  exec 3> "$tmp/in"; printf '{"jsonrpc":"2.0","id":7,"method":"ping"}\n' >&3
  n=0; while [ ! -s "$tmp/out" ]; do n=$((n + 1)); [ "$n" -lt 100 ] || fail "$what: no answer"; sleep 0.1; done
  ps -axww -o pid= -o command= > "$tmp/processes"; exec 3>&-; wait "$MCP_PID" || fail "$what: exit $?"; MCP_PID=""
  cat "$tmp/out" "$tmp/err" >> "$ALL"
  grep -Eq '"id": ?7' "$tmp/out" || fail "$what: a wrong answer"
  grep -qF -e "$tmp/bridge.py" -e "$ROOT/beam/bin/mcp_proxy.py" "$tmp/processes" || fail "$what: the connection is not in the process list"
  if grep -qF -- "$want" "$tmp/processes"; then fail "$what: the key is in the process list"; fi
  no_key "$what" "$want"
  if [ -n "$who" ]; then
    "$PY" -I - "$GOT" "$who" "$want" <<'PYTHON' || fail "$what: $(cat "$GOT")"
import json, sys
got = json.load(open(sys.argv[1]))
sys.exit(got != {"program": sys.argv[2], "url": "https://api.beamstudio.ai/mcp", "authorization": "Bearer " + sys.argv[3]})
PYTHON
  fi
  ok "$what"
}
say "beam mcp"
connection "with python3" "$WITH" "" "$KEY" /bin/sh "$BEAM"
connection "through uvx" "$tmp/uvx:$tmp/npx:$WITHOUT" uvx "$KEY" /bin/sh "$BEAM"
connection "through npx" "$tmp/npx:$WITHOUT" mcp-remote "$KEY" /bin/sh "$BEAM"
copy="$tmp/copy"; cp -R "$ROOT/beam" "$copy"; stand_in "$copy/bin/mcp-proxy"
connection "through a mcp-proxy next to beam" "$tmp/uvx:$tmp/npx:$WITHOUT" mcp-proxy "$KEY" /bin/sh "$copy/bin/beam"
version="$HOME/.claude/plugins/cache/beam-run/beam/$(cat "$ROOT/beam/VERSION")"; mkdir -p "$version"; cp -R "$ROOT/beam/." "$version/"
connection "through the launcher and npx" "$tmp/npx:$WITHOUT" mcp-remote "$KEY" /bin/sh "$ROOT/beam/bin/beam-launcher"
signed="$HOME/.config/beam"; mv "$signed" "$tmp/signed"
BEAM_API_KEY='from-env-$HOME-"q"-key-'$$; export BEAM_API_KEY
connection "a key from the environment, through uvx" "$tmp/uvx:$WITHOUT" uvx "$BEAM_API_KEY" /bin/sh "$BEAM"
connection "a key from the environment, through npx" "$tmp/npx:$WITHOUT" mcp-remote "$BEAM_API_KEY" /bin/sh "$BEAM"

say "a key no header can hold"
for bad in "two words" "carriage$(printf '\r')return" "umlaut-ü"; do
  BEAM_API_KEY="$bad"
  for with in uvx npx; do
    rm -f "$GOT"; b "$tmp/$with:$WITHOUT" mcp
    [ "$rc" -eq 3 ] && grep -q '"auth_invalid"' "$tmp/err" && [ ! -e "$GOT" ] || fail "$with was started with it (exit $rc)"
    no_key "$with" "$bad"
  done
done
for bad in "two words" "$(printf 'invented1\ninvented2')"; do
  BEAM_API_KEY="$bad" BEAM_WORKSPACE_ID=w b "$WITH" agent-builder models
  [ "$rc" -eq 3 ] && grep -q 'that no key has' "$tmp/out" || fail "the agent builder started with it (exit $rc)"
  no_key "the agent builder" "$bad"
done
# The key is in this command as typed, so only what Beam makes of it is looked at.
TRACE=""; b "$WITHOUT" login app "--api-key=$bad"; no_key "a flag with the key in it" "$bad"; TRACE="$trace"
ok "refused before anything starts, and not printed"
unset BEAM_API_KEY; rm -rf "$signed"; mv "$tmp/signed" "$signed"

b "$WITHOUT" mcp
[ "$rc" -eq 1 ] && grep -q 'Install Python 3' "$tmp/err" || fail "with none of the three, beam mcp should say to install Python 3 (exit $rc)"
ok "with none of the three, it says to install Python 3"
b "$WITH" logout; no_key "beam logout" "$KEY"

printf '\nKey-in-environment test PASSED.\n'
