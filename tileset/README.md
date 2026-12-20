# Tileset files

`bw_mapgen.py` draws each map with the tileset's real tiles, so it needs StarCraft's
own data for that tileset. These are Blizzard's files, so they aren't part of this
repository. Copy them from your own install into this folder.

For each tileset you want to use, put these five files here (lower-case names):

| File | What it holds |
|---|---|
| `NAME.cv5` | tile groups: terrain types, edges, doodads |
| `NAME.vf4` | walkability and height of every 8×8 cell |
| `NAME.vx4ex` | which 8×8 graphics each tile is made of |
| `NAME.vr4` | the 8×8 graphics |
| `NAME.wpe` | the palette |

`NAME` is one of `jungle`, `badlands`, `platform`, `ashworld`, `desert`, `ice`,
`twilight`. Jungle is the default and the most tested.

## Where to get them

StarCraft: Remastered is free to download from Blizzard. Its data sits in a CASC archive;
a CASC viewer such as CascView can extract the `TileSet` folder. Rename the files to
lower case (`Jungle.cv5` → `jungle.cv5`, and so on).

`.vx4ex` is the Remastered format. Older StarCraft installs have `.vx4` instead, which
this tool doesn't read.

The desktop app (`mapgen_gui.py`) can do this for you: point it at the folder you
extracted or downloaded the files to, or drop them onto its window, and it copies them
here under the right names.

Files in this folder other than this README are ignored by git.
