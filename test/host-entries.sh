#!/bin/sh
# The entries `beam register` keeps in Claude Code's and Cursor's settings: they start the current
# version after an update, those an older version wrote are corrected, and no tool is there twice.
# Offline, in a scratch HOME with each host's folder layout.
# shellcheck disable=SC2016
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"; PLUGIN="${BEAM_PLUGIN:-$ROOT/beam}"
SCRATCH="$(mktemp -d "${TMPDIR:-/tmp}/beam-entries.XXXXXX")"; SCRATCH="$(cd "$SCRATCH" && pwd -P)"
trap 'rm -rf -- "$SCRATCH"' EXIT HUP INT TERM
unset CLAUDE_CONFIG_DIR CLAUDE_CODE_PLUGIN_CACHE_DIR CODEX_HOME BEAM_CONFIG_DIR BEAM_API_KEY XDG_CONFIG_HOME
mkdir "$SCRATCH/bin"; printf '#!/bin/sh\nexit 6\n' > "$SCRATCH/bin/curl"; chmod +x "$SCRATCH/bin/curl"
PATH="$SCRATCH/bin:$ROOT/test/fixtures/stub-bin:$PATH"; export PATH
BEAM_STUB_LOG="$SCRATCH/host-calls"; export BEAM_STUB_LOG
say() { printf '\n=== %s ===\n' "$1"; }
fail() { printf 'FAIL: %s\n' "$1" >&2; exit 1; }

homes=0
new_home() {
  homes=$((homes + 1)); HOME="$SCRATCH/home $homes"; export HOME; mkdir -p "$HOME/.cursor" "$HOME/.claude/plugins"
  cmd="$HOME/.local/bin/beam"; claude="$HOME/.claude/plugins/cache/beam-run/beam"; codex="$HOME/.codex/plugins/cache/beam-run/beam"
  mine="$HOME/.claude.json"; cursor="$HOME/.cursor/mcp.json"
}
real() { mkdir -p "$1"; cp -R "$PLUGIN/." "$1/"; }
stand_in() { mkdir -p "$1/bin"; echo "$2" > "$1/VERSION"; printf '#!/bin/sh\necho "%s $*"\n' "$2" > "$1/bin/beam"; chmod +x "$1/bin/beam"; }
# $1 = Claude Code's folder, $2 = version folder, $3 = true/false: switched on, $4 = project it was added to, if any
claude_plugin() {
  python3 - "$@" <<'PY'
import json, os, sys
folder, copy, on, project = (sys.argv[1:] + [""])[:4]
entry = {"scope": "project" if project else "user", "installPath": copy}
if project: entry["projectPath"] = project
settings = os.path.join(project, ".claude") if project else folder
os.makedirs(settings, exist_ok=True); os.makedirs(folder + "/plugins", exist_ok=True)
json.dump({"version": 2, "plugins": {"beam@beam-run": [entry]}}, open(folder + "/plugins/installed_plugins.json", "w"))
json.dump({"enabledPlugins": {"beam@beam-run": on == "true"}}, open(settings + "/settings.json", "w"))
PY
}
# $1 = file, $2 = command of its own entry (- for none), $3 = command of an entry for the project /work
settings() {
  python3 - "$@" <<'PY'
import json, sys
path, command, project = (sys.argv[1:] + ["-"])[:3]
def servers(c): return {"other": {"command": "npx", "args": ["x"]}, **({} if c == "-" else {"beam": {"type": "stdio", "command": c, "args": ["mcp"], "env": {"A": "é"}}})}
json.dump({"numStartups": 7, "mcpServers": servers(command), "projects": {"/work": {"mcpServers": servers(project), "history": [1]}}}, open(path, "w"), indent=2)
PY
}
expect() {  # like settings: the file holds exactly this
  settings "$SCRATCH/expected" "$2" "${3:--}"
  python3 -c 'import json,sys; a,b=(json.load(open(p)) for p in sys.argv[1:]); sys.exit(a!=b)' "$1" "$SCRATCH/expected" || fail "$4: $(cat "$1")"
}
host_starts() {  # $1 = version folder
  out="$(printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"t","version":"1"}}}' | "$1/bin/beam" mcp 2>/dev/null)" || fail "beam mcp failed"
  if [ "$(printf '%s\n' "$out" | wc -l | tr -d ' ')" -ne 1 ] || ! printf '%s' "$out" | grep -q '"result"'; then fail "beam mcp did not give just its reply: $out"; fi
}
register() { "$1/bin/beam" register 2>/dev/null || fail "register failed"; }

say "after an update, entries of the old version start the new one"
new_home; stand_in "$codex/old" 0.0.1; real "$codex/new"; old="$codex/old/bin/beam"
settings "$mine" "$old" "$old"; settings "$cursor" "$old"; rm -rf "$codex/old"  # Codex deletes the folder
host_starts "$codex/new"
expect "$mine" "$cmd" "$cmd" "Claude Code's entries, its own and a project's"; expect "$cursor" "$cmd" - "Cursor's entry"
[ "$("$cmd" --version)" = "beam $(cat "$PLUGIN/VERSION")" ] || fail "the entry's command does not run this version"
stand_in "$codex/later" 9.0.0; rm -rf "$codex/new"
[ "$("$cmd" mcp)" = "9.0.0 mcp" ] || fail "the entry does not follow the next update"
echo ok

say "Claude Code's plugin and an entry are never both there"
for entry in old launcher; do
  new_home; stand_in "$claude/old" 0.0.1; real "$claude/new"; claude_plugin "$HOME/.claude" "$claude/new" true
  old="$claude/old/bin/beam"; [ "$entry" = old ] || old="$cmd"
  settings "$mine" "$old" "$old"; settings "$cursor" "$old"; host_starts "$claude/new"
  expect "$mine" - - "an entry ($entry) beside the plugin"; expect "$cursor" "$cmd" - "Cursor's entry has no plugin beside it"
  register "$claude/new" | grep -q '"registered":"claude-code cursor"' || fail "register did not count the plugin"
  expect "$mine" - - "register with the plugin"
  "$claude/new/bin/beam" doctor 2>&1 | grep -q 'registered in: claude cursor' || fail "doctor does not count the plugin"
done
new_home; real "$claude/new"; claude_plugin "$HOME/.claude" "$claude/new" false; settings "$mine" "$claude/new/bin/beam"; host_starts "$claude/new"
expect "$mine" "$cmd" - "the plugin is switched off, so the entry stays"
new_home; real "$claude/new"; claude_plugin "$HOME/.claude" "$claude/new" true "$HOME/site"
settings "$mine" "$claude/new/bin/beam" "$claude/new/bin/beam"; sed -i.bak "s#\"/work\"#\"$HOME/site\"#" "$mine"; host_starts "$claude/new"
sed -i.bak "s#\"$HOME/site\"#\"/work\"#" "$mine"; expect "$mine" "$cmd" - "a plugin added to one project replaces only that project's entry"
echo ok

say "register writes a path that lasts"
new_home; real "$claude/new"; settings "$mine" -; : > "$BEAM_STUB_LOG"; register "$claude/new" >/dev/null
python3 -c 'import json,sys; assert json.load(open(sys.argv[1]))["mcpServers"]["beam"] == {"command": sys.argv[2], "args": ["mcp"]}' "$mine" "$cmd" || fail "$(cat "$mine")"
[ -x "$cmd" ] || fail "register named a command that is not there"
grep -Fqx "claude mcp add --scope user beam -- $cmd mcp" "$BEAM_STUB_LOG" || fail "asked Claude Code for something else: $(cat "$BEAM_STUB_LOG")"
rm "$cmd"; mkdir -p "$HOME/src"; real "$HOME/src/beam"; ln -s "$HOME/src/beam/bin/beam" "$cmd"; register "$claude/new" >/dev/null
[ -L "$cmd" ] || fail "register replaced a link to a checkout"
register "$HOME/src/beam" >/dev/null; grep -qF "\"$HOME/src/beam/bin/beam\"" "$mine" || fail "a checkout did not register itself"
echo ok

say "beside the user's own beam script"
new_home; real "$claude/one"; real "$codex/two"; mkdir -p "$HOME/.local/bin"; printf '#!/bin/sh\necho mine\n' > "$cmd"; chmod +x "$cmd"
settings "$cursor" "$claude/one/bin/beam"; host_starts "$codex/two"; expect "$cursor" "$claude/one/bin/beam" - "two hosts must not rewrite each other's path"
rm -rf "$claude/one"; host_starts "$codex/two"; expect "$cursor" "$codex/two/bin/beam" - "an entry whose copy is gone"
[ "$("$cmd")" = mine ] || fail "the user's script was replaced"
echo ok

say "what Beam did not write stays"
new_home; real "$claude/new"; claude_plugin "$HOME/.claude" "$claude/new" true; stand_in "$HOME/src/beam" 1.0.0
for theirs in beam /opt/tools/bin/beam "$HOME/src/beam/bin/beam"; do
  settings "$mine" "$theirs" "$theirs"; settings "$cursor" "$theirs"; before="$(cksum "$mine" "$cursor")"; host_starts "$claude/new"
  [ "$(cksum "$mine" "$cursor")" = "$before" ] || fail "changed an entry for $theirs"
done
printf 'not json "/bin/beam"' > "$mine"; host_starts "$claude/new"; [ "$(cat "$mine")" = 'not json "/bin/beam"' ] || fail "touched a file it cannot read"
rm "$mine" "$cursor"; host_starts "$claude/new"
if [ -e "$mine" ] || [ -e "$cursor" ] || [ -e "$cmd" ]; then fail "a host start added something nobody asked for"; fi
mkdir "$HOME/dotfiles"; settings "$HOME/dotfiles/claude.json" "$claude/gone/bin/beam"; ln -s "$HOME/dotfiles/claude.json" "$mine"; host_starts "$claude/new"
[ -L "$mine" ] || fail "a linked settings file was replaced by a copy"; expect "$mine" - - "a linked settings file"
echo ok

say "Claude Code with its own folder"
new_home; work="$HOME/claude-work"; mkdir -p "$work"; CLAUDE_CONFIG_DIR="$work"; export CLAUDE_CONFIG_DIR
copy="$work/plugins/cache/beam-run/beam/new"; real "$copy"; claude_plugin "$work" "$copy" true
settings "$work/.claude.json" "$work/plugins/cache/beam-run/beam/gone/bin/beam"; host_starts "$copy"; expect "$work/.claude.json" - - "its own folder"
claude_plugin "$work" "$copy" false; register "$copy" >/dev/null; grep -qF "\"$cmd\"" "$work/.claude.json" || fail "registered elsewhere"
[ ! -e "$mine" ] || fail "wrote to the usual place"; unset CLAUDE_CONFIG_DIR
echo ok

say "uninstall takes out all of them"
new_home; real "$claude/new"; settings "$mine" "$claude/new/bin/beam" "$cmd"; settings "$cursor" "$cmd"; "$claude/new/bin/beam" uninstall >/dev/null 2>&1
expect "$mine" - - uninstall; expect "$cursor" - - uninstall
echo ok

printf '\nHost entry tests PASSED.\n'
