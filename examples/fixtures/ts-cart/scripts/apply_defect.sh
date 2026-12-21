#!/usr/bin/env bash
# Usage: apply_defect.sh <D01..D06> <dest-dir>
# Copies the fixture (without node_modules/defects) to dest, symlinks the
# original node_modules, applies one defect patch. Never modifies the original.
set -euo pipefail
id="${1:?usage: apply_defect.sh <ID> <dest-dir>}"
dest="${2:?usage: apply_defect.sh <ID> <dest-dir>}"
src="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
patch_file="$src/defects/$id.patch"
[ -f "$patch_file" ] || { echo "no such defect: $id" >&2; exit 2; }
[ -d "$src/node_modules" ] || { echo "run npm install in $src first" >&2; exit 2; }
if [ -e "$dest" ] && [ -n "$(ls -A "$dest" 2>/dev/null)" ]; then
  echo "dest must not exist or be empty: $dest" >&2; exit 2
fi
mkdir -p "$dest"
dest="$(cd "$dest" && pwd -P)"
(cd "$src" && tar --exclude=./node_modules --exclude=./defects --exclude=./scripts -cf - .) | tar -xf - -C "$dest"
ln -s "$src/node_modules" "$dest/node_modules"
patch -p1 --no-backup-if-mismatch -d "$dest" -i "$patch_file" >/dev/null
echo "applied $id in $dest"
