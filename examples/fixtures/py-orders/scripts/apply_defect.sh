#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || ! ${1:-} =~ ^D0[1-8]$ ]]; then
    echo "Usage: $0 <D01-D08> <dest-dir>" >&2
    exit 2
fi

fixture=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
destination=$(realpath -m -- "$2")
if [[ -z $2 || "$destination/" == "$fixture/"* ]]; then
    echo "Choose a destination outside the source fixture" >&2
    exit 2
fi

python3 - "$fixture" "$destination" <<'PY'
import shutil
import sys
from pathlib import Path

source, destination = map(Path, sys.argv[1:])
if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
    sys.exit(f"Destination must be new or empty: {destination}")

shutil.copytree(
    source,
    destination,
    dirs_exist_ok=True,
    ignore=shutil.ignore_patterns(
        ".venv", ".pytest_cache", ".hypothesis", "__pycache__", "*.sqlite3", "*.sqlite3-*"
    ),
)
PY

# Stop repository discovery at the destination's parent.
env -u GIT_DIR -u GIT_WORK_TREE GIT_CEILING_DIRECTORIES="$(dirname -- "$destination")" \
    git -C "$destination" apply --no-index "$destination/defects/$1.patch"
