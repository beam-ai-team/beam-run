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
set +e; out="$(PATH="$DISCOVERY_STUB:$PATH" "$BEAM" discovery campaign show "Q3 hiring" --json 2>&1)"; rc=$?; set -e
[ "$out" = "args: [campaign] [show] [Q3 hiring] [--json]" ] || fail "discovery arguments changed on the way: $out"
[ "$rc" -eq 3 ] || fail "expected discovery's own exit 3 to pass through, got $rc"
set +e; out="$(PATH="$ROOT/test/fixtures/stub-bin:/usr/bin:/bin" "$BEAM" discovery whoami 2>&1)"; rc=$?; set -e
rm -rf -- "$DISCOVERY_STUB"
[ "$rc" -eq 1 ] || fail "expected exit 1 when discovery is not installed, got $rc"
printf '%s' "$out" | grep -q '"discovery_not_installed"' || fail "missing discovery_not_installed error: $out"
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
