#!/usr/bin/env bash
# Render the deploy/ templates for this machine.
#
# The units, the udev rule and the sudoers drop-in are checked in with `<user>` placeholders
# instead of a real account name and home directory. This fills them in and writes the result
# to a directory of your choice; nothing is installed and nothing needs root.
#
#   deploy/render.sh <output-dir>
#
# Defaults: the invoking user, that user's home, and the checkout this script lives in.
# Override with CADENCE_USER / CADENCE_REPO.
set -euo pipefail

out="${1:?usage: deploy/render.sh <output-dir>}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
user="${CADENCE_USER:-$(id -un)}"
home="$(getent passwd "$user" | cut -d: -f6)"
repo="${CADENCE_REPO:-$(dirname "$here")}"

[ -n "$home" ] || { echo "render.sh: no such user: $user" >&2; exit 1; }

mkdir -p "$out"
for src in "$here"/*.service "$here"/*.timer "$here"/*.rules "$here"/cadence-sudoers; do
  # Longest match first: the repo path, then the home directory, then the bare username.
  sed -e "s|/home/<user>/Cadence|$repo|g" \
      -e "s|/home/<user>|$home|g" \
      -e "s|<user>|$user|g" \
      "$src" > "$out/$(basename "$src")"
done
echo "rendered for user=$user repo=$repo -> $out"
