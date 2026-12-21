#!/usr/bin/env bash
# Copy shows or movies from the server into .dev/real/ for local testing:
#
#   ./scripts/copy-from-server.sh "shows/Alias" "movies/Heat (1995)"
#   ./scripts/dev.sh real
#
# Paths are relative to the server's TV or movies folder (TV is tried first).
# NFOs, artwork and other small files are copied as they are. Video files
# become empty placeholders with the same names, so a copy is a few MB rather
# than gigabytes. Add --with-video to copy the real videos, which intro
# detection needs.
#
# Server settings come from scripts/server.env (not committed):
#   SERVER=myserver  TV_ROOT=/mnt/user/television  MOVIES_ROOT=/mnt/user/Movies
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f scripts/server.env ] && . scripts/server.env
: "${SERVER:?Set SERVER in scripts/server.env}" "${TV_ROOT:?Set TV_ROOT}" "${MOVIES_ROOT:?Set MOVIES_ROOT}"

with_video=0
n=0
for a in "$@"; do
  case "$a" in --with-video) with_video=1 ;; *) n=$((n + 1)) ;; esac
done
[ $n -gt 0 ] || { sed -n '2,15p' "$0"; exit 1; }

VIDEO='mkv|mp4|m4v|avi|mov|wmv|ts|m2ts|webm|mpg|mpeg|flv|vob|ogm'
excludes=(--exclude '._*' --exclude '.DS_Store')
if [ $with_video = 0 ]; then
  for x in ${VIDEO//|/ }; do excludes+=(--exclude "*.$x" --exclude "*.$(echo "$x" | tr a-z A-Z)"); done
fi

for p in "$@"; do
  [ "$p" = --with-video ] && continue
  p="${p#/}"; p="${p%/}"
  if ssh "$SERVER" "test -e \"$TV_ROOT/$p\""; then lib=tv; root=$TV_ROOT
  elif ssh "$SERVER" "test -e \"$MOVIES_ROOT/$p\""; then lib=movies; root=$MOVIES_ROOT
  else echo "Not found on $SERVER: $p" >&2; continue; fi
  dest=".dev/real/$lib/$(dirname "$p")"
  mkdir -p "$dest"
  rsync -a "${excludes[@]}" "$SERVER:$(printf "%q" "$root/$p")" "$dest/"
  if [ $with_video = 0 ]; then
    # Empty stand-ins for the videos, same names and folders.
    ssh "$SERVER" "cd \"$root\" && find \"$p\" -type f ! -name '._*' | grep -iE '\.($VIDEO)\$'" |
      while IFS= read -r f; do mkdir -p ".dev/real/$lib/$(dirname "$f")"; : > ".dev/real/$lib/$f"; done
  fi
  echo "Copied $lib/$p ($(du -sh ".dev/real/$lib/$p" | cut -f1))"
done
echo "Run: ./scripts/dev.sh real"
