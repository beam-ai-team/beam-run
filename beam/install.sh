#!/bin/sh
# Installs the copy of Beam Run this file is in, for use without a plugin, and runs its setup.
# GETTING_STARTED.md downloads such a copy to a temporary folder and starts this.
# The copy in ~/.config/beam-plugin stays in use until the new one is complete and has started.
# `beam uninstall` starts this with --remove, which only takes that copy away.
# What a person changed or added in it is kept: the copy has a list of the files the install put there.
set -eu

from="$(cd "$(dirname "$0")" && pwd -P)"; home="$HOME/.config/beam-plugin"; list=.installed-files
fail() { printf 'Beam Run was not %s: %s. What was there before is unchanged.\n' "$doing" "$1" >&2; exit 1; }

files_of() {
  # One line for each file in the folder $1: a checksum, a size and its path. Python writes __pycache__ by itself.
  (cd "$1" && {
    find . -name __pycache__ -prune -o -type f ! -name "$list" ! -name .DS_Store -exec cksum {} +
    # shellcheck disable=SC2016  # the inner shell reads these
    find . -type l -exec sh -c 'for one; do printf "%s %s\n" "$(readlink "$one" | cksum)" "$one"; done' sh {} +
  }) | LC_ALL=C sort
}

keep() {
  # $1 = an old copy, out of use. Its changed and added files go to a folder of their own. 1 = it could not be done.
  files_of "$1" > "$work/now" && LC_ALL=C comm -23 "$work/now" "$1/$list" > "$work/changed" || return 1
  [ -s "$work/changed" ] || return 0
  kept="$(mktemp -d "$home/kept-$(date +%Y%m%d).XXXXXX")" || return 1
  while read -r _ _ one; do
    mkdir -p "$kept/$(dirname "$one")" && cp -pP "$1/$one" "$kept/$one" || return 1
  done < "$work/changed"
  printf 'Files that you changed or added in the old copy of Beam are kept in %s\n' "$kept" >&2
}

doing=installed; [ "${1:-}" != --remove ] || doing=removed
# A folder somebody links to or works in can hold changes that are nowhere else.
for folder in "$home" "$home/beam"; do
  if [ -L "$folder" ]; then fail "$folder is a link you made, so it is yours to change"; fi
  if [ -e "$folder/.git" ]; then fail "$folder is a git checkout, so it is yours to change"; fi
done
if [ "$doing" = removed ] && [ ! -f "$home/beam/$list" ]; then
  fail "$home/beam has no list of its files, so it can't be told which are yours. If none are, delete that folder"
fi
mkdir -p "$home"
work="$(mktemp -d "$home/.new.XXXXXX")"   # beside the old copy, so that a rename is enough to swap them
trap 'rm -rf -- "$work"' EXIT
trap 'exit 130' HUP INT TERM
if [ "$doing" = installed ]; then
  cp -R "$from" "$work/beam" || fail "the new copy could not be written"
  "$work/beam/bin/beam" --version >/dev/null || fail "the new copy does not start"
  rm -f "$work/beam/$list"; files_of "$work/beam" > "$work/list" || fail "the list of its files could not be written"
  mv "$work/list" "$work/beam/$list"
fi

# Nothing may stop this between the renames.
trap '' HUP INT TERM
if [ -e "$home/beam" ]; then mv "$home/beam" "$work/old" || fail "$home/beam could not be moved"; fi
if [ "$doing" = installed ] && ! mv "$work/beam" "$home/beam"; then
  if [ -e "$work/old" ] && ! mv "$work/old" "$home/beam"; then
    trap - EXIT; printf 'Beam Run was not installed. The copy from before is in %s\n' "$work/old" >&2; exit 1
  fi
  fail "the new copy could not be moved into place"
fi
if [ -e "$work/old" ] && ! { [ -f "$work/old/$list" ] && keep "$work/old"; }; then
  # From an install before there was a list, or without room for a second copy of a file.
  if ! kept="$(mktemp -d "$home/kept-$(date +%Y%m%d).XXXXXX")" || ! rmdir "$kept" || ! mv "$work/old" "$kept"; then
    trap - EXIT; printf 'The old copy of Beam is in %s\n' "$work/old" >&2; exit 1
  fi
  printf 'The old copy of Beam is kept in %s, because it can have files of your own. If not, delete that folder.\n' "$kept" >&2
fi
rm -rf -- "$work"
trap - EXIT HUP INT TERM
if [ "$doing" = removed ]; then rmdir "$home" 2>/dev/null || :; exit 0; fi
exec "$home/beam/bin/beam" setup
