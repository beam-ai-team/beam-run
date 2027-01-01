#!/bin/sh
# Runs the install and first-setup lines of the guides exactly as they are written there, each in a
# new scratch HOME. Offline: a stand-in curl serves this checkout as GitHub's archive would.
# shellcheck disable=SC2016
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SCRATCH="$(mktemp -d "${TMPDIR:-/tmp}/beam-documented.XXXXXX")"; SCRATCH="$(cd "$SCRATCH" && pwd -P)"
trap 'rm -rf -- "$SCRATCH"' EXIT HUP INT TERM
unset CLAUDE_CONFIG_DIR CLAUDE_CODE_PLUGIN_CACHE_DIR CODEX_HOME BEAM_CONFIG_DIR BEAM_API_KEY BEAM_WORKSPACE_ID BEAM_WORKSPACE_URL BEAM_API_URL BEAM_MCP_URL XDG_CONFIG_HOME
say() { printf '\n=== %s ===\n' "$1"; }
fail() { printf 'FAIL: %s\n' "$1" >&2; exit 1; }

mkdir -p "$SCRATCH/bin" "$SCRATCH/site/beam-run-main"
cp -R "$ROOT/beam" "$ROOT/README.md" "$SCRATCH/site/beam-run-main/"
find "$SCRATCH/site" -name __pycache__ -prune -exec rm -rf {} +
tar -czf "$SCRATCH/main.tar.gz" -C "$SCRATCH/site" beam-run-main
mkdir "$SCRATCH/part"; cp -R "$SCRATCH/site/beam-run-main" "$SCRATCH/part/"; rm "$SCRATCH/part/beam-run-main/beam/VERSION"
tar -czf "$SCRATCH/no-version.tar.gz" -C "$SCRATCH/part" beam-run-main
cat > "$SCRATCH/discovery-install" <<'STUB'
[ -z "${NO_DISCOVERY:-}" ] || { echo "no node is on PATH" >&2; exit 1; }
mkdir -p "$HOME/.local/bin"; printf '#!/bin/sh\necho "discovery: $*"\n' > "$HOME/.local/bin/discovery"; chmod +x "$HOME/.local/bin/discovery"
STUB
cat > "$SCRATCH/bin/curl" <<STUB
#!/bin/sh
out=""; url=""; code=""
while [ \$# -gt 0 ]; do case "\$1" in -o) out="\$2"; shift ;; -w) code=200; shift ;; https://*) url="\$1" ;; esac; shift; done
case "\$url" in
  https://github.com/beam-ai-team/beam-run/archive/refs/heads/main.tar.gz)
    case "\${DOWNLOAD:-}" in
      cut) head -c 40000 "$SCRATCH/main.tar.gz" > "\$out"; exit 18 ;;
      cut-quietly) head -c 40000 "$SCRATCH/main.tar.gz" > "\$out" ;;
      none) exit 6 ;;
      *) cp "$SCRATCH/\${DOWNLOAD:-main}.tar.gz" "\$out" ;;
    esac ;;
  https://discovery.beam.ai/cli/install) cat "$SCRATCH/discovery-install" ;;
  https://app.beam.ai/api/cli/authorize) printf '{"version":1}' > "\$out"; printf '%s' "\$code" ;;
  *) echo "curl: (22) 404: \$url" >&2; exit 22 ;;
esac
STUB
printf '#!/bin/sh\nexit 0\n' > "$SCRATCH/bin/open"; cp "$SCRATCH/bin/open" "$SCRATCH/bin/xdg-open"; chmod +x "$SCRATCH"/bin/*
PATH="$SCRATCH/bin:$ROOT/test/fixtures/stub-bin:$PATH"; export PATH
BEAM_TEST_LISTENER_TTL=3; export BEAM_TEST_LISTENER_TTL
# The lines make their temporary folder with `mktemp -d`, which ignores TMPDIR on macOS.
mkdir "$SCRATCH/tmp"; printf '#!/bin/sh\n[ "$*" != -d ] || set -- -d "%s/XXXXXX"\nexec %s "$@"\n' "$SCRATCH/tmp" "$(command -v mktemp)" > "$SCRATCH/bin/mktemp"; chmod +x "$SCRATCH/bin/mktemp"

lines_after() {  # $1 = file, $2 = a line in it: the first code block below that line
  awk -v at="$2" '$0 == at { found = 1; next } found && /^```/ { if (inside) exit; inside = 1; next } inside' "$1" > "$SCRATCH/lines"
  [ -s "$SCRATCH/lines" ] || fail "no code block below '$2' in $1"
}
homes=0
new_home() { homes=$((homes + 1)); HOME="$SCRATCH/home $homes"; export HOME; mkdir -p "$HOME"; cmd="$HOME/.local/bin/beam"; }
paste_lines() {  # $1 = shell, reading the lines one by one as when they are pasted. Sets out, rc.
  case "$1" in bash) set -- bash --norc --noprofile -i ;; zsh) set -- zsh -f -i ;; esac
  set +e; out="$(cd "$HOME" && PS1='' PS2='' "$@" 2>&1 < "$SCRATCH/lines")"; rc=$?; set -e
}
is_set_up() {
  [ "$rc" -eq 3 ] || fail "$1: setup should end at sign-in (exit 3), got $rc: $out"
  printf '%s' "$out" | grep -q '✅ Process Discovery installed' || fail "$1: Discovery was not installed: $out"
  cmp -s "$ROOT/beam/bin/beam-launcher" "$cmd" || fail "$1: no launcher at ~/.local/bin/beam"
  [ "$("$cmd" --version)" = "beam $(cat "$ROOT/beam/VERSION")" ] || fail "$1: beam does not run this version"
  [ "$("$cmd" discovery --help)" = "discovery: --help" ] || fail "$1: beam discovery does not run"
}

GUIDE="$ROOT/GETTING_STARTED.md"
for shell in sh bash zsh; do
  command -v "$shell" >/dev/null 2>&1 || continue
  say "install without the plugin, pasted into $shell"
  new_home; lines_after "$GUIDE" '#### Without the plugin'; paste_lines "$shell"; is_set_up "$shell"
  diff -r -x .installed-files "$SCRATCH/site/beam-run-main/beam" "$HOME/.config/beam-plugin/beam" || fail "$shell: the copy is not the whole plugin"
  [ ! -e "$HOME/.config/beam-plugin/README.md" ] || fail "$shell: more than the plugin was unpacked"
  # Beam's own sign-in starts, up to its link. Nobody opens it.
  set +e; out="$("$cmd" login app 2>&1 </dev/null)"; rc=$?; set -e
  [ "$rc" -eq 0 ] || fail "$shell: beam login exited $rc: $out"
  printf '%s' "$out" | grep -q '"status":"waiting".*"connectUrl":"https://app.beam.ai/' || fail "$shell: beam login gave no link: $out"
  # The same lines again are how such a copy is updated.
  copy="$HOME/.config/beam-plugin/beam"; printf 'old\n' > "$copy/VERSION"; : > "$copy/dropped-since"; paste_lines "$shell"; is_set_up "$shell, second time"
  diff -r -x .installed-files "$SCRATCH/site/beam-run-main/beam" "$copy" || fail "$shell: the update left something of the old copy"
  kept="$(echo "$HOME/.config/beam-plugin"/kept-*)"; [ "$(cat "$kept/VERSION")" = old ] && [ -e "$kept/dropped-since" ] || fail "$shell: the update kept no copy of what was changed: $out"
  printf '%s' "$out" | grep -qF "$kept" || fail "$shell: the update does not say where that copy is: $out"; rm -r "$kept"
  echo ok

  say "a failed update leaves the install as it was, pasted into $shell"
  printf '0.0.1\n' > "$copy/VERSION"; before="$(cd "$copy" && find . -type f -exec cksum {} + | sort)"
  for DOWNLOAD in none cut cut-quietly no-version; do
    export DOWNLOAD; paste_lines "$shell"; [ "$rc" -ne 0 ] || fail "$DOWNLOAD: looked like a success: $out"
    if printf '%s' "$out" | grep -q 'Beam is installed\|Installing Process Discovery'; then fail "$DOWNLOAD: setup ran: $out"; fi
    [ "$(cd "$copy" && find . -type f -exec cksum {} + | sort)" = "$before" ] || fail "$DOWNLOAD: the old copy changed"
    [ "$("$cmd" --version)" = "beam 0.0.1" ] || fail "$DOWNLOAD: beam no longer runs"
    [ "$(ls -A "$HOME/.config/beam-plugin")" = beam ] || fail "$DOWNLOAD: left $(ls -A "$HOME/.config/beam-plugin")"
  done
  unset DOWNLOAD; echo ok

  say "first setup after a plugin install, pasted into $shell"
  lines_after "$GUIDE" '## Run setup'
  for place in .claude/plugins/cache/beam-run/beam/1 .codex/plugins/cache/beam-run/beam/1; do
    new_home; mkdir -p "$HOME/$place" "$HOME/.claude/plugins/marketplaces/beam-run"
    cp -R "$ROOT/beam/." "$HOME/$place/"; cp -R "$ROOT/beam" "$HOME/.claude/plugins/marketplaces/beam-run/beam"
    paste_lines "$shell"; is_set_up "$shell, $place"
  done
  echo ok
done

say "an install that stops half way puts the old copy back"
new_home; copy="$HOME/.config/beam-plugin/beam"; mkdir -p "$copy"; echo old > "$copy/mine"
mkdir "$SCRATCH/stop"; real_mv="$(command -v mv)"
printf '#!/bin/sh\ncase "$1" in */.new.*/beam) %s ;; esac\nexec %s "$@"\n' 'exit 1' "$real_mv" > "$SCRATCH/stop/mv"; chmod +x "$SCRATCH/stop/mv"
if out="$(PATH="$SCRATCH/stop:$PATH" sh "$ROOT/beam/install.sh" 2>&1 </dev/null)"; then fail "looked like a success: $out"; fi
if [ "$(cat "$copy/mine")" != old ] || [ "$(ls -A "$HOME/.config/beam-plugin")" != beam ]; then fail "the old copy is not back: $out"; fi
# Ctrl-C between the two renames: the swap is finished first.
printf '#!/bin/sh\n%s "$@" && case "$2" in */old) kill -INT "$PPID" ;; esac\n' "$real_mv" > "$SCRATCH/stop/mv"
PATH="$SCRATCH/stop:$PATH" sh "$ROOT/beam/install.sh" >/dev/null 2>&1 </dev/null || :
[ -x "$copy/bin/beam" ] || fail "Ctrl-C during the swap left no install"
rm -rf "$copy"; ln -s "$ROOT/beam" "$copy"; if sh "$ROOT/beam/install.sh" >/dev/null 2>&1 </dev/null; then fail "replaced a link the user made"; fi
[ -L "$copy" ] || fail "replaced a link the user made"
for theirs in link clone worktree; do
  new_home; work="$HOME/src"; mkdir -p "$work/beam" "$HOME/.config"; echo mine > "$work/beam/uncommitted"
  case "$theirs" in link) ln -s "$work" "$HOME/.config/beam-plugin" ;; clone) mkdir "$work/.git" ;; worktree) echo "gitdir: /x" > "$work/.git" ;; esac
  if [ "$theirs" != link ]; then mv "$work" "$HOME/.config/beam-plugin"; fi
  if out="$(sh "$ROOT/beam/install.sh" 2>&1 </dev/null)"; then fail "$theirs: installed over the user's own folder"; fi
  printf '%s' "$out" | grep -q 'yours to change' || fail "$theirs: does not say why: $out"
  [ "$(cat "$HOME/.config/beam-plugin/beam/uncommitted")" = mine ] || fail "$theirs: lost an uncommitted file"
  [ -z "$(find "$HOME/.config/beam-plugin/" -name '.new.*')" ] || fail "$theirs: left a temporary folder"
done
echo ok

say "Cursor's guide has the same lines"
lines_after "$GUIDE" '#### Without the plugin'; cp "$SCRATCH/lines" "$SCRATCH/expected"
lines_after "$ROOT/beam/skills/setup/cursor-install.md" '### Path 4 — Direct MCP registration (Option A)'
cmp "$SCRATCH/expected" "$SCRATCH/lines" || fail "the two guides differ"
echo ok

say "an incomplete copy says so"
new_home; mkdir -p "$HOME/copy"; cp -R "$ROOT/beam" "$HOME/copy/"; rm "$HOME/copy/beam/bin/login_listener.py"
set +e; out="$("$HOME/copy/beam/bin/beam" login app 2>&1 </dev/null)"; rc=$?; set -e
[ "$rc" -eq 1 ] || fail "expected exit 1, got $rc: $out"
printf '%s' "$out" | grep -q 'is incomplete.*GETTING_STARTED.md' || fail "no way out in: $out"
if printf '%s' "$out" | grep -q Traceback; then fail "a Python error: $out"; fi
echo ok

say "what setup says next"
new_home; plugin="$HOME/.claude/plugins/cache/beam-run/beam/1"; mkdir -p "$plugin"; cp -R "$ROOT/beam/." "$plugin/"
out="$(SHELL=/bin/zsh "$plugin/bin/beam" setup 2>&1 </dev/null)" || :
printf '%s' "$out" | grep -q 'beam login <instance>' || fail "without a terminal: no login command: $out"
if printf '%s' "$out" | grep -qi 'that URL\|Only here for'; then fail "without a terminal: $out"; fi
new_home; plugin="$HOME/.claude/plugins/cache/beam-run/beam/1"; mkdir -p "$plugin"; cp -R "$ROOT/beam/." "$plugin/"
in_terminal() { out="$(SHELL=/bin/zsh BEAM_TEST_INTERACTIVE=1 "$plugin/bin/beam" setup 2>&1 </dev/null)" || :; }
in_terminal
printf '%s' "$out" | tr '\n' ' ' | grep -q 'open a NEW terminal.*Process Discovery installed.*Only here for Process Discovery.*Ctrl-C, open a new terminal and run: beam discovery --help.*Which Beam instance' || fail "in a terminal: $out"
if printf '%s' "$out" | grep -qi 'API key'; then fail "setup asks for a key: $out"; fi
rm "$HOME/.local/bin/discovery"; NO_DISCOVERY=1; export NO_DISCOVERY; in_terminal
if printf '%s' "$out" | grep -q 'Only here for'; then fail "said Discovery is done when it is not: $out"; fi
printf '%s' "$out" | grep -q 'Which Beam instance' || fail "a failed Discovery install stopped setup: $out"
echo ok

printf '\nDocumented install PASSED.\n'
