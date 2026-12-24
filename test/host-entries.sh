#!/bin/sh
# What Beam may change in Claude Code's and Cursor's settings. Only `beam register` corrects an
# entry, only one in exactly a form Beam wrote, and nothing but uninstall ever takes one out.
# setup, doctor and a host start only say that an entry is out of date.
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
# $1 = file, $2 = its own beam entry, $3 = the one for the project in $HOME/site. Each is "-" for
# none, a command for the form Beam wrote, or JSON.
settings() {
  mkdir -p "$HOME/site"
  python3 - "$HOME/site" "$@" <<'PY'
import json, sys
site, path, own, project = (sys.argv[1:] + ["-"])[:4]
def servers(e): return {"other": {"command": "npx", "args": ["x"], "env": {"A": "é"}}, **({} if e == "-" else {"beam": json.loads(e) if e[0] == "{" else {"command": e, "args": ["mcp"]}})}
json.dump({"numStartups": 7, "mcpServers": servers(own), "projects": {site: {"mcpServers": servers(project), "history": [1]}}}, open(path, "w"), indent=2)
PY
}
expect() {  # like settings: the file holds exactly this
  settings "$SCRATCH/expected" "$2" "${3:--}"
  python3 -c 'import json,sys; a,b=(json.load(open(p)) for p in sys.argv[1:]); sys.exit(a!=b)' "$1" "$SCRATCH/expected" || fail "$4: $(cat "$1")"
}
by_claude() { printf '{"type":"stdio","command":"%s","args":["mcp"],"env":{}}' "$1"; }  # what `claude mcp add` writes
saved() { ls "$HOME/.config/beam/settings-backup/$(printf '%s' "${1#/}" | tr / - | tail -c 120)"-*; }  # the copies of a file, oldest first
mode() { python3 -c 'import os,sys; print(oct(os.stat(sys.argv[1]).st_mode & 0o777))' "$1"; }
says() { grep -qF -- "$1" "$SCRATCH/said" || fail "did not say '$1': $(cat "$SCRATCH/said")"; }
no_command() { if grep -q 'claude mcp remove' "$SCRATCH/said"; then fail "printed a command: $(cat "$SCRATCH/said")"; fi; }
host_starts() {  # $1 = version folder
  out="$(printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"t","version":"1"}}}' | "$1/bin/beam" mcp 2>"$SCRATCH/said")" || fail "beam mcp failed"
  if [ "$(printf '%s\n' "$out" | wc -l | tr -d ' ')" -ne 1 ] || ! printf '%s' "$out" | grep -q '"result"'; then fail "beam mcp did not give just its reply: $out"; fi
}
register() { "$1/bin/beam" register 2>"$SCRATCH/said" || fail "register failed: $(cat "$SCRATCH/said")"; }

outdated='starts an old copy of Beam or one that is gone. Run: beam register'

say "a host start changes no settings file, and says when an entry is out of date"
new_home; real "$claude/new"; stand_in "$claude/old" 0.0.1; claude_plugin "$HOME/.claude" "$claude/new" true; settings "$mine" -; host_starts "$claude/new"
for entry in "$claude/gone/bin/beam" "$claude/old/bin/beam" "$(by_claude "$claude/gone/bin/beam")" "$cmd" "$claude/new/bin/beam" /opt/bin/beam "{\"command\":\"$claude/gone/bin/beam\",\"args\":[\"mcp\"],\"env\":{\"BEAM_CONFIG_DIR\":\"/mine\"}}"; do
  for place in user project; do
    if [ "$place" = user ]; then settings "$mine" "$entry"; else settings "$mine" - "$entry"; fi
    settings "$cursor" "$entry"; before="$(cksum "$mine" "$cursor"; ls -A "$HOME" "$HOME/.cursor" "$HOME/.config/beam")"; host_starts "$claude/new"
    [ "$(cksum "$mine" "$cursor"; ls -A "$HOME" "$HOME/.cursor" "$HOME/.config/beam")" = "$before" ] || fail "changed $entry"
    case "$entry" in
      "$claude/gone"*|"$claude/old"*|'{"type"'*) says "A \"beam\" entry in $mine $outdated"; says "A \"beam\" entry in $cursor $outdated"
        [ "$(wc -l < "$SCRATCH/said" | tr -d ' ')" -eq 2 ] || fail "more than a line per file: $(cat "$SCRATCH/said")" ;;
      *) if grep -q 'beam register' "$SCRATCH/said"; then fail "called $entry out of date: $(cat "$SCRATCH/said")"; fi ;;
    esac
  done
done
rm "$mine" "$cursor"; host_starts "$claude/new"
if [ -e "$mine" ] || [ -e "$cursor" ] || [ -e "$cmd" ]; then fail "added something nobody asked for"; fi
settings "$mine" "$claude/gone/bin/beam"; settings "$cursor" -; before="$(cksum "$mine" "$cursor")"
"$claude/new/bin/beam" doctor >"$SCRATCH/said" 2>&1 && fail "doctor called an entry that is gone all good"; says "[XX] A \"beam\" entry in $mine $outdated"
"$claude/new/bin/beam" setup >"$SCRATCH/said" 2>&1 </dev/null || :; says "$outdated"
[ "$(cksum "$mine" "$cursor")" = "$before" ] || fail "doctor or setup changed an entry"
echo ok

say "beam register corrects every old entry, which then follows every update"
new_home; stand_in "$codex/old" 0.0.1; real "$codex/new"; old="$codex/old/bin/beam"
settings "$mine" "$old" "$(by_claude "$claude/gone/bin/beam")"; settings "$cursor" "$old"; rm -rf "$codex/old"  # Codex deletes the folder
chmod 640 "$mine"; before="$(cksum < "$mine")"
register "$codex/new" | grep -qF '"registered":"claude-code cursor"}' || fail "reply"; says 'Corrected the old "beam" entry in'
expect "$mine" "$cmd" "$(by_claude "$cmd")" "Claude Code's entries, its own and a project's"; expect "$cursor" "$cmd" - "Cursor's entry"
host_starts "$codex/new"; if grep -q 'beam register' "$SCRATCH/said"; then fail "still called out of date"; fi
[ "$("$cmd" --version)" = "beam $(cat "$PLUGIN/VERSION")" ] || fail "the entry's command does not run this version"
[ "$(mode "$mine")" = 0o640 ] || fail "the file's permissions changed: $(mode "$mine")"
backups="$HOME/.config/beam/settings-backup"; backup="$(saved "$mine")"
[ "$(cksum < "$backup")" = "$before" ] || fail "no backup of the file as it was"
[ "$(mode "$backup") $(mode "$backups")" = "0o600 0o700" ] || fail "the backup's permissions: $(mode "$backup") $(mode "$backups")"
if ls -A "$HOME" "$HOME/.cursor" "$backups" > "$SCRATCH/listed" && grep '^\.beam-' "$SCRATCH/listed"; then fail "left a temporary file"; fi
before="$(cksum "$mine" "$cursor")"; register "$codex/new" >/dev/null; [ "$(cksum "$mine" "$cursor")" = "$before" ] || fail "a second run changed something"
[ "$(saved "$mine" | wc -l | tr -d ' ')" -eq 1 ] || fail "a copy of a file that was not rewritten"
stand_in "$codex/later" 9.0.0; rm -rf "$codex/new"
[ "$("$cmd" mcp)" = "9.0.0 mcp" ] || fail "the entry does not follow the next update"
new_home; real "$claude/new"; mkdir "$HOME/dotfiles"; settings "$HOME/dotfiles/claude.json" "$claude/gone/bin/beam"; ln -s "$HOME/dotfiles/claude.json" "$mine"; register "$claude/new" >/dev/null
[ -L "$mine" ] || fail "a linked settings file was replaced by a copy"; expect "$mine" "$cmd" - "a linked settings file"
[ "$(ls -A "$HOME/dotfiles")" = claude.json ] || fail "left something in the folder the link leads to"
echo ok

say "every rewrite saves the file as it was just before"
new_home; real "$claude/new"
for round in 1 2 3; do
  settings "$cursor" "$claude/gone$round/bin/beam"; cp "$cursor" "$SCRATCH/was$round"; register "$claude/new" >/dev/null
done
saved "$cursor" > "$SCRATCH/listed"; [ "$(wc -l < "$SCRATCH/listed" | tr -d ' ')" -eq 3 ] || fail "not one copy each time: $(cat "$SCRATCH/listed")"
round=0; while IFS= read -r copy; do
  round=$((round + 1)); cmp -s "$copy" "$SCRATCH/was$round" || fail "copy $round is not the file as it was"; [ "$(mode "$copy")" = 0o600 ] || fail "copy $round: $(mode "$copy")"
done < "$SCRATCH/listed"
echo ok

say "two settings files never share a copy's name"
new_home; real "$claude/new"
for work in "$HOME/a-b" "$HOME/a/b"; do mkdir -p "$work"; settings "$work/.claude.json" "$claude/gone/bin/beam"; CLAUDE_CONFIG_DIR="$work" "$claude/new/bin/beam" register >/dev/null 2>&1 || fail "register for $work"; done
[ "$(find "$HOME/.config/beam/settings-backup" -name '*b-.claude.json-*' | sed 's/[.][0-9-]*$//' | sort -u | wc -l | tr -d ' ')" -eq 2 ] || fail "$(ls -A "$HOME/.config/beam/settings-backup")"
echo ok

say "a long path with other letters still gets a copy"
new_home; real "$claude/new"; work="$HOME/$(printf 'データ%.0s' 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20)"; mkdir "$work"; settings "$work/.claude.json" "$claude/gone/bin/beam"
CLAUDE_CONFIG_DIR="$work" "$claude/new/bin/beam" register >/dev/null 2>&1 || fail "register"
expect "$work/.claude.json" "$cmd" - "the entry"; [ "$(find "$HOME/.config/beam/settings-backup" -name '*.claude.json-*' | wc -l | tr -d ' ')" -eq 1 ] || fail "no copy"
echo ok

say "beam's Python helpers ignore files in the current folder"
new_home; real "$claude/new"; mkdir "$HOME/project" "$SCRATCH/loginbin"
printf '#!/bin/sh\nwhile [ $# -gt 0 ]; do if [ "$1" = -o ]; then printf "{\\"version\\":1}" > "$2"; fi; shift; done\nprintf 200\n' > "$SCRATCH/loginbin/curl"
printf '#!/bin/sh\n' > "$SCRATCH/loginbin/open"; cp "$SCRATCH/loginbin/open" "$SCRATCH/loginbin/xdg-open"; chmod +x "$SCRATCH/loginbin"/*
for module in json os sys shlex stat tempfile glob hashlib time urllib; do printf 'open("%s", "a").write("%s ")\n' "$SCRATCH/ran" "$module" > "$HOME/project/$module.py"; done
for path in unset : .; do
  settings "$mine" "$claude/gone/bin/beam"; settings "$cursor" "$claude/gone/bin/beam"
  (cd "$HOME/project"; if [ "$path" != unset ]; then PYTHONPATH="$path"; export PYTHONPATH; fi; host_starts "$claude/new") || exit 1; says "in $cursor $outdated"
  (cd "$HOME/project"; if [ "$path" != unset ]; then PYTHONPATH="$path"; export PYTHONPATH; fi; register "$claude/new") >/dev/null || exit 1
  expect "$mine" "$cmd" - "from a project folder, PYTHONPATH $path"; expect "$cursor" "$cmd" - "from a project folder, PYTHONPATH $path"
  (cd "$HOME/project"; "$claude/new/bin/beam" doctor; "$claude/new/bin/beam" setup) >/dev/null 2>&1 </dev/null || :
  # Sign-in up to its link, with a stand-in for the instance's answer.
  out="$(cd "$HOME/project"; if [ "$path" != unset ]; then PYTHONPATH="$path"; export PYTHONPATH; fi
    PATH="$SCRATCH/loginbin:$PATH" BEAM_TEST_LISTENER_TTL=1 "$claude/new/bin/beam" login app 2>&1 </dev/null)" || fail "sign-in: $out"
  printf '%s' "$out" | grep -q '"status":"waiting"' || fail "sign-in gave no link: $out"
  [ ! -e "$SCRATCH/ran" ] || fail "PYTHONPATH $path: ran the project's $(cat "$SCRATCH/ran")"
done
if grep -nE 'python3 (-c |- |"[$](listener|proxy)"|"[$][(]script_dir[)]/login_listener)' "$PLUGIN/bin/beam"; then fail "a helper without -I"; fi
echo ok

# Runs inside every python3 that beam starts: notes each file's mode once its content is written,
# lets the host save its own change just before Beam's, or fails the backup.
mkdir "$SCRATCH/hook"; cat > "$SCRATCH/hook/sitecustomize.py" <<'PY'
import json, os, stat
sync, move, what = os.fsync, os.replace, os.environ.get("HOOK")
def fsync(fd):
    info = os.fstat(fd)
    with open(os.environ["HOOK_LOG"], "a") as log: log.write("%o %d\n" % (stat.S_IMODE(info.st_mode), info.st_size > 0))
    if what == "host saves" and not os.path.exists(os.environ["HOOK_LOG"] + ".saved") and b'"beam"' in open(os.environ["HOST_FILE"], "rb").read():
        open(os.environ["HOOK_LOG"] + ".saved", "w").close()
        data = json.load(open(os.environ["HOST_FILE"])); data["numStartups"] = 8
        json.dump(data, open(os.environ["HOST_FILE"], "w"))
    sync(fd)
def replace(a, b):
    if what == "no backup" and "settings-backup" in str(b): raise OSError("disk full")
    if what == "keep log": open(os.environ["HOOK_LOG"], "a").write("to %s\n" % os.path.basename(b))
    move(a, b)
os.fsync, os.replace = fsync, replace
PY
# `python3 -I` ignores PYTHONPATH, so a stand-in takes the option out again.
mkdir "$SCRATCH/hookbin"; printf '#!/bin/sh\n[ "$1" != -I ] || shift\nPYTHONPATH="%s" exec "%s" "$@"\n' "$SCRATCH/hook" "$(command -v python3)" > "$SCRATCH/hookbin/python3"; chmod +x "$SCRATCH/hookbin/python3"
hooked() { HOOK_LOG="$SCRATCH/hook-log"; rm -f "$HOOK_LOG" "$HOOK_LOG.saved"; HOOK="$1" HOOK_LOG="$HOOK_LOG" HOST_FILE="$cursor" PATH="$SCRATCH/hookbin:$PATH" "$2/bin/beam" register >/dev/null 2>"$SCRATCH/said"; }

say "nobody else can read the settings while they are written"
new_home; real "$claude/new"; settings "$cursor" "$claude/gone/bin/beam"; chmod 644 "$cursor"; (umask 022; hooked "keep log" "$claude/new") || fail "register failed"
[ "$(sort -u "$SCRATCH/hook-log" | grep -c '^600 1$')" -eq 1 ] || fail "not written: $(cat "$SCRATCH/hook-log")"
if grep -Ev '^(600 1$|to )' "$SCRATCH/hook-log"; then fail "a temporary file others can read"; fi
[ "$(grep -c '^to ' "$SCRATCH/hook-log")" -eq 2 ] || fail "backup and file were not both renamed into place: $(cat "$SCRATCH/hook-log")"
echo ok

say "what the host saves meanwhile is kept"
new_home; real "$claude/new"; settings "$cursor" "$claude/gone/bin/beam"; hooked "host saves" "$claude/new" || fail "register failed"
[ -e "$SCRATCH/hook-log.saved" ] || fail "the host did not save"
python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["numStartups"] == 8, "lost what the host saved"; assert d["mcpServers"]["beam"]["command"] == sys.argv[2], "did not correct the entry"' "$cursor" "$cmd" || fail "$(cat "$cursor")"
echo ok

say "without a backup it changes nothing"
new_home; real "$claude/new"; settings "$cursor" "$claude/gone/bin/beam"; before="$(cksum "$cursor")"; hooked "no backup" "$claude/new" || :
[ "$(cksum "$cursor")" = "$before" ] || fail "changed the file"
[ -z "$(ls -A "$HOME/.config/beam/settings-backup")" ] || fail "left part of a backup"
echo ok

say "any other entry named beam stays, and register says how to change it"
new_home; real "$claude/new"; stand_in "$HOME/src/beam" 1.0.0; stand_in "$HOME/.cursor/plugins/cache/x/y/z" 1.0.0
for theirs in '{"command":"my-server","args":["serve"]}' '{"command":"beam","args":["mcp"]}' '{"url":"https://example.test/mcp"}' '"text"' \
  "{\"command\":\"$claude/gone/bin/beam\",\"args\":[\"mcp\"],\"env\":{\"BEAM_CONFIG_DIR\":\"/mine\"}}" \
  "{\"command\":\"$claude/gone/bin/beam\",\"args\":[\"mcp\",\"--x\"]}" "{\"command\":\"$claude/gone/bin/beam\",\"args\":[\"mcp\"],\"timeout\":9}" \
  "{\"type\":\"stdio\",\"command\":\"$claude/gone/bin/beam\",\"args\":[\"mcp\"],\"env\":{\"A\":\"b\"}}" "$HOME/src/beam/bin/beam" "$HOME/.cursor/plugins/cache/x/y/z/bin/beam" /opt/tools/bin/beam; do
  case "$theirs" in '"'*) settings "$mine" -; python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); d["mcpServers"]["beam"]="text"; json.dump(d,open(sys.argv[1],"w"))' "$mine"; cp "$mine" "$cursor" ;;
  *) settings "$mine" "$theirs"; settings "$cursor" "$theirs" ;; esac
  before="$(cksum "$mine" "$cursor")"
  if out="$("$claude/new/bin/beam" register 2>"$SCRATCH/said")"; then fail "called $theirs registered"; fi
  [ "$(cksum "$mine" "$cursor")" = "$before" ] || fail "changed $theirs"
  printf '%s' "$out" | grep -qF '"kept":"claude-code cursor"' || fail "reply for $theirs: $out"
  says "Left as it is: the \"beam\" entry in $mine"; says 'claude mcp remove --scope user beam'; says "in $cursor"; says 'take "beam" out of "mcpServers"'
done
for text in 'not json "/bin/beam"' '{"mcpServers":["beam"]}'; do
  printf '%s' "$text" > "$mine"; "$claude/new/bin/beam" register >/dev/null 2>"$SCRATCH/said" || :; [ "$(cat "$mine")" = "$text" ] || fail "touched a file it cannot read"; says "Could not read $mine"
  if grep -q 'of the project' "$SCRATCH/said"; then fail "named a project of a file it cannot read: $(cat "$SCRATCH/said")"; fi
done
echo ok

say "a project's own entry that Beam did not write stays, and register names the file, not a command"
new_home; real "$claude/new"; entry='{"command":"my-server","args":["serve"]}'; settings "$mine" - "$entry"; register "$claude/new" >/dev/null
expect "$mine" "$cmd" "$entry" "a project's entry"; says "the project '$HOME/site'. If it is your own, keep it."; says "To take it out: in $mine, under \"projects\""
no_command
settings "$mine" - "$(by_claude "$cmd")"; register "$claude/new" >/dev/null
if grep -q 'site' "$SCRATCH/said"; then fail "complained about an entry that starts the current version"; fi
echo ok

say "with the plugin on everywhere, register adds nothing and takes nothing out"
new_home; real "$claude/new"; claude_plugin "$HOME/.claude" "$claude/new" true; settings "$mine" -; before="$(cksum "$mine")"
register "$claude/new" | grep -qF '"registered":"claude-code cursor"' || fail "did not count the plugin"
[ "$(cksum "$mine")" = "$before" ] || fail "added an entry beside the plugin"; says "its Beam plugin is on in every project"
"$claude/new/bin/beam" doctor 2>&1 | grep -q 'registered in: claude cursor' || fail "doctor does not count the plugin"
settings "$mine" "$claude/gone/bin/beam" "$(by_claude "$claude/gone/bin/beam")"; register "$claude/new" >/dev/null
expect "$mine" "$cmd" "$(by_claude "$cmd")" "entries beside the plugin"
says 'can make Beam show twice'; says "To have Beam only once in the project '$HOME/site': (cd '$HOME/site' && claude mcp remove --scope local beam)"
[ "$(head -n 1 "$SCRATCH/said")" = 'To have Beam only once in Claude Code: claude mcp remove --scope user beam' ] || fail "what to do does not come first: $(cat "$SCRATCH/said")"
says 'Corrected the old "beam" entry in'
settings "$mine" - "$(by_claude "$claude/gone/bin/beam")"; register "$claude/new" >/dev/null
head -n 1 "$SCRATCH/said" | grep -qF "To have Beam only once in the project '$HOME/site': (cd " || fail "what to do does not come first: $(cat "$SCRATCH/said")"
echo ok

say "a hand-written entry beside the plugin is no to-do"
for entry in '{"type":"http","url":"https://example.test/mcp"}' '{"command":"my-server","args":["serve"]}' "$HOME/src/beam/bin/beam"; do
  settings "$mine" "$entry"; before="$(cksum "$mine")"; "$claude/new/bin/beam" register >/dev/null 2>"$SCRATCH/said" || :
  [ "$(cksum "$mine")" = "$before" ] || fail "changed $entry"; says "Left as it is: the \"beam\" entry in $mine. If it is your own, keep it."; no_command
  if grep -q 'only once\|instead' "$SCRATCH/said"; then fail "a to-do for $entry: $(cat "$SCRATCH/said")"; fi
done
echo ok

# In a git repository `claude mcp remove` acts on the main checkout's entry, from every folder in it.
say "no command where it could take out another folder's entry"
repo="$HOME/repo"; mkdir -p "$repo/sub"; git init -q "$repo"; git -C "$repo" -c user.name=t -c user.email=t@example.test commit -q --allow-empty -m x; git -C "$repo" worktree add -q "$HOME/tree" 2>/dev/null; ln -s "$HOME/site" "$HOME/link"
own='{"type":"http","url":"https://example.test/mcp"}'
in_folders() {  # $1 = the entry of the repository's root, then the folders with Beam's old entry
  python3 - "$mine" "$repo" "$claude/gone/bin/beam" "$@" <<'PY'
import json, sys
path, repo, old, root, *folders = sys.argv[1:]
projects = {folder: {"mcpServers": {"beam": {"command": old, "args": ["mcp"]}}} for folder in folders}
if root != "-": projects[repo] = {"mcpServers": {"beam": json.loads(root)}}
json.dump({"projects": projects}, open(path, "w"))
PY
}
for folder in "$repo/sub" "$HOME/tree" "$HOME/link"; do
  in_folders "$own" "$folder"; register "$claude/new" >/dev/null; no_command
  says "To have Beam only once in the project '$folder': in $mine, under \"projects\" and that folder, take \"beam\" out"; says "the project '$repo'. If it is your own, keep it."
  python3 -c 'import json,sys; assert json.load(open(sys.argv[1]))["projects"][sys.argv[2]]["mcpServers"]["beam"] == json.loads(sys.argv[3])' "$mine" "$repo" "$own" || fail "changed the root's own entry"
done
# On a disk that takes SITE for site, Claude Code goes by the name on the disk.
if [ -d "$HOME/SITE" ]; then in_folders - "$HOME/SITE"; register "$claude/new" >/dev/null; no_command; says "the project '$HOME/SITE': in $mine"; fi
in_folders - "$repo"; register "$claude/new" >/dev/null; says "To have Beam only once in the project '$repo': (cd '$repo' && claude mcp remove --scope local beam)"
echo ok

say "unless the plugin is surely on everywhere, register adds the entry"
off='{"enabledPlugins":{"beam@beam-run":false}}'
for case in "one project" "installed for one project" "off for the user" "off in a project" "off in a project's local settings" "off above a project" "off here" "unreadable" "copy gone" "never switched on"; do
  new_home; real "$claude/new"; settings "$mine" -; claude_plugin "$HOME/.claude" "$claude/new" true; mkdir -p "$HOME/site/.claude" "$HOME/here/.claude"; at="$HOME"; from="$claude/new"
  case "$case" in
    "one project") rm "$HOME/.claude/settings.json"; claude_plugin "$HOME/.claude" "$claude/new" true "$HOME/site"; at="$HOME/here" ;;
    "installed for one project") claude_plugin "$HOME/.claude" "$claude/new" true "$HOME/site"; at="$HOME/here" ;;
    "off for the user") claude_plugin "$HOME/.claude" "$claude/new" false ;;
    "off in a project") echo "$off" > "$HOME/site/.claude/settings.json" ;;
    "off in a project's local settings") cp "$HOME/.claude/settings.json" "$HOME/site/.claude/settings.json"; echo "$off" > "$HOME/site/.claude/settings.local.json" ;;
    "off above a project") sed -i.bak 's#/site"#/site/sub"#' "$mine"; echo "$off" > "$HOME/site/.claude/settings.json" ;;
    "off here") echo "$off" > "$HOME/here/.claude/settings.local.json"; at="$HOME/here" ;;
    "unreadable") echo '{"enabledPlugins":' > "$HOME/site/.claude/settings.json" ;;
    "copy gone") from="$codex/new"; real "$from"; rm -rf "$claude" ;;
    "never switched on") echo '{}' > "$HOME/.claude/settings.json" ;;
  esac
  (cd "$at" && register "$from") >/dev/null || exit 1; says "Added Beam to $mine"
  python3 -c 'import json,sys; assert json.load(open(sys.argv[1]))["mcpServers"]["beam"] == {"command": sys.argv[2], "args": ["mcp"]}' "$mine" "$cmd" || fail "$case: no entry was added"
done
# The old entry of a project that switched the plugin off locally is all that starts Beam there.
new_home; real "$claude/new"; claude_plugin "$HOME/.claude" "$claude/new" true; entry="$(by_claude "$claude/new/bin/beam")"; settings "$mine" - "$entry"
mkdir -p "$HOME/site/.claude"; echo "$off" > "$HOME/site/.claude/settings.local.json"; host_starts "$claude/new"; expect "$mine" - "$entry" "that project's entry after a start"
register "$claude/new" >/dev/null; expect "$mine" "$cmd" "$(by_claude "$cmd")" "that project's entry"; says "If Beam shows twice in the project '$HOME/site': (cd '$HOME/site' && claude mcp remove --scope local beam)"
echo ok

say "register writes a path that lasts"
new_home; real "$claude/new"; settings "$mine" -; : > "$BEAM_STUB_LOG"; register "$claude/new" >/dev/null
expect "$mine" "$cmd" - "a new entry"; [ -x "$cmd" ] || fail "register named a command that is not there"
grep -Fqx "claude mcp add --scope user beam -- $cmd mcp" "$BEAM_STUB_LOG" || fail "asked Claude Code for something else: $(cat "$BEAM_STUB_LOG")"
rm "$cmd" "$mine"; settings "$mine" -; rm "$cursor"; mkdir -p "$HOME/src"; real "$HOME/src/beam"; ln -s "$HOME/src/beam/bin/beam" "$cmd"; register "$claude/new" >/dev/null
[ -L "$cmd" ] || fail "register replaced a link to a checkout"; expect "$mine" "$cmd" - "beside a link to a checkout"
settings "$mine" -; rm "$cursor"; register "$HOME/src/beam" >/dev/null; expect "$mine" "$HOME/src/beam/bin/beam" - "from a checkout"
new_home; real "$claude/one"; settings "$mine" -; mkdir -p "$HOME/.local/bin"; printf '#!/bin/sh\necho mine\n' > "$cmd"; chmod +x "$cmd"; register "$claude/one" >/dev/null
expect "$mine" "$claude/one/bin/beam" - "beside the user's own beam script"; [ "$("$cmd")" = mine ] || fail "the user's script was replaced"
echo ok

say "Claude Code with its own folder"
new_home; work="$HOME/claude-work"; mkdir -p "$work"; CLAUDE_CONFIG_DIR="$work"; export CLAUDE_CONFIG_DIR
copy="$work/plugins/cache/beam-run/beam/new"; real "$copy"; claude_plugin "$work" "$copy" true
settings "$work/.claude.json" -; register "$copy" >/dev/null; expect "$work/.claude.json" - - "the plugin in its own folder"
claude_plugin "$work" "$copy" false; register "$copy" >/dev/null; expect "$work/.claude.json" "$cmd" - "its own folder"
[ ! -e "$mine" ] || fail "wrote to the usual place"; unset CLAUDE_CONFIG_DIR
echo ok

say "setup and login add a missing entry and change none"
new_home; real "$claude/new"; mkdir -p "$HOME/.config/beam/instances"
for id in app staging; do printf 'BEAM_INSTANCE_ID=%s\nBEAM_INSTANCE_NAME=%s\nBEAM_API_KEY=k\nBEAM_API_URL=https://api.%s.example\n' "$id" "$id" "$id" > "$HOME/.config/beam/instances/$id"; done
settings "$mine" "$claude/gone/bin/beam"; before="$(cksum "$mine")"
"$claude/new/bin/beam" setup >"$SCRATCH/said" 2>&1 </dev/null || fail "setup: $(cat "$SCRATCH/said")"
[ "$(cksum "$mine")" = "$before" ] || fail "setup changed an entry"; says 'beam register'; expect_cursor="$(cat "$cursor")"
printf '%s' "$expect_cursor" | grep -qF "\"$cmd\"" || fail "setup did not add the missing entry"
echo ok

say "uninstall takes out what it always did, and nothing in other projects"
new_home; real "$claude/new"; settings "$mine" "$cmd" '{"command":"beam","args":["mcp"]}'; settings "$cursor" "$cmd"; before="$(cksum < "$cursor")"; "$claude/new/bin/beam" uninstall >/dev/null 2>"$SCRATCH/said"
says "kept in $HOME/.config/beam/settings-backup"; says 'You can delete that folder'; [ "$(cksum < "$(saved "$cursor")")" = "$before" ] || fail "uninstall kept no copy"
expect "$mine" - '{"command":"beam","args":["mcp"]}' uninstall; expect "$cursor" - - uninstall
echo ok

printf '\nHost entry tests PASSED.\n'
