#!/bin/sh
# Smoke test for the beam CLI — read-only (never creates tasks).
# Local:  BEAM_WORKSPACE_URL='<url>' BEAM_API_KEY='<key>' sh test/smoke.sh
# CI:     provides both values via secrets; falls back to offline checks when absent.
set -eu

BEAM="${BEAM_BIN:-$(cd "$(dirname "$0")/.." && pwd)/beam/bin/beam}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PATH="$ROOT/test/fixtures/stub-bin:$PATH"; export PATH; unset CLAUDE_CONFIG_DIR  # host CLIs are stubbed: a test never edits a real config
VERSION_FILE="$ROOT/beam/VERSION"
say() { printf '\n=== %s ===\n' "$1"; }
fail() { printf 'FAIL: %s\n' "$1" >&2; exit 1; }
# Isolate credentials: without this the offline assertions can read the
# developer's real ~/.config/beam. A unique temporary directory also prevents
# authenticated smoke tests from overwriting saved credentials.
SMOKE_CONFIG_DIR="$(mktemp -d "${TMPDIR:-/tmp}/beam-smoke.XXXXXX")" || fail "could not create temporary config directory"
# A scratch HOME too: `beam login` registers the MCP connection in HOME's host configs.
SMOKE_HOME="$(mktemp -d "${TMPDIR:-/tmp}/beam-smoke-home.XXXXXX")" || fail "could not create temporary home"
trap 'rm -rf -- "$SMOKE_CONFIG_DIR" "$SMOKE_HOME"' EXIT HUP INT TERM
export BEAM_CONFIG_DIR="$SMOKE_CONFIG_DIR" HOME="$SMOKE_HOME"

say "version contract"
[ -r "$VERSION_FILE" ] || fail "missing beam/VERSION"
EXPECTED_VERSION="$(tr -d '[:space:]' < "$VERSION_FILE")"
[ -n "$EXPECTED_VERSION" ] || fail "empty beam/VERSION"
for manifest in "$ROOT"/beam/.claude-plugin/plugin.json "$ROOT"/beam/.codex-plugin/plugin.json "$ROOT"/beam/.cursor-plugin/plugin.json; do
  ACTUAL_VERSION="$(awk -F'"' '/"version"/ { print $4; exit }' "$manifest")"
  # Codex appends SemVer build metadata for plugin cache invalidation; it is
  # still the same release version as the shared VERSION file.
  ACTUAL_RELEASE_VERSION="${ACTUAL_VERSION%%+*}"
  [ "$ACTUAL_RELEASE_VERSION" = "$EXPECTED_VERSION" ] || fail "$manifest release version ($ACTUAL_VERSION) does not match $VERSION_FILE ($EXPECTED_VERSION)"
done
CLI_VERSION="$("$BEAM" --version | awk '{ print $2 }')" || fail "version"
[ "$CLI_VERSION" = "$EXPECTED_VERSION" ] || fail "CLI version ($CLI_VERSION) does not match $VERSION_FILE ($EXPECTED_VERSION)"
echo "ok ($EXPECTED_VERSION)"
say "help";    "$BEAM" --help >/dev/null || fail "help"
say "unknown-command exits 2"
set +e; "$BEAM" definitely-not-a-command >/dev/null 2>&1; rc=$?; set -e
[ "$rc" -eq 2 ] || fail "expected exit 2 for unknown command, got $rc"
echo "ok"
say "discovery hands off to the installed discovery CLI"
DISCOVERY_STUB="$(mktemp -d "${TMPDIR:-/tmp}/beam-discovery-stub.XXXXXX")" || fail "could not create discovery stub dir"
cat > "$DISCOVERY_STUB/discovery" <<'STUB'
#!/bin/sh
printf 'args:'; for a in "$@"; do printf ' [%s]' "$a"; done; printf '\n'
exit 3
STUB
chmod +x "$DISCOVERY_STUB/discovery"
set +e; out="$(PATH="$DISCOVERY_STUB:$PATH" "$BEAM" discovery "<any command>" two "three four" --five 2>&1)"; rc=$?; set -e
[ "$out" = "args: [<any command>] [two] [three four] [--five]" ] || fail "discovery arguments changed on the way: $out"
[ "$rc" -eq 3 ] || fail "expected discovery's own exit 3 to pass through, got $rc"
NO_DISCOVERY_PATH="$ROOT/test/fixtures/stub-bin:/usr/bin:/bin"
set +e; out="$(PATH="$NO_DISCOVERY_PATH" "$BEAM" discovery --help 2>&1)"; rc=$?; set -e
[ "$rc" -eq 1 ] || fail "expected exit 1 when discovery is not installed, got $rc"
printf '%s' "$out" | grep -q '"discovery_not_installed"' || fail "missing discovery_not_installed error: $out"
printf '%s' "$out" | grep -qF 'curl -fsSL https://discovery.beam.ai/cli/install | sh' || fail "missing install command: $out"
[ ! -e "$HOME/.local/bin/discovery" ] || fail "beam discovery installed something"
mkdir -p "$HOME/.local/bin"; cp "$DISCOVERY_STUB/discovery" "$HOME/.local/bin/discovery"
set +e; out="$(PATH="$NO_DISCOVERY_PATH" "$BEAM" discovery "<any command>" two "three four" --five 2>&1)"; rc=$?; set -e
[ "$out" = "args: [<any command>] [two] [three four] [--five]" ] || fail "discovery off PATH was not run from ~/.local/bin: $out"
[ "$rc" -eq 3 ] || fail "expected exit 3 from ~/.local/bin/discovery, got $rc"
rm -f "$HOME/.local/bin/discovery"
echo "ok"
say "setup installs discovery and carries on when it cannot"
# A stand-in curl: serves the installer in $INSTALLER, or fails as it does offline.
cat > "$DISCOVERY_STUB/curl" <<'STUB'
#!/bin/sh
[ "$*" = "-fsSL --proto =https --proto-redir =https https://discovery.beam.ai/cli/install" ] || { echo "unexpected curl: $*" >&2; exit 2; }
[ -n "${INSTALLER:-}" ] || { echo "curl: (6) Could not resolve host: discovery.beam.ai" >&2; exit 6; }
cat "$INSTALLER"
STUB
chmod +x "$DISCOVERY_STUB/curl"
rm "$DISCOVERY_STUB/discovery"
setup_with() {  # $1 = installer (empty: offline). Sets out, err, rc.
  set +e
  out="$(INSTALLER="$1" SHELL=/bin/zsh PATH="$DISCOVERY_STUB:$NO_DISCOVERY_PATH" "$BEAM" setup 2>"$DISCOVERY_STUB/err" </dev/null)"; rc=$?
  set -e
  err="$(cat "$DISCOVERY_STUB/err")"
  [ "$rc" -eq 3 ] || fail "setup should still exit 3 (sign in next), got $rc: $out $err"
  printf '%s' "$out" | grep -q '⬜ Sign in' || fail "setup stopped before the sign-in step: $out"
}
setup_with ""
printf '%s' "$out" | grep -q '⬜ Process Discovery not ready' || fail "offline install was not reported: $out"
printf '%s' "$err" | grep -q 'Could not resolve host' || fail "offline reason was hidden: $err"
# Like the real one: the launcher is written first, and its --version decides the install's exit status.
cat > "$DISCOVERY_STUB/install" <<'STUB'
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/discovery" <<'LAUNCHER'
#!/bin/sh
[ -z "${DISCOVERY_FAULT:-}" ] || { echo "$DISCOVERY_FAULT" >&2; exit 1; }
echo "a launcher warning" >&2
echo "ran: $*"
LAUNCHER
chmod +x "$HOME/.local/bin/discovery"
echo "a PATH hint"
exec "$HOME/.local/bin/discovery" --version
STUB
for DISCOVERY_FAULT in "no node is on PATH" "this machine has v18.0.0" "could not be downloaded"; do
  export DISCOVERY_FAULT; rm -f "$HOME/.local/bin/discovery"
  setup_with "$DISCOVERY_STUB/install"
  printf '%s' "$out" | grep -q '⬜ Process Discovery not ready' || fail "failed install ($DISCOVERY_FAULT) was not reported: $out"
  [ "$(printf '%s\n' "$err" | grep -c "$DISCOVERY_FAULT")" -eq 1 ] || fail "install's reason was not shown once: $err"
  [ -x "$HOME/.local/bin/discovery" ] || fail "the partial install left no launcher"
  setup_with ""
  printf '%s' "$out" | grep -q '⬜ Process Discovery not ready' || fail "offline retry after a failed install ($DISCOVERY_FAULT) said installed: $out"
  printf '%s' "$err" | grep -q 'Could not resolve host' || fail "offline retry hid curl's reason: $err"
  [ "$(printf '%s\n' "$err" | grep -c "$DISCOVERY_FAULT")" -eq 1 ] || fail "offline retry did not show Discovery's reason once: $err"
done
unset DISCOVERY_FAULT
setup_with "$DISCOVERY_STUB/install"
printf '%s' "$out" | grep -q '✅ Process Discovery installed' || fail "good install was not reported: $out"
[ "$(printf '%s\n' "$err" | grep -c 'a launcher warning')" -eq 1 ] || fail "a launcher warning was not shown once: $err"
setup_with ""
printf '%s' "$out" | grep -q '✅ Process Discovery installed' || fail "a working install was not recognised offline: $out"
if printf '%s' "$out$err" | grep -q 'ran: --version'; then fail "setup showed the version check: $out $err"; fi
[ "$(PATH="$NO_DISCOVERY_PATH" "$BEAM" discovery --help 2>/dev/null)" = "ran: --help" ] || fail "beam discovery does not run after setup"
rm -rf -- "$DISCOVERY_STUB"
echo "ok"
say "unconfirmed agent deletion exits 2"
set +e; "$BEAM" agents delete agent-demo >/dev/null 2>&1; rc=$?; set -e
[ "$rc" -eq 2 ] || fail "expected exit 2 for unconfirmed deletion, got $rc"
echo "ok"

if [ -z "${BEAM_API_KEY:-}" ]; then
  say "doctor (no key — expect exit 3)"
  set +e; "$BEAM" doctor >/dev/null; dc=$?; set -e
  [ "$dc" -eq 3 ] || fail "expected doctor exit 3 with no key, got $dc"
  echo "ok (exit 3)"
  echo; echo "Offline smoke PASSED. Set BEAM_API_KEY to exercise the authenticated path."
  exit 0
fi
[ -n "${BEAM_WORKSPACE_URL:-}" ] || fail "BEAM_WORKSPACE_URL is required with BEAM_API_KEY"

# Authenticated path — key comes from the environment, never argv.
say "login (env key)";      "$BEAM" login >/dev/null || fail "login"
say "doctor";               "$BEAM" doctor || fail "doctor"
say "whoami";               "$BEAM" whoami >/dev/null || fail "whoami"
say "workspace (best-effort)"
"$BEAM" workspace >/dev/null 2>&1 && echo "ok" || echo "no workspace auto-set (ok)"
say "agents list (best-effort)"
"$BEAM" agents list >/dev/null 2>&1 && echo "ok" || echo "agents list needs a workspace (ok)"

echo; echo "Authenticated smoke PASSED."
