#!/bin/sh
# Installs the copy of Beam Run this file is in, for use without a plugin, and runs its setup.
# GETTING_STARTED.md downloads such a copy to a temporary folder and starts this.
# The copy in ~/.config/beam-plugin stays in use until the new one is complete and has started.
set -eu

from="$(cd "$(dirname "$0")" && pwd -P)"; home="$HOME/.config/beam-plugin"
fail() { printf 'Beam Run was not installed: %s. What was there before is unchanged.\n' "$1" >&2; exit 1; }

# A folder somebody links to or works in can hold changes that are nowhere else.
for folder in "$home" "$home/beam"; do
  if [ -L "$folder" ]; then fail "$folder is a link you made, so it is yours to change"; fi
  if [ -e "$folder/.git" ]; then fail "$folder is a git checkout, so it is yours to change"; fi
done
mkdir -p "$home"
work="$(mktemp -d "$home/.new.XXXXXX")"   # beside the old copy, so that a rename is enough to swap them
trap 'rm -rf -- "$work"' EXIT
trap 'exit 130' HUP INT TERM
cp -R "$from" "$work/beam" || fail "the new copy could not be written"
"$work/beam/bin/beam" --version >/dev/null || fail "the new copy does not start"

# Nothing may stop this between the two renames.
trap '' HUP INT TERM
if [ -e "$home/beam" ]; then mv "$home/beam" "$work/old" || fail "$home/beam could not be moved"; fi
if ! mv "$work/beam" "$home/beam"; then
  if [ -e "$work/old" ] && ! mv "$work/old" "$home/beam"; then
    trap - EXIT; printf 'Beam Run was not installed. The copy from before is in %s\n' "$work/old" >&2; exit 1
  fi
  fail "the new copy could not be moved into place"
fi
rm -rf -- "$work"
trap - EXIT HUP INT TERM
exec "$home/beam/bin/beam" setup
