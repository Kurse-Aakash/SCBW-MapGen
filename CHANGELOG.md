# Changelog

Maps are tied to `GENERATOR_VERSION`: a map code rebuilds the same map only with the
version that made it. The version goes up whenever the generated maps change.

## Unreleased
* Desktop app for Linux (`mapgen_gui.py`, Tkinter). It links tileset files from a folder
  or by drag and drop, sets every option, and has name and description templates with a
  preview, live progress, Cancel, and a results list with previews.
  `--install-desktop-entry` adds it to the applications menu.
* `--name`, `--description` and `--no-code-in-description` set the text shown in the game
  lobby, with placeholders such as `{players}` and `{seed}`. The defaults are unchanged,
  so maps come out byte for byte as before.
* `maps.json` also lists each map's name, description and file names.
* Simpler naming. Names and descriptions are used exactly as typed: unknown words in braces
  and stray braces no longer stop a run, and the app passes values so that a name starting
  with `-` (like `-=Kurse=-`) isn't read as an option. A blank name gives a place name
  picked from the seed, as `make_random_maps.py` did. Files are named the StarCraft way,
  `(4)Ashvale.scm`, with ` 2`, ` 3` added when names repeat. A name saved by earlier
  versions of the app (`Random {tileset} ({players}p)`) is read as blank.
* The name you give is used everywhere a map is named: the lobby, the `.scm` and `.png` files,
  the app's run folder (`Name date time`), the results list, `maps.json`, the progress log
  and the overview captions. In the app the name is required and the description starts
  empty; on the command line a missing `--name` still gives a place name.
* Fixed: when a better map replaced one already kept, it was saved as `Name 2` even though
  the first one was then deleted. A ` 2` added to a repeated name now also appears in its
  lobby name and description, and the map code is set off from the description with a
  full stop.
* The desktop app no longer crashes with `[xcb] Unknown sequence number` on Pythons whose Tk
  has X11 built in (uv's Python builds). Drag and drop stays off there, and the app and
  `--check` say why. `SCBW_MAPGEN_DND=0` or `=1` overrides this.
* Setup check built into the program: `bw_mapgen.py --check`, `mapgen_gui.py --check`, the
  *Check setup* button in the app, and `check-deps.sh` (now a thin wrapper). It reports the
  Python version, packages, Tkinter, drag and drop and tileset files, and prints install
  commands matched to the Python in use (`python3.12-tkinter` for Python 3.12 on
  Enterprise Linux; `python3.12-tk` on Debian/Ubuntu). The generator and the app print the
  same report, instead of crashing, when something they need is missing.

## 2.2
* 8-player maps get a "crossroads" centre: a ring of eight curved cliff ridges with lanes
  between them, an outer ring of mesas (some with ramps) that split each lane, and an
  open or lake hub.
* Map codes for text seeds that look like options use `~` (`ice-2p-x7~lake`). Codes
  already printed on 2.x maps keep working.
* Files are closed after reading.

## 2.1
* Two bases in every empty map corner instead of one, one along each edge, with the line
  between them broken by terrain like any other pair.
* A line breaker on a line to a corner base is a single piece, not one copy per player.

## 2.0
* Seeding: every stage draws from its own random stream, hashed from the seed, the player
  count and the stage name. Text seeds, map codes (`--code`), `--seed`,
  `--seed-start random`; the code and version are written into each map's description and
  `maps.json`.
* Parallel search (`--jobs`). The maps kept are the same for any number of processes.
* Speed: about 2.5-4× faster per seed. Walk-grid work moved to numpy and scipy, and
  repeated work is cached.

## Before 2.0
* Natural walls: cliff, lake on one flank, or moat (`--natural-wall`), with shore leaks
  plugged on the finished tiles.
* `--expansions`: a 4th and 5th base for every player on 5-8 player maps.
* 2 and 4 players start in the corners, 8 players two to a side.
* The separate modules (bw_tiles, bw_tilesets, bw_terrain, bw_anyset, bw_rmg, bw_scx and
  make_random_maps) merged into the single `bw_mapgen.py`.
