#!/bin/sh
set -eu

PLUGINS_DIR="${ANTIGRAVITY_PLUGINS_DIR:-$HOME/.gemini/config/plugins}"
SRC_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)

exec python3 -I - "$SRC_DIR" "$PLUGINS_DIR" <<'PY'
import os
import sys
from pathlib import Path

src_dir = Path(sys.argv[1]).resolve(strict=True)
plugins_dir = Path(sys.argv[2]).expanduser()
plugins_dir.mkdir(parents=True, exist_ok=True)
target = plugins_dir / "session-history"

try:
    os.symlink(str(src_dir), str(target))
    print(f"linked {target} -> {src_dir}")
    sys.exit(0)
except FileExistsError:
    pass

if os.path.islink(target):
    raw_link = os.readlink(target)
    try:
        current = target.resolve(strict=True)
    except OSError:
        print(f"refusing to replace dangling symlink: {target} -> {raw_link}", file=sys.stderr)
        sys.exit(1)
    if current == src_dir:
        print(f"session-history link already points to {src_dir}")
        sys.exit(0)
    print(f"refusing to replace existing symlink: {target} -> {current}", file=sys.stderr)
    sys.exit(1)

print(f"refusing to replace existing file or directory: {target}", file=sys.stderr)
print("move it to a verified backup first, then rerun this script", file=sys.stderr)
sys.exit(1)
PY
