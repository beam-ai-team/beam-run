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
# Nobody's own npm settings: they can hold a sign-in, and a folder of their own for installs.
NPM_CONFIG_USERCONFIG="$SCRATCH/npmrc"; : > "$NPM_CONFIG_USERCONFIG"; export NPM_CONFIG_USERCONFIG
(cd "$SCRATCH/out" && npm pack "$ROOT/beam" --silent >/dev/null)
tgz="$(ls "$SCRATCH"/out/*.tgz)"; tar -tzf "$tgz" | sort > "$SCRATCH/files"
for file in bin/beam bin/beam-launcher bin/login_listener.py bin/mcp_proxy.py VERSION LICENSE README.md contracts/operations.yaml internal/agent-builder/scripts/beam.py skills/beam/SKILL.md playbooks/get-oriented.md; do
  grep -qx "package/$file" "$SCRATCH/files" || fail "$file is missing"
done
if grep -E '/(evals|tests|__pycache__|\.env|\.git)(/|$)|\.pyc$|HOSTED_RUNTIME|install\.sh' "$SCRATCH/files"; then fail "the files above do not belong in it"; fi
ok "$(wc -l < "$SCRATCH/files" | tr -d ' ') files"

say "a clean install"
node_path="$PATH"
with_npm() { env PATH="$node_path" npm "$@" 2>"$SCRATCH/err" || fail "npm: $(cat "$SCRATCH/err")"; }
npm_add() { with_npm install -g --offline --no-audit --no-fund --prefix "$1" "$2" >/dev/null; }
npm_remove() { with_npm uninstall -g --prefix "$1" @beam-ai/cli >/dev/null; }
npm_add "$SCRATCH/npm" "$tgz"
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
cmd="$HOME/.local/bin/beam"; plugins="$HOME/.claude/plugins/cache/beam-run/beam"; no_npm="$HOME/.local/bin:$PATH"
plugin() { rm -rf "$plugins"; mkdir -p "$plugins/$1"; cp -R "$ROOT/beam/." "$plugins/$1/"; echo "$1" > "$plugins/$1/VERSION"; }
runs() { got="$(PATH="$1" "$cmd" --version)" || :; [ "$got" = "beam $2" ] || fail "$3: ran '$got', expected $2"; ok "$3"; }
plugin 0.0.1
runs "$no_npm:$npm_bin" "$VERSION" "an older plugin: npm's copy runs"
runs "$no_npm" "$VERSION" "also for an agent that starts without npm's folder on PATH"
"$plugins/0.0.1/bin/beam" setup >/dev/null 2>&1 </dev/null || :
runs "$no_npm:$npm_bin" "$VERSION" "the plugin's setup leaves it so"
older='from npm (.*) is older than the plugin'
doctor() { PATH="$npm_bin:$PATH" "$1" doctor 2>&1 || :; }
doctor "$npm_bin/beam" | grep -q 'installed with npm' || fail "doctor does not say that npm's copy runs"
if doctor "$npm_bin/beam" | grep -q "$older"; then fail "doctor calls the newer copy older"; fi
plugin "$VERSION"
if doctor "$npm_bin/beam" | grep -q "$older"; then fail "doctor calls an equal copy older"; fi
plugin 99.0.0
runs "$no_npm:$npm_bin" 99.0.0 "a newer plugin: the plugin's copy runs"
[ "$(PATH="$npm_bin:$no_npm" beam --version)" = "beam 99.0.0" ] || fail "npm's older copy runs when its folder is first on PATH"
[ "$("$npm_bin/beam" --version)" = "beam 99.0.0" ] || fail "npm's older copy runs when it is started by its full path"
printf 'a b' > "$SCRATCH/in"
# shellcheck disable=SC2016  # expanded by the stand-in, not here
echo '#!/bin/sh
for a in "$@"; do printf "[%s]" "$a"; done; cat; echo problem >&2; exit 42' > "$plugins/99.0.0/bin/beam"
set +e; out="$("$npm_bin/beam" "two words" "" '*' < "$SCRATCH/in" 2>"$SCRATCH/err")"; rc=$?; set -e
[ "$out/$rc/$(cat "$SCRATCH/err")" = "[two words][][*]a b/42/problem" ] || fail "changed on the way to the newer copy: $out/$rc"
plugin 99.0.0
ok "also when npm's folder is first on PATH"
for copy in "$npm_bin/beam" "$plugins/99.0.0/bin/beam"; do
  doctor "$copy" | grep "$older" | grep -qF 'npm install -g @beam-ai/cli@latest' || fail "doctor of $copy does not say how to update npm's copy"
done
if "$plugins/99.0.0/bin/beam" doctor 2>&1 | grep -q 'installed with npm'; then fail "doctor calls the plugin's copy npm's"; fi
ok "doctor says when npm's copy is the older one"

say "a launcher from before npm"
plugin 0.0.1
# What a plugin's setup wrote then: it knows only the plugins' folders, and comes first on PATH.
printf '#!/bin/sh\n# beam launcher.\nexec "%s/0.0.1/bin/beam" "$@"\n' "$plugins" > "$cmd"
runs "$no_npm:$npm_bin" 0.0.1 "it runs the plugin's copy"
set +e; out="$(PATH="$no_npm:$npm_bin" "$npm_bin/beam" setup 2>&1 </dev/null)"; set -e
runs "$no_npm:$npm_bin" "$VERSION" "setup by npm's full path, as the README says, replaces it"
grep -qF 'npm prefix -g)/bin/beam" setup' "$ROOT/beam/README.md" || fail "the README does not say so"
# The old plugin's setup can put it back. The next start of a copy that knows npm repairs that.
printf '#!/bin/sh\n# beam launcher.\nexec "%s/0.0.1/bin/beam" "$@"\n' "$plugins" > "$cmd"
"$plugins/0.0.1/bin/beam" mcp </dev/null >/dev/null 2>&1 || fail "beam mcp"
runs "$no_npm:$npm_bin" "$VERSION" "a host that starts Beam replaces it too"

say "another Node version"
newer="$SCRATCH/newer"; mkdir "$newer"; tar -xzf "$tgz" -C "$newer"; echo 98.0.0 > "$newer/package/VERSION"
sed 's/"version": *"[^"]*"/"version": "98.0.0"/' "$ROOT/beam/package.json" > "$newer/package/package.json"
with_npm pack "$newer/package" --silent --pack-destination "$newer" >/dev/null && npm_add "$SCRATCH/npm2" "$newer"/*.tgz
npm2_bin="$SCRATCH/npm2/bin"; mkdir -p "$HOME/.cursor"; echo '{"mcpServers":{}}' > "$HOME/.cursor/mcp.json"
entry() { sed -n 's/.*"command": "\([^"]*\)".*/\1/p' "$HOME/.cursor/mcp.json"; }
PATH="$npm_bin:$PATH" beam register >/dev/null 2>&1 || fail "register from npm's copy"
[ "$(entry)" = "$cmd" ] || fail "register saved a folder of one Node version: $(entry)"
runs "$no_npm:$npm2_bin" 98.0.0 "the newer copy runs after a switch"
ln -sf "$plugins/0.0.1/bin/beam" "$cmd"; echo '{"mcpServers":{}}' > "$HOME/.cursor/mcp.json"
PATH="$npm_bin:$PATH" beam register >/dev/null 2>&1 || fail "register over an old link into the plugin"
[ "$(entry)" = "$cmd" ] || fail "register over an old link saved: $(entry)"
old_entry="$(cd "$SCRATCH/npm" && pwd -P)/lib/node_modules/@beam-ai/cli/bin/beam"
npm_remove "$SCRATCH/npm"; [ ! -e "$old_entry" ] || fail "npm left its copy behind"
printf '{"mcpServers":{"beam":{"command":"%s","args":["mcp"]}}}\n' "$old_entry" > "$HOME/.cursor/mcp.json"
PATH="$npm2_bin:$PATH" beam doctor 2>&1 | grep -q 'Run: beam register' || fail "doctor does not see that the agent's entry is gone"
PATH="$npm2_bin:$PATH" beam register >/dev/null 2>&1 || fail "register did not correct the entry of the old Node version"
[ "$(entry)" = "$cmd" ] || fail "register left the old entry: $(entry)"
runs "$no_npm" 98.0.0 "the agent's entry works without npm's folder on PATH"

say "npm's copy is removed"
npm_remove "$SCRATCH/npm2"
runs "$no_npm:$npm2_bin" 0.0.1 "the plugin's copy runs again"
rm -rf "$plugins"
if "$cmd" whoami >/dev/null 2>"$SCRATCH/err"; then fail "beam runs, but nothing is installed"; fi
grep -q 'installed with npm is gone' "$SCRATCH/err" || fail "without a plugin, beam does not say what to do: $(cat "$SCRATCH/err")"
ok "without a plugin, beam says what to do"
plugin 0.0.1

say "npm's own folder is ~/.local"
rm "$cmd"; npm_add "$HOME/.local" "$tgz"
link="$(readlink "$cmd")"; npm_bin="$HOME/.local/bin"; setup
[ "$(readlink "$cmd")" = "$link" ] || fail "setup replaced npm's own link, so npm could not update it"
if printf '%s' "$out" | grep -q 'Left the beam command'; then fail "setup warns about its own link: $out"; fi
"$plugins/0.0.1/bin/beam" setup >/dev/null 2>&1 </dev/null || :
[ "$(readlink "$cmd")" = "$link" ] || fail "the plugin's setup replaced npm's own link"
npm_add "$HOME/.local" "$tgz"
"$cmd" uninstall >"$SCRATCH/said" 2>&1 </dev/null || fail "uninstall"
[ "$(readlink "$cmd")" = "$link" ] || fail "beam uninstall took npm's link and left npm's copy"
grep -qF 'npm uninstall -g @beam-ai/cli' "$SCRATCH/said" || fail "uninstall does not say how to remove npm's copy"
ok "npm's own link stays"
npm_remove "$HOME/.local"; npm_bin="$SCRATCH/npm/bin"
npm_add "$SCRATCH/npm" "$tgz"

say "a command that is a link to a link, as Yarn makes it"
mkdir "$SCRATCH/yarn" "$SCRATCH/yarn/.bin"; ln -s ../../npm/lib/node_modules/@beam-ai/cli/bin/beam "$SCRATCH/yarn/.bin/beam"; ln -s .bin/beam "$SCRATCH/yarn/beam"
[ "$("$SCRATCH/yarn/beam" --version)" = "beam $VERSION" ] || fail "beam does not start"
ok "it starts"

say "what the user wrote stays"
rm -f "$cmd"; printf '#!/bin/sh\necho mine\n' > "$cmd"; chmod +x "$cmd"
setup; [ "$("$cmd")" = mine ] || fail "setup replaced the user's own script"
printf '%s' "$out" | grep -qF "Left $cmd" || fail "setup did not say so: $out"
ok "their own beam script"

printf '\nnpm package PASSED.\n'
