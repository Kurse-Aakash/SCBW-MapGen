#!/usr/bin/env bash
# Check what SCBW-MapGen needs on this machine:  bash check-deps.sh   (or PYTHON=python3.12 bash check-deps.sh)
# The check itself is built into the program (python3 bw_mapgen.py --check); this wrapper
# only adds a message for when Python itself is missing or too old to run it.
# Exit status: 0 when the generator and the desktop app can both run, 1 otherwise.
PY="${PYTHON:-python3}"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "$PY not found: install Python 3.9 or newer (Debian/Ubuntu: sudo apt install python3; Fedora/EL: sudo dnf install python3)"
  exit 1
fi
if ! "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
  echo "$PY is $("$PY" -c 'import sys; print(sys.version.split()[0])'): SCBW-MapGen needs Python 3.9 or newer"
  exit 1
fi
exec "$PY" "$DIR/bw_mapgen.py" --check --tileset-dir "$DIR/tileset"
