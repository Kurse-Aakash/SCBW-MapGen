# SCBW-MapGen

Random map generator for **StarCraft: Brood War**. From a seed, it builds a complete,
playable melee map for 2–8 players and writes it as a `.scm` file (original StarCraft
tilesets) or a `.scx` file (Brood War tilesets). Each map comes with a preview image
drawn in the tileset's real tile art.

It's in the spirit of Age of Empires' random map scripts. Each map follows a set of design
rules, its details are rolled from the seed, and maps that break a rule are thrown away.

The generator is one file, [`bw_mapgen.py`](bw_mapgen.py), usable from the command line.
[`mapgen_gui.py`](mapgen_gui.py) is a desktop app for it on Linux.

## What a map looks like

* **Fair by construction.** All N players get identical slices of the map: everything is
  placed once and copied by N-fold rotation round the centre.
  * 2 and 4 players start in the corners.
  * 8 players start two to a side.
  * 3, 5, 6 and 7 players start evenly round a ring.
* **Main:** every main sits on a raised plateau with one ramp down to its natural.
* **Natural:** every natural sits in a pocket with one choke that a Barracks and two
  Supply Depots can wall off. The generator finds that wall and checks it on the
  finished tiles. The pocket wall is cliffs, a lake on one flank, or a moat.
* **Other bases:**
  * A shared third between each pair of neighbours.
  * Two bases in every empty map corner.
  * Optionally a 4th and 5th base for every player (`--expansions`).
* **Centre:** a plateau, lake, ring of pillars, or open ground with a base. 8-player maps
  get a "crossroads" instead: a ring of cliff ridges with lanes between them, and an
  outer ring of mesas that split each lane into separate routes.
* **Extra terrain** rolled per map: highlands, cliff ridges, lakes, and island or cliff
  bases that can only be reached by air or drop.
* **Terrain rules,** checked on the finished map:
  * every player can walk to every other;
  * island bases are cut off;
  * every base sits on flat ground;
  * nothing is exposed behind a mineral line;
  * the straight line between any base and its nearest bases crosses a cliff, plateau or
    water;
  * rush distances between neighbouring mains are within 10% of each other.

## Requirements

* Python 3.9 or newer (the tests pass on 3.9 and 3.13), with numpy, scipy and Pillow:

  ```
  pip install -r requirements.txt
  ```

* **The tileset files from your own copy of StarCraft.** They are Blizzard's game data,
  so they aren't included here. See [`tileset/README.md`](tileset/README.md) for which
  files are needed and how to get them; StarCraft: Remastered is free to download.

## Desktop app (Linux)

`python3 bw_mapgen.py --check` checks everything the generator and the app need: the
Python version, numpy, scipy, Pillow, Tkinter, drag and drop, `xdg-open`, a display, and
which tilesets are ready. For anything missing it prints the install command for your
system, matched to your Python (for example `python3.12-tkinter` when `python3` is 3.12
on Enterprise Linux). You can also run `bash check-deps.sh`, `python3 mapgen_gui.py
--check`, or press *Check setup* in the app. If something the program needs is missing
when you run it, it prints the same report instead of crashing.

```
sudo apt install python3-tk                  # Tkinter (Fedora: python3-tkinter, Arch: tk)
pip install -r requirements-gui.txt          # numpy, scipy, Pillow, and tkinterdnd2 for drag and drop
python3 mapgen_gui.py
python3 mapgen_gui.py --install-desktop-entry   # optional: add SCBW-MapGen to your applications menu
```

The window has four sections:

1. **Tileset files.** Type or browse to the folder you downloaded or extracted the files
   to, and press *Link folder*. The folder is searched, subfolders too, and the files are
   copied into `tileset/` under lower-case names (`Jungle.cv5` becomes `jungle.cv5`). You
   can also drop files or whole folders onto the window, or click the drop area to pick
   files. A table shows which tilesets are ready.
2. **Map settings.** Tileset, players, bases per player, natural walls, seeds (search, a
   random start, an exact seed, or a map code), parallel jobs and the output folder.
3. **Name and description.** Type the map's name (required) and, if you like, a
   description. Both are used exactly as you type them. The name goes everywhere the map
   is named: the game lobby, the map and preview files (`(4)Kurse's Jungle.scm`), the
   run's folder (`maps/Kurse's Jungle 2026-12-20 184305/`), the results list, `maps.json`
   and the overview captions. A preview shows the lobby name, the description and the file
   name. You can choose whether the map code is added to the end of the description.
4. **Generate.** Live progress and a log, and Cancel. When the run finishes you get a list
   of the maps with a preview, and buttons to show the map file, open the preview, copy
   the map code or save the map somewhere else.

Without `tkinterdnd2` the app still works, with *Browse* and the file picker instead of
drag and drop. Drag and drop also stays off on Pythons whose Tk has X11 built in, such as
uv's Python builds: `tkinterdnd2` loads the system's X11 library, and two copies in one
process crash with `[xcb] Unknown sequence number`. The app and `--check` say when this
applies. For drag and drop there, use a system Python with its Tkinter package. Setting
`SCBW_MAPGEN_DND=0` turns drag and drop off anywhere; `=1` forces it on. Each run goes into its own folder inside the output folder, named with the
date and time. Your last folder and settings are remembered in
`~/.config/scbw-mapgen/gui.json`.

## Usage (command line)

```
python3 bw_mapgen.py                                    # Jungle, 2-8 players: the fairest map of each
python3 bw_mapgen.py --players 4 8 --keep 2             # two maps each for 4 and 8 players
python3 bw_mapgen.py --players 5 6 7 8 --expansions 2   # a 4th and 5th base for every player
python3 bw_mapgen.py --tileset badlands --players 2     # another tileset
python3 bw_mapgen.py --seed-start random                # fresh maps (the start is printed)
python3 bw_mapgen.py --players 6 --seed volcano         # exactly one seed: a number or any text
python3 bw_mapgen.py --code jungle-7p-174-x2            # rebuild a map from its code
```

Maps go into `maps/` (change it with `--out`). Each run writes:

* `(N)Name.scm`: the map, named the usual StarCraft way, e.g. `(4)Ashvale.scm`. Open it in
  StarEdit or ScmDraft, or play it.
* `(N)Name.png`: a preview, with minerals in blue, geysers in green,
  numbered start locations, and the planned natural walls (Barracks in orange, Supply
  Depots in yellow).
* `maps.json`: the code, name, description, file names, layout choices and measurements
  of every map kept.
* `overview.png`: all the previews side by side.

| Option | Default | |
|---|---|---|
| `--players N ...` | 2–8 | player counts to make maps for |
| `--tileset` | `jungle` | `badlands`, `platform`, `ashworld`, `jungle`, `desert`, `ice` or `twilight` |
| `--tileset-dir` | `./tileset` | where the tileset files are |
| `--keep` | 1 | maps to keep per player count (the fairest ones) |
| `--tries` | 50–300 | seeds to try per player count |
| `--target` | 10 | stop once the kept maps' rush distances are within this many % |
| `--seed-start` | 1 | first seed to try, or `random` |
| `--seed` | | build exactly this seed instead of searching |
| `--code` | | rebuild a map from its code (sets tileset, players, seed and options) |
| `--expansions` | 0 | 1 = a 4th base per player, 2 = a 4th and 5th (5-player maps then grow to 256×256) |
| `--natural-wall` | `random` | force every natural's wall: `cliff`, `lake` or `moat` |
| `--jobs` | all cores | seeds built at once; the maps kept are the same for any value |
| `--name` | blank: a place name | map name shown in the game lobby, used as typed |
| `--description` | `{players}-player random map, {bases} bases each.` | map description, used as typed |
| `--no-code-in-description` | | don't add the map code and generator version to the description |
| `--check` | | check this machine's setup, print install commands for anything missing, and exit |
| `--out` | `maps` | output folder |

Names and descriptions are used exactly as typed, for example `--name "Kurse's Jungle"`.
Leave the name out and each map gets a place name picked from its seed (`Ashvale`,
`Briarwood`, ...); the same map code always gets the same name. Files are named the usual
StarCraft way, `(players)Name.scm`, leaving out only characters Windows can't use in file
names. If one run makes two maps with the same name, the second gets a ` 2` added, in its lobby
name and description as well as its file name.
Optionally, `{players}`, `{seed}`, `{tileset}`, `{bases}`, `{rush}`, `{spread}`, `{code}` and
`{version}` are filled in for each map, and `{name}` puts the map's name in a description;
anything else in braces stays as written. StarCraft shows only Latin-1 characters;
anything else appears as `?`.

### Seeds and map codes

Every map kept gets a **code** such as `jungle-7p-174-x2`, made of:

* the tileset;
* the number of players;
* the seed;
* any options (`x1`/`x2` for expansions, `cliff`/`lake`/`moat` for a forced natural wall).

The code is printed, saved in `maps.json`, and written into the map's in-game
description. Build it again with `--code` and you get the same file, byte for byte, as
long as the generator version matches. The version is stored next to the code; see
`GENERATOR_VERSION` at the top of the file.

* **Text seeds:** any text works as a seed. If a text seed could be mistaken for an
  option, its code uses `~` before the options, for example `ice-2p-x7~lake`.
* **Independent stages:** each stage of the generator draws from its own random stream,
  derived by hashing the seed, the player count and the stage name. So:
  * turning on `--expansions` adds bases to the same map instead of reshuffling it;
  * seed 42 on 5 players has nothing to do with seed 42 on 6 players;
  * a change to one stage doesn't reshuffle the others.
* **Same results everywhere:** results don't depend on the number of processes, Python's
  hash seed, or the order Python happens to store things in.

### Speed

On a 2-core machine, the default run (Jungle, 2–8 players, one map each) takes about
10 minutes. Most of that is 7 and 8 players, where only some seeds pass every check.
`--jobs` spreads the search across all cores, so it scales with your core count.

## How it works

The pipeline, in the order the code runs it:

1. **Layout.** `Builder` places the mains, naturals and natural pockets, then the thirds,
   the centre, any extra bases, the corner bases and the extra terrain. Then it adds a
   mesa or pond across every straight line between nearby bases that nothing breaks yet.
   The layout is just sets of tiles: high ground, cliff, ramp, water, island.
2. **Terrain.** `generate` paints the layout with real tiles from the tileset data. It
   uses ISOM edge pieces, as StarEdit's terrain brush does, plus diagonal ramp doodads,
   blend patches and decoration. `organic_n` bends cliff edges so they don't look
   machine-made, with the same N-fold symmetry as the layout.
3. **Checks.** `check` tests the finished tiles at walk-cell level (8×8 pixels):
   connectivity, rush distances, mineral cover, the line rule, and a search for each
   natural's Depot | Barracks | Depot wall (`find_wall`). If only some naturals can't be
   walled, `make_map` widens or narrows those chokes by a tile and rebuilds.
4. **Output.** `build_chk` writes the `scenario.chk`: terrain, doodads, units, start
   locations, named locations marking terrain features and walls, and melee settings.
   `build_mpq` packs it into the MPQ archive StarCraft reads.

## Tilesets

Jungle has been tested the most. Badlands has also built complete maps.

The other tilesets load, and the generator picks their ramp art automatically, but whole
maps on them haven't been tested much:

* **Ash World:** has no diagonal ramp art facing south-west, so those ramps use another
  diagonal.
* **Ice:** needs a strip of dirt between snow and water, and that strip can leave gaps.
  The generator plugs them.

Installation isn't supported.

## Tests

```
python3 -m unittest discover -s tests -v
```

The layout, seed, file-format and desktop-app logic tests run anywhere; they need no
display or Tkinter. The full-map test also needs the
Jungle files in `tileset/` and is skipped without them. Some tests pin the exact output of
the current `GENERATOR_VERSION`, so an accidental change to the generated maps shows up as
a failure.

## Credits

The ISOM tables embedded in `bw_mapgen.py`, and the ISOM-to-tile logic, come from
[Chkdraft](https://github.com/TheNitesWhoSay/Chkdraft) by Justin Forsberg (MIT licence);
see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). StarCraft and Brood War are
trademarks of Blizzard Entertainment. This project isn't affiliated with or endorsed by
Blizzard.
