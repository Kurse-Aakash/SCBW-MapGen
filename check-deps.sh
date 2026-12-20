#!/usr/bin/env bash
# Check what SCBW-MapGen needs on this machine:  bash check-deps.sh   (or PYTHON=python3.12 bash check-deps.sh)
# Exit status: 0 when the generator and the desktop app can both run, 1 otherwise.
PY="${PYTHON:-python3}"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ok=0; missing_pip=(); missing_sys=()
pass() { printf '  \033[32m✔\033[0m %s\n' "$1"; }
fail() { printf '  \033[31m✘\033[0m %s\n' "$1"; ok=1; }
note() { printf '  \033[33m•\033[0m %s\n' "$1"; }

echo "Python ($PY)"
if ! command -v "$PY" >/dev/null 2>&1; then
  fail "$PY not found"; missing_sys+=(python3)
else
  ver=$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
  if "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then pass "Python $ver"; else fail "Python $ver (needs 3.9 or newer)"; fi

  echo "Generator (bw_mapgen.py)"
  for mod in numpy scipy PIL; do
    pkg=$mod; [ "$mod" = PIL ] && pkg=Pillow
    if v=$("$PY" -c "import $mod; print($mod.__version__)" 2>/dev/null); then pass "$pkg $v"; else fail "$pkg missing"; missing_pip+=("$pkg"); fi
  done

  echo "Desktop app (mapgen_gui.py)"
  if v=$("$PY" -c 'import tkinter; print(tkinter.TkVersion)' 2>/dev/null); then pass "Tkinter (Tk $v)"
  else fail "Tkinter missing"; missing_sys+=(tk); fi
  if "$PY" -c 'from PIL import ImageTk' 2>/dev/null; then pass "Pillow ImageTk (map previews)"; else note "Pillow ImageTk not usable: previews won't show in the app"; fi
  if v=$("$PY" -c 'import tkinterdnd2, importlib.metadata as m; print(m.version("tkinterdnd2"))' 2>/dev/null); then pass "tkinterdnd2 $v (drag and drop)"
  else note "tkinterdnd2 missing: drag and drop is off (Browse and the file picker still work)"; missing_pip+=(tkinterdnd2); fi
fi
if command -v xdg-open >/dev/null 2>&1; then pass "xdg-open (opens folders and previews)"; else note "xdg-open missing: the Open/Show buttons won't work (package xdg-utils)"; fi
if [ -n "$DISPLAY$WAYLAND_DISPLAY" ]; then pass "a display is available"; else note "no display found (\$DISPLAY / \$WAYLAND_DISPLAY): the app needs a desktop session; the command line works anyway"; fi

echo "Tileset files ($DIR/tileset)"
any=0
for t in jungle badlands platform ashworld desert ice twilight; do
  have=0; for e in cv5 vf4 vx4ex vr4 wpe; do [ -f "$DIR/tileset/$t.$e" ] && have=$((have + 1)); done
  if [ $have -eq 5 ]; then pass "$t ready"; any=1; elif [ $have -gt 0 ]; then note "$t: $have of 5 files"; fi
done
[ $any -eq 1 ] || note "no complete tileset yet: link or drop the files in the app, or see tileset/README.md"

if [ ${#missing_sys[@]} -gt 0 ] || [ ${#missing_pip[@]} -gt 0 ]; then
  echo; echo "To install what's missing:"
  if [ ${#missing_sys[@]} -gt 0 ]; then
    if command -v apt-get >/dev/null; then echo "  sudo apt install python3 python3-tk"
    elif command -v dnf >/dev/null; then echo "  sudo dnf install python3 python3-tkinter"
    elif command -v pacman >/dev/null; then echo "  sudo pacman -S python tk"
    elif command -v zypper >/dev/null; then echo "  sudo zypper install python3 python3-tk"
    else echo "  install Python 3.9+ with Tkinter from your distribution's packages"; fi
  fi
  [ ${#missing_pip[@]} -gt 0 ] && echo "  $PY -m pip install --user ${missing_pip[*]}     (or: $PY -m pip install -r $DIR/requirements-gui.txt)"
  echo "  (if pip refuses with 'externally-managed-environment', use a venv: $PY -m venv --system-site-packages .venv && . .venv/bin/activate && pip install -r requirements-gui.txt)"
fi
echo
[ $ok -eq 0 ] && echo "Ready: $PY mapgen_gui.py  (or the command line: $PY bw_mapgen.py --help)" || echo "Not ready yet: install the items marked ✘ above."
exit $ok
