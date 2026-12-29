#!/bin/sh
# The npm package made from this checkout: what is in it, that a clean install works, and which copy
# of beam runs when a plugin is installed too. Offline, in a scratch HOME.
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SCRATCH="$(mktemp -d "${TMPDIR:-/tmp}/beam-npm.XXXXXX")"
SCRATCH="$(cd "$SCRATCH" && pwd -P)"
trap 'rm -rf -- "$SCRATCH"' EXIT HUP INT TERM
unset CLAUDE_CONFIG_DIR CLAUDE_CODE_PLUGIN_CACHE_DIR CODEX_HOME BEAM_CONFIG_DIR BEAM_API_KEY XDG_CONFIG_HOME
HOME="$SCRATCH/home"; export HOME; mkdir -p "$HOME" "$SCRATCH/stubs" "$SCRATCH/out"
say() { printf '\n=== %s ===\n' "$1"; }
ok() { printf '  ok   %s\n' "$1"; }
fail() { printf 'FAIL: %s\n' "$1" >&2; exit 1; }
VERSION="$(cat "$ROOT/beam/VERSION")"

say "one version everywhere"
for file in package.json .claude-plugin/plugin.json .cursor-plugin/plugin.json .codex-plugin/plugin.json plugin.json; do
  found="$(sed -n 's/^ *"version": *"\([^"+]*\).*/\1/p' "$ROOT/beam/$file" | head -n1)"
  [ "$found" = "$VERSION" ] || fail "beam/$file says '$found', beam/VERSION says '$VERSION'"
done
cmp -s "$ROOT/LICENSE" "$ROOT/beam/LICENSE" || fail "beam/LICENSE differs from LICENSE"
ok "$VERSION"

say "what is in the package"
(cd "$SCRATCH/out" && npm pack "$ROOT/beam" --silent >/dev/null)
tgz="$(ls "$SCRATCH"/out/*.tgz)"; tar -tzf "$tgz" | sort > "$SCRATCH/files"
for file in bin/beam bin/beam-launcher bin/login_listener.py bin/mcp_proxy.py VERSION LICENSE README.md contracts/operations.yaml internal/agent-builder/scripts/beam.py skills/beam/SKILL.md playbooks/get-oriented.md; do
  grep -qx "package/$file" "$SCRATCH/files" || fail "$file is missing"
done
if grep -E '/(evals|tests|__pycache__|\.env|\.git)(/|$)|\.pyc$|HOSTED_RUNTIME|install\.sh' "$SCRATCH/files"; then fail "the files above do not belong in it"; fi
ok "$(wc -l < "$SCRATCH/files" | tr -d ' ') files"

say "a clean install"
npm install -g --offline --no-audit --no-fund --prefix "$SCRATCH/npm" "$tgz" >/dev/null 2>"$SCRATCH/err" || fail "npm: $(cat "$SCRATCH/err")"
npm_bin="$SCRATCH/npm/bin"
printf '#!/bin/sh\necho offline >&2\nexit 6\n' > "$SCRATCH/stubs/curl"; chmod +x "$SCRATCH/stubs/curl"
PATH="$SCRATCH/stubs:$ROOT/test/fixtures/stub-bin:/usr/bin:/bin"; export PATH
[ "$("$npm_bin/beam" --version)" = "beam $VERSION" ] || fail "beam --version"
"$npm_bin/beam" agent-builder --help >/dev/null || fail "the agent builder does not start"
setup() { set +e; out="$(PATH="$npm_bin:$PATH" beam setup 2>&1 </dev/null)"; rc=$?; set -e; [ "$rc" -eq 3 ] || fail "setup exited $rc: $out"; }
setup; printf '%s' "$out" | grep -q 'installed with npm' || fail "setup does not say where Beam came from: $out"
[ "$("$HOME/.local/bin/beam" --version)" = "beam $VERSION" ] || fail "the command setup made does not run"
ok "beam, the agent builder and beam setup"

say "with a plugin's copy too"
cmd="$HOME/.local/bin/beam"; plugin="$HOME/.claude/plugins/cache/beam-run/beam/99.0.0"
mkdir -p "$plugin"; cp -R "$ROOT/beam/." "$plugin/"; echo 99.0.0 > "$plugin/VERSION"
runs() { got="$(PATH="$1" "$cmd" --version)"; [ "$got" = "beam $2" ] || fail "$3: ran '$got', expected $2"; ok "$3"; }
runs "$HOME/.local/bin:$PATH" "$VERSION" "after setup from npm, npm's copy runs"
"$plugin/bin/beam" setup >/dev/null 2>&1 </dev/null || :
runs "$HOME/.local/bin:$PATH" "$VERSION" "the plugin's setup leaves it so"
rm "$cmd"; "$plugin/bin/beam" setup >/dev/null 2>&1 </dev/null || :
[ ! -L "$cmd" ] || fail "the plugin's setup did not install the launcher"
runs "$HOME/.local/bin:$PATH:$npm_bin" "$VERSION" "plugin first, npm later on PATH: npm's copy runs"
runs "$HOME/.local/bin:$PATH" 99.0.0 "without npm's command on PATH, the plugin's copy runs"
npm_doctor="$(PATH="$npm_bin:$PATH" beam doctor 2>&1 || :)"
printf '%s' "$npm_doctor" | grep -q 'installed with npm' || fail "doctor does not say that npm's copy runs"
if "$plugin/bin/beam" doctor 2>&1 | grep -q 'installed with npm'; then fail "doctor calls the plugin's copy npm's"; fi
ok "doctor says which copy runs"

say "what the user wrote stays"
rm "$cmd"; printf '#!/bin/sh\necho mine\n' > "$cmd"; chmod +x "$cmd"
setup; [ "$("$cmd")" = mine ] || fail "setup replaced the user's own script"
printf '%s' "$out" | grep -qF "Left $cmd" || fail "setup did not say so: $out"
ok "their own beam script"

printf '\nnpm package PASSED.\n'
