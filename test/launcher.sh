#!/bin/sh
# What `beam` runs after a plugin update: the launcher `beam setup` installs, and how a link
# from an older version is replaced. Offline, in a scratch HOME with each host's folder layout.
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SCRATCH="$(mktemp -d "${TMPDIR:-/tmp}/beam-launcher.XXXXXX")"
SCRATCH="$(cd "$SCRATCH" && pwd -P)"  # macOS: TMPDIR is behind a link and ends in a slash
trap 'rm -rf -- "$SCRATCH"' EXIT HUP INT TERM
unset CLAUDE_CONFIG_DIR CLAUDE_CODE_PLUGIN_CACHE_DIR CODEX_HOME BEAM_CONFIG_DIR BEAM_API_KEY XDG_CONFIG_HOME
mkdir "$SCRATCH/bin"
printf '#!/bin/sh\necho offline >&2\nexit 6\n' > "$SCRATCH/bin/curl"; chmod +x "$SCRATCH/bin/curl"
PATH="$SCRATCH/bin:$ROOT/test/fixtures/stub-bin:/usr/bin:/bin"; export PATH
say() { printf '\n=== %s ===\n' "$1"; }
fail() { printf 'FAIL: %s\n' "$1" >&2; exit 1; }

homes=0
new_home() { homes=$((homes + 1)); HOME="$SCRATCH/home $homes"; export HOME; mkdir -p "$HOME/.local/bin"; cmd="$HOME/.local/bin/beam"; }
stand_in() {  # $1 = version folder, $2 = version: a small CLI that says what ran
  mkdir -p "$1/bin"; printf '%s\n' "$2" > "$1/VERSION"
  # shellcheck disable=SC2016  # expanded by the stand-in, not here
  printf '#!/bin/sh\nprintf "%%s:" "%s"; for a in "$@"; do printf "[%%s]" "$a"; done; echo\n' "$2" > "$1/bin/beam"
  chmod +x "$1/bin/beam"
}
cursor_copy() { stand_in "$1" "$2"; mkdir -p "$1/.cursor-plugin"; printf '{\n  "name": "%s",\n  "author": {"name": "beam"}\n}\n' "${3:-beam}" > "$1/.cursor-plugin/plugin.json"; : > "$1/.cache-complete"; }
real() { mkdir -p "$1"; cp -R "$ROOT/beam/." "$1/"; }  # $1 = version folder: this checkout's plugin
launcher() { cp "$ROOT/beam/bin/beam-launcher" "$cmd"; }
runs() { out="$("$cmd" x 2>&1)" || fail "$2: exit $? $out"; [ "$out" = "$1:[x]" ] || fail "$2: ran '$out', expected $1"; }
is_launcher() { [ ! -L "$cmd" ] && cmp -s "$ROOT/beam/bin/beam-launcher" "$cmd"; }
setup() { set +e; out="$("$1/bin/beam" setup 2>&1 </dev/null)"; rc=$?; set -e; [ "$rc" -eq 3 ] || fail "setup exited $rc: $out"; }
host_starts_mcp() {  # $1 = version folder: what every host does with a new version
  printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"t","version":"1"}}}' > "$SCRATCH/req"
  out="$("$1/bin/beam" mcp < "$SCRATCH/req" 2>"$SCRATCH/err")" || fail "beam mcp failed: $(cat "$SCRATCH/err")"
  [ "$(printf '%s\n' "$out" | wc -l | tr -d ' ')" -eq 1 ] || fail "beam mcp printed more than its reply: $out"
  printf '%s' "$out" | grep -q '"result"' || fail "beam mcp gave no reply: $out"
}

say "the newest version wins, compared as numbers"
new_home; launcher
claude="$HOME/.claude/plugins/cache/beam-run/beam"; codex="$HOME/.codex/plugins/cache/beam-run/beam"; cursor="$HOME/.cursor/plugins/cache/some-team/id-7"
stand_in "$claude/0.7.1-prism.9" 0.7.1-prism.9;                runs 0.7.1-prism.9 "one version"
stand_in "$claude/0.7.1-prism.10" 0.7.1-prism.10;              runs 0.7.1-prism.10 "prism.10 against prism.9"
stand_in "$codex/0.7.1-prism.11+codex.2026" 0.7.1-prism.11;    runs 0.7.1-prism.11 "a newer version in the other host"
stand_in "$claude/0.7.1" 0.7.1;                                runs 0.7.1 "a release against its previews"
stand_in "$claude/0.10.0-prism.1" 0.10.0-prism.1;              runs 0.10.0-prism.1 "0.10 against 0.7"
cursor_copy "$cursor/9f2c" 0.11.0;                             runs 0.11.0 "Cursor's commit-named folder"
echo ok

say "unfinished, replaced and unreadable copies are skipped"
cursor_copy "$cursor/aaaa" 1.0.0; rm "$cursor/aaaa/.cache-complete"; runs 0.11.0 "Cursor copy without .cache-complete"
stand_in "$claude/2.0.0" 2.0.0; : > "$claude/2.0.0/.orphaned_at"; runs 0.11.0 "a version Claude Code replaced"
mkdir -p "$claude/3.0.0/bin"; echo 3.0.0 > "$claude/3.0.0/VERSION"; runs 0.11.0 "no program yet"
: > "$claude/3.0.0/bin/beam"; chmod +x "$claude/3.0.0/bin/beam"; runs 0.11.0 "an empty program"
stand_in "$claude/4.0.0" 4.0.0; chmod -x "$claude/4.0.0/bin/beam"; runs 0.11.0 "a program that cannot run yet"
stand_in "$claude/5.0.0" ""; stand_in "$claude/unknown" unknown;   runs 0.11.0 "an empty or odd version"
stand_in "$claude/6.0.0" 6.0.0; rm "$claude/6.0.0/VERSION";    runs 0.11.0 "no version file"
echo ok

say "in Cursor's cache, only this plugin and nothing outside"
cursor_copy "$HOME/.cursor/plugins/cache/some-team/other/ab" 7.0.0 other-plugin; runs 0.11.0 "another plugin with a beam program"
cursor_copy "$HOME/elsewhere/v" 8.0.0; ln -s "$HOME/elsewhere/v" "$cursor/linked"; runs 0.11.0 "a version folder linked from outside"
ln -s "$HOME/elsewhere" "$HOME/.cursor/plugins/cache/some-team/linked";            runs 0.11.0 "a plugin folder linked from outside"
cursor_copy "$cursor/cc" 8.0.0; ln -sf "$HOME/elsewhere/v/bin/beam" "$cursor/cc/bin/beam"; runs 0.11.0 "a program linked from outside"
ln -s "$HOME/elsewhere/v" "$claude/8.0.0";                                         runs 0.11.0 "the same in Claude Code's cache"
echo ok

say "arguments, streams and exit codes pass through"
new_home; launcher; stand_in "$HOME/.codex/plugins/cache/m/beam/1.0.0" 1.0.0
cat > "$HOME/.codex/plugins/cache/m/beam/1.0.0/bin/beam" <<'STUB'
#!/bin/sh
for a in "$@"; do printf '[%s]' "$a"; done; cat; echo problem >&2; exit 42
STUB
set +e; out="$(printf 'line 1\nline 2' | "$cmd" "two words" "" --json '*' 2>"$SCRATCH/err")"; rc=$?; set -e
[ "$out" = "[two words][][--json][*]line 1
line 2" ] || fail "changed on the way: $out"
[ "$rc" -eq 42 ] || fail "expected exit 42, got $rc"
[ "$(cat "$SCRATCH/err")" = problem ] || fail "stderr changed: $(cat "$SCRATCH/err")"
echo ok

say "nothing installed"
new_home; launcher
none() { set +e; out="$(PATH="$1" "$cmd" whoami 2>"$SCRATCH/err")"; rc=$?; set -e; err="$(cat "$SCRATCH/err")"
  [ "$rc" -eq 127 ] || fail "expected exit 127, got $rc"; [ -z "$out" ] || fail "printed to stdout: $out"
  [ "$(printf '%s\n' "$err" | wc -l | tr -d ' ')" -eq 1 ] || fail "more than one line: $err"
  printf '%s' "$err" | grep -qF "$2" || fail "no way to install in: $err"; }
mkdir "$SCRATCH/codex-only"; cp "$SCRATCH/bin/curl" "$SCRATCH/codex-only/codex"
none "$PATH" "claude plugin install beam@beam-run"
none "$SCRATCH/codex-only:/usr/bin:/bin" "codex plugin add beam@beam-run"
none /usr/bin:/bin "GETTING_STARTED.md"
echo ok

say "setup installs the launcher, and the next version needs no step"
new_home; claude="$HOME/.claude/plugins/cache/beam-run/beam"
real "$claude/a"; setup "$claude/a"; is_launcher || fail "setup did not install the launcher"
[ "$("$cmd" --version)" = "beam $(cat "$ROOT/beam/VERSION")" ] || fail "launcher does not run this version"
if PATH="$HOME/.local/bin:$PATH" "$cmd" doctor 2>&1 | grep -q 'not on PATH'; then fail "doctor says beam is not on PATH"; fi
stand_in "$claude/9.0.0" 9.0.0; rm -rf "$claude/a"; runs 9.0.0 "after an update that deleted the old folder"
echo ok

say "a host starting the new version replaces the old link"
for old in kept deleted; do
  new_home; codex="$HOME/.codex/plugins/cache/beam-run/beam"
  mkdir -p "$HOME/.config/beam"; printf 'signed-in state\n' > "$HOME/.config/beam/keep"
  stand_in "$codex/0.7.1-prism.9" 0.7.1-prism.9; ln -s "$codex/0.7.1-prism.9/bin/beam" "$cmd"
  cp "$codex/0.7.1-prism.9/bin/beam" "$SCRATCH/old-program"
  [ "$old" = kept ] || rm -rf "$codex/0.7.1-prism.9"
  real "$codex/new"; host_starts_mcp "$codex/new"
  is_launcher || fail "the link to the $old version was not replaced"
  [ "$old" = deleted ] || cmp -s "$SCRATCH/old-program" "$codex/0.7.1-prism.9/bin/beam" || fail "wrote through the link into the old version"
  [ "$("$cmd" --version)" = "beam $(cat "$ROOT/beam/VERSION")" ] || fail "beam still runs the old version"
  [ "$(cat "$HOME/.config/beam/keep")" = "signed-in state" ] || fail "settings changed"
done
# A host may pass its folder with links resolved; that is still the usual place.
new_home; mkdir "$SCRATCH/real $homes"; rm -r "$HOME"; ln -s "$SCRATCH/real $homes" "$HOME"; mkdir -p "$HOME/.local/bin"
codex="$(cd "$HOME" && pwd -P)/.codex/plugins/cache/beam-run/beam"; ln -s "$codex/gone/bin/beam" "$cmd"
real "$codex/new"; host_starts_mcp "$codex/new"; is_launcher || fail "the link was not replaced in a linked home"
[ ! -e "$HOME/.config/beam/plugin-cache" ] || fail "recorded the usual place as a special one"
echo ok

say "what the user chose stays"
new_home; plugin="$HOME/.claude/plugins/cache/beam-run/beam/a"; real "$plugin"
host_starts_mcp "$plugin"; [ ! -e "$cmd" ] || fail "a host start added a beam command nobody set up"
printf '#!/bin/sh\necho mine\n' > "$cmd"; chmod +x "$cmd"; host_starts_mcp "$plugin"; [ "$("$cmd")" = mine ] || fail "a host start replaced the user's own script"
setup "$plugin"; [ "$("$cmd")" = mine ] || fail "setup replaced the user's own script"
printf '%s' "$out" | grep -qF "Left $cmd" || fail "setup did not say it left the user's own script: $out"
"$plugin/bin/beam" uninstall >/dev/null 2>&1 || fail "uninstall"; [ "$("$cmd")" = mine ] || fail "uninstall removed the user's own script"
rm "$cmd"; stand_in "$HOME/work/beam-run/beam" 0.0.1; ln -s "$HOME/work/beam-run/beam/bin/beam" "$cmd"
host_starts_mcp "$plugin"; runs 0.0.1 "a linked checkout after a host start"
setup "$plugin"; printf '%s' "$out" | grep -qF "$HOME/work/beam-run/beam/bin/beam" || fail "setup did not say it left the checkout: $out"
runs 0.0.1 "a linked checkout after an installed copy's setup"
rm "$cmd"; real "$HOME/work/two/beam"; setup "$HOME/work/two/beam"
[ "$(readlink "$cmd")" = "$HOME/work/two/beam/bin/beam" ] || fail "setup from a checkout did not link to it"
rm -rf "$HOME/work"; setup "$plugin"; is_launcher || fail "setup kept a link to a checkout that is gone"
echo ok

say "a host with its own config folder, unknown to the terminal"
# As in real life: Codex does not pass CODEX_HOME to beam mcp, and the terminal has no variable either.
this="beam $(cat "$ROOT/beam/VERSION")"; saved=.config/beam/plugin-caches
for place in ".codex/profiles/work" ".claude/work" "other place"; do
  new_home; cache="$HOME/$place/plugins/cache"; real "$cache/beam-run/beam/new"
  case "$place" in .claude/*) echo '{}' > "$HOME/$place/plugins/installed_plugins.json" ;; *) : > "$HOME/$place/config.toml" ;; esac
  stand_in "$cache/beam-run/beam/old" 0.0.1; ln -s "$cache/beam-run/beam/old/bin/beam" "$cmd"
  host_starts_mcp "$cache/beam-run/beam/new"; is_launcher || fail "$place: the old link was not replaced"
  [ "$("$cmd" --version)" = "$this" ] || fail "$place: not found from a terminal without the variable"
  rm "$cmd"; setup "$cache/beam-run/beam/new"; [ "$("$cmd" --version)" = "$this" ] || fail "$place: setup left a beam that finds nothing"
  [ "$(cat "$HOME/$saved")" = "$cache" ] || fail "$place: expected its cache saved once: $(cat "$HOME/$saved")"
done
echo ok

say "a working link stays when the launcher would find nothing"
new_home; cache="$HOME/.codex/profiles/work/plugins/cache"; real "$cache/m/beam/new"; : > "$HOME/.codex/profiles/work/config.toml"
stand_in "$cache/m/beam/old" 0.0.1; ln -s "$cache/m/beam/old/bin/beam" "$cmd"
mkdir -p "$HOME/$saved"  # a folder in the way: the place cannot be saved
host_starts_mcp "$cache/m/beam/new"; runs 0.0.1 "a link whose cache could not be saved"
[ "$(ls -A "$HOME/.local/bin")" = beam ] || fail "left a temporary file behind"
rmdir "$HOME/$saved"; : > "$cache/m/beam/new/.orphaned_at"; : > "$cache/m/beam/old/.orphaned_at"
host_starts_mcp "$cache/m/beam/new"; runs 0.0.1 "a link when no version counts as installed"
echo ok

say "several such folders"
new_home
for n in 1 2 1; do
  cache="$HOME/work $n/plugins/cache"; mkdir -p "$cache"; : > "$HOME/work $n/config.toml"; real "$cache/m/beam/a"; setup "$cache/m/beam/a"
done
[ "$(cat "$HOME/$saved")" = "$HOME/work 1/plugins/cache
$HOME/work 2/plugins/cache" ] || fail "expected both, once each: $(cat "$HOME/$saved")"
stand_in "$HOME/work 1/plugins/cache/m/beam/b" 9.0.0; runs 9.0.0 "the first folder after the second was saved"
rm -rf "$HOME/work 1"; [ "$("$cmd" --version)" = "$this" ] || fail "a saved folder that is gone stopped beam"
"$cmd" uninstall >/dev/null 2>&1; if [ -e "$cmd" ] || [ -e "$HOME/$saved" ]; then fail "uninstall left something behind"; fi
# The old link leads to one custom folder, the host that starts is in another.
new_home; for n in 1 2; do mkdir -p "$HOME/work $n/plugins/cache"; : > "$HOME/work $n/config.toml"; done
stand_in "$HOME/work 1/plugins/cache/m/beam/z" 9.0.0; ln -s "$HOME/work 1/plugins/cache/m/beam/z/bin/beam" "$cmd"
real "$HOME/work 2/plugins/cache/m/beam/a"; host_starts_mcp "$HOME/work 2/plugins/cache/m/beam/a"
is_launcher || fail "the link into another custom folder was not replaced"; runs 9.0.0 "the folder the old link led to"
echo ok

say "a checkout stored under a path that looks like a cache"
new_home; plugin="$HOME/.claude/plugins/cache/beam-run/beam/a"; real "$plugin"; mkdir "$HOME/.codex"; : > "$HOME/.codex/config.toml"
checkout_stays() {  # $1 = plugin folder in the checkout, $2 = where its .git is
  rm -f "$cmd"; stand_in "$HOME/$1" 0.0.1; mkdir -p "$HOME/$2/.git"; ln -s "$HOME/$1/bin/beam" "$cmd"
  host_starts_mcp "$plugin"; [ -L "$cmd" ] || fail "a host start replaced the checkout at $1"
}
# Shaped like a cache, but no host's files beside it.
checkout_stays work/plugins/cache/x/beam/copy work
checkout_stays work/cache/x/beam/copy work
setup "$plugin"; [ -L "$cmd" ] || fail "setup replaced the checkout"; runs 0.0.1 "the checkout after setup"
# Inside a real cache.
checkout_stays .codex/plugins/cache/x/beam-run/beam .codex/plugins/cache/x/beam-run
checkout_stays .codex/plugins/cache/x/beam/beam .codex/plugins/cache/x/beam
checkout_stays .cursor/plugins/cache/x/beam/beam .cursor/plugins/cache/x/beam
echo ok

printf '\nLauncher tests PASSED.\n'
