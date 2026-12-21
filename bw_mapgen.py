#!/usr/bin/env python3
"""
bw_mapgen.py - random StarCraft / Brood War maps, from a seed to a playable .scm/.scx.

One file holding the whole pipeline (formerly bw_tiles, bw_tilesets, bw_terrain,
bw_anyset, bw_rmg, bw_scx and make_random_maps):

  1. Layout   - N players placed with N-fold rotational symmetry, so every spawn gets the
                same map. 2 and 4 players start in the corners, 8 players two to a side,
                the rest evenly round a ring. Each main sits on a plateau with one ramp;
                the natural is tucked in a pocket - walled by cliffs, a lake on one flank,
                or a moat - with a choke a Barracks and two Supply Depots can wall.
                Shared thirds (with --expansions, also a 4th and 5th base per player),
                a centre feature, corner bases and extra terrain (highlands, ridges,
                lakes, island bases) are rolled per map.
  2. Terrain  - the layout is painted with real tiles from the tileset's own data files
                (ISOM edges, ramp doodads, blend patches, trees and ground detail), with
                organically bent cliff edges.
  3. Checks   - everyone connected, island bases cut off, bases on flat ground, nothing
                exposed behind a mineral line, every natural wallable, every base-to-base
                line broken by terrain, rush distances within 10%.
  4. Output   - the fairest maps per player count, as .scm (original tilesets) or .scx
                (Brood War tilesets), each with a preview PNG, plus an overview sheet.

Usage:
    python3 bw_mapgen.py                          # Jungle, 2-8 players, fairest map of each
    python3 bw_mapgen.py --players 4 8 --tileset badlands --keep 2
    python3 bw_mapgen.py --players 5 6 7 8 --expansions 2        # a 4th and 5th base each
    python3 bw_mapgen.py --seed-start random                     # fresh maps (start is printed)
    python3 bw_mapgen.py --players 6 --seed volcano              # exactly one seed (number or text)
    python3 bw_mapgen.py --code jungle-7p-42-x2                  # rebuild a map from its code

Seeds: every map has a code (tileset, players, seed, options) printed when it is kept and
written into the map's description and maps.json; the same code with the same
GENERATOR_VERSION always rebuilds the same map. Each stage draws from its own random
stream (see stream()), so options like --expansions add to a map instead of reshuffling it.
Searches run on all CPU cores (--jobs); the maps kept are the same for any --jobs.

Needs the tileset files <name>.cv5 .vf4 .vr4 .vx4ex .wpe (StarCraft: Remastered's TileSet
folder) in ./tileset next to this script, or --tileset-dir. Python 3.9+, numpy, scipy, Pillow.
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import collections
import contextlib
import io
import json
import math
import os
import random
import struct
import sys
import time
import zlib
from dataclasses import dataclass, field

FOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tileset")
GENERATOR_VERSION = "2.2"


def _read_bytes(path):
    with open(path, "rb") as f:
        return f.read()          # maps are reproducible from their code with the same version


def seed_value(seed):
    """A seed as given (an integer, or any text) -> the integer every stream is drawn from."""
    text = str(seed).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    return int.from_bytes(hashlib.blake2b(text.encode("utf-8"), digest_size=6).digest(), "big")


def stream(*parts):
    """A 64-bit number for one purpose of one map, e.g. stream(7, 42, "features"). Each part
    of the generator draws from its own stream, so changing one stage (or turning on
    --expansions) never reshuffles the dice for the others, and seed 42 on 5 players has
    nothing to do with seed 42 on 6. Stable across runs, machines and Python versions."""
    key = ":".join(str(p) for p in ("bw_mapgen",) + parts).encode("utf-8")
    return int.from_bytes(hashlib.blake2b(key, digest_size=8).digest(), "big")


# ============================================================================
# Map model: tiles, footprints, placed objects  (from bw_tiles.py)
# ============================================================================

# Footprints in tiles (width, height), as used by the game's placement grid.
# 1 tile = 32 x 32 pixels; 4 x 4 walk cells of 8 x 8 pixels per tile.
FOOTPRINTS = {
    "start_location": (4, 3),   # same size as a Command Center / Nexus / Hatchery
    "natural": (4, 3),          # a main's natural expansion
    "third": (4, 3),            # a shared third base
    "centre": (4, 3),           # a base in the middle of the map
    "corner": (4, 3),           # a neutral base tucked into a map corner
    "expansion": (4, 3),        # an island base (air / drop only)
    "cliff_island": (4, 3),     # a base on a plateau with no ramp (air / drop only)
    "fourth": (4, 3),           # an extra base per player (--expansions 1 or 2)
    "fifth": (4, 3),            # a second extra base per player (--expansions 2)
    "mineral_field": (2, 1),
    "vespene_geyser": (4, 2),
}


@dataclass
class Placed:
    kind: str
    x: int          # top-left tile column
    y: int          # top-left tile row
    owner: int | None = None

    @property
    def size(self) -> tuple[int, int]:
        return FOOTPRINTS[self.kind]

    def tiles(self) -> set[tuple[int, int]]:
        w, h = self.size
        return {(self.x + dx, self.y + dy) for dx in range(w) for dy in range(h)}


@dataclass
class TileMap:
    """The layout: placed objects plus sets of tiles for each kind of terrain."""
    width: int
    height: int
    objects: list[Placed] = field(default_factory=list)
    _used: dict[tuple[int, int], Placed] = field(default_factory=dict, repr=False)
    cliffs: set[tuple[int, int]] = field(default_factory=set, repr=False)
    ramps: set[tuple[int, int]] = field(default_factory=set, repr=False)
    high_ground: set[tuple[int, int]] = field(default_factory=set, repr=False)
    water: set[tuple[int, int]] = field(default_factory=set, repr=False)
    island: set[tuple[int, int]] = field(default_factory=set, repr=False)

    def __post_init__(self):
        for side in (self.width, self.height):
            if not 64 <= side <= 256:
                raise ValueError(f"Map sides must be 64-256 tiles, got {side}")

    def place(self, kind: str, x: int, y: int, owner: int | None = None) -> Placed:
        obj = Placed(kind, x, y, owner)
        w, h = obj.size
        if x < 0 or y < 0 or x + w > self.width or y + h > self.height:
            raise ValueError(f"{kind} at ({x},{y}) size {w}x{h} falls off the "
                             f"{self.width}x{self.height} map")
        clash = obj.tiles() & self._used.keys()
        if clash:
            other = self._used[next(iter(clash))]
            raise ValueError(f"{kind} at ({x},{y}) overlaps {other.kind} at ({other.x},{other.y})")
        for t in obj.tiles():
            self._used[t] = obj
        self.objects.append(obj)
        return obj

    def add_shape_plateau(self, tiles: set[tuple[int, int]], thickness: int = 2,
                          ramp_tiles: set[tuple[int, int]] | None = None) -> None:
        """Raised plateau covering any set of tiles. Tiles within `thickness` of the
        shape's edge become cliff, except those in `ramp_tiles`, which become ramp;
        the rest is high ground."""
        for t in tiles:
            if t in self._used:
                o = self._used[t]
                raise ValueError(f"Plateau covers {o.kind} at ({o.x},{o.y})")
            if t in self.cliffs or t in self.high_ground or t in self.water or t in self.ramps:
                raise ValueError(f"Plateau runs into other terrain at {t}")
        r = thickness
        for tx, ty in tiles:
            edge = any((tx + dx, ty + dy) not in tiles
                       for dx in range(-r, r + 1) for dy in range(-r, r + 1))
            if edge and ramp_tiles and (tx, ty) in ramp_tiles:
                self.ramps.add((tx, ty))
            else:
                (self.cliffs if edge else self.high_ground).add((tx, ty))

    def centre_of(self, o: Placed) -> tuple[float, float]:
        w, h = o.size
        return o.x + w / 2, o.y + h / 2


# ============================================================================
# Tileset data: ISOM tables (from Chkdraft's sc.h), loading, tile art  (bw_tilesets.py)
# ============================================================================

ISOM_TABLES = json.loads('{"badlands":{"types":{"2":{"isom":1,"link":1,"name":"Dirt"},"3":{"isom":2,"link":2,"name":"High Dirt"},"4":{"isom":9,"link":4,"name":"Mud"},"5":{"isom":3,"link":3,"name":"Water"},"6":{"isom":4,"link":5,"name":"Grass"},"7":{"isom":7,"link":6,"name":"High Grass"},"14":{"isom":5,"link":9,"name":"Asphalt"},"15":{"isom":6,"link":10,"name":"Rocky Ground"},"18":{"isom":8,"link":7,"name":"Structure"},"20":{"isom":41,"link":0,"name":""},"21":{"isom":69,"link":0,"name":""},"22":{"isom":111,"link":0,"name":""},"27":{"isom":83,"link":0,"name":""},"28":{"isom":55,"link":0,"name":""},"31":{"isom":97,"link":0,"name":""},"34":{"isom":13,"link":0,"name":""},"35":{"isom":27,"link":0,"name":""}},"count":36},"platform":{"types":{"2":{"isom":1,"link":1,"name":"Space"},"3":{"isom":2,"link":3,"name":"Platform"},"4":{"isom":11,"link":4,"name":"Plating"},"5":{"isom":4,"link":5,"name":"High Platform"},"6":{"isom":12,"link":6,"name":"High Plating"},"7":{"isom":8,"link":7,"name":"Solar Array"},"8":{"isom":9,"link":8,"name":"Low Platform"},"9":{"isom":10,"link":9,"name":"Rusty Pit"},"10":{"isom":13,"link":10,"name":"Elevated Catwalk"},"11":{"isom":14,"link":2,"name":"Dark Platform"},"13":{"isom":136,"link":0,"name":""},"14":{"isom":94,"link":0,"name":""},"15":{"isom":108,"link":0,"name":""},"16":{"isom":52,"link":0,"name":""},"17":{"isom":66,"link":0,"name":""},"18":{"isom":80,"link":0,"name":""},"19":{"isom":122,"link":0,"name":""},"20":{"isom":24,"link":0,"name":""},"21":{"isom":38,"link":0,"name":""}},"count":22},"install":{"types":{"2":{"isom":1,"link":1,"name":"Substructure"},"3":{"isom":2,"link":2,"name":"Floor"},"4":{"isom":4,"link":4,"name":"Substructure Plating"},"5":{"isom":5,"link":5,"name":"Plating"},"6":{"isom":3,"link":3,"name":"Roof"},"7":{"isom":7,"link":7,"name":"Bottomless Pit"},"8":{"isom":6,"link":6,"name":"Substructure Panels"},"10":{"isom":50,"link":0,"name":""},"11":{"isom":64,"link":0,"name":""},"12":{"isom":22,"link":0,"name":""},"13":{"isom":36,"link":0,"name":""},"14":{"isom":78,"link":0,"name":""},"15":{"isom":92,"link":0,"name":""}},"count":16},"ashworld":{"types":{"2":{"isom":2,"link":2,"name":"Dirt"},"3":{"isom":3,"link":3,"name":"Lava"},"4":{"isom":5,"link":5,"name":"High Dirt"},"5":{"isom":6,"link":6,"name":"High Lava"},"6":{"isom":4,"link":4,"name":"Shale"},"7":{"isom":7,"link":7,"name":"High Shale"},"8":{"isom":1,"link":1,"name":"Magma"},"9":{"isom":8,"link":8,"name":"Broken Rock"},"11":{"isom":55,"link":0,"name":""},"12":{"isom":69,"link":0,"name":""},"13":{"isom":83,"link":0,"name":""},"14":{"isom":97,"link":0,"name":""},"15":{"isom":111,"link":0,"name":""},"16":{"isom":41,"link":0,"name":""},"17":{"isom":27,"link":0,"name":""}},"count":18},"jungle":{"types":{"2":{"isom":1,"link":1,"name":"Dirt"},"3":{"isom":2,"link":2,"name":"High Dirt"},"4":{"isom":13,"link":4,"name":"Mud"},"5":{"isom":3,"link":3,"name":"Water"},"8":{"isom":4,"link":8,"name":"Jungle"},"9":{"isom":5,"link":11,"name":"Raised Jungle"},"10":{"isom":9,"link":14,"name":"High Jungle"},"11":{"isom":7,"link":12,"name":"Ruins"},"12":{"isom":10,"link":15,"name":"High Ruins"},"13":{"isom":11,"link":16,"name":"High Raised Jungle"},"15":{"isom":6,"link":10,"name":"Rocky Ground"},"16":{"isom":8,"link":13,"name":"Temple"},"17":{"isom":12,"link":17,"name":"High Temple"},"22":{"isom":171,"link":0,"name":""},"23":{"isom":45,"link":0,"name":""},"24":{"isom":115,"link":0,"name":""},"25":{"isom":87,"link":0,"name":""},"26":{"isom":129,"link":0,"name":""},"28":{"isom":59,"link":0,"name":""},"29":{"isom":73,"link":0,"name":""},"30":{"isom":143,"link":0,"name":""},"32":{"isom":101,"link":0,"name":""},"33":{"isom":157,"link":0,"name":""},"34":{"isom":17,"link":0,"name":""},"35":{"isom":31,"link":0,"name":""}},"count":36},"desert":{"types":{"2":{"isom":1,"link":1,"name":"Dirt"},"3":{"isom":2,"link":2,"name":"High Dirt"},"4":{"isom":13,"link":4,"name":"Dried Mud"},"5":{"isom":3,"link":3,"name":"Tar"},"8":{"isom":4,"link":8,"name":"Sand Dunes"},"9":{"isom":5,"link":11,"name":"Sandy Sunken Pit"},"10":{"isom":9,"link":14,"name":"High Sand Dunes"},"11":{"isom":7,"link":12,"name":"Crags"},"12":{"isom":10,"link":15,"name":"High Crags"},"13":{"isom":11,"link":16,"name":"High Sandy Sunken Pit"},"15":{"isom":6,"link":10,"name":"Rocky Ground"},"16":{"isom":8,"link":13,"name":"Compound"},"17":{"isom":12,"link":17,"name":"High Compound"},"22":{"isom":171,"link":0,"name":""},"23":{"isom":45,"link":0,"name":""},"24":{"isom":115,"link":0,"name":""},"25":{"isom":87,"link":0,"name":""},"26":{"isom":129,"link":0,"name":""},"28":{"isom":59,"link":0,"name":""},"29":{"isom":73,"link":0,"name":""},"30":{"isom":143,"link":0,"name":""},"32":{"isom":101,"link":0,"name":""},"33":{"isom":157,"link":0,"name":""},"34":{"isom":17,"link":0,"name":""},"35":{"isom":31,"link":0,"name":""}},"count":36},"ice":{"types":{"2":{"isom":1,"link":1,"name":"Snow"},"3":{"isom":2,"link":2,"name":"High Snow"},"4":{"isom":13,"link":4,"name":"Moguls"},"5":{"isom":3,"link":3,"name":"Ice"},"8":{"isom":4,"link":8,"name":"Dirt"},"9":{"isom":5,"link":11,"name":"Water"},"10":{"isom":9,"link":14,"name":"High Dirt"},"11":{"isom":7,"link":12,"name":"Grass"},"12":{"isom":10,"link":15,"name":"High Grass"},"13":{"isom":11,"link":16,"name":"High Water"},"15":{"isom":6,"link":10,"name":"Rocky Snow"},"16":{"isom":8,"link":13,"name":"Outpost"},"17":{"isom":12,"link":17,"name":"High Outpost"},"22":{"isom":171,"link":0,"name":""},"23":{"isom":45,"link":0,"name":""},"24":{"isom":115,"link":0,"name":""},"25":{"isom":87,"link":0,"name":""},"26":{"isom":129,"link":0,"name":""},"28":{"isom":59,"link":0,"name":""},"29":{"isom":73,"link":0,"name":""},"30":{"isom":143,"link":0,"name":""},"32":{"isom":101,"link":0,"name":""},"33":{"isom":157,"link":0,"name":""},"34":{"isom":17,"link":0,"name":""},"35":{"isom":31,"link":0,"name":""}},"count":36},"twilight":{"types":{"2":{"isom":1,"link":1,"name":"Dirt"},"3":{"isom":2,"link":2,"name":"High Dirt"},"4":{"isom":13,"link":4,"name":"Mud"},"5":{"isom":3,"link":3,"name":"Water"},"8":{"isom":4,"link":8,"name":"Crushed Rock"},"9":{"isom":5,"link":11,"name":"Sunken Ground"},"10":{"isom":9,"link":14,"name":"High Crushed Rock"},"11":{"isom":7,"link":12,"name":"Flagstones"},"12":{"isom":10,"link":15,"name":"High Flagstones"},"13":{"isom":11,"link":16,"name":"High Sunken Ground"},"15":{"isom":6,"link":10,"name":"Crevices"},"16":{"isom":8,"link":13,"name":"Basilica"},"17":{"isom":12,"link":17,"name":"High Basilica"},"22":{"isom":171,"link":0,"name":""},"23":{"isom":45,"link":0,"name":""},"24":{"isom":115,"link":0,"name":""},"25":{"isom":87,"link":0,"name":""},"26":{"isom":129,"link":0,"name":""},"28":{"isom":59,"link":0,"name":""},"29":{"isom":73,"link":0,"name":""},"30":{"isom":143,"link":0,"name":""},"32":{"isom":101,"link":0,"name":""},"33":{"isom":157,"link":0,"name":""},"34":{"isom":17,"link":0,"name":""},"35":{"isom":31,"link":0,"name":""}},"count":36}}')


ORDER = ["badlands", "platform", "install", "ashworld", "jungle", "desert", "ice", "twilight"]
ERA = {name: i for i, name in enumerate(ORDER)}       # 0-4 original StarCraft, 5-7 Brood War
NICE = {"badlands": "Badlands", "platform": "Space Platform", "install": "Installation",
        "ashworld": "Ash World", "jungle": "Jungle", "desert": "Desert", "ice": "Ice",
        "twilight": "Twilight"}


def load(name, folder=FOLDER):
    """Tileset object + terrain names + edge table for any of the eight tilesets."""
    tables = ISOM_TABLES[name]
    types = {int(k): (v["isom"], v["link"]) for k, v in tables["types"].items()}
    ts = Tileset(os.path.join(folder, f"{name}.cv5"), types=types, type_count=tables["count"])
    names = {int(k): v["name"] for k, v in tables["types"].items() if v["name"]}
    link_to = {types[i][1]: i for i in names}
    edges = {}
    half = tables["count"] // 2
    for idx, (iso, _) in types.items():
        if idx <= half:
            continue
        s0 = ts.isom_links[iso]
        o, n = link_to.get(s0["tl"]["id"]), link_to.get(s0["br"]["id"])
        if o and n:
            edges[(o, n)] = iso
    return ts, names, types, edges



class Art:
    """Real tile graphics: VR4 (8x8 mini-tile pixels), VX4EX (mega-tile -> mini-tiles, with
    horizontal flip), WPE (256-colour palette)."""

    def __init__(self, name, folder=FOLDER):
        import numpy as np
        p = lambda e: os.path.join(folder, f"{name}.{e}")
        self.vr4 = np.frombuffer(_read_bytes(p("vr4")), np.uint8).reshape(-1, 8, 8)
        self.vx4 = np.frombuffer(_read_bytes(p("vx4ex")), "<u4").reshape(-1, 16)
        self.pal = np.frombuffer(_read_bytes(p("wpe")), np.uint8).reshape(256, 4)[:, :3].copy()
        self.cv5 = _read_bytes(p("cv5"))
        self.cache = {}

    def megatile(self, tile_value):
        import numpy as np, struct
        if tile_value in self.cache:
            return self.cache[tile_value]
        g, s = tile_value >> 4, tile_value & 15
        out = np.zeros((32, 32), np.uint8)
        if (g + 1) * 52 <= len(self.cv5):
            mega = struct.unpack_from("<H", self.cv5, g * 52 + 20 + 2 * s)[0]
            if mega < len(self.vx4):
                for k, v in enumerate(self.vx4[mega]):
                    mini = self.vr4[v >> 1]
                    if v & 1:
                        mini = mini[:, ::-1]
                    out[(k // 4) * 8:(k // 4) * 8 + 8, (k % 4) * 8:(k % 4) * 8 + 8] = mini
        self.cache[tile_value] = out
        return out

    def render(self, mtxm, W, H, px_per_tile=8):
        """Map image; px_per_tile 32 = full game size."""
        import numpy as np
        from PIL import Image
        idx = np.zeros((H * 32, W * 32), np.uint8)
        for ty in range(H):
            for tx in range(W):
                idx[ty * 32:ty * 32 + 32, tx * 32:tx * 32 + 32] = self.megatile(mtxm[ty * W + tx])
        img = Image.fromarray(self.pal[idx])
        if px_per_tile != 32:
            img = img.resize((W * px_per_tile, H * px_per_tile), Image.LANCZOS)
        return img


# ============================================================================
# ISOM -> tiles, walkability, ramps, doodads, decoration  (bw_terrain.py)
# ============================================================================

SOFT = 48


BL, TR, BR, TL, FR, FL, LH, RH = 49, 50, 51, 52, 53, 54, 55, 56


TRBL_NW, TRBL_SE, TLBR_NE, TLBR_SW = 255, 256, 257, 258


QUADS = ("tl", "tr", "br", "bl")


JUNGLE_TYPES = {2: (1, 1), 3: (2, 2), 4: (13, 4), 5: (3, 3), 8: (4, 8), 9: (5, 11), 10: (9, 14),
                11: (7, 12), 12: (10, 15), 13: (11, 16), 15: (6, 10), 16: (8, 13), 17: (12, 17),
                22: (171, 0), 23: (45, 0), 24: (115, 0), 25: (87, 0), 26: (129, 0), 28: (59, 0),
                29: (73, 0), 30: (143, 0), 32: (101, 0), 33: (157, 0), 34: (17, 0), 35: (31, 0)}


JUNGLE_COUNT = 36


def q(left=0, top=0, right=0, bottom=0, link_id=0, stack_top=False):
    return dict(l=left, t=top, r=right, b=bottom, id=link_id, st=stack_top)


SHAPES = [
    {"tr": q(right=BR, bottom=BR, link_id=TRBL_NW, stack_top=True), "br": q(left=BR, top=BR),
     "bl": q(right=BR, bottom=FR, link_id=TRBL_NW, stack_top=True)},                                  # 0 EdgeNW
    {"tl": q(left=BL, bottom=BL, link_id=TLBR_NE, stack_top=True),
     "br": q(left=BL, bottom=FL, link_id=TLBR_NE, stack_top=True), "bl": q(top=BL, right=BL)},         # 1 EdgeNE
    {"tl": q(right=TL, bottom=TL), "tr": q(left=TL, top=FL, link_id=TRBL_SE),
     "bl": q(left=TL, top=TL, link_id=TRBL_SE)},                                                       # 2 EdgeSE
    {"tl": q(top=FR, right=TR, link_id=TLBR_SW), "tr": q(left=TR, bottom=TR),
     "br": q(top=TR, right=TR, link_id=TLBR_SW)},                                                      # 3 EdgeSW
    {"br": q(left=BL, bottom=BL, link_id=TLBR_NE, stack_top=True),
     "bl": q(right=BR, bottom=BR, link_id=TRBL_NW, stack_top=True)},                                   # 4 JutOutN
    {"tl": q(left=BL, bottom=FL, link_id=TLBR_NE, stack_top=True),
     "bl": q(left=TL, top=FL, link_id=TRBL_SE)},                                                       # 5 JutOutE
    {"tl": q(top=TR, right=TR, link_id=TLBR_SW), "tr": q(left=TL, top=TL, link_id=TRBL_SE)},           # 6 JutOutS
    {"tr": q(right=BR, bottom=FR, link_id=TRBL_NW, stack_top=True),
     "br": q(top=FR, right=TR, link_id=TLBR_SW)},                                                      # 7 JutOutW
    {"tl": q(top=FR, right=TR, link_id=TLBR_SW), "tr": q(left=RH, bottom=RH), "br": q(left=RH, top=RH),
     "bl": q(right=BR, bottom=FR, link_id=TRBL_NW)},                                                   # 8 JutInE
    {"tl": q(right=LH, bottom=LH), "tr": q(left=TL, top=FL, link_id=TRBL_SE),
     "br": q(left=BL, bottom=FL, link_id=TLBR_NE), "bl": q(top=LH, right=LH)},                         # 9 JutInW
    {"tl": q(left=BL, bottom=BL, link_id=TLBR_NE, stack_top=True),
     "tr": q(right=BR, bottom=BR, link_id=TRBL_NW, stack_top=True), "br": q(left=BR, top=BR),
     "bl": q(top=BL, right=BL)},                                                                       # 10 JutInN
    {"tl": q(right=TL, bottom=TL), "tr": q(left=TR, bottom=TR), "br": q(top=TR, right=TR, link_id=TLBR_SW),
     "bl": q(left=TL, top=TL, link_id=TRBL_SE)},                                                       # 11 JutInS
    {"tl": q(top=TR, right=TR, link_id=TLBR_SW), "tr": q(left=TL, top=TL, link_id=TRBL_SE),
     "br": q(left=BL, bottom=BL, link_id=TLBR_NE), "bl": q(right=BR, bottom=BR, link_id=TRBL_NW)},     # 12 Horizontal
    {"tl": q(left=BL, bottom=FL, link_id=TLBR_NE), "tr": q(right=BR, bottom=FR, link_id=TRBL_NW),
     "br": q(top=FR, right=TR, link_id=TLBR_SW), "bl": q(left=TL, top=FL, link_id=TRBL_SE)},           # 13 Vertical
]


EMPTY_Q = q()


QSIDES = {"tl": ("r", "b"), "tr": ("l", "b"), "br": ("l", "t"), "bl": ("t", "r")}


EDGE = {0x0: ("tl", "r"), 0x2: ("tl", "b"), 0x4: ("tr", "l"), 0x6: ("tr", "b"),
        0x8: ("br", "l"), 0xA: ("br", "t"), 0xC: ("bl", "t"), 0xE: ("bl", "r")}


def _qmatch(sq, links, no_stack_above):
    for d in "ltrb":
        a, b = links[d], sq[d]
        if not (a == b or (a <= SOFT and b <= SOFT)):
            return False
    return no_stack_above or not sq["st"]


class Group:
    __slots__ = ("idx", "type", "flags", "links", "stack", "mega")

    def __init__(self, idx, raw):
        v = struct.unpack("<2H4H4H16H", raw)
        self.idx = idx
        self.type, self.flags = v[0], v[1]
        self.links = dict(zip("ltrb", v[2:6]))
        self.stack = dict(zip("ltrb", v[6:10]))
        self.mega = v[10:26]

    def shape_quadrant(self):
        hard = [self.links[d] > SOFT for d in "ltrb"]
        return any(hard) and not all(hard)


def new_shape_links(ttype=0):
    return {"type": ttype, **{qd: {QSIDES[qd][0]: 0, QSIDES[qd][1]: 0, "id": 0} for qd in QUADS}}


class Tileset:
    def __init__(self, cv5_path, types=JUNGLE_TYPES, type_count=JUNGLE_COUNT):
        data = _read_bytes(cv5_path)
        self.groups = [Group(i, data[i * 52:(i + 1) * 52]) for i in range(len(data) // 52)]
        self.types = types
        self.type_count = type_count
        self._build_hash()
        self._build_links()

    # --- loadIsom ---
    def _build_hash(self):
        self.hash_to_groups = {}
        for i in range(0, len(self.groups), 2):
            g = self.groups[i]
            L = g.links
            h = ((((L["l"] << 6 | L["t"]) << 6 | L["r"]) << 6 | L["b"]) << 6)
            if max(L.values()) >= 48:
                h |= g.type
            self.hash_to_groups.setdefault(h, []).append(i)

    # --- generateIsomLinks ---
    def _build_links(self):
        cv = self.groups
        by_type = {}
        for i in range(0, min(1024, len(cv)), 2):
            if cv[i].type > 0:
                by_type.setdefault(cv[i].type, []).append(i)
        half = self.type_count // 2
        solid = sorted(((idx, iv, lid) for idx, (iv, lid) in self.types.items() if 1 <= idx <= half and iv),
                       key=lambda t: t[1])
        other = sorted(((idx, iv) for idx, (iv, lid) in self.types.items() if idx > half and iv),
                       key=lambda t: t[1])
        links = []
        for idx, iv, lid in solid:
            while len(links) < iv:
                links.append(new_shape_links())
            L = cv[by_type[idx][0]].links
            links.append({"type": idx,
                          "tl": {"r": L["r"], "b": L["b"], "id": lid},
                          "tr": {"l": L["l"], "b": L["b"], "id": lid},
                          "br": {"l": L["l"], "t": L["t"], "id": lid},
                          "bl": {"t": L["t"], "r": L["r"], "id": lid}})
        n_solid = len(links)
        while len(links) < other[0][1]:
            links.append(new_shape_links())
        for idx, iv in other:
            assert len(links) == iv, (idx, iv, len(links))
            shapes = [new_shape_links(idx) for _ in range(14)]
            stg = [dict(tl=None, tr=None, br=None, bl=None) for _ in range(14)]
            for gi in by_type.get(idx, []):
                g = cv[gi]
                if not g.shape_quadrant():
                    continue
                nsa = g.stack["t"] == 0
                for si, sh in enumerate(SHAPES):
                    for qd in QUADS:
                        if _qmatch(sh.get(qd, EMPTY_Q), g.links, nsa):
                            a, b = QSIDES[qd]
                            shapes[si][qd][a] = g.links[a]
                            shapes[si][qd][b] = g.links[b]
                            stg[si][qd] = gi
            # populateJutInEastWest
            if shapes[8]["tr"]["l"] == 0:
                ne_bl, se_tl = cv[stg[1]["bl"]].links, cv[stg[2]["tl"]].links
                shapes[8]["tr"]["l"], shapes[8]["tr"]["b"] = ne_bl["l"], ne_bl["b"]
                shapes[8]["br"]["l"], shapes[8]["br"]["t"] = se_tl["l"], se_tl["t"]
            if shapes[9]["tl"]["r"] == 0:
                nw_br, sw_tr = cv[stg[0]["br"]].links, cv[stg[3]["tr"]].links
                shapes[9]["tl"]["r"], shapes[9]["tl"]["b"] = nw_br["r"], nw_br["b"]
                shapes[9]["bl"]["t"], shapes[9]["bl"]["r"] = sw_tr["t"], sw_tr["r"]
            # populateEmptyQuadrantLinks
            s = shapes
            s[0]["tl"]["r"] = s[0]["tr"]["l"]; s[0]["tl"]["b"] = s[0]["bl"]["t"]
            s[1]["tr"]["l"] = s[1]["tl"]["r"]; s[1]["tr"]["b"] = s[1]["br"]["t"]
            s[2]["br"]["l"] = s[2]["bl"]["r"]; s[2]["br"]["t"] = s[2]["tr"]["b"]
            s[3]["bl"]["t"] = s[3]["tl"]["b"]; s[3]["bl"]["r"] = s[3]["br"]["l"]
            s[4]["tl"]["b"] = s[4]["bl"]["t"]; s[4]["tl"]["r"] = s[4]["tl"]["b"]
            s[4]["tr"]["b"] = s[4]["br"]["t"]; s[4]["tr"]["l"] = s[4]["tr"]["b"]
            f = s[5]["tl"]["r"]
            s[5]["tr"]["l"] = s[5]["tr"]["b"] = s[5]["br"]["l"] = s[5]["br"]["t"] = f
            s[6]["br"]["t"] = s[6]["tr"]["b"]; s[6]["br"]["l"] = s[6]["br"]["t"]
            s[6]["bl"]["t"] = s[6]["tl"]["b"]; s[6]["bl"]["r"] = s[6]["bl"]["t"]
            f = s[7]["tr"]["l"]
            s[7]["tl"]["r"] = s[7]["tl"]["b"] = s[7]["bl"]["r"] = s[7]["bl"]["t"] = f
            # populateHardcodedLinkIds
            for si, sh in enumerate(SHAPES):
                for qd in QUADS:
                    lid = sh.get(qd, EMPTY_Q)["id"]
                    if lid >= TRBL_NW:
                        s[si][qd]["id"] = lid
            # populateLinkIdsToSolidBrushes
            outer = cv[stg[0]["tr"]].links["l"] if stg[0]["tr"] is not None else None
            inner = cv[stg[0]["br"]].links["r"] if stg[0]["br"] is not None else None
            for i in range(n_solid):
                bl, blid = links[i]["tl"]["r"], links[i]["tl"]["id"]
                if bl == outer:
                    for si, qd in ((0, "tl"), (1, "tr"), (2, "br"), (3, "bl"), (4, "tl"), (4, "tr"), (5, "tr"),
                                   (5, "br"), (7, "tl"), (7, "bl"), (6, "br"), (6, "bl")):
                        s[si][qd]["id"] = blid
                if bl == inner:
                    for si, qd in ((0, "br"), (1, "bl"), (2, "tl"), (3, "tr"), (8, "tr"), (8, "br"), (9, "tl"),
                                   (9, "bl"), (10, "br"), (10, "bl"), (11, "tl"), (11, "tr")):
                        s[si][qd]["id"] = blid
            links.extend(shapes)
        self.isom_links = links

    # --- IsomRect::getHash ---
    def rect_hash(self, rect):
        h = 0
        last = 0
        for v in rect:  # left, top, right, bottom
            v &= 0x7FFF
            k = v >> 4
            if k < len(self.isom_links):
                sl = self.isom_links[k]
                qd, d = EDGE[v & 0xE]
                e = sl[qd].get(d, 0)
                h = (h | e) << 6
                if sl["type"] and e > SOFT:
                    last = sl["type"]
        return h | last

    def tiles_from_isom(self, isom, width, height, seed=1):
        """isom: flat list of u16, 4 per rect, (width/2+1) x (height+1) rects. Returns (tiles, misses)."""
        rnd = random.Random(seed)
        iw = width // 2 + 1
        cv = self.groups
        tiles = [0] * (width * height)
        misses = 0
        self.last_misses = []
        for y in range(height):
            for x in range(width // 2):
                o = (y * iw + x) * 4
                cands = self.hash_to_groups.get(self.rect_hash(isom[o:o + 4]))
                if not cands:
                    misses += 1
                    self.last_misses.append((x, y))
                    continue
                g = cands[0]
                if y > 0:
                    above = tiles[(y - 1) * width + 2 * x] >> 4
                    if above < len(cv):
                        want = cv[above].stack["b"]
                        for c in cands:
                            if cv[c].stack["t"] == want:
                                g = c
                                break
                sub = self.random_subtile(g, rnd)
                if y > 0 and cv[g].stack["t"]:
                    above_t = tiles[(y - 1) * width + 2 * x]
                    if cv[above_t >> 4].stack["b"] == cv[g].stack["t"] and self.groups[g].mega[above_t & 15]:
                        sub = above_t & 15
                tiles[y * width + 2 * x] = 16 * g + sub
                tiles[y * width + 2 * x + 1] = 16 * (g + 1) + sub
        return tiles, misses

    def random_subtile(self, g, rnd):
        a, b = self.groups[g].mega, self.groups[g + 1].mega
        nz = [i for i in range(16) if a[i] and b[i]]
        if not nz:
            return 0
        # the first variants are the common ones; the rest are decorated and should be rare
        weights = [10 if i < 9 else 1 for i in nz]
        return rnd.choices(nz, weights)[0]

    def group_flags(self, g):
        return self.groups[g].flags


SHAPE_OF = {(0, 1, 1, 0): 0, (0, 0, 1, 1): 1, (1, 0, 0, 1): 2, (1, 1, 0, 0): 3, (0, 0, 1, 0): 4,
            (0, 0, 0, 1): 5, (1, 0, 0, 0): 6, (0, 1, 0, 0): 7, (1, 1, 1, 0): 8, (1, 0, 1, 1): 9,
            (0, 1, 1, 1): 10, (1, 1, 0, 1): 11, (1, 0, 1, 0): 12, (0, 1, 0, 1): 13}


def diamond_corners(i, j):
    """top, right, bottom, left corner points of diamond D(i,j); a point is named by the diamond it tops."""
    return (i, j), (i + 1, j + 1), (i, j + 2), (i - 1, j + 1)


def corner_tile(i, j):
    """tile-corner coordinates of corner point (i, j)."""
    return 2 * i, j - 1


def tile_kinds(m):
    """Per-tile terrain from a TileMap: 'H' high dirt, 'W' water, 'D' dirt."""
    K = {}
    for t in m.water:
        K[t] = "W"
    for s in (m.high_ground, m.cliffs, m.ramps):
        for t in s:
            K[t] = "H"
    return K


class Preview:
    """Draw tiles by walkability / height using the tileset's VF4 flags."""

    def __init__(self, ts, vf4_path):
        self.ts = ts
        self.vf = _read_bytes(vf4_path)

    def mini(self, tile):
        g, s = tile >> 4, tile & 15
        if g >= len(self.ts.groups):
            return (0,) * 16
        m = self.ts.groups[g].mega[s]
        return struct.unpack("<16H", self.vf[m * 32:m * 32 + 32])

    def walk_grid(self, tiles, W, H):
        """8x8-pixel walk grid: 0 = blocked, 1 low, 2 mid, 3 high (bytearray, row-major)."""
        import numpy as np
        cache = self.__dict__.setdefault("_levels", {})
        t = np.asarray(tiles, dtype=np.int64)
        uniq, inv = np.unique(t, return_inverse=True)
        for u in uniq.tolist():
            if u not in cache:
                cache[u] = [0 if not v & 1 else 3 if v & 4 else 2 if v & 2 else 1 for v in self.mini(u)]
        lut = np.array([cache[u] for u in uniq.tolist()], np.uint8)
        g = lut[inv.ravel()].reshape(H, W, 4, 4).transpose(0, 2, 1, 3).reshape(H * 4, W * 4)
        return bytearray(g.tobytes())

    def image(self, tiles, W, H, water_groups=(6, 7)):
        from PIL import Image
        G = self.walk_grid(tiles, W, H)
        img = Image.new("RGB", (W * 4, H * 4))
        px = img.load()
        col = {1: (96, 120, 64), 2: (150, 160, 105), 3: (200, 200, 160)}
        for y in range(H * 4):
            for x in range(W * 4):
                v = G[y * W * 4 + x]
                if v:
                    px[x, y] = col[v]
                else:
                    g = tiles[(y // 4) * W + x // 4] >> 4
                    px[x, y] = (30, 60, 120) if g in water_groups else (45, 30, 20)
        return img


def ramp_clusters(m):
    """Connected groups of the layout's ramp tiles -> list of (cx, cy, open sides)."""
    R = set(m.ramps)
    solid = m.high_ground | m.cliffs | R
    seen, out = set(), []
    for t in sorted(R):
        if t in seen:
            continue
        st, comp = [t], []
        seen.add(t)
        while st:
            a = st.pop()
            comp.append(a)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    b = (a[0] + dx, a[1] + dy)
                    if b in R and b not in seen:
                        seen.add(b)
                        st.append(b)
        cx = sum(p[0] for p in comp) / len(comp) + 0.5
        cy = sum(p[1] for p in comp) / len(comp) + 0.5
        sides = {n for n, (dx, dy) in (("W", (-1, 0)), ("E", (1, 0)), ("N", (0, -1)), ("S", (0, 1)))
                 if any((p[0] + dx, p[1] + dy) not in solid for p in comp)}
        out.append((cx, cy, sides))
    return out


def ramp_facing(sides, y=0.0, height=256):
    """Diagonal direction for a ramp. Ramps in an east/west wall turn toward the map edge
    they're nearer to, so the two halves of the map mirror each other and the bump the
    ramp needs grows away from the natural's choke."""
    ew = "W" if "W" in sides else "E" if "E" in sides else "W"
    if "N" in sides:
        ns = "N"
    elif "S" in sides:
        ns = "S"
    else:
        ns = "S" if y < height / 2 else "N"
    return ns + ew


def _edge_frame(facing, x, y, rx, ry):
    """a = position along the ramp's cliff edge, s = distance out to the low side (>0 = low)."""
    a = x - rx
    dy = y - ry
    slope = 0.5 if facing in ("SW", "NE") else -0.5       # SW/NE edges run down-right
    s = dy - slope * a
    if facing in ("NW", "NE"):
        s = -s
    return a, s


def carve_ramps(K, ramps, half_len=6, depth=6):
    """Cut a straight diagonal cliff edge through each ramp so a ramp doodad fits there."""
    for rx, ry, facing in ramps:
        for x in range(int(rx) - 16, int(rx) + 17):
            for y in range(int(ry) - 16, int(ry) + 17):
                a, s = _edge_frame(facing, x + 0.5, y + 0.5, rx, ry)
                if abs(a) > half_len:
                    continue
                if 0 < s <= depth:
                    K.pop((x, y), None)
                elif -depth <= s <= 0:
                    K[(x, y)] = "H"
    return K


class Doodads:
    def __init__(self, cv5_path, vf4_path):
        cv = _read_bytes(cv5_path)
        self.vf = _read_bytes(vf4_path)
        self.dd = {}
        for g in range(1024, len(cv) // 52):
            v = struct.unpack("<26H", cv[g * 52:g * 52 + 52])
            if v[0] != 1:
                continue
            d = self.dd.setdefault(v[6], {"w": v[7], "h": v[8], "groups": [],
                                          "flags": v[1], "overlay": v[2]})
            d["groups"].append(g)
        self.cv = cv

    def cells(self, k):
        d = self.dd[k]
        out = {}
        for r in range(d["h"]):
            g = d["groups"][r]
            mega = struct.unpack("<16H", self.cv[g * 52 + 20:g * 52 + 52])
            for c in range(d["w"]):
                if mega[c]:
                    out[(c, r)] = (g, c, mega[c])
        return out

    def levels(self, mega):
        f = struct.unpack("<16H", self.vf[mega * 32:mega * 32 + 32])
        return [0 if not v & 1 else 3 if v & 4 else 2 if v & 2 else 1 for v in f]

    def seam_score(self, k, G, GW, GH, x0, y0):
        L = {}
        for (c, r), (_, _, mg) in self.cells(k).items():
            for i, v in enumerate(self.levels(mg)):
                L[(c * 4 + i % 4, r * 4 + i // 4)] = v
        s = n = 0
        for (mx, my), v in L.items():
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = mx + dx, my + dy
                if (nx, ny) in L:
                    continue
                gx, gy = x0 * 4 + nx, y0 * 4 + ny
                if not (0 <= gx < GW and 0 <= gy < GH):
                    continue
                u = G[gy * GW + gx]
                n += 1
                if u == v:
                    s += 1
                elif u and v:
                    s -= 3
        return s / n if n else -9

    def place(self, k, mtxm, W, x0, y0):
        for (c, r), (g, sub, _) in self.cells(k).items():
            mtxm[(y0 + r) * W + x0 + c] = 16 * g + sub
        d = self.dd[k]
        return struct.pack("<HHHBB", k, x0 * 32 + d["w"] * 16, y0 * 32 + d["h"] * 16, 0, 0)


def _value_noise(W, H, cell, rnd):
    """Smooth random field over tiles, values roughly -1..1."""
    import numpy as np
    gw, gh = W // cell + 3, H // cell + 3
    g = np.array([[rnd.uniform(-1, 1) for _ in range(gw)] for _ in range(gh)])
    ys, xs = np.mgrid[0:H + 2, 0:W + 2] / cell
    x0, y0 = xs.astype(int), ys.astype(int)
    fx, fy = xs - x0, ys - y0
    sx, sy = fx * fx * (3 - 2 * fx), fy * fy * (3 - 2 * fy)
    a = g[y0, x0] * (1 - sx) + g[y0, x0 + 1] * sx
    b = g[y0 + 1, x0] * (1 - sx) + g[y0 + 1, x0 + 1] * sx
    return a * (1 - sy) + b * sy


def symmetric_noise(W, H, rnd, cells=(24, 11, 5), weights=(1.0, 0.5, 0.25)):
    """Layered noise that looks the same after a half turn (the layout's own symmetry)."""
    f = sum(w * _value_noise(W, H, c, rnd) for c, w in zip(cells, weights))
    f = (f + f[::-1, ::-1]) / 2
    return f / (f.std() + 1e-9) * 0.5


HALL_KINDS = ("start_location", "natural", "third", "centre", "expansion", "cliff_island", "corner",
              "fourth", "fifth")


def base_zones(m, margin=9):
    """Tiles around every town hall spot and its resources."""
    halls = [o for o in m.objects if o.kind in HALL_KINDS]
    z = set()
    for o in halls:
        for x in range(o.x - margin, o.x + 4 + margin):
            for y in range(o.y - margin, o.y + 3 + margin):
                z.add((x, y))
    return z


def mining_zones(m, pad=3, reach=14):
    """Every tile workers use to mine: for each mineral patch / geyser, the box spanning it
    and the town hall spot it belongs to, plus `pad` tiles all round. Nothing -- not even
    walkable ground detail -- may be placed here."""
    halls = [o for o in m.objects if o.kind in HALL_KINDS]
    z = set()
    for r in (o for o in m.objects if o.kind in ("mineral_field", "vespene_geyser")):
        rw, rh = r.size
        rcx, rcy = r.x + rw / 2, r.y + rh / 2
        hall = min(halls, key=lambda h: (h.x + 2 - rcx) ** 2 + (h.y + 1.5 - rcy) ** 2)
        if (hall.x + 2 - rcx) ** 2 + (hall.y + 1.5 - rcy) ** 2 > reach ** 2:
            continue
        x0, x1 = min(r.x, hall.x) - pad, max(r.x + rw, hall.x + 4) + pad
        y0, y1 = min(r.y, hall.y) - pad, max(r.y + rh, hall.y + 3) + pad
        for x in range(x0, x1):
            for y in range(y0, y1):
                z.add((x, y))
    return z


DECOR = {
    # ground type: (blocking doodads -- trees, rocks, statues; walkable detail doodads)
    2: ([75, 76, 77, 78, 79, 80, 81, 127, 128, 129, 130, 131, 132, 133, 134,
         82, 83, 85, 87, 89, 90, 91, 92, 120, 121, 124, 125, 146, 150, 151],
        [95, 96, 97, 98, 99, 100, 102, 104, 105, 106, 107, 108, 109, 113, 114, 116, 117, 118, 119]),
    3: ([25, 27, 28, 29, 30, 31, 57, 58, 59, 60, 23, 24, 55, 56],
        [32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 49, 50, 51, 53, 54]),
    8: ([180, 181, 182, 183, 185, 186, 187], []),
    10: ([248, 249, 250, 251, 253, 254, 255], []),
    11: ([200, 201, 202, 203, 204, 205, 207, 210, 211], [208]),
    12: ([226, 227, 228, 229, 230, 231, 233, 236, 237], [234]),
    # (164-173 are water details too, but their CV5 flags are 0 -- hidden doodads --
    #  and a map that lists them fails to load with hr=0x80070057)
    5: ([], [162, 163]),
}


def _components(G, GW, GH):
    """Label 4-connected walkable regions of a walk grid; 0 = blocked. Flat, indexable like G."""
    import numpy as np
    from scipy import ndimage
    a = np.frombuffer(bytes(G), np.uint8).reshape(GH, GW) > 0
    lab, _ = ndimage.label(a)
    return lab.ravel()


def _grid_graph(walk, eight=False):
    """Sparse graph of a boolean walk grid (H x W): an edge between neighbouring walkable
    cells, 4- or 8-connected. Node i is cell (i // W, i % W)."""
    import numpy as np
    import scipy.sparse as sp
    H, W = walk.shape
    idx = np.arange(H * W).reshape(H, W)
    rows, cols = [], []
    for dy, dx in [(0, 1), (1, 0)] + ([(1, 1), (1, -1)] if eight else []):
        sl_a = (slice(0, H - dy), slice(max(0, -dx), W - max(0, dx)))
        sl_b = (slice(dy, H), slice(max(0, dx), W - max(0, -dx)))
        both = walk[sl_a] & walk[sl_b]
        rows.append(idx[sl_a][both])
        cols.append(idx[sl_b][both])
    rows, cols = np.concatenate(rows), np.concatenate(cols)
    return sp.csr_matrix((np.ones(len(rows), np.int8), (rows, cols)), shape=(H * W, H * W))


def _clearance(blocked, W, H):
    """Tiles to the nearest blocked tile (8-way steps); map edges don't count."""
    from collections import deque
    INF = 10 ** 6
    d = [INF] * (W * H)
    q = deque()
    for i, b in enumerate(blocked):
        if b:
            d[i] = 0
            q.append(i)
    while q:
        a = q.popleft()
        x, y = a % W, a // W
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                nx, ny = x + dx, y + dy
                if 0 <= nx < W and 0 <= ny < H and d[ny * W + nx] > d[a] + 1:
                    d[ny * W + nx] = d[a] + 1
                    q.append(ny * W + nx)
    return d


def place_doodads(m, ts, dd, mtxm, tile, G, ramps, seed=11, density=1.0, log=print, table=None):
    """Scatter trees, rocks, ruins and ground detail. Returns (dd2 bytes, thg2 bytes, sprites).
    Anything that blocks movement only goes in wide-open ground (or ground units can't
    reach anyway), well away from bases, ramps and other blockers."""
    W, H = m.width, m.height
    GW = W * 4
    rnd = random.Random(seed)
    lab = _components(G, GW, H * 4)
    starts = [o for o in m.objects if o.kind == "start_location"]
    main = {lab[((o.y + 1) * 4 + 2) * GW + (o.x + 2) * 4] for o in starts} - {0}
    tile_walk = [0] * (W * H)
    tile_main = [False] * (W * H)
    for ty in range(H):
        for tx in range(W):
            c = 0
            for k in range(16):
                s = (ty * 4 + k // 4) * GW + tx * 4 + k % 4
                if G[s]:
                    c += 1
                    if lab[s] in main:
                        tile_main[ty * W + tx] = True
            tile_walk[ty * W + tx] = c
    clear = _clearance([w < 12 for w in tile_walk], W, H)
    mining = mining_zones(m)
    zones = base_zones(m, margin=8) | mining
    halls = base_zones(m, margin=3) | mining
    ramp_zone = set()
    for (_, _, x0, y0, _) in ramps:
        for x in range(x0 - 8, x0 + 14):
            for y in range(y0 - 8, y0 + 14):
                ramp_zone.add((x, y))
    walls = set()
    sizes = {"barracks": (4, 3), "depot": (2, 2)}
    for kind, wx, wy, _ in getattr(m, "walls", []):
        w, h = sizes.get(kind, (4, 3))
        for x in range(wx - 4, wx + w + 4):
            for y in range(wy - 4, wy + h + 4):
                walls.add((x, y))
    used = set()
    keep_out = set()                           # spacing between blocking doodads
    dd2, thg2, sprites = bytearray(), bytearray(), []
    counts = {"block": 0, "detail": 0}
    table = table if table is not None else DECOR      # {ground type: (blockers, details)}
    cells_of = {k: dd.cells(k) for ks in table.values() for lst in ks for k in lst
                if dd.dd[k]["flags"]}            # flags 0 = hidden doodad; maps listing one won't load
    decor = {g: ([k for k in b if k in cells_of], [k for k in d if k in cells_of])
             for g, (b, d) in table.items()}

    def fits(k, x0, y0, ground):
        for (c, r) in cells_of[k]:
            x, y = x0 + c, y0 + r
            if not (0 <= x < W and 0 <= y < H) or (x, y) in used or (x, y) in ramp_zone:
                return False
            g = tile[y * W + x] >> 4
            if ts.groups[g].type != ground or ts.groups[g].shape_quadrant() \
                    or max(ts.groups[g].links.values()) > 48:
                return False
        return True

    def put(k, x0, y0, kind):
        dd.place(k, mtxm, W, x0, y0)
        info = dd.dd[k]
        cx, cy = x0 * 32 + info["w"] * 16, y0 * 32 + info["h"] * 16
        dd2.extend(struct.pack("<HHHBB", k, cx, cy, 0, 0))
        if info["overlay"]:
            thg2.extend(struct.pack("<HHHBBH", info["overlay"], cx, cy, 0, 0, info["flags"]))
            sprites.append((cx, cy, min(info["w"], info["h"]) * 0.45))
        counts[kind] += 1
        for c, r in cells_of[k]:
            used.add((x0 + c, y0 + r))

    def blocker_ok(k, x0, y0, ground, on_main):
        fp = [(x0 + c, y0 + r) for c, r in cells_of[k]]
        if any(t in zones or t in walls or t in keep_out for t in fp):
            return False
        if on_main and any(not (0 <= tx < W and 0 <= ty < H) or clear[ty * W + tx] < 7 for tx, ty in fp):
            return False
        return fits(k, x0, y0, ground)

    # 1) groves: a few trees / rocks / ruins bunched together
    order = [(x, y) for y in range(H) for x in range(W)]
    rnd.shuffle(order)
    groves = 0
    for x0, y0 in order:
        g = tile[y0 * W + x0] >> 4
        ground = ts.groups[g].type
        if ground not in decor or not decor[ground][0] or (x0, y0) in keep_out:
            continue
        on_main = tile_main[y0 * W + x0]
        if on_main and (clear[y0 * W + x0] < 10 or rnd.random() > 0.035 * density):
            continue
        if not on_main and rnd.random() > 0.25 * density:
            continue
        blockers = decor[ground][0]
        size = rnd.randint(2, 5) if on_main else rnd.randint(3, 8)
        spread = 3 if on_main else 4
        grove = []
        for _ in range(size * 4):
            if len(grove) >= size:
                break
            k = rnd.choice(blockers)
            x = x0 + rnd.randint(-spread, spread)
            y = y0 + rnd.randint(-spread, spread)
            if blocker_ok(k, x, y, ground, on_main):
                put(k, x, y, "block")
                grove.append((k, x, y))
        if not grove:
            continue
        groves += 1
        gap = 9 if on_main else 3
        xs = [x for _, x, _ in grove]
        ys = [y for _, _, y in grove]
        for tx in range(min(xs) - gap, max(xs) + 3 + gap):
            for ty in range(min(ys) - gap, max(ys) + 3 + gap):
                keep_out.add((tx, ty))

    # 2) ground detail: cracks, pebbles, flowers, lily pads -- all walkable
    rnd.shuffle(order)
    for x0, y0 in order:
        g = tile[y0 * W + x0] >> 4
        ground = ts.groups[g].type
        if ground not in decor or not decor[ground][1]:
            continue
        if rnd.random() > (0.02 if ground == 5 else 0.06) * density:
            continue
        k = rnd.choice(decor[ground][1])
        fp = [(x0 + c, y0 + r) for c, r in cells_of[k]]
        if any(t in halls or t in walls for t in fp) or not fits(k, x0, y0, ground):
            continue
        put(k, x0, y0, "detail")
    log(f"  doodads: {groves} groves with {counts['block']} trees/rocks/ruins, {counts['detail']} ground details, "
        f"{len(sprites)} tree sprites")
    return bytes(dd2), bytes(thg2), sprites


# ============================================================================
# Terrain on any tileset: palettes, corner fields, organic edges  (bw_anyset.py)
# ============================================================================

BASE = {
    "badlands": ("Dirt", "High Dirt", "Water", None),
    "platform": ("Platform", "High Platform", "Space", None),
    "install": ("Substructure", "Floor", "Bottomless Pit", None),
    "ashworld": ("Dirt", "High Dirt", "Magma", None),
    "jungle": ("Dirt", "High Dirt", "Water", None),
    "desert": ("Dirt", "High Dirt", "Tar", None),
    "ice": ("Snow", "High Snow", "Water", "Dirt"),
    "twilight": ("Dirt", "High Dirt", "Water", None),
}


PRIMARY = {"badlands": "Grass", "platform": "Plating", "install": "Substructure Plating",
           "ashworld": "Shale", "jungle": "Jungle", "desert": "Sand Dunes", "ice": "Moguls",
           "twilight": "Crushed Rock"}


class Palette:
    def __init__(self, name, folder=FOLDER):
        self.name = name
        self.era = ERA[name]
        self.folder = folder
        self.cv5 = os.path.join(folder, f"{name}.cv5")
        self.vf4 = os.path.join(folder, f"{name}.vf4")
        self.ts, self.names, self.types, edges = load(name, folder)
        by_name = {v: k for k, v in self.names.items()}
        lo, hi, moat, shore = BASE[name]
        self.low, self.high, self.moat = by_name[lo], by_name[hi], by_name[moat]
        self.shore = by_name[shore] if shore else None
        self.solid = {i: self.types[i][0] for i in self.names}
        self.pair = {frozenset(k): (k[0], k[1], v) for k, v in edges.items()}
        self.vf = _read_bytes(self.vf4)
        self.info = {i: self._terrain_info(i) for i in self.names}
        self.edge_walk = {}
        for (o, n), base in edges.items():
            idx = [i for i, (iso, _) in self.types.items() if iso == base][0]
            c = self._level_counts(idx)
            tot = sum(c.values()) or 1
            self.edge_walk[frozenset((o, n))] = 1 - c[0] / tot
        self._patches()
        self.doodads = Doodads(self.cv5, self.vf4)
        self._classify_doodads()
        self.ramps = {}

    # -- terrain facts
    def _levels(self, mega):
        return [0 if not v & 1 else 3 if v & 4 else 2 if v & 2 else 1
                for v in struct.unpack("<16H", self.vf[mega * 32:mega * 32 + 32])]

    def _level_counts(self, ttype):
        c = collections.Counter()
        for g in range(0, min(1024, len(self.ts.groups)), 2):
            G = self.ts.groups[g]
            if G.type == ttype:
                for s in range(16):
                    if G.mega[s]:
                        c.update(self._levels(G.mega[s]))
        return c

    def _terrain_info(self, t):
        c = self._level_counts(t)
        tot = sum(c.values())
        walk = (1 - c[0] / tot) if tot else 0.0
        level = max((k for k in c if k), key=lambda k: c[k], default=0)
        build = any(not (self.ts.groups[g].flags & 0x80) for g in range(0, min(1024, len(self.ts.groups)), 2)
                    if self.ts.groups[g].type == t)
        return dict(walk=walk, level=level, build=build)

    def blend(self, a, b):
        p = frozenset((a, b))
        return p in self.pair and self.edge_walk.get(p, 0) > 0.995

    def _patches(self):
        """Patch terrains: walkable, same height, blending with no cliff."""
        self.patches = []                      # (terrain, parent, threshold, buildable)
        self.parent = {}
        for base in (self.low, self.high):
            kids = [t for t in self.names if t not in (self.low, self.high, self.moat, self.shore)
                    and self.blend(base, t) and self.info[t]["walk"] > 0.99]
            kids.sort(key=lambda t: (self.names[t] != PRIMARY.get(self.name), not self.info[t]["build"], t))
            for n, t in enumerate(kids):
                self.parent[t] = base
                thr = 0.25 if n == 0 else 0.55 if self.info[t]["build"] else 0.62
                self.patches.append((t, base, thr, self.info[t]["build"]))
                for g in self.names:             # patches inside patches (e.g. ruins in jungle)
                    if g not in self.parent and g not in (self.low, self.high, self.moat, self.shore) \
                            and g not in kids and self.blend(t, g) and self.info[g]["walk"] > 0.99:
                        self.parent[g] = t
                        self.patches.append((g, t, 0.55, self.info[g]["build"]))

    # -- doodads
    def _classify_doodads(self):
        vx = _read_bytes(os.path.join(self.folder, f"{self.name}.vx4ex"))
        minis = lambda m: [v >> 1 for v in struct.unpack("<16I", vx[m * 64:m * 64 + 64])]
        art = {}
        for t in self.names:
            s = set()
            for g in range(0, min(1024, len(self.ts.groups))):
                G = self.ts.groups[g]
                if G.type == t and max(G.links.values()) <= 48:
                    for mg in G.mega:
                        if mg:
                            s.update(minis(mg))
            art[t] = s
        self.decor = collections.defaultdict(lambda: ([], []))
        self.ramp_candidates = []
        lo_lv, hi_lv = self.info[self.low]["level"], self.info[self.high]["level"]
        for k, d in self.doodads.dd.items():
            if not d["flags"]:
                continue                                    # hidden doodad: maps won't load
            cells = self.doodads.cells(k)
            if not cells:
                continue
            lv = collections.Counter()
            mm = []
            for (_, _, mg) in cells.values():
                lv.update(self._levels(mg))
                mm += minis(mg)
            tot = sum(lv.values())
            walk = 1 - lv[0] / tot
            levels = {x for x in lv if x}
            if levels == {lo_lv, hi_lv} and 4 <= d["w"] <= 8 and 4 <= d["h"] <= 8 and walk >= 0.5:
                self.ramp_candidates.append(k)
                continue
            if len(levels) > 1 or d["w"] > 8 or d["h"] > 8:
                continue
            share = {t: sum(1 for x in mm if x in s) / len(mm) for t, s in art.items()}
            lvl = next(iter(levels)) if levels else 0
            fit = [t for t in share if share[t] >= 0.05 and self.info[t]["level"] == lvl
                   and (self.info[t]["walk"] > 0.5) == bool(levels)]
            if not fit:
                continue
            ground = max(fit, key=share.get)
            blockers, details = self.decor[ground]
            if walk >= 0.999 or (not levels and self.info[ground]["walk"] < 0.5):
                if d["w"] * d["h"] <= 16:
                    details.append(k)
            elif walk < 0.999:
                blockers.append(k)

    KNOWN_RAMPS = {"jungle": {"SW": 278, "SE": 277, "NW": 275, "NE": 274}}

    def _ground_like(self, ks, keep=0.5):
        """The ramp candidates whose colours are closest to plain low/high ground."""
        import numpy as np
        art = Art(self.name, self.folder)
        def colour(tiles):
            return np.mean([art.pal[art.megatile(t)].reshape(-1, 3).mean(0) for t in tiles], 0)
        ground = []
        for t in (self.low, self.high):
            for g in range(0, min(1024, len(self.ts.groups)), 2):
                G = self.ts.groups[g]
                if G.type == t and max(G.links.values()) <= 48 and G.mega[0]:
                    ground.append(16 * g)
                    break
        ref = colour(ground)
        dist = {k: np.linalg.norm(colour([16 * g + s for g, s, _ in self.doodads.cells(k).values()]) - ref)
                for k in ks}
        ranked = sorted(ks, key=dist.get)
        return ranked[:max(4, int(len(ranked) * keep))]

    def find_ramps(self, log=print):
        """Fit every ramp candidate onto a test plateau's diagonal cliffs. A candidate only
        counts if, once placed, ground units can walk from the low ground onto the top."""
        if self.name in self.KNOWN_RAMPS:
            self.ramps = dict(self.KNOWN_RAMPS[self.name])
            log(f"  {self.name}: ramps {self.ramps}")
            return self.ramps
        W = H = 96
        cx, cy, r = 48, 48, 22
        K = {(x, y): "H" for y in range(H) for x in range(W)
             if abs(x + 0.5 - cx) / 2 + abs(y + 0.5 - cy) <= r}
        C = corners(self, K, W, H)
        isom = build_isom(self, C, W, H)
        tiles, _ = self.ts.tiles_from_isom(isom, W, H)
        pv = Preview(self.ts, self.vf4)
        G = pv.walk_grid(tiles, W, H)
        # middle of each diagonal edge, and a low-ground point outside it
        # prefer ramp art that looks like the ground it joins (dirt ramps, not metal stairs)
        cands = self._ground_like(self.ramp_candidates)
        mids = {"SW": (26, 59, (16, 72)), "SE": (70, 59, (80, 72)), "NW": (26, 37, (16, 24)), "NE": (70, 37, (80, 24))}
        top = (cx, cy)
        for face, (mx, my, outside) in mids.items():
            scored = []
            for k in cands:
                w, h = self.doodads.dd[k]["w"], self.doodads.dd[k]["h"]
                best = None
                for x0 in range(mx - w // 2 - 4, mx - w // 2 + 5):
                    for y0 in range(my - h // 2 - 4, my - h // 2 + 5):
                        sc = self.doodads.seam_score(k, G, W * 4, H * 4, x0, y0)
                        if best is None or sc > best[0]:
                            best = (sc, x0, y0)
                scored.append((best[0], k, best[1], best[2]))
            scored.sort(reverse=True)
            for sc, k, x0, y0 in scored[:8]:
                if sc < 0.75:
                    break
                mt = list(tiles)
                self.doodads.place(k, mt, W, x0, y0)
                G2 = pv.walk_grid(mt, W, H)
                lab = _components(G2, W * 4, H * 4)
                at = lambda x, y: lab[(y * 4 + 2) * W * 4 + x * 4 + 2]
                if at(*top) and at(*top) == at(*outside):
                    self.ramps[face] = k
                    break
        log(f"  {self.name}: ramps {self.ramps}")
        return self.ramps


def diamond_ok(P, vals):
    k = set(vals)
    return len(k) == 1 or (len(k) == 2 and frozenset(k) in P.pair)


def diamond_value(P, vals):
    k = set(vals)
    if len(k) == 1:
        return P.solid[vals[0]]
    outer, inner, base = P.pair[frozenset(k)]
    return base + SHAPE_OF[tuple(1 if v == inner else 0 for v in vals)]


def build_isom(P, C, W, H):
    D = {}
    for i in range(0, W // 2 + 2):
        for j in range(0, H + 2):
            if (i + j) % 2 == 0:
                D[(i, j)] = diamond_value(P, [C.get(c, P.low) for c in diamond_corners(i, j)])
    iw = W // 2 + 1
    lowv = P.solid[P.low]
    out = []
    for y in range(H + 1):
        for x in range(iw):
            if (x + y) % 2 == 0:
                a, b = D.get((x, y), lowv), D.get((x + 1, y + 1), lowv)
                vals, fl = (a, a, b, b), (8, 10, 0, 2)
            else:
                a, b = D.get((x, y + 1), lowv), D.get((x + 1, y), lowv)
                vals, fl = (a, b, b, a), (4, 12, 14, 6)
            out.extend((v << 4) | f for v, f in zip(vals, fl))
    return out


def _all_diamonds(W, H):
    for i in range(-1, W // 2 + 2):
        for j in range(-1, H + 2):
            if (i + j) % 2 == 0:
                yield i, j


def corners(P, K, W, H, need=2):
    """Layout tiles ('H' high, 'W' moat, else low) -> corner terrain ids, made valid."""
    code = {"H": P.high, "W": P.moat}
    C = {}
    for i in range(-1, W // 2 + 3):
        for j in range(-1, H + 4):
            if (i + j) % 2:
                continue
            px, py = corner_tile(i, j)
            cnt = collections.Counter()
            for tx in (px - 1, px):
                for ty in (py - 1, py):
                    k = K.get((min(max(tx, 0), W - 1), min(max(ty, 0), H - 1)))
                    if k:
                        cnt[k] += 1
            C[(i, j)] = code["H"] if cnt["H"] >= need else code["W"] if cnt["W"] >= need else P.low
    # moat that needs a shore band: low corners touching the moat become shore
    for _ in range(50):
        if P.shore:
            for c, v in list(C.items()):
                if v == P.shore:
                    C[c] = P.low
            touch = set()
            for i, j in _all_diamonds(W, H):
                cs = diamond_corners(i, j)
                if any(C.get(c) == P.moat for c in cs):
                    touch.update(c for c in cs if C.get(c, P.low) == P.low)
            for c in touch:
                C[c] = P.shore
        bad = False
        for i, j in _all_diamonds(W, H):
            cs = diamond_corners(i, j)
            if diamond_ok(P, [C.get(c, P.low) for c in cs]):
                continue
            bad = True
            if P.shore:
                # keep the moat whole (it's what cuts the islands off): pull cliffs back instead
                for c in cs:
                    if C.get(c) == P.high:
                        C[c] = P.low
                continue
            for c in cs:
                if C.get(c) == P.moat:
                    C[c] = P.low
        if not bad:
            break
    return C


def decorate(P, Bc, m, ramps, seed=7):
    W, H = m.width, m.height
    import numpy as np
    rnd = random.Random(seed)
    noise = {t: symmetric_noise(W, H, rnd) for t, *_ in P.patches}
    island = np.zeros((H + 2, W + 2))
    for (x, y) in m.island:
        island[y, x] = 1
    zones = base_zones(m)
    near_ramp = {(x, y) for rx, ry, _ in ramps for x in range(int(rx) - 9, int(rx) + 10)
                 for y in range(int(ry) - 9, int(ry) + 10)}
    C = dict(Bc)

    def same(i, j, kind):
        return all(Bc.get((i + di, j + dj), P.low) == kind for di in (-1, 0, 1) for dj in (-2, -1, 0, 1, 2)
                   if (i + di + j + dj) % 2 == 0)

    first = {}
    for t, parent, thr, build in P.patches:
        first.setdefault(parent, t)
    for (i, j), k in Bc.items():
        px, py = corner_tile(i, j)
        if not (0 <= px <= W and 0 <= py <= H) or (px, py) in near_ramp:
            continue
        if k not in (P.low, P.high) or not same(i, j, k):
            continue
        x, y = px, py
        in_zone = (px, py) in zones
        for t, parent, thr, build in P.patches:
            if parent != k:
                continue
            v = noise[t][y, x] + (0.9 * island[y, x] if t == first.get(k) and k == P.low else 0)
            if v > thr and (build or not in_zone):
                C[(i, j)] = t
                # a patch inside this patch?
                for t2, p2, thr2, b2 in P.patches:
                    if p2 == t and noise[t2][y, x] > thr2 and v > thr + 0.35 and (b2 or not in_zone):
                        C[(i, j)] = t2
                        break
                break
    return settle(P, C, Bc, W, H)


def settle(P, C, Bc, W, H):
    changed = True
    while changed:
        changed = False
        for i, j in _all_diamonds(W, H):
            cs = diamond_corners(i, j)
            if diamond_ok(P, [C.get(c, P.low) for c in cs]):
                continue
            for c in cs:
                v = C.get(c, P.low)
                if v != Bc.get(c, P.low):
                    par = P.parent.get(v, Bc.get(c, P.low))
                    C[c] = par if P.parent.get(par) is not None or par == Bc.get(c, P.low) else Bc.get(c, P.low)
            if not diamond_ok(P, [C.get(c, P.low) for c in cs]):
                for c in cs:
                    C[c] = Bc.get(c, P.low)
            changed = True
    return C


def _raw_noise(W, H, cell, rnd):
    """Smooth random field, (H+2) x (W+2), values roughly -1..1."""
    return _value_noise(W, H, cell, rnd)


def organic(K, m, amount=7.0, seed=5, log=None):
    """Bend the layout's terrain outlines with a smooth displacement field, leaving
    bases, mining areas and ramps where they are. (bw_rmg swaps in a symmetric version.)"""
    import numpy as np
    W, H = m.width, m.height
    rnd = random.Random(seed)
    def raw():
        return _raw_noise(W, H, 26, rnd) + 0.5 * _raw_noise(W, H, 11, rnd) + 0.22 * _raw_noise(W, H, 5, rnd)
    gx, gy = raw(), raw()
    keep = set(base_zones(m, margin=4)) | mining_zones(m, pad=7) | getattr(m, "keep_extra", set())
    for rx, ry, _ in ramp_clusters(m):
        keep |= {(x, y) for x in range(int(rx) - 9, int(rx) + 10) for y in range(int(ry) - 9, int(ry) + 10)}
    blocked = [False] * (W * H)
    for (x, y) in keep:
        if 0 <= x < W and 0 <= y < H:
            blocked[y * W + x] = True
    dist = np.array(_clearance(blocked, W, H), dtype=float).reshape(H, W)
    fade = np.clip((dist - 1) / 5.0, 0, 1)
    mx = max(np.abs(gx).max(), np.abs(gy).max()) or 1
    out = {}
    for y in range(H):
        for x in range(W):
            f = fade[y, x] * amount / mx
            sx = min(max(int(round(x + f * gx[y, x])), 0), W - 1)
            sy = min(max(int(round(y + f * gy[y, x])), 0), H - 1)
            k = K.get((sx, sy))
            if k:
                out[(x, y)] = k
    for t in keep:
        if t in K:
            out[t] = K[t]
        else:
            out.pop(t, None)
    return out


def generate(m, P, seed=1, decorate_map=True, log=print, organic_amount=0.0, ramp_face=None, bend=None):
    """organic_amount > 0 bends cliff and shore outlines by up to that many tiles (via
    organic(), or `bend` with the same signature); ramp_face(cx, cy, sides) -> "NE"/"NW"/"SE"/"SW"
    overrides ramp facing."""
    W, H = m.width, m.height
    ts = P.ts
    if not P.ramps:
        P.find_ramps(log=log)
    K = tile_kinds(m)
    if organic_amount:
        K = (bend or organic)(K, m, amount=organic_amount, seed=seed + 5, log=log)
    ramps = []
    for cx, cy, sides in ramp_clusters(m):
        face = ramp_face(cx, cy, sides) if ramp_face else ramp_facing(sides, cy, H)
        if face not in P.ramps:                     # try the other diagonals this tileset has
            alts = [f for f in (face[0] + ("E" if face[1] == "W" else "W"),
                                ("S" if face[0] == "N" else "N") + face[1]) if f in P.ramps]
            face = alts[0] if alts else None
        if face:
            ramps.append((cx, cy, face))
        else:
            log(f"  ! no ramp art for the ramp at ({cx:.0f},{cy:.0f})")
    carve_ramps(K, ramps)
    Bc = corners(P, K, W, H)
    C = decorate(P, Bc, m, ramps, seed=seed + 6) if decorate_map else dict(Bc)
    for _ in range(12):
        isom = build_isom(P, C, W, H)
        tiles, miss = ts.tiles_from_isom(isom, W, H, seed=seed)
        if not miss or C == Bc:
            break
        for x, y in ts.last_misses:
            for i in range(x - 2, x + 4):
                for j in range(y - 2, y + 4):
                    if (i, j) in C:
                        C[(i, j)] = Bc[(i, j)]
        C = settle(P, C, Bc, W, H)
    if miss:
        log(f"  ! {miss} tiles without art")
    pv = Preview(ts, P.vf4)
    G = pv.walk_grid(tiles, W, H)
    dd = P.doodads
    mtxm = list(tiles)
    dd2 = bytearray()
    placed = []
    for rx, ry, face in ramps:
        k = P.ramps[face]
        w, h = dd.dd[k]["w"], dd.dd[k]["h"]
        best = None
        for x0 in range(int(rx - w / 2) - 5, int(rx - w / 2) + 6):
            for y0 in range(int(ry - h / 2) - 5, int(ry - h / 2) + 6):
                if 0 <= x0 and 0 <= y0 and x0 + w <= W and y0 + h <= H:
                    sc = dd.seam_score(k, G, W * 4, H * 4, x0, y0)
                    if best is None or sc > best[0]:
                        best = (sc, x0, y0)
        sc, x0, y0 = best
        dd2 += dd.place(k, mtxm, W, x0, y0)
        placed.append((face, k, x0, y0, round(sc, 3)))
    plugged = plug_island_leaks(P, m, mtxm, tiles, log=log)
    thg2, sprites = b"", []
    if decorate_map:
        G2 = pv.walk_grid(mtxm, W, H)
        more, thg2, sprites = place_doodads(m, ts, dd, mtxm, tiles, G2, placed, seed=seed + 10, log=log,
                                            table={g: (list(b), list(d)) for g, (b, d) in P.decor.items()})
        dd2 += more
    return dict(mtxm=mtxm, tile=tiles, isom=isom, dd2=bytes(dd2), thg2=thg2, sprites=sprites,
                ramps=placed, era=P.era, ts=ts, preview=pv, corners=C, plugged=plugged)


def plug_pocket_leaks(P, m, r, rounds=40):
    """A natural walled partly by water: where water meets cliff the tileset leaves a strip
    of shore that ground units can walk along. With each natural's choke blocked, look for
    a walk path (anywhere on the map) from the natural to just outside its choke; fill its
    narrowest point near the water with a water tile, and repeat until the pocket is
    sealed. Returns the tiles filled."""
    import numpy as np
    from scipy import ndimage
    W, H = m.width, m.height
    GW, GH = W * 4, H * 4
    pv, mtxm, tiles = r["preview"], r["mtxm"], r["tile"]
    moat_g = next(g for g in range(0, 1024, 2) if P.ts.groups[g].type == P.moat
                  and max(P.ts.groups[g].links.values()) <= 48)
    sub = next((i for i in range(16) if P.ts.groups[moat_g].mega[i] and P.ts.groups[moat_g + 1].mega[i]), 0)
    near_water = {(x + dx, y + dy) for x, y in m.water for dx in range(-3, 4) for dy in range(-3, 4)}
    full = np.frombuffer(bytes(pv.walk_grid(mtxm, W, H)), np.uint8).reshape(GH, GW) > 0
    yy, xx = np.mgrid[0:GH, 0:GW]
    EIGHT = np.ones((3, 3), int)
    filled = []

    def room(t):
        return sum(1 for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                   if 0 <= t[0] + dx < W and 0 <= t[1] + dy < H
                   and all(v & 1 for v in pv.mini(mtxm[(t[1] + dy) * W + t[0] + dx])))

    for owner, (cgx, cgy), (ox, oy) in getattr(m, "chokes", []):
        nat = next(o for o in m.objects if o.kind == "natural" and o.owner == owner)
        choke = np.hypot((xx + 0.5) / 4 - cgx, (yy + 0.5) / 4 - cgy) <= 5.0     # counts as closed
        for _ in range(rounds):
            G = full & ~choke

            def cell_near(tx, ty):
                for rr in range(0, 40):
                    ys, xs = np.nonzero(G[max(0, int(ty * 4) - rr):int(ty * 4) + rr + 1,
                                          max(0, int(tx * 4) - rr):int(tx * 4) + rr + 1])
                    if len(ys):
                        return ys[0] + max(0, int(ty * 4) - rr), xs[0] + max(0, int(tx * 4) - rr)
                return None
            src, dst = cell_near(nat.x + 2, nat.y + 1.5), cell_near(cgx + ox * 9, cgy + oy * 9)
            if src is None or dst is None:
                break
            lab, _ = ndimage.label(G, structure=EIGHT)
            if lab[src] != lab[dst]:
                break                                   # sealed
            # shortest walk from the natural to outside the choke (within its region only)
            from scipy.sparse.csgraph import dijkstra
            s0, d0 = src[0] * GW + src[1], dst[0] * GW + dst[1]
            _, pred = dijkstra(_grid_graph(lab == lab[src], eight=True), directed=False, unweighted=True,
                               indices=s0, return_predecessors=True)
            path, a = [], d0
            while a >= 0:
                path.append((a % GW // 4, a // GW // 4))
                a = pred[a]
            cand = [t for t in dict.fromkeys(path) if t in near_water and t not in m._used
                    and math.hypot(t[0] + 0.5 - cgx, t[1] + 0.5 - cgy) > 5.5]
            if not cand:
                break
            tx, ty = min(cand, key=room)            # one tile at a time keeps the patch small
            mtxm[ty * W + tx] = tiles[ty * W + tx] = 16 * (moat_g + (tx & 1)) + sub
            filled.append((tx, ty))
            near_water |= {(tx + dx, ty + dy) for dx in range(-3, 4) for dy in range(-3, 4)}
            f = pv.mini(mtxm[ty * W + tx])
            for k in range(16):
                full[ty * 4 + k // 4, tx * 4 + k % 4] = bool(f[k] & 1)
    return filled


def plug_island_leaks(P, m, mtxm, tiles, log=print, rounds=40):
    """Where the tileset needs a shore band between moat and cliffs (Ice: water -> dirt ->
    snow -> high snow), a cliff that runs into the moat leaves a 1-2 tile walkable gap.
    Find any ground path off an island and fill its narrowest point with moat tiles."""
    W, H = m.width, m.height
    GW = W * 4
    pv = Preview(P.ts, P.vf4)
    moat_g = next(g for g in range(0, 1024, 2) if P.ts.groups[g].type == P.moat
                  and max(P.ts.groups[g].links.values()) <= 48)
    sub = next((i for i in range(16) if P.ts.groups[moat_g].mega[i] and P.ts.groups[moat_g + 1].mega[i]), 0)
    starts = [o for o in m.objects if o.kind == "start_location"]
    islands = [o for o in m.objects if o.kind in ("expansion", "cliff_island")]
    plugged = []

    def fill(tx, ty):
        v = 16 * (moat_g + (tx & 1)) + sub
        mtxm[ty * W + tx] = v
        tiles[ty * W + tx] = v
        plugged.append((tx, ty))

    if P.shore:
        # where the layout's cliffs ran into the moat, the cliffs had to step back; anything
        # the layout meant to be blocked there that's now walkable becomes moat
        blocked = m.water | m.cliffs
        for (tx, ty) in blocked:
            if (tx, ty) in m._used or not (0 <= tx < W and 0 <= ty < H):
                continue
            if not any((tx + dx, ty + dy) in m.water for dx in range(-4, 5) for dy in range(-4, 5)):
                continue
            if any(v & 1 for v in pv.mini(mtxm[ty * W + tx])):
                fill(tx, ty)
    for _ in range(rounds):
        G = pv.walk_grid(mtxm, W, H)
        lab = _components(G, GW, H * 4)
        def comp(o):
            for rr in range(12):
                for dx in range(-rr, rr + 1):
                    for dy in range(-rr, rr + 1):
                        v = lab[((o.y + 1) * 4 + dy) * GW + (o.x + 2) * 4 + dx]
                        if v:
                            return v
            return 0
        main = {comp(o) for o in starts}
        leak = [o for o in islands if comp(o) in main]
        if not leak:
            break
        o = leak[0]
        # shortest walk path island -> main, then the path tile with the least room around it
        src = next(((o.y + 1) * 4 + dy) * GW + (o.x + 2) * 4 + dx for dy in range(-8, 9) for dx in range(-8, 9)
                   if lab[((o.y + 1) * 4 + dy) * GW + (o.x + 2) * 4 + dx] in main)
        par = {src: None}
        q = collections.deque([src])
        goal = None
        while q:
            a = q.popleft()
            t = ((a % GW) // 4, (a // GW) // 4)
            if t in m.high_ground or (abs(t[0] - o.x) > 60 or abs(t[1] - o.y) > 60):
                goal = a
                break
            x = a % GW
            for b in (a - 1 if x else -1, a + 1 if x < GW - 1 else -1, a - GW, a + GW):
                if 0 <= b < len(G) and G[b] and b not in par:
                    par[b] = a
                    q.append(b)
        path = []
        a = goal
        while a is not None:
            path.append(((a % GW) // 4, (a // GW) // 4))
            a = par[a]
        def room(t):
            x, y = t
            return sum(1 for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                       if 0 <= x + dx < W and 0 <= y + dy < H and
                       all(v & 1 for v in pv.mini(mtxm[(y + dy) * W + x + dx])))
        near_water = lambda t: any((t[0] + dx, t[1] + dy) in m.water for dx in range(-3, 4) for dy in range(-3, 4))
        cand = [t for t in dict.fromkeys(path) if t not in m.island and t not in m.high_ground and near_water(t)]
        if not cand:
            break
        x, y = min(cand, key=room)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                tx, ty = x + dx, y + dy
                if 0 <= tx < W and 0 <= ty < H and (tx, ty) not in m._used:
                    fill(tx, ty)
    if plugged:
        log(f"  plugged {len(set(plugged))} tiles where cliffs meet the moat")
    return plugged


# ============================================================================
# Random map generator: layout, wall-off search, checks  (bw_rmg.py)
# ============================================================================

SIZE = {2: 128, 3: 192, 4: 192, 5: 192, 6: 256, 7: 256, 8: 256}


def worm(cx, cy, length, angle, bend, thick, phase):
    """A curved, tapering ridge: tiles near a bent centre line through (cx, cy)."""
    ca, sa = math.cos(angle), math.sin(angle)
    pts = []
    for i in range(41):
        t = -1 + i / 20
        u = t * length
        v = bend * (t * t - 0.33) + 1.2 * math.sin(2.5 * t + phase)
        w = thick * (1 - 0.45 * t * t)
        pts.append((cx + u * ca - v * sa, cy + u * sa + v * ca, w))
    out = set()
    for x0, y0, w in pts:
        r = int(w) + 1
        for y in range(int(y0) - r, int(y0) + r + 1):
            for x in range(int(x0) - r, int(x0) + r + 1):
                if (x + 0.5 - x0) ** 2 + (y + 0.5 - y0) ** 2 <= w * w:
                    out.add((x, y))
    return out


NATURAL_WALLS = ["cliff", "lake", "lake", "moat"]   # natural pocket walls, rolled per map (weights by repeats)
NATURAL_WALL = None                                  # force one of them (--natural-wall)
EDGE_GAP = {"corners": 21, "sides": 24}


NEIGHBOURS = 3


SNAP_CHOKES = False


def base_pairs(m, k=NEIGHBOURS):
    """Pairs of town-hall spots: every base with its k nearest other bases."""
    halls = [o for o in m.objects if o.kind in HALL_KINDS]
    c = lambda o: (o.x + 2, o.y + 1.5)
    pairs = set()
    for i, a in enumerate(halls):
        near = sorted((math.dist(c(a), c(b)), j) for j, b in enumerate(halls) if j != i)[:k]
        for _, j in near:
            pairs.add((min(i, j), max(i, j)))
    return [(halls[i], halls[j]) for i, j in sorted(pairs)]


def _segment(a, b, step=0.5):
    (x0, y0), (x1, y1) = (a.x + 2, a.y + 1.5), (b.x + 2, b.y + 1.5)
    n = max(1, int(math.dist((x0, y0), (x1, y1)) / step))
    return [(x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n) for i in range(n + 1)]


def through_choke(m, a, b):
    """A natural's walled choke is itself the obstacle on a line that passes through it."""
    for _, (cx, cy), _ in getattr(m, "chokes", []):
        for x, y in _segment(a, b, step=1.0):
            if math.hypot(x - cx, y - cy) <= 4.5:
                return True
    return False


def layout_blocked(m, a, b):
    """Does the straight line between two bases cross a plateau, cliff or moat in the layout?"""
    if through_choke(m, a, b):
        return True
    rough = m.cliffs | m.water | m.high_ground
    own = {t for o in (a, b) for t in o.tiles()}
    return any((int(x), int(y)) in rough and (int(x), int(y)) not in own for x, y in _segment(a, b))


def terrain_blocked(m, tiles, pv, a, b):
    """Same test on the finished terrain: the line must pass over ground units can't walk
    (cliff faces, water/tar/space/magma/pits) or over ground at another height."""
    if through_choke(m, a, b):
        return True
    W = m.width
    def level(px, py):
        f = pv.mini(tiles[int(py // 32) * W + int(px // 32)])
        v = f[int((py % 32) // 8) * 4 + int((px % 32) // 8)]
        return 0 if not v & 1 else 2 if v & 2 else 1
    la = level((a.x + 2) * 32, (a.y + 1.5) * 32)
    lb = level((b.x + 2) * 32, (b.y + 1.5) * 32)
    run = 0
    for x, y in _segment(a, b, step=0.25):
        lv = level(x * 32, y * 32)
        if lv == 0:
            run += 1
            if run >= 3:                        # at least ~1 tile of solid blocking terrain
                return True
        else:
            run = 0
            if lv not in (la, lb):              # crossed a plateau (or a dip) neither base is on
                return True
    return False


class Reject(Exception):
    pass


def blob(cx, cy, a, b, angle, wob, phase, W, H):
    """Tiles of a wobbly ellipse centred at (cx, cy) with semi-axes a, b, turned by angle."""
    ca, sa = math.cos(angle), math.sin(angle)
    r = int(max(a, b) * (1 + abs(wob)) + 2)
    out = set()
    for y in range(int(cy) - r, int(cy) + r + 1):
        for x in range(int(cx) - r, int(cx) + r + 1):
            dx, dy = x + 0.5 - cx, y + 0.5 - cy
            u, v = dx * ca + dy * sa, -dx * sa + dy * ca
            phi = math.atan2(v / b, u / a)
            lim = 1 + wob * (0.45 * math.sin(2 * phi + phase[0]) + 0.4 * math.sin(3 * phi + phase[1])
                             + 0.25 * math.sin(5 * phi + phase[0] * 1.7) + 0.15 * math.sin(7 * phi + phase[1] * 2.3))
            if (u / a) ** 2 + (v / b) ** 2 <= lim * lim:
                out.add((x, y))
    return out


def _hall_gap(px, py, w, h):
    """Whole tiles between a w x h rect at (px, py) and a 4x3 hall at (0, 0)."""
    return max(max(-(px + w), px - 4, 0), max(-(py + h), py - 3, 0))


# where a mineral patch (2x1) or geyser (4x2) can sit exactly 3 tiles from a hall, relative
# to the hall's top-left tile, in the order ring_line has always tried them
_RING_OFFSETS = [(dx, dy) for dx in range(-6, 9) for dy in range(-5, 8) if _hall_gap(dx, dy, 2, 1) == 3]
_GEYSER_OFFSETS = [(dx, dy) for dx in range(-8, 9) for dy in range(-6, 8) if _hall_gap(dx, dy, 4, 2) == 3]


class Builder:
    def rng(self, stage):
        """This map's own random stream for one stage (see stream())."""
        return random.Random(stream(self.n, self.seed, stage))

    def __init__(self, n, seed, expansions=0):
        self.n, self.seed = n, seed
        self.expansions = expansions                # extra rings of bases: 0, 1 (4ths) or 2 (4ths + 5ths)
        self.rnd = self.rng("layout")
        self.W = self.H = 256 if expansions and n == 5 else SIZE[n]   # 5 bases each need the room
        with contextlib.redirect_stdout(io.StringIO()):
            self.m = TileMap(self.W, self.H)
        self.cx, self.cy = self.W / 2, self.H / 2
        self.theta0 = self.rnd.uniform(0, 2 * math.pi)
        # 2 and 4 players: mains in the corners; 8 players: two mains on each side
        self.layout = "corners" if n in (2, 4) else "sides" if n == 8 else "ring"
        if self.layout == "corners":
            self.theta0 = math.pi / 4 if n == 4 else self.rnd.choice([math.pi / 4, 3 * math.pi / 4])
        elif self.layout == "sides":
            self.theta0 = math.pi / 8
        self.reserved = set()                   # ground features must stay off
        self.corridors = set()                  # walking lanes (main -> natural -> middle)
        self.style = {}

    # -- helpers
    def ang(self, k, extra=0.0):
        return self.theta0 + 2 * math.pi * k / self.n + extra

    def polar(self, k, r, extra=0.0):
        a = self.ang(k, extra)
        return self.cx + r * math.cos(a), self.cy + r * math.sin(a)

    def on_map(self, tiles, margin=1):
        return all(margin <= x < self.W - margin and margin <= y < self.H - margin for x, y in tiles)

    def free(self, tiles):
        m = self.m
        return not (tiles & self.reserved or tiles & m._used.keys() or tiles & m.high_ground
                    or tiles & m.cliffs or tiles & m.ramps or tiles & m.water or tiles & m.island)

    def grow_round(self, tiles, r):
        """Like grow, but a round brush (euclidean radius r) so corners don't bulge."""
        offs = [(dx, dy) for dx in range(-int(r), int(r) + 1) for dy in range(-int(r), int(r) + 1)
                if dx * dx + dy * dy <= r * r]
        return {(x + dx, y + dy) for x, y in tiles for dx, dy in offs}

    def grow(self, tiles, r):
        return {(x + dx, y + dy) for x, y in tiles for dx in range(-r, r + 1) for dy in range(-r, r + 1)}

    def reserve_line(self, p, q, width, lane=False):
        (x0, y0), (x1, y1) = p, q
        n = int(math.hypot(x1 - x0, y1 - y0)) + 1
        for i in range(n + 1):
            x, y = x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n
            for dx in range(-width, width + 1):
                for dy in range(-width, width + 1):
                    self.reserved.add((int(x) + dx, int(y) + dy))
                    if lane:
                        self.corridors.add((int(x) + dx, int(y) + dy))

    @staticmethod
    def facing_out(vx, vy):
        if abs(vx) > abs(vy):
            return "right" if vx > 0 else "left"
        return "down" if vy > 0 else "up"

    # -- resources -------------------------------------------------------------
    @staticmethod
    def _gap(hx, hy, px, py, w, h):
        """Whole tiles between a resource rect and the 4x3 hall at (hx, hy)."""
        return max(max(hx - (px + w), px - (hx + 4), 0), max(hy - (py + h), py - (hy + 3), 0))

    @staticmethod
    def _touch(a, b):
        """Rects (x, y, w, h) touching along an edge or at a corner, without overlapping."""
        ax, ay, aw, ah = a
        bx, by, bw, bh = b
        gx = max(bx - (ax + aw), ax - (bx + bw))
        gy = max(by - (ay + ah), ay - (by + bh))
        return max(gx, gy) == 0 and not (gx < 0 and gy < 0)

    def ring_line(self, hx, hy, theta, k):
        """A mineral line wrapped round the hall exactly 3 tiles out (the closest the game
        allows), centred on direction theta, every patch touching the next; the geyser
        closes one end of the line. Returns (patch rects, geyser rect)."""
        c = (hx + 2, hy + 1.5)
        ring = [(hx + dx, hy + dy, 2, 1) for dx, dy in _RING_OFFSETS]
        ang = lambda r: math.atan2(r[1] + r[3] / 2 - c[1], r[0] + r[2] / 2 - c[0])
        diff = lambda a1, a2: (a1 - a2 + math.pi) % (2 * math.pi) - math.pi
        start = min(ring, key=lambda r: abs(diff(ang(r), theta)))
        line = [start]
        ends = {+1: start, -1: start}
        side = 1
        while len(line) < k:
            end = ends[side]
            cands = [r for r in ring if r not in line and self._touch(r, end)
                     and not any(self._overlap(r, q) for q in line)
                     and side * diff(ang(r), ang(end)) > 0]
            if not cands:
                side = -side
                if not [r for r in ring if r not in line and self._touch(r, ends[side])
                        and not any(self._overlap(r, q) for q in line)
                        and side * diff(ang(r), ang(ends[side])) > 0]:
                    raise Reject("mineral line won't fit")
                continue
            nxt = max(cands, key=lambda r: side * diff(ang(r), ang(end)))
            line.append(nxt)
            ends[side] = nxt
            side = -side
        # geyser (4x2) at whichever end has room, also 3 tiles from the hall
        for e in (ends[+1], ends[-1]):
            sgn = +1 if e is ends[+1] else -1
            opts = [(hx + dx, hy + dy, 4, 2) for dx, dy in _GEYSER_OFFSETS]
            opts = [g for g in opts if not any(self._overlap(g, q) for q in line)
                    and (self._touch(g, e) or self._gap_rr(g, e) <= 1)
                    and sgn * diff(ang(g), ang(e)) > 0]
            if opts:
                return line, min(opts, key=lambda g: self._gap_rr(g, e) * 10 + abs(diff(ang(g), ang(e))))
        raise Reject("no room for the geyser")

    @staticmethod
    def _overlap(a, b):
        return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]

    @staticmethod
    def _gap_rr(a, b):
        return max(max(b[0] - (a[0] + a[2]), a[0] - (b[0] + b[2]), 0), max(b[1] - (a[1] + a[3]), a[1] - (b[1] + b[3]), 0))

    def behind(self, hx, hy, rects, s0, s1):
        """Tiles straight out behind the resources (away from the hall), s0..s1 tiles past them."""
        c = (hx + 2, hy + 1.5)
        out = set()
        for (px, py, w, h) in rects:
            for tx in range(px, px + w):
                for ty in range(py, py + h):
                    dx, dy = tx + 0.5 - c[0], ty + 0.5 - c[1]
                    n = math.hypot(dx, dy) or 1
                    ux, uy = dx / n, dy / n
                    s = s0
                    while s <= s1:
                        out.add((int(math.floor(tx + 0.5 + ux * s)), int(math.floor(ty + 0.5 + uy * s))))
                        s += 0.5
        return out

    def rough(self):
        m = self.m
        return m.cliffs | m.water | m.high_ground | m.ramps

    def cover(self, hx, hy, rects, rough=None):
        """Share of resources with something units can't cross (cliff, plateau edge,
        moat, map edge) close behind them -- 1 to 5 tiles out."""
        rough = self.cliffs_and_water() if rough is None else rough
        ok = 0
        for r in rects:
            t = self.behind(hx, hy, [r], 1, 7)
            if any(not (0 <= x < self.W and 0 <= y < self.H) or (x, y) in rough for x, y in t):
                ok += 1
        return ok / len(rects)

    def cliffs_and_water(self):
        return self.m.cliffs | self.m.water

    def base_arc(self, cx, cy, owner, kind, k, theta):
        hx, hy = int(round(cx - 2)), int(round(cy - 1.5))
        line, gey = self.ring_line(hx, hy, theta, k)
        m = self.m
        hall = m.place(kind, hx, hy, owner)
        for (px, py, _, _) in line:
            m.place("mineral_field", px, py, owner)
        m.place("vespene_geyser", gey[0], gey[1], owner)
        return hall, line + [gey]

    def lay_base(self, cx, cy, owner, kind, k, theta):
        """Hall + resources, or Reject if they'd land on terrain or off the map."""
        hx, hy = int(round(cx - 2)), int(round(cy - 1.5))
        line, gey = self.ring_line(hx, hy, theta, k)
        rects = line + [gey, (hx, hy, 4, 3)]
        tiles = {(x, y) for (px, py, w, h) in rects for x in range(px, px + w) for y in range(py, py + h)}
        if not self.on_map(tiles, 1) or tiles & self.m._used.keys() or tiles & self.rough() \
                or (kind != "natural" and tiles & self.corridors):
            raise Reject(f"{kind} at ({hx},{hy}) doesn't fit")
        return self.base_arc(cx, cy, owner, kind, k, theta)

    def pick_theta(self, cx, cy, k, avoid=None, prefer=None, copies=None):
        """Direction for a base's mineral line: the one with the most terrain already behind
        it (cliffs, moat, map edge), steering clear of `avoid` (e.g. the ramp). With
        `copies` (list of (cx, cy, avoid) for every player's copy, turned by 2*pi*k/n),
        the direction must work for all of them."""
        if copies is None:
            copies = [(cx, cy, avoid)]
        rough_now, cw_now = self.rough(), self.cliffs_and_water()   # fixed while we search
        best = None
        for i in range(24):
            th0 = 2 * math.pi * i / 24
            total, ok = 0.0, True
            for kk, (qx, qy, av) in enumerate(copies):
                th = th0 + 2 * math.pi * kk / self.n if len(copies) > 1 else th0
                hx, hy = int(round(qx - 2)), int(round(qy - 1.5))
                try:
                    line, gey = self.ring_line(hx, hy, th, k)
                except Reject:
                    ok = False
                    break
                rects = line + [gey]
                tiles = {(x, y) for (px, py, w, h) in rects for x in range(px, px + w) for y in range(py, py + h)}
                if not self.on_map(tiles, 1) or tiles & self.m._used.keys() or \
                        self.grow_round(tiles, 3.0) & rough_now or tiles & self.corridors:
                    ok = False
                    break
                score = self.cover(hx, hy, rects, cw_now)
                if av is not None:
                    for pt in (av if isinstance(av, list) else [av]):
                        a = math.atan2(pt[1] - qy, pt[0] - qx)
                        score -= 0.6 * max(0.0, math.cos(th - a))
                        if math.cos(th - a) > 0.5:          # never put the line straight across a way in
                            ok = False
                if prefer is not None:
                    score += 0.25 * math.cos(th - (prefer + (2 * math.pi * kk / self.n if len(copies) > 1 else 0)))
                total += score
            if ok and (best is None or total > best[0]):
                best = (total, th0)
        if best is None:
            raise Reject("no direction fits a mineral line")
        return best[1]

    def back_up(self, hall, rects, style):
        """Put terrain right behind any resource that has nothing behind it: a low mesa
        (cliff) or a pond of the tileset's moat, one tile clear of the patches."""
        hx, hy = hall.x, hall.y
        rough = self.cliffs_and_water()
        need = []
        for r in rects:
            t = self.behind(hx, hy, [r], 1, 7)
            if not any(not (0 <= x < self.W and 0 <= y < self.H) or (x, y) in rough for x, y in t):
                need.append(r)
        if not need:
            return 0
        wall = self.behind(hx, hy, rects, 4, 8)
        wall = {(x, y) for x, y in wall if 0 <= x < self.W and 0 <= y < self.H}
        # fill pin-holes so the backing is one solid piece
        wall |= {(x, y) for x, y in self.grow(wall, 1) if sum((x + dx, y + dy) in wall
                 for dx in (-1, 0, 1) for dy in (-1, 0, 1)) >= 5}
        wall -= self.m._used.keys()
        keep_clear = self.grow_round({t for r in rects for t in self._rect_tiles(r)}, 3.5)
        wall -= keep_clear
        wall -= self.worker_area(hall, rects)
        wall -= self.corridors
        if style == "pond":
            wall -= self.grow(self.m.high_ground | self.m.cliffs | self.m.ramps, 2)
            wall -= self.grow_round({t for r in rects for t in self._rect_tiles(r)}, 4.2)   # shores spill ~2-3 tiles
            self.m.water |= wall
        else:
            wall -= self.m.high_ground | self.m.water | self.grow(self.m.water, 1)
            self.m.cliffs |= wall
        self.reserved |= self.grow(wall, 2)
        return len(wall)

    @staticmethod
    def _rect_tiles(r):
        px, py, w, h = r
        return {(x, y) for x in range(px, px + w) for y in range(py, py + h)}

    def worker_area(self, hall, rects):
        """Tiles workers cross: the box spanning the hall and each resource."""
        out = set()
        for (px, py, w, h) in rects:
            x0, x1 = min(px, hall.x), max(px + w, hall.x + 4)
            y0, y1 = min(py, hall.y), max(py + h, hall.y + 3)
            out |= {(x, y) for x in range(x0, x1) for y in range(y0, y1)}
        return out

    # -- stages
    def players(self):
        n, W = self.n, self.W
        rnd = self.rnd
        self.R = W / 2 * rnd.uniform(0.62, 0.70)
        self.style["main shape"] = "organic"
        self.main_r = rnd.choice([13, 14])
        side = rnd.choice([-1, 1])
        self.nat_turn = side * math.radians(rnd.uniform(55, 80))
        if self.layout == "corners":                # hall centres EDGE_GAP tiles from both edges
            self.R = (W / 2 - EDGE_GAP["corners"]) * math.sqrt(2)
            self.nat_turn *= 0.6                    # natural along the edge, not into it
        elif self.layout == "sides":
            self.R = (W / 2 - EDGE_GAP["sides"]) / math.cos(math.pi / 8)
        self.style["mains"] = self.layout
        self.nat_dist = self.main_r + rnd.uniform(15, 19)
        self.mains, self.nats, self.lines = [], [], {}
        spin = rnd.uniform(-0.5, 0.5)
        for k in range(n):
            mx, my = self.polar(k, self.R)
            inward = (self.cx - mx, self.cy - my)
            a = math.atan2(inward[1], inward[0]) + self.nat_turn
            nx, ny = mx + self.nat_dist * math.cos(a), my + self.nat_dist * math.sin(a)
            theta = math.atan2(my - ny, mx - nx) + spin          # mineral line faces away from the ramp
            try:
                main, rects = self.base_arc(mx, my, k + 1, "start_location", 8, theta)
            except ValueError as e:
                raise Reject(str(e))
            self.lines[id(main)] = rects
            self.mains.append((main, (mx, my)))
            self.nats.append((nx, ny))
        mphase = (rnd.random() * 6, rnd.random() * 6)
        mwob = rnd.uniform(0.18, 0.28)
        mturn = rnd.uniform(0, math.pi)
        for k in range(n):
            main, (mx, my) = self.mains[k]
            rects = self.lines[id(main)]
            r = self.main_r + 1
            t = blob(mx, my, r * 1.12, r * 0.95, self.ang(k, mturn), mwob, mphase, self.W, self.H)
            core = blob(mx, my, self.main_r + 3, self.main_r + 3, 0, 0, (0, 0), self.W, self.H)
            t |= core
            # the main's cliff edge runs right behind its mineral line: cut the plateau back
            # so there's 1-2 tiles of high ground, then the cliff, behind the patches
            t -= self.behind(main.x, main.y, rects, 4.5, 40)
            keep = self.worker_area(main, rects) | self.grow({q for r_ in rects for q in self._rect_tiles(r_)}, 1)
            t |= self.grow_round(keep, 3.2)  # 2 tiles of high ground, then the 2-tile cliff band
            nx, ny = self.nats[k]
            ramp_tiles = {(a, b) for a, b in t if self._on_ray(a, b, mx, my, nx, ny, 2.2)}
            band = self._edge_band(t, 2)
            self.m.ramps |= band & ramp_tiles
            self.m.cliffs |= band - ramp_tiles
            self.m.high_ground |= t - band
            # walking lane from the main to its natural (stops short of the natural's hall)
            self.reserve_line((mx, my), (mx + (nx - mx) * 0.7, my + (ny - my) * 0.7), 5, lane=True)
        for k in range(n):                       # any patch the plateau edge misses gets a cliff behind it
            main = self.mains[k][0]
            self.back_up(main, self.lines[id(main)], "mesa")
        # naturals: line direction picked once (most terrain behind it), then turned for each player
        def ways_in(k):
            nx_, ny_ = self.nats[k]
            mx_, my_ = self.mains[k][1]
            phi = self.choke_dir(nx_, ny_, mx_, my_)
            return [(mx_, my_), (nx_ + 10 * math.cos(phi), ny_ + 10 * math.sin(phi))]
        style = rnd.choice(["mesa", "pond"])
        nx0, ny0 = self.nats[0]
        if SNAP_CHOKES:      # chokes squared to the grid: each natural picks its own direction
            thetas = [self.pick_theta(self.nats[k][0], self.nats[k][1], 7, avoid=ways_in(k)) for k in range(n)]
        else:                # one direction, turned with each player
            th0 = self.pick_theta(nx0, ny0, 7, copies=[(self.nats[k][0], self.nats[k][1], ways_in(k))
                                                       for k in range(n)])
            thetas = [th0 + 2 * math.pi * k / n for k in range(n)]
        for k in range(n):
            nx, ny = self.nats[k]
            o, rects = self.lay_base(nx, ny, k + 1, "natural", 7, thetas[k])
            self.lines[id(o)] = rects
            self.reserve_line((nx, ny), (nx + (self.cx - nx) * 0.6, ny + (self.cy - ny) * 0.6), 4)
        for o in [o for o in self.m.objects if o.kind == "natural"]:
            self.back_up(o, self.lines[id(o)], style)
        self.natural_pockets()
        for o in self.m.objects:
            self.reserved |= self.grow(o.tiles(), 4)

    def choke_dir(self, Nx, Ny, mx, my):
        """The natural's choke faces the middle of the map, never back toward its main."""
        phi = math.atan2(self.cy - Ny, self.cx - Nx)
        back = math.atan2(my - Ny, mx - Nx)
        d = (phi - back + math.pi) % (2 * math.pi) - math.pi
        if abs(d) < math.radians(80):
            phi = back + math.copysign(math.radians(80), d if d else 1)
        # square the choke up with the tile grid (open to N, E, S or W), so the
        # Depot|Barracks|Depot line sits straight across it for every player
        best = None
        for ax in (0, math.pi / 2, math.pi, -math.pi / 2):
            dd = (ax - back + math.pi) % (2 * math.pi) - math.pi
            if abs(dd) < math.radians(70):
                continue
            score = math.cos(ax - phi)
            if best is None or score > best[0]:
                best = (score, ax)
        return phi if not SNAP_CHOKES else (best[1] if best else phi)

    def natural_pockets(self):
        """Rule: a natural sits in a pocket -- the main's plateau on one side and a wall
        wrapped round the rest -- with one choke facing the middle of the map, about
        7 tiles wide, so a Barracks and two Supply Depots can wall it off.
        The wall is rolled per map (the same for every player):
          cliff - a cliff ridge all the way round;
          lake  - a lake takes over the bigger free stretch of the wall, cliff elsewhere;
          moat  - water on every free stretch of the wall.
        Cliff always stays at the choke's lips, next to the main's plateau and right behind
        the mineral line (so the minerals keep something solid behind them).
        Water can't touch cliffs on most tilesets, so where the two meet there is a strip
        of shore; plug_pocket_leaks() closes those once the real tiles are laid."""
        rnd = self.rng("natural pockets")
        m = self.m
        srnd = self.rng("natural walls")
        wall = srnd.choice(NATURAL_WALLS)
        wall = NATURAL_WALL or wall                       # forced from the command line
        wet_from = math.radians(srnd.uniform(55, 65))     # where the water starts, off the choke direction
        lake_thick = srnd.uniform(3.0, 5.0)               # how far the water spreads out past the wall
        gap = rnd.choice([7, 8, 8, 9])
        Rn = 14
        wob = (rnd.uniform(0, 6.3), rnd.uniform(0, 6.3))
        nats = sorted((o for o in m.objects if o.kind == "natural"), key=lambda o: o.owner)
        ramp_list = ramp_clusters(m)
        m.chokes = []
        m.keep_extra = set()
        provisional = []
        base_gap = gap
        for o in nats:
            k = o.owner - 1
            gap = base_gap + getattr(self, "gap_adjust", {}).get(o.owner, 0)
            Nx, Ny = o.x + 2, o.y + 1.5
            mx, my = self.mains[k][1]
            dist = math.dist((mx, my), (Nx, Ny))
            ux, uy = (Nx - mx) / dist, (Ny - my) / dist
            foot = (mx + ux * (self.main_r + 5), my + uy * (self.main_r + 5))   # just below the ramp
            phi = self.choke_dir(Nx, Ny, mx, my)
            # a wobbly (not round) pocket; same wobble for every player, turned with them
            base_ang = math.atan2(Ny - self.cy, Nx - self.cx)
            def rad(x, y):
                a = math.atan2(y + 0.5 - Ny, x + 0.5 - Nx) - base_ang
                return Rn + 1.6 * math.sin(3 * a + wob[0]) + 0.9 * math.sin(5 * a + wob[1])
            region = {(x, y) for x in range(int(Nx - Rn - 5), int(Nx + Rn + 6))
                      for y in range(int(Ny - Rn - 5), int(Ny + Rn + 6))
                      if math.hypot(x + 0.5 - Nx, y + 0.5 - Ny) <= rad(x, y)}
            region |= {(x, y) for x in range(int(foot[0]) - 6, int(foot[0]) + 7)
                       for y in range(int(foot[1]) - 6, int(foot[1]) + 7)
                       if math.hypot(x + 0.5 - foot[0], y + 0.5 - foot[1]) <= 5.5}
            steps = int(math.dist(foot, (Nx, Ny))) + 1
            for i in range(steps + 1):
                px, py = foot[0] + (Nx - foot[0]) * i / steps, foot[1] + (Ny - foot[1]) * i / steps
                region |= {(int(px) + dx, int(py) + dy) for dx in range(-4, 5) for dy in range(-4, 5)}
            region |= set(self.lines.get(id(o)) and {q for r in self.lines[id(o)] for q in self._rect_tiles(r)} or ())
            # the main's ramp gets a straight diagonal cliff cut round it later; keep the
            # pocket wall clear of that cut so it isn't carved away
            for rcx, rcy, sides in ramp_list:
                if math.dist((rcx, rcy), (mx, my)) > self.main_r + 8:
                    continue
                face = self.ramp_face(rcx, rcy, sides)
                for x in range(int(rcx) - 12, int(rcx) + 13):
                    for y in range(int(rcy) - 12, int(rcy) + 13):
                        a_, s_ = _edge_frame(face, x + 0.5, y + 0.5, rcx, rcy)
                        if abs(a_) <= 8 and 0 < s_ <= 9:
                            region.add((x, y))
            ring = self.grow_round(region, 4.6) - region          # thick enough to render as solid cliff
            # cut the choke
            gx, gy = math.cos(phi), math.sin(phi)
            ring = {(x, y) for x, y in ring
                    if not ((x + 0.5 - Nx) * gx + (y + 0.5 - Ny) * gy > 0
                            and abs(-(x + 0.5 - Nx) * gy + (y + 0.5 - Ny) * gx) <= gap / 2)}
            ring = {t for t in ring if 0 <= t[0] < self.W and 0 <= t[1] < self.H}
            ring -= m.high_ground | m.cliffs | m.ramps                 # already blocking
            lake = set()
            if wall != "cliff":
                def rel(t, ref):
                    return (math.atan2(t[1] + 0.5 - Ny, t[0] + 0.5 - Nx) - ref + math.pi) % (2 * math.pi) - math.pi
                back = math.atan2(my - Ny, mx - Nx)
                res = [q for r_ in self.lines.get(id(o), []) for q in self._rect_tiles(r_)]
                mdir = math.atan2(sum(q[1] + 0.5 for q in res) / len(res) - Ny,
                                  sum(q[0] + 0.5 for q in res) / len(res) - Nx)
                # water only where the wall isn't doing another job: clear of the choke's
                # lips, the main's plateau and the cliff right behind the mineral line
                free = {t for t in ring if abs(rel(t, phi)) >= wet_from and abs(rel(t, back)) >= math.radians(50)
                        and abs(rel(t, mdir)) >= math.radians(28)}
                if wall == "lake":                  # the biggest free stretch only
                    parts, seen = [], set()
                    for t in free:
                        if t in seen:
                            continue
                        part, stack = set(), [t]
                        seen.add(t)
                        while stack:
                            x_, y_ = stack.pop()
                            part.add((x_, y_))
                            for d_ in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                                u = (x_ + d_[0], y_ + d_[1])
                                if u in free and u not in seen:
                                    seen.add(u)
                                    stack.append(u)
                        parts.append(part)
                    free = max(parts, key=len) if parts else set()
                wet = free
                ring -= wet
                lake = (self.grow_round(wet, lake_thick) | wet) - region
                lake -= self.grow(set(m._used), 4) | self.grow(m.high_ground | m.cliffs | m.ramps | ring, 2) | self.corridors
                lake = {t for t in lake if 1 <= t[0] < self.W - 1 and 1 <= t[1] < self.H - 1}
            m.water -= self.grow(ring, 2)                                # cliffs win over ponds (they can't touch)
            if ring & m._used.keys():
                raise Reject("natural pocket would cover a base")
            m.cliffs |= ring
            m.water |= lake
            self.reserved |= self.grow(lake, 2)
            m.keep_extra |= self.grow(lake, 3)
            self.reserved |= self.grow(ring, 2)
            m.keep_extra |= self.grow(ring, 3)            # the bend-the-edges pass leaves the pocket alone
            # where the choke is: centre of the gap, on the ring
            rr = rad(int(Nx + gx * Rn), int(Ny + gy * Rn))
            cxg, cyg = Nx + gx * (rr + 1.5), Ny + gy * (rr + 1.5)
            m.chokes.append((o.owner, (cxg, cyg), (gx, gy)))
            # keep the choke and the way out of it clear of other features
            for i in range(-4, 13):
                px, py = cxg + gx * i, cyg + gy * i
                for dx in range(-4, 5):
                    for dy in range(-4, 5):
                        self.corridors.add((int(px) + dx, int(py) + dy))
                        self.reserved.add((int(px) + dx, int(py) + dy))
            m.keep_extra |= {(x, y) for x in range(int(cxg) - 9, int(cxg) + 10)
                             for y in range(int(cyg) - 9, int(cyg) + 10)}
            # rough wall spot so decoration stays clear of the choke until the real wall is found
            provisional += [("barracks", int(cxg) - 2, int(cyg) - 1, o.owner),
                            ("depot", int(cxg) - 4, int(cyg) - 1, o.owner),
                            ("depot", int(cxg) + 2, int(cyg) - 1, o.owner)]
        m.walls = provisional
        self.style["natural choke"] = f"{base_gap} tiles"
        self.style["natural wall"] = wall

    def thirds(self):
        rnd = self.rnd
        off = math.pi / self.n
        nat_pts = self.nats + [c for _, c in self.mains]
        opts = [(self.R * f, off + d) for f in (0.5, 0.58, 0.66, 0.74, 0.82, 0.9, 1.0)
                for d in (0, -0.25 * off, 0.25 * off, -0.5 * off, 0.5 * off)]
        rnd.shuffle(opts)
        style = rnd.choice(["mesa", "pond"])
        made = None
        for r, off in opts:
            pts = [self.polar(k, r, off) for k in range(self.n)]
            if not (all(math.hypot(x - a, y - b) > 24 for x, y in pts for a, b in nat_pts) and
                    all(10 < x < self.W - 10 and 10 < y < self.H - 10 for x, y in pts)):
                continue
            # every copy's hall + line must fit (off the choke lanes, terrain, other bases)
            plan = []
            try:
                x0, y0 = pts[0]
                theta0 = self.pick_theta(x0, y0, 7, prefer=math.atan2(y0 - self.cy, x0 - self.cx),
                                         copies=[(x, y, None) for x, y in pts])
                for k, (x, y) in enumerate(pts):
                    hx, hy = int(round(x - 2)), int(round(y - 1.5))
                    if self._rect_tiles((hx, hy, 4, 3)) & (self.corridors | self.m._used.keys() | self.rough()):
                        raise Reject("third hall blocked")
                    plan.append((x, y, theta0 + 2 * math.pi * k / self.n))
            except Reject:
                continue
            made = []
            for x, y, th in plan:
                o, rects = self.lay_base(x, y, None, "third", 7, th)
                self.lines[id(o)] = rects
                made.append(o)
                self.reserve_line((x, y), (x + (self.cx - x) * 0.4, y + (self.cy - y) * 0.4), 3)
            break
        if made is None:
            raise Reject("no room for thirds")
        for o in made:
            self.back_up(o, self.lines[id(o)], style)
        for o in self.m.objects:
            self.reserved |= self.grow(o.tiles(), 4)
        self.style["thirds"] = f"{self.n} shared"

    def _base_fits(self, x, y, theta, k=7, near=24):
        """Would a hall at (x, y) with its line toward theta land clear of the map edge,
        other bases (and `near` tiles from their halls), terrain and walking lanes?"""
        hx, hy = int(round(x - 2)), int(round(y - 1.5))
        try:
            line, gey = self.ring_line(hx, hy, theta, k)
        except Reject:
            return False
        tiles = {q for r in line + [gey, (hx, hy, 4, 3)] for q in self._rect_tiles(r)}
        return (self.on_map(tiles, 2) and not tiles & self.m._used.keys()
                and not self.grow_round(tiles, 2.5) & self.rough() and not tiles & self.corridors
                and not tiles & self.reserved - self.grow(set(self.m._used), 4))

    def _open_lines(self, p, existing, new_pts, k=NEIGHBOURS):
        """How many of the straight lines from a planned hall at p to its k nearest halls
        (existing ones and the rest of its ring) cross no plateau, cliff or water yet."""
        class Spot:                                 # stands in for a hall not placed yet
            def __init__(self, x, y):
                self.x, self.y = int(round(x - 2)), int(round(y - 1.5))
            def tiles(self):
                return {(self.x + i, self.y + j) for i in range(4) for j in range(3)}
        me = Spot(*p)
        others = existing + [Spot(x, y) for x, y in new_pts[1:]]
        near = sorted(others, key=lambda o: math.dist((o.x, o.y), (me.x, me.y)))[:k]
        return sum(not layout_blocked(self.m, me, o) for o in near)

    def extra_bases(self):
        """--expansions: one or two more rings of bases (4ths, then 5ths), one per player,
        copied round the map like everything else. Each ring tries spots from just outside
        the centre out to past the mains, in every part of a player's slice, and takes the
        spot (of the first dozen that fit, 30 tiles - 24 with 8 players - from every other hall)
        whose lines to its nearest bases already cross the most terrain."""
        if not self.expansions:
            return
        rnd = self.rnd
        n = self.n
        made = []
        gap = 24 if n >= 8 else 30                  # tiles between town halls
        for kind in ("fourth", "fifth")[:self.expansions]:
            halls = [(o.x + 2, o.y + 1.5) for o in self.m.objects if o.kind in HALL_KINDS]
            opts = [(0.25 + 0.05 * i, j / 16) for i in range(25) for j in range(16)]
            rnd.shuffle(opts)
            style = rnd.choice(["mesa", "pond"])
            existing = [o for o in self.m.objects if o.kind in HALL_KINDS]
            cands = []
            for f, frac in opts:
                r, off = self.R * f, 2 * math.pi / n * frac
                pts = [self.polar(k, r, off) for k in range(n)]
                if not all(12 < x < self.W - 12 and 12 < y < self.H - 12 for x, y in pts):
                    continue
                if any(math.dist(p, h) < gap for p in pts for h in halls):
                    continue
                if n > 1 and math.dist(pts[0], pts[1]) < gap:
                    continue
                try:
                    th0 = self.pick_theta(pts[0][0], pts[0][1], 7,
                                          prefer=math.atan2(pts[0][1] - self.cy, pts[0][0] - self.cx),
                                          copies=[(x, y, None) for x, y in pts])
                except Reject:
                    continue
                ths = [th0 + 2 * math.pi * k / n for k in range(n)]
                if not all(self._base_fits(x, y, th) for (x, y), th in zip(pts, ths)):
                    continue
                # prefer spots whose lines to their nearest bases already cross terrain:
                # every open one needs a mesa or pond dropped across it later
                cands.append((self._open_lines(pts[0], existing, pts) + rnd.random() * 0.5, pts, ths))
                if len(cands) >= 12:
                    break
            if not cands:
                raise Reject(f"no room for {kind} bases")
            _, pts, ths = min(cands, key=lambda c: c[0])
            placed = []
            for (x, y), th in zip(pts, ths):
                o, rects = self.lay_base(x, y, None, kind, 7, th)
                self.lines[id(o)] = rects
                placed.append(o)
                self.reserve_line((x, y), (x + (self.cx - x) * 0.35, y + (self.cy - y) * 0.35), 3)
            for o in placed:
                self.back_up(o, self.lines[id(o)], style)
            for o in self.m.objects:
                self.reserved |= self.grow(o.tiles(), 4)
            made.append(kind)
        self.style["bases per player"] = 3 + len(made)

    def _corner_spot(self, cx, cy, theta, taken=frozenset()):
        """Tiles of a corner base (hall + 7 patches + geyser) at (cx, cy) with its line
        toward theta, or None if it would leave the map or touch bases or terrain."""
        hx, hy = int(round(cx - 2)), int(round(cy - 1.5))
        try:
            line, gey = self.ring_line(hx, hy, theta, 7)
        except Reject:
            return None
        tiles = {q for r in line + [gey, (hx, hy, 4, 3)] for q in self._rect_tiles(r)}
        if not self.on_map(tiles, 1) or tiles & self.m._used.keys() or tiles & taken \
                or self.grow(tiles, 2) & self.rough():
            return None
        return tiles

    def _put_corner(self, cx, cy, theta):
        o, rects = self.base_arc(cx, cy, None, "corner", 7, theta)
        self.lines[id(o)] = rects
        self.back_up(o, rects, "mesa")
        self.reserved |= self.grow(o.tiles() | {q for r in rects for q in self._rect_tiles(r)}, 4)

    def corners(self):
        """No empty corners: any map corner without resources nearby gets two bases, one
        along each edge from the corner, mineral lines against the edge behind them and
        28-40 tiles apart, so impede() breaks the line between them like any other pair.
        Where two won't fit, one base with its line wrapped into the corner."""
        made, pairs = 0, 0
        halls = [(o.x + 2, o.y + 1.5) for o in self.m.objects if o.kind in HALL_KINDS]
        for (sx, sy) in ((0, 0), (1, 0), (0, 1), (1, 1)):
            ccx, ccy = sx * self.W, sy * self.H
            if any(math.hypot(o.x + 1 - ccx, o.y + 0.5 - ccy) < 30 for o in self.m.objects
                   if o.kind in ("mineral_field", "vespene_geyser")):
                continue
            ux, uy = (1 if sx == 0 else -1), (1 if sy == 0 else -1)       # from the corner inward
            done = False
            for e in (12, 11, 13, 10, 14):                 # hall centre to its edge
                for a in (36, 32, 40, 30, 44):             # hall centre to the corner, along the edge
                    spots = [(ccx + ux * a, ccy + uy * e, math.atan2(-uy, 0)),   # along the top/bottom edge
                             (ccx + ux * e, ccy + uy * a, math.atan2(0, -ux))]   # along the left/right edge
                    if any(math.dist((x, y), h) < 24 for x, y, _ in spots for h in halls):
                        continue
                    t1 = self._corner_spot(*spots[0])
                    t2 = t1 and self._corner_spot(*spots[1], taken=self.grow(t1, 3))
                    if not t2:
                        continue
                    for x, y, th in spots:
                        self._put_corner(x, y, th)
                    made, pairs, done = made + 2, pairs + 1, True
                    break
                if done:
                    break
            if done:
                continue
            theta = math.atan2(ccy - self.cy, ccx - self.cx)
            for d in (10, 11, 12, 13, 14, 16):
                cx = d if sx == 0 else self.W - d
                cy = d if sy == 0 else self.H - d
                if self._corner_spot(cx, cy, theta) is None:
                    continue
                self._put_corner(cx, cy, theta)
                made, done = made + 1, True
                break
            if not done:
                raise Reject(f"corner {(sx, sy)} left empty")
        self.style["corner bases"] = made
        self.style["corner pairs"] = pairs

    def _ring_fits(self, copies, pad=2):
        """All N copies of a piece of terrain on the map, clear of everything already
        placed (by `pad` tiles) and of each other."""
        union = set()
        for t in copies:
            g = self.grow(t, pad)
            if not t or not self.on_map(t, 2) or not self.free(g) or g & union:
                return False
            union |= g
        return True

    def crossroads(self):
        """8 players: shape the open middle into several routes instead of one open field.
          hub     - open ground, or a small lake that routes split round;
          ridges  - 8 curved cliff ridges 25-30 tiles out; the gaps between them are lanes;
          mesas   - 8 small mesas further out, each in line with a lane, so a route coming
                    out of a gap forks left or right round it (some have a ramp toward the
                    middle: a high-ground route over the top).
        Everything is copied 8 ways like the rest of the map; a ring that won't fit in
        full is left out."""
        rnd = self.rnd
        n, cx, cy = self.n, self.cx, self.cy
        lane = rnd.choice([0.0, math.pi / n])              # lanes point at the mains, or between them
        phase = rnd.random() * 6
        made = []
        # ridges: tangential arcs centred between the lanes
        for r1 in (rnd.uniform(25, 30), 27, 24, 31):
            gap = rnd.uniform(7, 9)
            half = (2 * math.pi * r1 / n - gap) / 2
            if half < 4:
                continue
            copies = []
            for k in range(n):
                a = self.ang(k, lane + math.pi / n)
                x, y = cx + r1 * math.cos(a), cy + r1 * math.sin(a)
                copies.append(worm(x, y, half - 1, a + math.pi / 2, half * half / (2 * r1), 2.2, phase))
            if self._ring_fits(copies):
                for t in copies:
                    self.m.add_shape_plateau(t, thickness=2)
                    self.reserved |= self.grow(t, 3)
                made.append("ridges")
                break
        else:
            r1 = 27
        # mesas: in line with each lane, far enough out to leave a ring road between
        ramps = rnd.choice([0, 1, 1])
        a0, b0 = rnd.uniform(6, 8), rnd.uniform(4, 5)
        tries = [(r1 + d, off, scale) for scale in (1.0, 0.8, 0.65)
                 for off in (0.0, 0.25, -0.25, 0.5, -0.5, 0.75, -0.75, 1.0)
                 for d in (rnd.uniform(13, 17), 12, 15, 18, 21)]
        for r2, off, scale in tries:            # in line with the lanes first, then further round
            a_, b_ = a0 * scale, b0 * scale
            copies, ramp_sets = [], []
            for k in range(n):
                a = self.ang(k, lane + off * math.pi / n)
                x, y = cx + r2 * math.cos(a), cy + r2 * math.sin(a)
                t = blob(x, y, a_, b_, a + math.pi / 2, 0.2, (phase, phase * 1.3), self.W, self.H)
                copies.append(t)
                ramp_sets.append({(p, q) for p, q in t if ramps and self._on_ray(p, q, x, y, cx, cy, 2.2)})
            if self._ring_fits(copies):
                for t, rt in zip(copies, ramp_sets):
                    self.m.add_shape_plateau(t, thickness=2, ramp_tiles=rt or None)
                    self.reserved |= self.grow(t, 3)
                made.append("mesas with ramps" if ramps else "mesas")
                break
        # hub: a small lake that routes split round, or open ground
        if rnd.random() < 0.5:
            rad = rnd.uniform(6, 8)
            t = blob(cx, cy, rad, rad, 0, 0.25, (phase, phase * 0.7), self.W, self.H)
            if self.free(self.grow(t, 3)):
                self.m.water |= t
                made.append("hub lake")
        return made

    def centre(self):
        rnd = self.rnd
        if self.n == 8:
            made = self.crossroads()
            self.style["centre"] = "crossroads"
            self.style["crossroads"] = ", ".join(made) or "none fitted"
            self.reserved |= self.grow(self.m.high_ground | self.m.cliffs | self.m.water, 3)
            return
        kind = rnd.choice(["plateau", "lake", "pillars", "open"])
        cx, cy = self.cx, self.cy
        if kind == "plateau":
            rad = rnd.uniform(10, 13)
            tiles = blob(cx, cy, rad, rad, 0, 0.22, (rnd.random() * 6, rnd.random() * 6), self.W, self.H)
            ramp_tiles = set()
            for k in range(self.n):
                tx, ty = self.polar(k, 100)
                ramp_tiles |= {(x, y) for x, y in tiles
                               if self._on_ray(x, y, cx, cy, tx, ty, 2.2)}
            if self.free(tiles):
                self.m.add_shape_plateau(tiles, thickness=2, ramp_tiles=ramp_tiles)
            else:
                kind = "open"
        elif kind == "lake":
            rad = rnd.uniform(7, 11)
            tiles = blob(cx, cy, rad, rad * 0.85, rnd.uniform(0, 3), 0.3, (rnd.random() * 6, rnd.random() * 6), self.W, self.H)
            if self.free(tiles):
                self.m.water |= tiles
            else:
                kind = "open"
        elif kind == "pillars":
            r = rnd.uniform(10, 16)
            ok = []
            for k in range(self.n):
                x, y = self.polar(k, r, math.pi / self.n)
                t = blob(x, y, 5, 3.5, self.ang(k, math.pi / self.n), 0.3, (1, 2), self.W, self.H)
                ok.append(t)
            if all(self.free(t) for t in ok):
                for t in ok:
                    self.m.add_shape_plateau(t, thickness=2)
            else:
                kind = "open"
        if kind == "open":
            try:
                th = self.pick_theta(cx, cy, 7)
                o, rects = self.lay_base(cx, cy, None, "centre", 7, th)
                self.lines[id(o)] = rects
                self.back_up(o, rects, rnd.choice(["mesa", "pond"]))
            except (Reject, ValueError):
                pass
        self.style["centre"] = kind
        self.reserved |= self.grow(self.m.high_ground | self.m.cliffs | self.m.water, 3)

    @staticmethod
    def _on_ray(x, y, cx, cy, tx, ty, half):
        dx, dy = x + 0.5 - cx, y + 0.5 - cy
        ux, uy = tx - cx, ty - cy
        n = math.hypot(ux, uy) or 1
        ux, uy = ux / n, uy / n
        return dx * ux + dy * uy > 0 and abs(dx * uy - dy * ux) <= half

    def features(self):
        """Roll extra terrain per sector; every feature is copied to all N sectors or none."""
        rnd = self.rnd
        count = rnd.randint(3, 6)
        made = collections.Counter()
        tries = 0
        while sum(made.values()) < count and tries < 60:
            tries += 1
            kind = rnd.choices(["highland", "cliff_island", "lake", "island_lake", "ridge"],
                               [3, 1, 2, 1, 3])[0]
            r = rnd.uniform(0.25, 0.98) * self.W / 2
            off = rnd.uniform(0, 2 * math.pi / self.n)
            turn = rnd.uniform(0, math.pi)
            phase = (rnd.random() * 6, rnd.random() * 6)
            if kind == "highland":
                a, b, wob = rnd.uniform(7, 12), rnd.uniform(5, 9), rnd.uniform(0.2, 0.35)
            elif kind == "cliff_island":
                a, b, wob = rnd.uniform(10, 12), rnd.uniform(9, 11), 0.15
            elif kind == "lake":
                a, b, wob = rnd.uniform(5, 10), rnd.uniform(4, 8), rnd.uniform(0.25, 0.4)
            elif kind == "island_lake":
                a, b, wob = rnd.uniform(18, 21), rnd.uniform(17, 20), 0.08
            else:
                a, b, wob = rnd.uniform(9, 16), 1.6, 0.05
                bend = rnd.choice([-1, 1]) * rnd.uniform(3, 8)
            copies = []
            for k in range(self.n):
                x, y = self.polar(k, r, off)
                if kind == "ridge":
                    t = worm(x, y, a, self.ang(k, off + turn), bend, 2.4, phase[0])
                else:
                    t = blob(x, y, a, b, self.ang(k, off + turn), wob, phase, self.W, self.H)
                copies.append((k, x, y, t))
            pad = 3 if kind in ("ridge", "highland") else 4
            if not all(self.on_map(t, 2) and self.free(self.grow(t, pad if kind != "ridge" else 2))
                       for _, _, _, t in copies):
                continue
            # copies mustn't touch each other either
            union = set()
            clash = False
            for _, _, _, t in copies:
                g = self.grow(t, pad)
                if g & union:
                    clash = True
                union |= g
            if clash:
                continue
            try:
                self._build(kind, copies, rnd)
            except (ValueError, Reject):
                continue
            made[kind] += 1
            for _, _, _, t in copies:
                self.reserved |= self.grow(t, 3)
        self.style["features"] = dict(made)

    def _build(self, kind, copies, rnd):
        m = self.m
        if kind in ("highland", "ridge"):
            nramps = 0 if kind == "ridge" else rnd.choice([0, 1, 1, 2])
            for k, x, y, t in copies:
                ramp_tiles = set()
                targets = [(self.cx, self.cy), self.polar(k, self.R)][:nramps]
                for tx, ty in targets:
                    ramp_tiles |= {(a, b) for a, b in t if self._on_ray(a, b, x, y, tx, ty, 2.2)}
                m.add_shape_plateau(t, thickness=2, ramp_tiles=ramp_tiles)
        elif kind in ("cliff_island", "island_lake"):
            hall_kind = "cliff_island" if kind == "cliff_island" else "expansion"
            plans = []
            for k, x, y, t in copies:                       # plan every copy before placing any
                theta = math.atan2(y - self.cy, x - self.cx)
                hx, hy = int(round(x - 2)), int(round(y - 1.5))
                line, gey = self.ring_line(hx, hy, theta, 6)
                rects = line + [gey]
                fake = type("H", (), {"x": hx, "y": hy})
                body = set(t) if kind == "cliff_island" else {p for p in t if self._depth(p, t) > 6}
                body -= self.behind(hx, hy, rects, 4.5 if kind == "cliff_island" else 3.5, 40)
                need = self.worker_area(fake, rects) | self.grow({q for r in rects for q in self._rect_tiles(r)}, 1) \
                    | self.grow(self._rect_tiles((hx, hy, 4, 3)), 1)
                if kind == "cliff_island":
                    body = (body | self.grow(need, 3)) & set(t) | self.grow(need, 3)
                    band = self._edge_band(body, 2)
                    if not need <= body - band:
                        raise Reject("cliff island too small")
                else:
                    band = set()
                    body |= self.grow(need, 2)
                    if not self.grow(body, 3) <= set(t) | self.grow(body, 3) - self.grow(body, 3):
                        pass
                    if not self.grow(body, 2) <= set(t):
                        raise Reject("island too small")
                if {q for r in rects + [(hx, hy, 4, 3)] for q in self._rect_tiles(r)} & m._used.keys():
                    raise Reject("island base overlaps")
                plans.append((x, y, t, theta, body, band))
            for x, y, t, theta, body, band in plans:
                o, rects = self.base_arc(x, y, None, hall_kind, 6, theta)
                self.lines[id(o)] = rects
                if kind == "cliff_island":
                    m.cliffs |= band
                    m.high_ground |= body - band
                else:
                    m.island |= body
                    m.water |= t - body
        elif kind == "lake":
            for k, x, y, t in copies:
                m.water |= t

    @staticmethod
    def _edge_band(t, r):
        return {(x, y) for x, y in t if any((x + dx, y + dy) not in t
                                             for dx in range(-r, r + 1) for dy in range(-r, r + 1))}

    @staticmethod
    def _depth(p, t, cap=12):
        x, y = p
        for d in range(1, cap + 1):
            if any((x + dx, y + dy) not in t for dx in (-d, 0, d) for dy in (-d, 0, d)):
                return d
        return cap + 1

    def impede(self):
        """Rule: between every base and its nearest bases, the straight line must be broken
        by a plateau or the tileset's moat. Where it isn't, drop a mesa (plateau with no
        ramp) or a pond across the line -- copied to every player's slice of the map."""
        rnd = self.rnd
        added = collections.Counter()
        for _ in range(40):
            open_pairs = [(a, b) for a, b in base_pairs(self.m) if not layout_blocked(self.m, a, b)]
            if not open_pairs:
                break
            a, b = open_pairs[0]
            (x0, y0), (x1, y1) = (a.x + 2, a.y + 1.5), (b.x + 2, b.y + 1.5)
            line_ang = math.atan2(y1 - y0, x1 - x0)
            done = False
            for t in sorted((0.5, 0.45, 0.55, 0.4, 0.6, 0.35, 0.65, 0.3, 0.7), key=lambda v: abs(v - 0.5) + rnd.random() * 0.05):
                mx, my = x0 + (x1 - x0) * t, y0 + (y1 - y0) * t
                r_mid = math.dist((mx, my), (self.cx, self.cy))
                a_mid = math.atan2(my - self.cy, mx - self.cx)
                for length in (10, 8, 6.5, 5):
                    kind = rnd.choice(["mesa", "pond"])
                    half_w = rnd.choice([2.0, 2.4]) if kind == "mesa" else 2.0
                    phase = (rnd.random() * 6, rnd.random() * 6)
                    copies = []
                    # corner bases follow the square map, not the players' N-fold turn, so a
                    # line to one is broken by a single piece instead of N copies (which
                    # rarely all fit)
                    for k in range(1 if "corner" in (a.kind, b.kind) else self.n):
                        da = 2 * math.pi * k / self.n
                        x = self.cx + r_mid * math.cos(a_mid + da)
                        y = self.cy + r_mid * math.sin(a_mid + da)
                        # long axis across the line between the two bases
                        tset = blob(x, y, length, half_w, line_ang + da + math.pi / 2, 0.2, phase, self.W, self.H)
                        copies.append(tset)
                    union = set()
                    ok = True
                    m = self.m
                    mining = mining_zones(m, pad=2)
                    terrain = m.cliffs | m.high_ground | m.water | m.ramps | m.island
                    for tset in copies:
                        g = self.grow(tset, 3)
                        if (not self.on_map(tset, 2) or (self.grow(tset, 3) & m._used.keys()) or (tset & mining)
                                or (self.grow(tset, 2) & terrain) or (tset & self.corridors) or (g & union)):
                            ok = False
                            break
                        union |= g
                    if not ok:
                        continue
                    for tset in copies:
                        if kind == "mesa":
                            band = self._edge_band(tset, 2)
                            self.m.cliffs |= band
                            self.m.high_ground |= tset - band
                        else:
                            self.m.water |= tset
                        self.reserved |= self.grow(tset, 3)
                    added[kind] += 1
                    done = True
                    break
                if done:
                    break
            if not done:
                raise Reject(f"no room to break the line between {a.kind} ({a.x},{a.y}) and {b.kind} ({b.x},{b.y})")
        else:
            raise Reject("could not break every base-to-base line")
        self.style["line breakers"] = dict(added)

    def build(self):
        try:
            # extra_bases() goes before corners(): it fills them where it can
            for stage in (self.players, self.thirds, self.centre, self.extra_bases, self.corners,
                          self.features, self.impede):
                self.rnd = self.rng(stage.__name__)
                stage()
        except ValueError as e:
            raise Reject(str(e))
        # workers' paths clear, resources on flat ground with a tile of room round them
        m = self.m
        rough = m.cliffs | m.ramps | m.water
        for o in [o for o in m.objects if o.kind in HALL_KINDS]:
            rects = self.lines.get(id(o))
            if not rects:
                continue
            if self.worker_area(o, rects) & rough:
                raise Reject(f"{o.kind} at ({o.x},{o.y}): terrain in the workers' path")
            res = {q for r in rects for q in self._rect_tiles(r)} | o.tiles()
            if self.grow_round(res, 2.0) & rough:
                raise Reject(f"{o.kind} at ({o.x},{o.y}): resources too close to a cliff or water")
            hi = self.grow(res, 1) & m.high_ground
            if hi and hi != self.grow(res, 1):
                raise Reject(f"{o.kind} at ({o.x},{o.y}) straddles a plateau edge")
        # the ramp needs a straight diagonal cliff cut around it: keep bases out of that
        used = self.m._used
        for cx, cy, sides in ramp_clusters(self.m):
            face = self.ramp_face(cx, cy, sides)
            for x in range(int(cx) - 10, int(cx) + 11):
                for y in range(int(cy) - 10, int(cy) + 11):
                    a, s = _edge_frame(face, x + 0.5, y + 0.5, cx, cy)
                    if abs(a) <= 7 and abs(s) <= 7 and (x, y) in used:
                        raise Reject(f"{used[(x, y)].kind} too close to a ramp")
        return self.m

    def ramp_face(self, cx, cy, sides):
        """Diagonal nearest the way the ramp points out of its plateau; consistent under
        rotation, so every player's ramp is the same piece turned the same way."""
        best, src = None, None
        for x, y in [c for _, c in self.mains]:
            d = math.hypot(cx - x, cy - y)
            if best is None or d < best:
                best, src = d, (x, y)
        if best is None or best > self.main_r + 6:                 # not a main: use the blob's open side
            src = (cx - (("E" in sides) - ("W" in sides)), cy - (("S" in sides) - ("N" in sides)))
        a = math.degrees(math.atan2(cy - src[1], cx - src[0])) % 360 + 1e-3
        faces = {45: "SE", 135: "SW", 225: "NW", 315: "NE"}
        return faces[min(faces, key=lambda f: min(abs(a - f), 360 - abs(a - f)))]


def organic_n(K, m, n, amount=5.0, seed=5):
    """Like organic, but the bend field turns with the map so N-fold symmetry holds."""
    import numpy as np
    W, H = m.width, m.height
    rnd = random.Random(seed)
    S = max(W, H) * 2
    def raw():
        return (_raw_noise(S, S, 26, rnd) + 0.5 * _raw_noise(S, S, 11, rnd)
                + 0.22 * _raw_noise(S, S, 5, rnd))
    gx, gy = raw(), raw()
    cx, cy = W / 2, H / 2
    def sample(g, x, y):
        x, y = x + S / 4, y + S / 4
        x0, y0 = int(x), int(y)
        fx, fy = x - x0, y - y0
        return (g[y0, x0] * (1 - fx) * (1 - fy) + g[y0, x0 + 1] * fx * (1 - fy)
                + g[y0 + 1, x0] * (1 - fx) * fy + g[y0 + 1, x0 + 1] * fx * fy)
    # bases, their mining areas and the terrain right behind their mineral lines stay put
    keep = set(base_zones(m, margin=4)) | mining_zones(m, pad=7) | getattr(m, "keep_extra", set())
    for rx, ry, _ in ramp_clusters(m):
        keep |= {(x, y) for x in range(int(rx) - 9, int(rx) + 10) for y in range(int(ry) - 9, int(ry) + 10)}
    blocked = [False] * (W * H)
    for (x, y) in keep:
        if 0 <= x < W and 0 <= y < H:
            blocked[y * W + x] = True
    dist = np.array(_clearance(blocked, W, H), dtype=float).reshape(H, W)
    fade = np.clip((dist - 1) / 5.0, 0, 1)
    rots = [(math.cos(2 * math.pi * k / n), math.sin(2 * math.pi * k / n)) for k in range(n)]
    D = np.zeros((H, W, 2))
    for y in range(H):
        for x in range(W):
            if fade[y, x] == 0:
                continue
            px, py = x + 0.5 - cx, y + 0.5 - cy
            sx = sy = 0.0
            for c, s in rots:                       # d(p) = mean_k R_-k g(R_k p)
                qx, qy = c * px - s * py, s * px + c * py
                vx, vy = sample(gx, qx + cx, qy + cy), sample(gy, qx + cx, qy + cy)
                sx += c * vx + s * vy
                sy += -s * vx + c * vy
            D[y, x] = (sx / n, sy / n)
    mx = np.abs(D).max() or 1
    D *= amount / mx
    out = {}
    for y in range(H):
        for x in range(W):
            f = fade[y, x]
            sx = min(max(int(round(x + f * D[y, x, 0])), 0), W - 1)
            sy = min(max(int(round(y + f * D[y, x, 1])), 0), H - 1)
            k = K.get((sx, sy))
            if k:
                out[(x, y)] = k
    for t in keep:
        if t in K:
            out[t] = K[t]
        else:
            out.pop(t, None)
    return out


WALL_DIAG = {}


def find_wall(m, r, owner, choke, extra_blocked=()):
    """Look for a Barracks (4x3) + 2 Supply Depots (2x2) that cut the natural (and the main
    behind it) off from the rest of the map, near the natural's choke. Buildings go on
    tiles that are fully walkable and buildable, at the natural's ground height. Returns
    [("barracks", x, y), ("depot", x, y), ("depot", x, y)] or None.
    Works at walk-cell (8 px) level, so a wall has to close every walkable cell; the few
    pixels of slack between building sprites aren't modelled."""
    import numpy as np
    from scipy import ndimage
    W, H = m.width, m.height
    pv, ts, mt = r["preview"], r["ts"], r["mtxm"]
    G = np.frombuffer(bytes(pv.walk_grid(mt, W, H)), np.uint8).reshape(H * 4, W * 4) > 0
    (cgx, cgy), (ox, oy) = choke
    nat = next(o for o in m.objects if o.kind == "natural" and o.owner == owner)
    used = m._used
    # cells that are out of bounds for buildings
    def buildable(x, y):
        if not (0 <= x < W and 0 <= y < H) or (x, y) in used or (x, y) in extra_blocked:
            return False
        t = mt[y * W + x]
        g = ts.groups[t >> 4] if (t >> 4) < len(ts.groups) else None
        if g is None or g.flags & 0x80:
            return False
        f = pv.mini(t)
        return all(v & 1 for v in f) and not any(v & 2 for v in f)
    R = 12
    x0, y0 = int(cgx) - R, int(cgy) - R
    B = {(x, y): buildable(x, y) for x in range(x0 - 4, x0 + 2 * R + 4) for y in range(y0 - 4, y0 + 2 * R + 4)}
    def fits(x, y, w, h):
        return all(B.get((x + i, y + j), False) for i in range(w) for j in range(h))
    # inside / outside reference cells
    ins = ((nat.y + 1) * 4 + 2, (nat.x + 2) * 4 + 2)
    def walkable_near(px, py):
        for rr in range(0, 40):
            for dx in range(-rr, rr + 1):
                for dy in range(-rr, rr + 1):
                    y, x = py + dy, px + dx
                    if 0 <= y < H * 4 and 0 <= x < W * 4 and G[y, x]:
                        return (y, x)
        return None
    ins = walkable_near(ins[1], ins[0])
    out = walkable_near(int((cgx + ox * 9) * 4), int((cgy + oy * 9) * 4))
    if ins is None or out is None:
        return None
    lab0, _ = ndimage.label(G, structure=np.ones((3, 3), int))
    if lab0[ins] != lab0[out]:
        return []                                           # already closed (shouldn't happen)
    wx0, wy0 = (x0 - 4) * 4, (y0 - 4) * 4
    wx1, wy1 = (x0 + 2 * R + 4) * 4, (y0 + 2 * R + 4) * 4
    win = G[wy0:wy1, wx0:wx1].copy()
    def stamp(g, x, y, w, h, v=False):
        g[(y * 4 - wy0):((y + h) * 4 - wy0), (x * 4 - wx0):((x + w) * 4 - wx0)] = v
    # reference cells inside the window: just inside and just outside the choke. The
    # pocket is closed everywhere else, so cutting them apart inside the window is enough
    # (the final wall is re-checked over the whole map below).
    def near_in_window(px, py):
        best = None
        for rr in range(0, 24):
            for dx in range(-rr, rr + 1):
                for dy in range(-rr, rr + 1):
                    y, x = py + dy - wy0, px + dx - wx0
                    if 0 <= y < win.shape[0] and 0 <= x < win.shape[1] and win[y, x]:
                        return (y, x)
        return best
    ins_w = near_in_window(int((cgx - ox * 6) * 4), int((cgy - oy * 6) * 4))
    out_w = near_in_window(int((cgx + ox * 7) * 4), int((cgy + oy * 7) * 4))
    if ins_w is None or out_w is None:
        return None
    EIGHT = np.ones((3, 3), int)          # a diagonal slip between two corners counts as a gap
    def sealed_local(g):
        lab, _ = ndimage.label(g, structure=EIGHT)
        return lab[ins_w] != lab[out_w] and lab[ins_w] != 0 and lab[out_w] != 0
    def sealed(g):
        if not sealed_local(g):
            return False
        full = G.copy()
        full[wy0:wy1, wx0:wx1] = g
        lab, _ = ndimage.label(full, structure=EIGHT)
        return lab[ins] != lab[out] and lab[ins] != 0
    # the pocket must be closed everywhere except the choke: plug the choke and check
    plug = win.copy()
    for yy in range(win.shape[0]):
        for xx in range(win.shape[1]):
            if math.hypot((xx + wx0) / 4 - cgx, (yy + wy0) / 4 - cgy) <= 5.0:
                plug[yy, xx] = False
    if not sealed(plug):
        return None
    near = lambda q: math.hypot(q[0] + q[2] / 2 - cgx, q[1] + q[3] / 2 - cgy) <= 6.5
    def blocked_cells(x, y, w, h):
        return {(x + i, y + j) for i in range(w) for j in range(h)}
    def touches(rect, solid):
        x, y, w, h = rect
        ring = {(x + i, y - 1) for i in range(-1, w + 1)} | {(x + i, y + h) for i in range(-1, w + 1)} \
            | {(x - 1, y + j) for j in range(h)} | {(x + w, y + j) for j in range(h)}
        return bool(ring & solid)
    # terrain that isn't fully walkable, near the choke
    rough = {(x, y) for (x, y), b in B.items() if not b and (x, y) not in used}
    cand_r = [(x, y, 4, 3) for x in range(x0, x0 + 2 * R - 3) for y in range(y0, y0 + 2 * R - 2)
              if fits(x, y, 4, 3)]
    cand_r.sort(key=lambda q: (q[0] + 2 - cgx) ** 2 + (q[1] + 1.5 - cgy) ** 2)
    if os.environ.get("WALLDBG"):
        print("dbg: rax candidates", len(cand_r), "touching", sum(touches(q, rough) for q in cand_r[:40]),
              "ins_w", ins_w, "out_w", out_w, "win", win.shape, "already split", not sealed_local(win) is False)
    # Only one wall shape counts: Depot | Barracks | Depot in a line across the choke.
    # Each Depot shares an edge (at least a full tile) with an end of the Barracks, the
    # outer side of each Depot meets the cliff, and all three are needed: the Barracks
    # alone, or with either Depot alone, must still leave a way through.
    def end_slots(rx, axis):
        x, y = rx[0], rx[1]
        if axis == "h":                     # depots on the left and right short sides
            return ([(x - 2, y + d, 2, 2) for d in (-1, 0, 1, 2)],
                    [(x + 4, y + d, 2, 2) for d in (-1, 0, 1, 2)])
        return ([(x + d, y - 2, 2, 2) for d in (-1, 0, 1, 2, 3)],   # above and below
                [(x + d, y + 3, 2, 2) for d in (-1, 0, 1, 2, 3)])
    def outer_on_cliff(dp, rx):
        x, y, w, h = dp
        rxs = blocked_cells(*rx)
        ring = {(x + i, y - 1) for i in range(-1, w + 1)} | {(x + i, y + h) for i in range(-1, w + 1)} \
            | {(x - 1, y + j) for j in range(h)} | {(x + w, y + j) for j in range(h)}
        return bool((ring - rxs) & rough)
    global WALL_DIAG
    WALL_DIAG = {"narrow": 0, "one_depot": 0}
    for rx in cand_r[:60]:
        if not near(rx):
            continue
        g1 = win.copy()
        stamp(g1, *rx)
        if sealed_local(g1):
            WALL_DIAG["narrow"] += 1
            continue                        # Barracks alone closes it: choke too narrow
        for axis in ("h", "v"):
            left, right = end_slots(rx, axis)
            left = [d for d in left if fits(*d) and outer_on_cliff(d, rx)]
            right = [d for d in right if fits(*d) and outer_on_cliff(d, rx)]
            for d1 in left:
                g2 = g1.copy()
                stamp(g2, *d1)
                if sealed_local(g2):
                    WALL_DIAG["one_depot"] += 1
                    continue                # one Depot is enough: not the shape we want
                for d2 in right:
                    g2b = g1.copy()
                    stamp(g2b, *d2)
                    if sealed_local(g2b):
                        continue
                    g3 = g2.copy()
                    stamp(g3, *d2)
                    if sealed(g3):
                        return [("barracks", rx[0], rx[1]), ("depot", d1[0], d1[1]), ("depot", d2[0], d2[1])]
    return None


def check(m, r, n):
    W, H = m.width, m.height
    GW = W * 4
    pv = r["preview"]
    G = pv.walk_grid(r["mtxm"], W, H)
    lab = _components(G, GW, H * 4)

    def cell(o):
        for rr in range(16):
            for dx in range(-rr, rr + 1):
                for dy in range(-rr, rr + 1):
                    x, y = (o.x + 2) * 4 + dx, (o.y + 1) * 4 + 2 + dy
                    if 0 <= x < GW and 0 <= y < H * 4 and G[y * GW + x]:
                        return y * GW + x
        return None
    starts = sorted((o for o in m.objects if o.kind == "start_location"), key=lambda o: o.owner)
    halls = [o for o in m.objects if o.kind in HALL_KINDS]
    main = lab[cell(starts[0])]
    problems = []
    for o in halls:
        c = cell(o)
        reach = c is not None and lab[c] == main
        if o.kind in ("expansion", "cliff_island"):
            if reach:
                problems.append(f"{o.kind} at ({o.x},{o.y}) reachable by ground")
        elif not reach:
            problems.append(f"{o.kind} at ({o.x},{o.y}) cut off")
    for o in m.objects:
        if o.kind not in HALL_KINDS + ("mineral_field", "vespene_geyser"):
            continue
        lv = set()
        for (x, y) in o.tiles():
            f = pv.mini(r["mtxm"][y * W + x])
            if not all(v & 1 for v in f):
                problems.append(f"{o.kind} at ({o.x},{o.y}) on unwalkable ground")
                break
            lv.add(tuple(sorted({2 if v & 2 else 1 for v in f})))
        if len(lv) > 1:
            problems.append(f"{o.kind} at ({o.x},{o.y}) on mixed heights")
    if problems:
        return problems, {}
    # rush distances (walk, in tiles) between neighbouring mains, and main -> own natural
    import numpy as np
    from scipy.sparse.csgraph import dijkstra
    walk = np.frombuffer(bytes(G), np.uint8).reshape(H * 4, GW) > 0
    dist = dijkstra(_grid_graph(walk), directed=False, unweighted=True, indices=[cell(s) for s in starts])
    dist[np.isinf(dist)] = -4
    nats = {o.owner: o for o in m.objects if o.kind == "natural"}
    rush, natd = [], []
    for k, s in enumerate(starts):
        d = dist[k]
        rush.append(d[cell(starts[(k + 1) % n])] / 4)
        natd.append(d[cell(nats[s.owner])] / 4)
    spread = (max(rush) - min(rush)) / (sum(rush) / n)
    stats = {"rush": round(sum(rush) / n), "rush spread": round(spread * 100, 1),
             "natural": round(sum(natd) / n)}
    # every mineral patch and geyser must have terrain right behind it (within 5 tiles,
    # looking straight out from its town hall): cliff, moat, plateau edge or map edge
    halls = [o for o in m.objects if o.kind in HALL_KINDS]
    res_tiles = {t for o in m.objects if o.kind in ("mineral_field", "vespene_geyser") for t in o.tiles()}
    exposed = 0
    for o in m.objects:
        if o.kind not in ("mineral_field", "vespene_geyser"):
            continue
        w, h = o.size
        h_ = min(halls, key=lambda q: (q.x + 2 - o.x - w / 2) ** 2 + (q.y + 1.5 - o.y - h / 2) ** 2)
        c = (h_.x + 2, h_.y + 1.5)
        dx, dy = o.x + w / 2 - c[0], o.y + h / 2 - c[1]
        nrm = math.hypot(dx, dy) or 1
        ux, uy = dx / nrm, dy / nrm
        safe = False
        for tx in range(o.x, o.x + w):
            for ty in range(o.y, o.y + h):
                st = 0.75
                while st <= 9 and not safe:
                    px, py = (tx + 0.5 + ux * st) * 32, (ty + 0.5 + uy * st) * 32
                    gx, gy = int(px // 32), int(py // 32)
                    if not (0 <= gx < W and 0 <= gy < H):
                        safe = True
                    elif (gx, gy) not in res_tiles:
                        f = pv.mini(r["tile"][gy * W + gx])
                        if not f[int((py % 32) // 8) * 4 + int((px % 32) // 8)] & 1:
                            safe = True
                    st += 0.25
        if not safe:
            exposed += 1
    stats["exposed resources"] = exposed
    if exposed:
        problems.append(f"{exposed} resources with nothing behind them")
    # every natural must be wallable with a Barracks + 2 Supply Depots at its choke
    walls, unwallable = [], []
    for owner, centre, outward in getattr(m, "chokes", []):
        w = find_wall(m, r, owner, (centre, outward))
        if w is None:
            unwallable.append(owner)
            d = dict(WALL_DIAG)
            m.wall_fix = getattr(m, "wall_fix", {})
            m.wall_fix[owner] = +1 if (d.get("narrow", 0) or d.get("one_depot", 0)) else -1
        else:
            walls += [(kind, x, y, owner) for kind, x, y in w]
    if unwallable:
        problems.append(f"natural can't be walled for player(s) {unwallable}")
    else:
        m.walls = walls
    stats["walled naturals"] = len(getattr(m, "chokes", [])) - len(unwallable)
    open_lines = [(a, b) for a, b in base_pairs(m) if not terrain_blocked(m, r["tile"], pv, a, b)]
    for a, b in open_lines:
        problems.append(f"open line between {a.kind} ({a.x},{a.y}) and {b.kind} ({b.x},{b.y})")
    stats["lines checked"] = len(base_pairs(m))
    if spread > 0.10:
        problems.append(f"rush distances uneven ({min(rush):.0f}-{max(rush):.0f})")
    if max(natd) > 70:
        problems.append("natural too far by ground")
    return problems, stats


def make_map(n, seed, tileset="jungle", palette=None, log=print, expansions=0):
    """One map: n players, seed (an integer, or text - see seed_value()), expansions 0-2.
    Returns (layout, terrain, style, problems, stats); an empty `problems` means it passed.
    Builds, checks, and -- if only some naturals miss the Depot|Barracks|Depot wall --
    nudges those players' choke widths by a tile and rebuilds (up to 3 times). Cliff art
    lands slightly differently for each turned copy, so this keeps every wall exact."""
    seed = seed_value(seed)
    P = palette or Palette(tileset)
    if not P.ramps:
        P.find_ramps(log=lambda *a: None)
    adjust = {}
    for attempt in range(4):
        b = Builder(n, seed, expansions)
        b.gap_adjust = dict(adjust)
        m = b.build()
        if not hasattr(m, "walls"):
            m.walls = []
        edges = stream(n, seed, "edges") % 2 ** 31
        bend = lambda K, mm, amount=7.0, seed=0, log=None: organic_n(K, mm, n, amount, edges)
        r = generate(m, P, seed=stream(n, seed, "terrain") % 2 ** 31, log=lambda *a: None,
                     organic_amount=7.0, ramp_face=b.ramp_face, bend=bend)
        if b.style.get("natural wall", "cliff") != "cliff":
            r["pocket_plugs"] = plug_pocket_leaks(P, m, r)
        problems, stats = check(m, r, n)
        fixes = getattr(m, "wall_fix", {})
        others = [p for p in problems if not p.startswith(("natural can't be walled", "rush distances"))]
        if not fixes or others:
            break
        for owner, d in fixes.items():
            adjust[owner] = adjust.get(owner, 0) + d
        if any(abs(v) > 2 for v in adjust.values()):
            break
    if adjust:
        b.style["choke tweaks"] = dict(adjust)
    return m, r, b.style, problems, stats


# ============================================================================
# Writing .scm / .scx: scenario.chk and the MPQ archive  (bw_scx.py)
# ============================================================================

TILESETS = {
    # name: (ERA value, (left group, right group), {variation: weight}, ISOM value)
    "twilight": (7, (0x2, 0x3), {v: 1 for v in range(8)}, 0x10),          # Brood War only
    "jungle":   (4, (0x4, 0x5), {**{v: 34 for v in range(9)},
                                 **{v: 3 for v in range(10, 15)}}, 0x20),   # original + BW
}


UNIT_START = 214


UNIT_MINERAL = (176, 177, 178)


UNIT_GEYSER = 188


NEUTRAL = 11


MINERAL_AMOUNT, GAS_AMOUNT = 1500, 5000


_VCOD_SEEDS = [
    0x77CA1934, 0x7168DC99, 0xC3BF600A, 0xA775E7A7, 0xA67D291F, 0xBB3AB0D7, 0xED2431CC, 0x0B134C17,
    0xB7A22065, 0x6B18BD91, 0xDD5DC38D, 0x37D57AE2, 0xD46459F6, 0x0F129A63, 0x462E5C43, 0x2AF874E3,
    0x06376A08, 0x3BD6F637, 0x1663940E, 0xEC5C6745, 0xB7F77BD7, 0x9ED4FC1A, 0x8C3FFA73, 0x0FE1C02E,
    0x070974D1, 0xD764E395, 0x74681675, 0xDA4FA799, 0x1F1820D5, 0xBEA0E6E7, 0x1FE3B6A6, 0x70EF0CCA,
    0x311AD531, 0x3524B84D, 0x7DC7F8E3, 0xDE581AE1, 0x432705F4, 0x07DBACBA, 0x0ABE69DC, 0x49EC8FA8,
    0x3F1658D7, 0x8AC1DBE5, 0x05C0CF41, 0x721CCA9D, 0xA55FB1A2, 0x9B7023C4, 0x14E10484, 0xDA907B80,
    0x0669DBFA, 0x400FF3A3, 0xD4CEF3BE, 0xD7CBC9E3, 0x3401405A, 0xF81468F2, 0x1AC58E38, 0x4B3DD6FE,
    0xFA050553, 0x8E451034, 0xFE6991DD, 0xF0EEE0AF, 0xDD7E48F3, 0x75DCAD9F, 0xE5AC7A62, 0x67621B31,
    0x4D36CD20, 0x742198E0, 0x717909FB, 0x7FCD6736, 0x3CD65F77, 0xC6A6A2A2, 0x6ACEE31A, 0x6CA9CD4E,
    0x3B9DBA86, 0xFD76F4B5, 0xBCF044F8, 0x296EE92E, 0x6B2F2523, 0x4427AB08, 0x99CC127A, 0x75F2DCED,
    0x7E383CC5, 0xC51B1CF7, 0x65942DD1, 0xDD48C906, 0xAC2D32BE, 0x8132C9B5, 0x34D84A66, 0xDF153F35,
    0xB6EBEEB2, 0x964DF604, 0x9C944235, 0x61D38A62, 0x6F7BA852, 0xF4FC61DC, 0xFE2D146C, 0x0AA4EA99,
    0x13FED9E8, 0x594448D0, 0xE3F36680, 0x198DD934, 0xFE63D716, 0x3A7E1830, 0xB10F8D9B, 0x8CF5F012,
    0xDB58780A, 0x8CB8633E, 0x8EF3AA3A, 0x2E1A8A37, 0xEFF9315C, 0x7EE36DE3, 0x133EBD9B, 0xB9C044C6,
    0x90DA3ABC, 0x74B0ADA4, 0x892757F8, 0x373FE647, 0x5A7942E4, 0xEE8D43DF, 0xE8490AB4, 0x1A88C33C,
    0x766B0188, 0xA3FDC38A, 0x564E7A16, 0xBACB7FA7, 0xEC1C5E02, 0x76C9B9B0, 0x39B1821E, 0xC557C93E,
    0x4C382419, 0xB8542F5D, 0x8E575D6F, 0x520AA130, 0x5E71186D, 0x59C30613, 0x623EDC1F, 0xEBB5DADC,
    0xF995911B, 0xDAD591A7, 0x6BCE5333, 0x017000F5, 0xE8EED87F, 0xCEF10AC0, 0xD3B6EB63, 0xA5CCEF78,
    0xA4BC5DAA, 0xD2F2AB96, 0x9AEAFF61, 0xA2ED6AA8, 0x61ED3EBD, 0x9282C139, 0xB1233616, 0xE524A0B0,
    0xAAA79B05, 0x339B120D, 0xDA209283, 0xFCECB025, 0x2338D024, 0x74F295FC, 0x19E57380, 0x447D5097,
    0xDB449345, 0x691DADA2, 0xE7EE1444, 0xFF877F2C, 0xF1329E38, 0xDA29BC4D, 0xFE262742, 0xA92BD2C1,
    0x0E7A42F6, 0xD17CE8CB, 0x56EC5B0F, 0x3161B769, 0x25F96DB4, 0x6D793440, 0x0BA753FA, 0xCE82A4FA,
    0x614945C3, 0x8F2C450D, 0xF7604928, 0x1EC97DF3, 0xC189D00F, 0xD3F85226, 0x14358F4D, 0x0B5F9DBA,
    0x004AA907, 0x2F2622F7, 0x1FFB673E, 0xC6119CA1, 0x665D4F69, 0x90153458, 0x4654E56C, 0xD6635FAF,
    0xDF950C8A, 0xAFE40DBD, 0x4C4040BF, 0x7151F6A3, 0xF826ED29, 0xD5222885, 0xFACFBEBF, 0x517FC528,
    0x076306B8, 0x298FBDEC, 0x717E55FA, 0x6632401A, 0x9DDED4E8, 0x93FC5ED4, 0x3BD53D7A, 0x802E75CD,
    0x87744F0A, 0xEA8FCC1B, 0x7CDBA99A, 0xEFE55316, 0x6EC178AB, 0x5A8972A4, 0x50702C98, 0x1FDFA1FB,
    0x44D9B76B, 0x56828007, 0x83C0BFFD, 0x5BD0490E, 0x0E6A681E, 0x2F0BC29A, 0xE1A0438E, 0xB2F60C99,
    0x5E1C7AE0, 0x45A0C82C, 0x88E90B3C, 0xC696B9AC, 0x2A83AE74, 0x65FA13BB, 0xA61F4FEB, 0xE18A8AB0,
    0xB9B8E981, 0x4E1555D5, 0x9BADF245, 0x7E35C23E, 0x722E925F, 0x23685BB6, 0x0E45C66E, 0xD4873BE9,
    0xE3C041F4, 0xBE4405A8, 0x138A0FE4, 0xF437C41A, 0xEF55405A, 0x4B1D799D, 0x9C3A794A, 0xCC378576,
    0xB60F3D82, 0x7E93A660, 0xC4C25CBD, 0x907FC772, 0x10961B4D, 0x68680513, 0xFF7BC035, 0x2A438546,
]


_VCOD_OPS = [1, 4, 5, 6, 2, 1, 5, 2, 0, 3, 7, 7, 5, 4, 6, 3]


VCOD = struct.pack("<256I", *_VCOD_SEEDS) + bytes(_VCOD_OPS)


_DEFAULTS_B64 = (
    "eNrtWr1PW1cUv/e+Z/yhKCCCqhpVCKlSyuAsTx29pUmDLCELQuUJMbyBLp29sKEqQwdPb86QP4C5"
    "yoCsDk9iYejQgaHtxGRl8OSp53fuuf6KgThApcD5Ha7f/Thf9+vd44t3tzbbr5aMsQ8ARqFQKBQK"
    "hUKhUCgUCsWtoLm7tfnDVw/jPkGhUCgUCoVCoVAoFAqFQqFQKBSfh93mj+3V6IZ3yXolr7jH/21p"
    "th+XdRwUCoXiS0M0BQpXropkrPHtt2BZo0vFfcXrF8/bv9n51ri+i+44Un39ov1mQcdBoVDcTlzC"
    "/Ma/uv1TqlhP+NB4RzHjbnFrc+ds8WGsC7NBG+AZDmFKh7JBMnnWKbUp5ZTe+nrTp5YVeqaUIDug"
    "VJOdRk/mBc86Xc52pD48L6hum9J7N7KRjNmqiq1vxR+SM2tiJxdfMnk2hR92YLcu/APxtS3+oA52"
    "c9GRiuxA5ENfQn8q0p4JP3RsSFtd+D5ICj7m4kfQAZ0tN7JTl3QoqT6Vgl+58GNAMEaHYh+6zwt+"
    "XKEXz57z/UL535hsSjvGF21Uz+Pak2eoh4096/WfFY1Z+s4n6IeeEtX9UfZ+bMt8hXkTvZyQ79jR"
    "3MLPN0+8LNogD52Ugh/sH/i68hz4tcLt6D/q+5Keih34GOq6MtZvf7WsG/aQDwnjdF0CX+j7uOxl"
    "CTLoE56JmS2T+HU8kYKtT/FpLKU3Jj+UZk6ZJi3clAZ3hRYk8nu2TuWMaIPKHbsefaAlX7Mdor5t"
    "El+FpqRmBzN01flpb6Evn0Y9B0+67E3fwm6XfOzbp67lUoNc1+b/mzdhFELYEdmIb3PoL47p08Rx"
    "zJc1lYq8+rBDqcVFDixUss4audOJIetbfC5ELhXiNzHpnvFO9xdCU/dDbqJ9+jZpKtCalf0IB7bn"
    "urZFzvYo1exRdByfuZ47K2J7Ih1TT48iSy+V/bKvseZkeb98sgyJA1LehSPmnX1nwVcjbaCeg+ZS"
    "8bzQcueF88Kj6BXpBkEO7S1Xs+AGp7e8X/6+VCOPIHMcQ2q/XCoeLK3GLfczWUUZtqDfmkA91g+v"
    "YAkSkAaPtwfpo8jLIMFSl9bTyTL8Rc/gJaTAVyqC9zguFY9j+IceeZsymgYtfsy63OMeSYFabpXH"
    "6iiCdsicLI+8nCaM4Kxa0GwJYy7XltBB2OAdm3EpkzXcIT9yfp3l3JZQTWJCr9YjkJcAj9fUYN6E"
    "5RNOVZLK+d3iNfv8gDUe8jELvkPWkpsnNqV3T5U5Ua5RueU69r3LSdMi8/r58++YQBnx+mM4Ye3w"
    "1Pci47ZMvEnYO0v2Uu7zepSLhpr1fEGqITobQxnfUz+PHXmj+PGyQyueatZrGhBhdV1GLXcRDdiz"
    "8c/coHb+eTTkq5+JlEup+Yf1hbAsk3qUWg79zmU/4D1pORyqiqYqt43OEYxHh1Z0wn3zc5VzOGNl"
    "rj0SnlHU79kB26zJ8Y79ALspe3kR+f0xPY9obXD4hNxAVkeAt5SNzaMRy9hhYRTS4aoKqygbztvo"
    "W2Eo55JLpRwCsUwkg/W+vXzkcw6FvKejz4Rk8s+aR8V9wIJZpmN6jWKlNdoPjyj/NedfmgJ/SShR"
    "bLVEO63K63mNqETll7TmVsa0FEguobRClJiYZSG9YcqkH1ikfN/+MmEbXCWWecbca/xFo2QeU/4b"
    "1rbArSFWfDYmWyTyIUaFJCrDdemM43XruIRQxkr04qQcCO0F8XS01wIFSR/7uGvX/LhtyJoZ+6Vq"
    "zNTenrz/AdFvhnZ+cvN+rw9nSCbvk0nK5UzzrfnwFEjHToNMTpJ8qCeXd1TjI0qYGpzSG62+L9Xv"
    "bPFqQrz2e3lE++XT4mkRtaOW02J4hhxajPnbXk038Zv+s7Tz1xW3iSmPZMonSyYjOT4fo3kZjfY8"
    "/Ih5EV0aziEGxWcgjA2e4CjxaBn5npLwWkG0U5VdlE3McjhF6b80zzuR3pbqfwvv5hb/sht7xbW/"
    "hN3+c2He34so90PlViju4Pdn+gszxa3jP7eTb6k="
)


def _default_sections() -> dict[str, bytes]:
    blob, out, p = zlib.decompress(base64.b64decode(_DEFAULTS_B64)), {}, 0
    while p < len(blob):
        name = blob[p:p + 4].decode(); size = int.from_bytes(blob[p + 4:p + 8], "little")
        out[name] = blob[p + 8:p + 8 + size]; p += 8 + size
    return out


class Strings:
    """The STR section: 1-based string ids, 1024 slots like StarEdit writes."""
    def __init__(self):
        self.items: list[str] = []

    def add(self, s: str) -> int:
        if s in self.items:
            return self.items.index(s) + 1
        self.items.append(s)
        return len(self.items)

    def pack(self, slots: int = 1024) -> bytes:
        if len(self.items) > slots:
            raise ValueError("too many strings")
        head = 2 + 2 * slots
        data, offsets = bytearray(b"\0"), []                   # offset of "" for unused
        for s in self.items:
            offsets.append(head + len(data))
            data += s.encode("latin-1", "replace") + b"\0"
        offsets += [head] * (slots - len(offsets))
        return struct.pack("<H", slots) + struct.pack(f"<{slots}H", *offsets) + bytes(data)


def _feature_locations(m, limit: int, compact: bool = False) -> list[tuple[str, int, int, int, int]]:
    """Named boxes (in tiles) for the terrain features you'll paint by hand.
    Box-shaped features get one box; long diagonal walls get a row of small boxes.
    compact=True (for original-StarCraft maps, which only have 64 locations): one
    box per feature, and one box per wall instead of one per building."""
    from collections import deque

    out: list[tuple[str, int, int, int, int]] = []

    def components(tiles: set) -> list[set]:
        seen, comps = set(), []
        for t in sorted(tiles):                     # sorted: the same order wherever the map was built
            if t in seen:
                continue
            comp, q = set(), deque([t]); seen.add(t)
            while q:
                x, y = q.popleft(); comp.add((x, y))
                for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                    if n in tiles and n not in seen:
                        seen.add(n); q.append(n)
            comps.append(comp)
        return comps

    def bbox(c):
        xs = [x for x, _ in c]; ys = [y for _, y in c]
        return min(xs), min(ys), max(xs) + 1, max(ys) + 1

    def name_raised(c):
        for o in m.objects:
            if (o.x, o.y) in c:
                if o.kind == "start_location": return f"P{o.owner} main (high ground)"
                if o.kind == "cliff_island": return "Cliff island (high, no ramp)"
        x0, y0, x1, y1 = bbox(c)
        if x0 <= m.width / 2 <= x1 and y0 <= m.height / 2 <= y1: return "Centre plateau (high)"
        if x0 == 0 or x1 == m.width: return "Divider plateau (high, no ramp)"
        return "Cliff wall"

    def add_shape(label, c):
        x0, y0, x1, y1 = bbox(c)
        if compact or len(c) >= 0.6 * (x1 - x0) * (y1 - y0):
            out.append((label, x0, y0, x1, y1))
            return
        # diagonal / thin shape: a trail of small boxes along it
        pts = sorted(c)
        step = max(1, len(pts) // max(1, min(12, len(pts) // 12)))
        done = set()
        for x, y in pts[::step]:
            key = (x // 4, y // 4)
            if key in done: continue
            done.add(key)
            out.append((label, x - 1, y - 1, x + 2, y + 2))

    raised = m.cliffs | m.high_ground
    # each main plateau gets one clean box (the square around the start location,
    # stretched to the map edge where the plateau runs there); whatever else is
    # joined onto it is treated as ordinary cliff wall
    for o in sorted((o for o in m.objects if o.kind == "start_location"), key=lambda o: o.owner):
        cx, cy = o.x + 2, o.y + 1.5
        box = {t for t in raised if abs(t[0] + 0.5 - cx) <= 18 and (
            abs(t[1] + 0.5 - cy) <= 18
            or (t[1] < cy and all((t[0], yy) in raised for yy in range(t[1], int(cy))))
            or (t[1] > cy and all((t[0], yy) in raised for yy in range(int(cy), t[1] + 1))))}
        if box:
            out.append((f"P{o.owner} main (high ground)", *bbox(box)))
            raised = raised - box
    for c in sorted(components(raised), key=len, reverse=True):
        add_shape(name_raised(c), c)
    for c in components(m.ramps):
        out.append(("Ramp", *bbox(c)))
    for c in components(m.water):
        out.append(("Water", *bbox(c)))
    for c in components(m.island):
        out.append(("Island ground", *bbox(c)))
    sizes = {"barracks": (4, 3), "depot": (2, 2)}
    walls = getattr(m, "walls", [])
    if compact:
        groups: list[list] = []
        for w_ in walls:
            for g in groups:
                if g[0][3] == w_[3] and any(abs(w_[1] - a[1]) < 10 and abs(w_[2] - a[2]) < 10 for a in g):
                    g.append(w_); break
            else:
                groups.append([w_])
        for g in groups:
            x0 = min(x for _, x, _, _ in g); y0 = min(y for _, _, y, _ in g)
            x1 = max(x + sizes[k][0] for k, x, _, _ in g); y1 = max(y + sizes[k][1] for k, _, y, _ in g)
            out.append((f"P{g[0][3]} wall: Barracks + 2 Depots", x0, y0, x1, y1))
    else:
        for kind, x, y, owner in walls:
            w, h = sizes[kind]
            out.append((f"P{owner} wall: {kind.title()}", x, y, x + w, y + h))
    if len(out) > limit:
        print(f"Note: {len(out)} terrain markers but only {limit} location slots; "
              f"the last {len(out) - limit} were left out.")
        out = out[:limit]
    return out


def build_chk(m, name: str = "Hexagon 6P", description: str = "", seed: int = 1,
              fmt: str = "scx", tileset: str | None = None, terrain: dict | None = None) -> bytes:
    """terrain: optional dict(mtxm, tile, isom, dd2) from generate (Jungle).
    fmt "scx" = Brood War map, "scm" = original StarCraft map (also plays in
    Brood War). Original maps can't use Brood War tilesets and hold 64 locations."""
    if fmt not in ("scx", "scm"):
        raise ValueError("fmt must be 'scx' or 'scm'")
    tileset = tileset or ("twilight" if fmt == "scx" else "jungle")
    era, groups, weights, isom_value = TILESETS[tileset]
    if fmt == "scm" and era > 4:
        raise ValueError(f"{tileset} is a Brood War tileset; .scm maps need badlands, "
                         f"space, installation, ash world or jungle")
    W, H = m.width, m.height
    rnd = random.Random(seed)
    variations, vweights = list(weights), list(weights.values())
    strs = Strings()
    name_id = strs.add(name)
    n_starts = sum(o.kind == "start_location" for o in m.objects)
    desc_id = strs.add(description or (f"{n_starts}-player random map made with bw_mapgen.py." if terrain else
                       f"{n_starts}-player map laid out with bw_mapgen.py. "
                       "Terrain is flat: paint cliffs, ramps and water over the named locations."))
    force_ids = [strs.add(f"Force {i}") for i in range(1, 5)]

    # terrain: plain ground, left/right tile pairs with a random variation each
    tiles = []
    for y in range(H):
        row = []
        for x in range(0, W, 2):
            v = rnd.choices(variations, vweights)[0]
            row += [(groups[0] << 4) | v, (groups[1] << 4) | v]
        tiles += row[:W]
    mtxm = struct.pack(f"<{W * H}H", *tiles)
    isom = struct.pack(f"<{(W // 2 + 1) * (H + 1) * 4}H", *([isom_value] * ((W // 2 + 1) * (H + 1) * 4)))
    tile, dd2, thg2 = mtxm, b"", b""
    if terrain:
        era = terrain.get("era", era)
        if fmt == "scm" and era > 4:
            raise ValueError("Desert, Ice and Twilight are Brood War tilesets: write .scx")
        mtxm = struct.pack(f"<{W * H}H", *terrain["mtxm"])
        tile = struct.pack(f"<{W * H}H", *terrain["tile"])
        isom = struct.pack(f"<{len(terrain['isom'])}H", *terrain["isom"])
        dd2 = terrain["dd2"]
        thg2 = terrain.get("thg2", b"")

    # units: start locations, minerals, geysers (centres in pixels)
    units, serial = bytearray(), 0
    def unit(uid, cx, cy, owner, flags_elems, amount=0):
        nonlocal serial
        serial += 1
        units.extend(struct.pack("<IHHHHHHBBBBIHHII", serial, cx, cy, uid, 0, 0x18,
                                 flags_elems, owner, 100, 100, 100, amount, 0, 0, 0, 0))
    starts = sorted((o for o in m.objects if o.kind == "start_location"), key=lambda o: o.owner)
    if len(starts) > 8:
        raise ValueError("StarCraft maps hold at most 8 start locations")
    slot = {o.owner: i for i, o in enumerate(starts)}
    for o in starts:
        unit(UNIT_START, o.x * 32 + 64, o.y * 32 + 48, slot[o.owner], 0x03)
    for i, o in enumerate(o for o in m.objects if o.kind == "mineral_field"):
        unit(UNIT_MINERAL[i % 3], o.x * 32 + 32, o.y * 32 + 16, NEUTRAL, 0x12, MINERAL_AMOUNT)
    for o in (o for o in m.objects if o.kind == "vespene_geyser"):
        unit(UNIT_GEYSER, o.x * 32 + 64, o.y * 32 + 32, NEUTRAL, 0x13, GAS_AMOUNT)

    # locations: 255 slots in Brood War, 64 in original StarCraft; #64 is "Anywhere"
    slots = 255 if fmt == "scx" else 64
    feats = _feature_locations(m, limit=slots - 1, compact=fmt == "scm")
    mrgn = [b"\0" * 20] * slots
    free = [i for i in range(slots) if i != 63]
    for (label, x0, y0, x1, y1), i in zip(feats, free):
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(W, x1), min(H, y1)
        mrgn[i] = struct.pack("<IIIIHH", x0 * 32, y0 * 32, x1 * 32, y1 * 32, strs.add(label), 0)
    mrgn[63] = struct.pack("<IIIIHH", 0, 0, W * 32, H * 32, strs.add("Anywhere"), 0)

    n = len(starts)
    ownr = bytes([6] * n + [0] * (8 - n) + [0, 0, 0, 0])            # humans, rest inactive
    side = bytes([5] * 8 + [7, 7, 7, 4])                            # user-select race
    forc = bytes([0] * 8) + struct.pack("<4H", *force_ids) + bytes([0x0F, 0x0F, 0x0F, 0x0F])

    d = _default_sections()
    if fmt == "scm":
        # original StarCraft: no Brood War sections, version 59
        secs = [
            ("VER ", struct.pack("<H", 59)), ("IVER", struct.pack("<H", 10)),
            ("VCOD", VCOD), ("IOWN", ownr), ("OWNR", ownr),
            ("ERA ", struct.pack("<H", era)), ("DIM ", struct.pack("<HH", W, H)),
            ("SIDE", side), ("MTXM", mtxm),
            ("PUNI", d["PUNI"]), ("UPGR", d["UPGR"]), ("PTEC", d["PTEC"]),
            ("UNIT", bytes(units)), ("ISOM", isom), ("TILE", tile),
            ("DD2 ", dd2), ("THG2", thg2), ("MASK", b"\xff" * (W * H)), ("STR ", b""),
            ("UPRP", b"\0" * (64 * 20)), ("UPUS", b"\0" * 64),
            ("MRGN", b"".join(mrgn)), ("TRIG", b""), ("MBRF", b""),
            ("SPRP", struct.pack("<HH", name_id, desc_id)), ("FORC", forc),
            ("WAV ", b"\0" * (512 * 4)),
            ("UNIS", d["UNIS"]), ("UPGS", d["UPGS"]), ("TECS", d["TECS"]),
            ("SWNM", b"\0" * (256 * 4)),
        ]
        return _pack_sections(secs, strs)
    secs = [
        ("TYPE", b"RAWB"),                                # Brood War
        ("VER ", struct.pack("<H", 205)),
        ("IVER", struct.pack("<H", 10)),
        ("IVE2", struct.pack("<H", 11)),
        ("VCOD", VCOD),
        ("IOWN", ownr),
        ("OWNR", ownr),
        ("ERA ", struct.pack("<H", era)),
        ("DIM ", struct.pack("<HH", W, H)),
        ("SIDE", side),
        ("MTXM", mtxm),
        ("PUNI", d["PUNI"]), ("UPGR", d["UPGR"]), ("PTEC", d["PTEC"]),
        ("UNIT", bytes(units)),
        ("ISOM", isom),
        ("TILE", tile),
        ("DD2 ", dd2),
        ("THG2", thg2),
        ("MASK", b"\xff" * (W * H)),
        ("STR ", b""),                                    # filled in below
        ("UPRP", b"\0" * (64 * 20)),
        ("UPUS", b"\0" * 64),
        ("MRGN", b"".join(mrgn)),
        ("TRIG", b""),
        ("MBRF", b""),
        ("SPRP", struct.pack("<HH", name_id, desc_id)),
        ("FORC", forc),
        ("WAV ", b"\0" * (512 * 4)),
        ("UNIS", d["UNIS"]), ("UPGS", d["UPGS"]), ("TECS", d["TECS"]),
        ("SWNM", b"\0" * (256 * 4)),
        ("COLR", bytes(range(8))),
        ("PUPx", d["PUPx"]), ("PTEx", d["PTEx"]), ("UNIx", d["UNIx"]),
        ("UPGx", d["UPGx"]), ("TECx", d["TECx"]),
    ]
    return _pack_sections(secs, strs)


def _pack_sections(secs, strs) -> bytes:
    strs_data = strs.pack()
    out = bytearray()
    for nm, data in secs:
        if nm == "STR ":
            data = strs_data
        out += nm.encode("latin-1") + struct.pack("<I", len(data)) + data
    return bytes(out)


def _crypt_table():
    seed, table = 0x00100001, [0] * 0x500
    for i in range(0x100):
        idx = i
        for _ in range(5):
            seed = (seed * 125 + 3) % 0x2AAAAB; hi = (seed & 0xFFFF) << 16
            seed = (seed * 125 + 3) % 0x2AAAAB; lo = seed & 0xFFFF
            table[idx] = hi | lo; idx += 0x100
    return table


_CT = _crypt_table()


def _hash(s: str, kind: int) -> int:
    s1, s2 = 0x7FED7FED, 0xEEEEEEEE
    for ch in s.upper().encode("latin-1"):
        s1 = (_CT[(kind << 8) + ch] ^ (s1 + s2)) & 0xFFFFFFFF
        s2 = (ch + s1 + s2 + (s2 << 5) + 3) & 0xFFFFFFFF
    return s1


def _encrypt(data: bytes, key: int) -> bytes:
    out, s2 = bytearray(), 0xEEEEEEEE
    for i in range(len(data) // 4):
        s2 = (s2 + _CT[0x400 + (key & 0xFF)]) & 0xFFFFFFFF
        v, = struct.unpack_from("<I", data, i * 4)
        c = (v ^ (key + s2)) & 0xFFFFFFFF
        key = ((((~key) << 0x15) + 0x11111111) | (key >> 0x0B)) & 0xFFFFFFFF
        s2 = (v + s2 + (s2 << 5) + 3) & 0xFFFFFFFF
        out += struct.pack("<I", c)
    return bytes(out)


SECTOR_SHIFT = 3


def build_mpq(files: dict[str, bytes], hash_entries: int = 16) -> bytes:
    """MPQ format 0 archive laid out like real StarCraft maps: each file is split
    into 4096-byte sectors behind a sector offset table and flagged "compressed",
    with every sector stored as-is (allowed when compressing wouldn't make it
    smaller). Files aren't encrypted; the hash and block tables are, as the
    format requires."""
    header_size, data = 32, bytearray()
    sector = 512 << SECTOR_SHIFT
    blocks = []
    for name, content in files.items():
        ns = max(1, (len(content) + sector - 1) // sector)
        table_len = (ns + 1) * 4
        offsets = [table_len + min(i * sector, len(content)) for i in range(ns)] + [table_len + len(content)]
        body = struct.pack(f"<{ns + 1}I", *offsets) + content
        blocks.append((header_size + len(data), len(body), len(content), 0x80000200))
        data += body
    ht = [(0xFFFFFFFF, 0xFFFFFFFF, 0xFFFF, 0xFFFF, 0xFFFFFFFF)] * hash_entries
    for bi, name in enumerate(files):
        i = _hash(name, 0) % hash_entries
        while ht[i][4] != 0xFFFFFFFF:
            i = (i + 1) % hash_entries
        ht[i] = (_hash(name, 1), _hash(name, 2), 0, 0, bi)
    ht_raw = b"".join(struct.pack("<IIHHI", *e) for e in ht)
    bt_raw = b"".join(struct.pack("<IIII", *b) for b in blocks)
    ht_pos = header_size + len(data)
    bt_pos = ht_pos + len(ht_raw)
    total = bt_pos + len(bt_raw)
    header = struct.pack("<4sIIHHIIII", b"MPQ\x1a", header_size, total, 0, SECTOR_SHIFT,
                         ht_pos, bt_pos, hash_entries, len(blocks))
    return (header + bytes(data) + _encrypt(ht_raw, _hash("(hash table)", 3))
            + _encrypt(bt_raw, _hash("(block table)", 3)))


def write_scm(m, path: str, name: str = "Hexagon 6P", description: str = "",
              tileset: str = "jungle", terrain: dict | None = None) -> None:
    """Original-StarCraft map (.scm); plays in StarCraft and Brood War."""
    write_scx(m, path, name, description, fmt="scm", tileset=tileset, terrain=terrain)


def write_scx(m, path: str, name: str = "Hexagon 6P", description: str = "",
              fmt: str = "scx", tileset: str | None = None, terrain: dict | None = None) -> None:
    chk = build_chk(m, name=name, description=description, fmt=fmt, tileset=tileset, terrain=terrain)
    archive = build_mpq({
        "staredit\\scenario.chk": chk,
        "(listfile)": b"staredit\\scenario.chk\r\n",
    })
    with open(path, "wb") as f:
        f.write(archive)
    print(f"Saved {path} ({len(archive):,} bytes; scenario.chk {len(chk):,} bytes)")


# ============================================================================
# Batch driver: search seeds, keep the fairest, write maps + previews
# ============================================================================

BUDGET = {2: 50, 3: 60, 4: 70, 5: 70, 6: 80, 7: 300, 8: 300}   # seeds tried per player count


def render_preview(art, m, r, path, px=8):
    """The map in its real tile art, with mineral fields (blue), geysers (green), start
    locations (numbered red discs) and the planned natural walls (Barracks orange,
    Supply Depots yellow) drawn on top."""
    from PIL import ImageDraw, ImageFont
    img = art.render(r["mtxm"], m.width, m.height, px_per_tile=px)
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 20)
    except OSError:
        font = ImageFont.load_default()
    for o in m.objects:
        if o.kind in ("mineral_field", "vespene_geyser"):
            w, h = o.size
            d.rectangle((o.x * px, o.y * px, (o.x + w) * px - 1, (o.y + h) * px - 1),
                        fill=(80, 200, 255) if o.kind == "mineral_field" else (60, 220, 90), outline=(0, 0, 0))
    for kind, wx, wy, owner in getattr(m, "walls", []):
        w, h = (4, 3) if kind == "barracks" else (2, 2)
        d.rectangle((wx * px, wy * px, (wx + w) * px - 1, (wy + h) * px - 1),
                    outline=(255, 150, 40) if kind == "barracks" else (255, 235, 60), width=2)
    for o in m.objects:
        if o.kind == "start_location":
            x, y = (o.x + 2) * px, (o.y + 1.5) * px
            d.ellipse((x - 14, y - 14, x + 14, y + 14), fill=(200, 30, 30), outline=(255, 255, 255), width=2)
            d.text((x, y), str(o.owner), fill=(255, 255, 255), font=font, anchor="mm")
    img.save(path)
    return img


_WALLS = ("cliff", "lake", "moat")


def _is_option(part):
    return part in _WALLS or (part[:1] == "x" and part[1:].isdigit())


def map_code(tileset, n, seed, expansions=0, wall=None):
    """A short code that rebuilds a map exactly (with the same GENERATOR_VERSION),
    e.g. jungle-7p-42, jungle-7p-42-x2, badlands-4p-volcano-moat. A text seed that could
    be read as an option (x7, lake, ...) gets its options joined with ~ instead, and a
    closing ~ if it has none: ice-2p-x7~lake, ice-2p-x7~."""
    seed = str(seed)
    opts = ([f"x{expansions}"] if expansions else []) + ([wall] if wall else [])
    head = f"{tileset}-{n}p-{seed}"
    if _is_option(seed.split("-")[-1]) or "~" in seed:
        return head + "".join("~" + o for o in opts) + ("" if opts else "~")
    return head + "".join("-" + o for o in opts)


def parse_code(code):
    """map_code() backwards: -> dict(tileset, players, seed, expansions, wall)."""
    code = code.strip()
    head, *tilde = code.split("~")
    parts = head.split("-")
    if len(parts) < 3 or not parts[1].endswith("p") or not parts[1][:-1].isdigit() or parts[0] not in ERA:
        raise ValueError(f"not a map code: {code!r} (expected e.g. jungle-7p-42-x2)")
    out = dict(tileset=parts[0], players=int(parts[1][:-1]), expansions=0, wall=None)
    rest = parts[2:]
    opts = [o for o in tilde if o]
    if not tilde:                             # options are the trailing dash parts
        while len(rest) > 1 and _is_option(rest[-1]):
            opts.insert(0, rest.pop())
    for o in opts:
        if not _is_option(o):
            raise ValueError(f"not a map code option: {o!r} in {code!r}")
        if o in _WALLS:
            out["wall"] = o
        else:
            out["expansions"] = int(o[1:])
    out["seed"] = "-".join(rest)              # text seeds may contain dashes
    if not out["seed"]:
        raise ValueError(f"map code has no seed: {code!r}")
    return out


NAME_TEMPLATE = ""                         # blank: a place name picked from the seed (PLACE_NAMES)
DESCRIPTION_TEMPLATE = "{players}-player random map, {bases} bases each."
CODE_IN_DESCRIPTION = True                 # add " Code <code> (bw_mapgen <version>)." to it
TEMPLATE_FIELDS = ("name", "tileset", "players", "seed", "code", "bases", "version", "rush", "spread")

# names for maps whose name is left blank (the first fourteen are make_random_maps.py's)
PLACE_NAMES = (
    "Ashvale", "Briarwood", "Cinder Hollow", "Deepfern", "Emberglade", "Fallow Rise", "Gloomroot",
    "Hearthmoss", "Ironvine", "Junglemere", "Kestrel Pass", "Lowmarsh", "Mirewatch", "Nettlecross",
    "Ambergate", "Blackwater", "Coldharbor", "Dusk Basin", "Eastmarch", "Flintridge", "Greywater",
    "Highfall", "Ivory Reach", "Jadecliff", "Kingsrest", "Lanternfen", "Mossgate", "Northwatch",
    "Oakshade", "Pale Crossing", "Quarry Hill", "Redmoor", "Stonebrook", "Thornfield", "Umber Vale",
    "Vesper Keep", "Willowmere", "Yarrow Bend", "Zephyr Point", "Ashfall", "Bramblecourt",
    "Copperhead", "Drydock", "Eagle Rest", "Fernhollow", "Glasswater", "Hollowmere", "Irongate",
    "Juniper Run", "Krakenfold", "Lostwood", "Marrowfield", "Nightfall", "Old Quarry", "Pinecrest",
    "Ravenhold", "Saltmarsh", "Tidewater", "Underbridge", "Vinewatch", "Wolfden", "Yellowstone Ridge",
)
_BAD_FILE_CHARS = set('<>:"/\\|?*') | {chr(i) for i in range(32)}   # not allowed in Windows file names


def place_name(n, seed):
    """The name a map gets when none is given: fixed by players and seed."""
    return PLACE_NAMES[stream(n, seed, "name") % len(PLACE_NAMES)]


def fill_template(template, **fields):
    """A name or description as typed, with any known placeholder ({players}, {seed}, ...)
    filled in. Anything else - unknown words in braces, stray braces - stays as written,
    so whatever is typed works."""
    import re

    def sub(m):
        if m.group(0) == "{{":
            return "{"
        if m.group(0) == "}}":
            return "}"
        key = m.group(1)
        return str(fields[key]) if key in fields else m.group(0)
    return re.sub(r"\{\{|\}\}|\{(\w+)\}", sub, template)


def map_texts(P, n, seed, style, stats, code, suffix=""):
    """(name, description) written into a map, from NAME_TEMPLATE and DESCRIPTION_TEMPLATE.
    suffix (" 2" when a run repeats a name) is added to the name everywhere it appears."""
    fields = dict(tileset=NICE[P.name], players=n, seed=seed, code=code,
                  bases=style.get("bases per player", 3), version=GENERATOR_VERSION,
                  rush=stats.get("rush", ""), spread=stats.get("rush spread", ""))
    name = (fill_template(NAME_TEMPLATE, **fields).strip() or place_name(n, seed)) + suffix
    desc = fill_template(DESCRIPTION_TEMPLATE, name=name, **fields).strip()
    if CODE_IN_DESCRIPTION and code not in desc:
        if desc and desc[-1] not in ".!?":
            desc += "."
        desc = (desc + " " if desc else "") + f"Code {code} (bw_mapgen {GENERATOR_VERSION})."
    return name, desc


def file_safe(text, fallback="Map"):
    """text without the characters Windows doesn't allow in file or folder names."""
    return " ".join("".join(c for c in text if c not in _BAD_FILE_CHARS).split()).rstrip(".") or fallback


def map_file_stem(n, name):
    """StarCraft's usual file naming, "(4)Lost Temple": the player count, then the map's name."""
    return f"({n}){file_safe(name)}"


def map_file_base(out, n, name):
    """map_file_stem() in folder out; if a run makes two maps with the same name, the later
    ones get 2, 3, ... -> (path without extension, suffix)."""
    for i in range(1, 1000):
        suffix = "" if i == 1 else f" {i}"
        base = os.path.join(out, map_file_stem(n, name) + suffix)
        if not any(os.path.exists(base + ext) for ext in (".scm", ".scx", ".png")):
            return base, suffix
    raise ValueError(f"too many maps named {name!r} in {out}")


def save_map(P, art, out, n, seed, m, r, style, stats, code):
    base, suffix = map_file_base(out, n, map_texts(P, n, seed, style, stats, code)[0])
    name, desc = map_texts(P, n, seed, style, stats, code, suffix)
    ext = "scm" if P.era <= 4 else "scx"
    with contextlib.redirect_stdout(io.StringIO()):
        kw = dict(name=name, terrain=r, description=desc)
        if ext == "scm":
            write_scm(m, f"{base}.scm", **kw)
        else:
            write_scx(m, f"{base}.scx", tileset="twilight", **kw)
    render_preview(art, m, r, f"{base}.png")
    return [f"{base}.{ext}", f"{base}.png"], name, desc


# ---- seed search, optionally over several processes
_WORKER = {}


def _worker_init(tileset, folder, wall):
    global NATURAL_WALL
    NATURAL_WALL = wall
    P = Palette(tileset, folder)
    P.find_ramps(log=lambda *a: None)
    _WORKER["P"] = P


def _evaluate(task, keep=False):
    """Build and check one seed. Returns a summary, plus the map itself if it passed (only
    the parts needed to save it, so it is cheap to send back from a worker process)."""
    n, seed, expansions = task
    t0 = time.time()
    try:
        m, r, style, problems, stats = make_map(n, seed, palette=_WORKER["P"], expansions=expansions)
    except Reject as e:
        return dict(seed=seed, ok=False, why=f"rejected - {str(e)[:70]}", t=time.time() - t0)
    hard = [p for p in problems if not p.startswith("rush")]
    res = dict(seed=seed, ok=bool(stats) and not hard, why=hard[0] if hard else ("" if stats else "no stats"),
               spread=stats.get("rush spread"), rush=stats.get("rush"), t=time.time() - t0)
    if res["ok"] or keep:
        terrain = {k: r[k] for k in ("mtxm", "tile", "isom", "dd2", "thg2", "era")}
        res["map"] = (m, terrain, style, stats)
    return res


def _results_in_order(tasks, jobs, init_args):
    """Yield _evaluate() results in task order. With jobs > 1 the seeds are built in
    parallel (a few ahead of the one being looked at), but the caller still sees them in
    seed order, so a parallel run keeps exactly the maps a single-process run would."""
    if jobs <= 1:
        if not _WORKER:
            _worker_init(*init_args)
        for task in tasks:
            yield _evaluate(task, keep=True)
        return
    pool = concurrent.futures.ProcessPoolExecutor(jobs, initializer=_worker_init, initargs=init_args)
    try:
        pending = collections.deque()
        tasks = iter(tasks)
        for task in tasks:
            pending.append(pool.submit(_evaluate, task))
            if len(pending) >= 2 * jobs:
                break
        while pending:
            res = pending.popleft().result()
            nxt = next(tasks, None)
            if nxt is not None:
                pending.append(pool.submit(_evaluate, nxt))
            yield res
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def search(P, art, out, n, seeds, keep, target, log=print, expansions=0, jobs=1, wall=None):
    """Try the given seeds in order; keep the `keep` fairest maps that pass every check
    (uneven rush distances are tolerated and ranked), writing each one as soon as it
    enters the top `keep`, so an interrupted run still leaves its best maps on disk.
    Stops early once `keep` maps are within `target` % rush spread."""
    good = []                                   # (spread, seed, info, files)
    init_args = (P.name, P.folder, wall)
    gen = _results_in_order(((n, sd, expansions) for sd in seeds), jobs, init_args)
    for res in gen:
        seed = res["seed"]
        if not res["ok"]:
            log(f"  seed {seed}: {'' if res['why'].startswith('rejected') else 'failed - '}{res['why']}")
            continue
        spread = res["spread"]
        log(f"  seed {seed}: ok, rush {res['rush']} tiles, spread {spread}%  ({res['t']:.0f}s)")
        if len(good) < keep or spread < good[-1][0]:
            m, r, style, stats = res["map"]
            code = map_code(P.name, n, seed, expansions, wall)
            info = dict(code=code, version=GENERATOR_VERSION, players=n, seed=seed, size=m.width,
                        spread=spread, **style, **stats, walls=[list(w) for w in getattr(m, "walls", [])])
            if len(good) >= keep:               # make room first, so the new map can take the
                for f in good.pop()[3]:         # name (and file name) of the one it replaces
                    if os.path.exists(f):
                        os.remove(f)
            files, info["name"], info["description"] = save_map(P, art, out, n, seed, m, r, style, stats, code)
            good.append((spread, seed, info, files))
            good.sort(key=lambda g: g[0])
        if len(good) >= keep and all(g[0] <= target for g in good):
            gen.close()
            break
    return good


def overview(paths, labels, out_path, thumb=420):
    """All previews side by side, captioned."""
    from PIL import Image, ImageDraw, ImageFont
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 18)
    except OSError:
        font = ImageFont.load_default()
    cols = min(4, len(paths))
    rows = (len(paths) + cols - 1) // cols
    pad, cap = 12, 30
    sheet = Image.new("RGB", (cols * (thumb + pad) + pad, rows * (thumb + cap + pad) + pad), (24, 24, 24))
    d = ImageDraw.Draw(sheet)
    for i, (p, label) in enumerate(zip(paths, labels)):
        with Image.open(p) as src:
            im = src.copy()
        im.thumbnail((thumb, thumb))
        x = pad + (i % cols) * (thumb + pad)
        y = pad + (i // cols) * (thumb + cap + pad)
        d.text((x, y + 4), label, fill=(235, 235, 235), font=font)
        sheet.paste(im, (x, y + cap))
    sheet.save(out_path)


# ---------------------------------------------------------------- setup check (--check)
GENERATOR_PACKAGES = (("numpy", "numpy"), ("scipy", "scipy"), ("PIL", "Pillow"))   # (import, pip name)
TILESET_EXTS = ("cv5", "vf4", "vx4ex", "vr4", "wpe")


def _which(cmd):
    import shutil
    return shutil.which(cmd)


def _owner_package(path):
    """The distribution package a file comes from (rpm or dpkg), or ''."""
    import subprocess
    if not path:
        return ""
    for cmd in (["rpm", "-qf", "--qf", "%{NAME}", path], ["dpkg", "-S", path]):
        if not _which(cmd[0]):
            continue
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        if out.returncode == 0 and out.stdout.strip():
            name = out.stdout.strip().splitlines()[0]
            return name.split(":")[0].strip() if cmd[0] == "dpkg" else name.strip()
    return ""


def install_hints(manager, owner, missing_pip, need_tk, python="python3"):
    """Commands that install what's missing. manager: 'apt', 'dnf', 'pacman', 'zypper' or None;
    owner: the package this Python comes from ('' if not from one). Tkinter comes in a
    package matching the exact Python: on Enterprise Linux 9, python3.12 needs
    python3.12-tkinter (python3-tkinter only serves the system's Python 3.9), and Debian's
    /usr/bin/python3.12 belongs to python3.12-minimal, whose Tkinter is python3.12-tk."""
    out = []
    base = owner[:-len("-minimal")] if owner.endswith("-minimal") else owner
    versioned = base.startswith("python3.") and base[len("python3."):].isdigit()
    if need_tk:
        if manager == "apt":
            out.append(f"sudo apt install {base + '-tk' if versioned else 'python3-tk'}")
        elif manager == "dnf":
            out.append(f"sudo dnf install {(base or 'python3') + '-tkinter'}")
            out.append("(if dnf stops at a repository that won't load, add --disablerepo=NAME for that repository)")
        elif manager == "pacman":
            out.append("sudo pacman -S tk")
        elif manager == "zypper":
            out.append(f"sudo zypper install {(base or 'python3') + '-tk'}")
        else:
            out.append("install Tkinter for this Python from your system's packages")
        if not owner:
            out.append(f"({python} isn't from a system package: add Tkinter the way that Python was installed)")
        out.append("or, without system packages (uv's own Python builds include Tkinter, https://docs.astral.sh/uv/):")
        out.append("  uv venv --managed-python --python 3.12 .venv && . .venv/bin/activate && "
                   "uv pip install -r requirements-gui.txt")
    if missing_pip:
        out.append(f"{python} -m pip install --user {' '.join(missing_pip)}   "
                   f"(or: {python} -m pip install -r requirements-gui.txt)")
        out.append(f"(if pip refuses with 'externally-managed-environment': {python} -m venv "
                   "--system-site-packages .venv && . .venv/bin/activate && pip install -r requirements-gui.txt)")
    return out


def tk_bundles_x11(root):
    """True if this Tk draws on X11 with its own built-in copy of Xlib (uv's and other
    python-build-standalone Pythons do this): then no system libX11 is loaded in the process.
    tkinterdnd2's library links the system libX11, and two copies of Xlib on one display
    abort with "[xcb] Unknown sequence number", so drag and drop must stay off."""
    try:
        if root.tk.call("tk", "windowingsystem") != "x11":
            return False
        with open("/proc/self/maps") as f:
            return not any("/libX11.so" in line for line in f)
    except Exception:
        return False


def check_environment(tileset_dir=FOLDER, tk_root=None):
    """What this machine has for the generator and the desktop app. Returns a dict with
    rows [(kind, text)] where kind is 'head', 'ok', 'fail' or 'note'; hints (install
    commands); generator_ready; app_ready. Needs only the standard library."""
    import importlib
    import importlib.metadata as md
    import importlib.util
    rows, missing_pip, need_tk = [], [], False
    py = sys.executable or "python3"
    rows.append(("head", f"Python ({py})"))
    v = sys.version_info
    rows.append(("ok" if v >= (3, 9) else "fail", f"Python {v.major}.{v.minor}.{v.micro}" +
                 ("" if v >= (3, 9) else " (needs 3.9 or newer)")))
    gen_ok = v >= (3, 9)
    rows.append(("head", "Generator (bw_mapgen.py)"))
    for mod, pip in GENERATOR_PACKAGES:
        if importlib.util.find_spec(mod) is None:
            rows.append(("fail", f"{pip} missing"))
            missing_pip.append(pip)
            gen_ok = False
        else:
            try:
                ver = md.version(pip)
            except md.PackageNotFoundError:
                ver = "(version unknown)"
            rows.append(("ok", f"{pip} {ver}"))
    rows.append(("head", "Desktop app (mapgen_gui.py)"))
    app_ok = gen_ok
    try:
        import tkinter
        rows.append(("ok", f"Tkinter (Tk {tkinter.TkVersion})"))
        tk_ok = True
    except ImportError:
        rows.append(("fail", "Tkinter missing"))
        need_tk, app_ok, tk_ok = True, False, False
    if tk_ok and importlib.util.find_spec("PIL") is not None:
        try:
            importlib.import_module("PIL.ImageTk")
            rows.append(("ok", "Pillow ImageTk (map previews in the app)"))
        except ImportError:
            rows.append(("note", "Pillow ImageTk not usable: previews won't show in the app"))
    if importlib.util.find_spec("tkinterdnd2") is not None:
        try:
            ver = md.version("tkinterdnd2")
        except md.PackageNotFoundError:
            ver = ""
        bundled = False
        if tk_ok and sys.platform.startswith("linux") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            root, made = tk_root, False
            try:
                if root is None:
                    import tkinter
                    root, made = tkinter.Tk(), True
                    root.withdraw()
                bundled = tk_bundles_x11(root)
            except Exception:
                pass
            finally:
                if made:
                    root.destroy()
        if bundled:
            rows.append(("note", f"tkinterdnd2 {ver} installed, but this Python's Tk has X11 built in (as uv's "
                                 "Python builds do), and drag and drop would crash it, so the app keeps it off. "
                                 "Browse and the file picker work; for drag and drop use a system Python with its "
                                 "Tkinter package.".replace("  ", " ")))
        else:
            rows.append(("ok", f"tkinterdnd2 {ver} (drag and drop)".replace("  ", " ")))
    else:
        rows.append(("note", "tkinterdnd2 missing: drag and drop is off (Browse and the file picker still work)"))
        missing_pip.append("tkinterdnd2")
    if sys.platform.startswith("linux"):
        if _which("xdg-open"):
            rows.append(("ok", "xdg-open (opens folders and previews)"))
        else:
            rows.append(("note", "xdg-open missing: the Show/Open buttons won't work (package xdg-utils)"))
        if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            rows.append(("ok", "a display is available"))
        else:
            rows.append(("note", "no display found ($DISPLAY / $WAYLAND_DISPLAY): the app needs a desktop "
                                 "session; the command line works anyway"))
    rows.append(("head", f"Tileset files ({tileset_dir})"))
    ready = []
    for t in ORDER:
        if t == "install":
            continue
        have = sum(os.path.isfile(os.path.join(tileset_dir, f"{t}.{e}")) for e in TILESET_EXTS)
        if have == len(TILESET_EXTS):
            rows.append(("ok", f"{t} ready"))
            ready.append(t)
        elif have:
            rows.append(("note", f"{t}: {have} of {len(TILESET_EXTS)} files"))
    if not ready:
        rows.append(("note", "no complete tileset yet: link or drop the files in the app, or see tileset/README.md"))
    manager = next((m for m, cmd in (("apt", "apt-get"), ("dnf", "dnf"), ("pacman", "pacman"),
                                     ("zypper", "zypper")) if _which(cmd)), None)
    owner = _owner_package(os.path.realpath(py)) if need_tk else ""
    hints = install_hints(manager, owner, missing_pip, need_tk, os.path.basename(py))
    return dict(rows=rows, hints=hints, generator_ready=gen_ok, app_ready=app_ok, tilesets=ready)


def format_check(result, color=False):
    marks = {"ok": ("✔", "32"), "fail": ("✘", "31"), "note": ("•", "33")}
    lines = []
    for kind, text in result["rows"]:
        if kind == "head":
            lines.append(text)
        else:
            mark, code = marks[kind]
            lines.append(f"  {chr(27)}[{code}m{mark}{chr(27)}[0m {text}" if color else f"  {mark} {text}")
    if result["hints"]:
        lines += ["", "To install what's missing:"] + ["  " + h for h in result["hints"]]
    lines.append("")
    if result["app_ready"]:
        lines.append("Ready: python3 mapgen_gui.py  (or the command line: python3 bw_mapgen.py --help)")
    elif result["generator_ready"]:
        lines.append("The command line is ready (python3 bw_mapgen.py --help); the desktop app needs the items marked ✘.")
    else:
        lines.append("Not ready yet: install the items marked ✘ above.")
    return "\n".join(lines)


def main(argv=None):
    global NATURAL_WALL, NAME_TEMPLATE, DESCRIPTION_TEMPLATE, CODE_IN_DESCRIPTION
    p = argparse.ArgumentParser(description="Random StarCraft / Brood War maps.",
                                formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--players", type=int, nargs="+", default=list(range(2, 9)), help="player counts (2-8)")
    p.add_argument("--tileset", default="jungle", choices=[t for t in ORDER if t != "install"])
    p.add_argument("--tileset-dir", default=FOLDER, help="folder with the tileset's .cv5 .vf4 .vr4 .vx4ex .wpe")
    p.add_argument("--out", default="maps", help="output folder")
    p.add_argument("--keep", type=int, default=1, help="maps to keep per player count")
    p.add_argument("--tries", type=int, default=None, help="seeds to try per player count (default: 50-300 by count)")
    p.add_argument("--seed-start", default="1",
                   help="first seed to try; 'random' picks a random start (printed, so the run can be repeated)")
    p.add_argument("--seed", default=None,
                   help="build exactly this seed (a number or any text) instead of searching")
    p.add_argument("--code", default=None,
                   help="rebuild a map from its code, e.g. jungle-7p-42-x2 (sets tileset, players, seed, ...)")
    p.add_argument("--target", type=float, default=10.0, help="stop once kept maps are within this rush spread (%%)")
    p.add_argument("--expansions", type=int, choices=[0, 1, 2], default=0,
                   help="extra bases per player beyond main, natural and shared third: 1 = a 4th, "
                        "2 = a 4th and a 5th (5-player maps grow to 256x256)")
    p.add_argument("--natural-wall", choices=["random", "cliff", "lake", "moat"], default="random",
                   help="what walls in each natural: cliffs, a lake on one flank, or a moat")
    p.add_argument("--jobs", type=int, default=os.cpu_count() or 1,
                   help="seeds built at once (processes); results are the same for any value")
    p.add_argument("--name", default=NAME_TEMPLATE,
                   help="map name, used as typed (files are named like \"(4)Lost Temple.scm\"); "
                        "blank: a place name picked from the seed. May use "
                        + ", ".join("{" + f + "}" for f in TEMPLATE_FIELDS if f != "name"))
    p.add_argument("--description", default=DESCRIPTION_TEMPLATE,
                   help="map description, used as typed; may use the same {...} as --name, and {name}")
    p.add_argument("--no-code-in-description", action="store_true",
                   help="don't add the map code and generator version to the description")
    p.add_argument("--quiet", action="store_true", help="only print the maps kept")
    p.add_argument("--check", action="store_true",
                   help="check this machine's setup (Python, packages, Tkinter, tileset files), "
                        "print install commands for anything missing, and exit")
    args = p.parse_args(argv)
    if args.check:
        result = check_environment(os.path.abspath(args.tileset_dir))
        print(format_check(result, color=sys.stdout.isatty()))
        sys.exit(0 if result["app_ready"] else 1)
    import importlib.util
    if any(importlib.util.find_spec(mod) is None for mod, _ in GENERATOR_PACKAGES):
        print(format_check(check_environment(os.path.abspath(args.tileset_dir)), color=sys.stdout.isatty()))
        sys.exit(1)
    if args.code:
        c = parse_code(args.code)
        args.tileset, args.players, args.seed = c["tileset"], [c["players"]], c["seed"]
        args.expansions, args.natural_wall = c["expansions"], c["wall"] or "random"
    for n in args.players:
        if not 2 <= n <= 8:
            p.error("players must be 2-8")
    if args.seed_start == "random":
        args.seed_start = str(random.SystemRandom().randrange(1, 10 ** 6))
        print(f"random seed start: {args.seed_start}  (repeat with --seed-start {args.seed_start})")
    if not args.seed_start.isdigit():
        p.error("--seed-start must be a whole number or 'random'")
    NATURAL_WALL = None if args.natural_wall == "random" else args.natural_wall
    NAME_TEMPLATE, DESCRIPTION_TEMPLATE = args.name, args.description
    CODE_IN_DESCRIPTION = not args.no_code_in_description
    os.makedirs(args.out, exist_ok=True)
    P = Palette(args.tileset, args.tileset_dir)
    P.find_ramps(log=lambda *a: None)
    art = Art(args.tileset, args.tileset_dir)
    _WORKER["P"] = P
    log = (lambda *a: None) if args.quiet else print
    kept = []
    for n in args.players:
        t0 = time.time()
        size = 256 if args.expansions and n == 5 else SIZE[n]
        if args.seed is not None:
            seeds = [args.seed if not args.seed.lstrip("-").isdigit() else int(args.seed)]
            print(f"{n} players, seed {args.seed} ({size}x{size}, {NICE[args.tileset]}):")
        else:
            first = int(args.seed_start)
            seeds = range(first, first + (args.tries or BUDGET[n]))
            print(f"{n} players ({size}x{size}, {NICE[args.tileset]}, {3 + args.expansions} bases each), "
                  f"seeds {seeds.start}-{seeds.stop - 1}:")
        good = search(P, art, args.out, n, seeds, args.keep if args.seed is None else 1,
                      args.target if args.seed is None else 1e9, log, args.expansions,
                      1 if args.seed is not None else args.jobs, NATURAL_WALL)
        if not good:
            print("  no map passed the checks")
        for spread, seed, info, files in good:
            print(f"  kept \"{info['name']}\" ({info['code']}): rush {info['rush']} tiles, spread {spread}%, "
                  f"natural {info['natural']}, centre {info['centre']}, {info['natural wall']} naturals"
                  f"  -> {os.path.basename(files[0])}")
            kept.append((info, files))
        print(f"  ({time.time() - t0:.0f}s)")
    if kept:
        with open(os.path.join(args.out, "maps.json"), "w") as f:
            json.dump([dict(info, files=[os.path.basename(p) for p in files]) for info, files in kept],
                      f, indent=1, default=str)
        overview([f[1] for _, f in kept],
                 [(i["name"] if len(i["name"]) <= 28 else i["name"][:27] + "…") +
                  f"  ·  {i['code']}  ·  {i['spread']}%" for i, _ in kept],
                 os.path.join(args.out, "overview.png"))
        print(f"wrote {len(kept)} maps, maps.json and overview.png to {args.out}/")


if __name__ == "__main__":
    main()
