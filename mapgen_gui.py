#!/usr/bin/env python3
"""
mapgen_gui.py - desktop front end for bw_mapgen.py (Tkinter; made for Linux).

    python3 mapgen_gui.py                          # open the window
    python3 mapgen_gui.py --install-desktop-entry  # add SCBW-MapGen to your applications menu

In the window you can:
  * link StarCraft's tileset files: type or browse to the folder you extracted or
    downloaded them to (it's searched, subfolders too, and the files are copied into
    ./tileset), drop files or whole folders onto the window, or pick files;
  * set every generator option (players, tileset, expansions, natural walls, seeds ...);
  * write the map name and description shown in the game lobby, with placeholders such
    as {players} or {seed} filled in for each map;
  * generate, follow the progress, cancel, and open the maps and previews.

Needs Tkinter and what bw_mapgen.py needs (numpy, scipy, Pillow); drag and drop needs
tkinterdnd2, and without it the window works the same, with Browse and Add files instead.
Drag and drop stays off on Pythons whose Tk has X11 built in (uv's builds): loading it
there crashes X11. SCBW_MAPGEN_DND=0 turns it off anywhere, =1 forces it on.
`python3 mapgen_gui.py --check` (or the Check setup button) says what is missing on this
machine and how to install it.
Your folder and settings are remembered in ~/.config/scbw-mapgen/gui.json.
"""
import argparse
import collections
import datetime
import json
import os
import shutil
import signal
import subprocess
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import bw_mapgen as G  # noqa: E402

GENERATOR = os.path.join(HERE, "bw_mapgen.py")
CONFIG = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                      "scbw-mapgen", "gui.json")
EXTS = ("cv5", "vf4", "vx4ex", "vr4", "wpe")
TILESETS = [t for t in G.ORDER if t != "install"]
WANTED = {f"{t}.{e}" for t in TILESETS for e in EXTS}          # the only files ever copied
SCAN_LIMIT = 200_000                                           # files looked at per folder scan
SAMPLE = dict(tileset="Jungle", players=6, seed=20, code="jungle-6p-20-x2", bases=5,
              version=G.GENERATOR_VERSION, rush=171, spread=7.6)


# ================================================================ tileset files
def tileset_state(folder):
    out = {}
    for t in TILESETS:
        files = {e: os.path.isfile(os.path.join(folder, f"{t}.{e}")) for e in EXTS}
        out[t] = dict(nice=G.NICE[t], files=files, complete=all(files.values()),
                      format="scm" if G.ERA[t] <= 4 else "scx")
    return out


def looks_like_install(folder):
    """A StarCraft install keeps its tilesets packed in CASC archives, not as loose files."""
    names = {n.lower() for n in os.listdir(folder)} if os.path.isdir(folder) else set()
    return bool(names & {".build.info", "starcraft.exe", "x86_64", "x86"}) or \
        os.path.isdir(os.path.join(folder, "Data", "data"))


def _copy_in(path, dest):
    """Copy one tileset file into dest under its lower-case name. -> 'copied' or 'already'."""
    key = os.path.basename(path).lower()
    target = os.path.join(dest, key)
    if os.path.isfile(target) and os.path.getsize(target) == os.path.getsize(path):
        with open(target, "rb") as a, open(path, "rb") as b:
            if a.read() == b.read():
                return "already"
    os.makedirs(dest, exist_ok=True)
    shutil.copyfile(path, target + ".part")
    os.replace(target + ".part", target)
    return "copied"


def scan_and_link(src, dest):
    """Find tileset files anywhere under src (names matched ignoring case) and copy them
    into dest under lower-case names. Returns (copied, already, looked_at)."""
    found, looked = {}, 0
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            looked += 1
            key = f.lower()
            if key in WANTED and key not in found:
                found[key] = os.path.join(root, f)
        if looked >= SCAN_LIMIT or len(found) == len(WANTED):
            break
    copied, already = [], []
    for key, path in sorted(found.items()):
        (copied if _copy_in(path, dest) == "copied" else already).append(key)
    return copied, already, looked


def add_paths(paths, dest):
    """Files and folders dropped or picked: folders are scanned, tileset files copied,
    anything else skipped. -> (copied, already, skipped, hints)."""
    copied, already, skipped, hints = [], [], [], []
    for p in paths:
        if os.path.isdir(p):
            c, a, _ = scan_and_link(p, dest)
            copied += c
            already += a
            if not c and not a:
                hints.append(no_files_hint(p))
        elif os.path.isfile(p) and os.path.basename(p).lower() in WANTED:
            (copied if _copy_in(p, dest) == "copied" else already).append(os.path.basename(p).lower())
        else:
            skipped.append(os.path.basename(p))
    return copied, already, skipped, hints


def no_files_hint(folder):
    if looks_like_install(folder):
        return (f"No tileset files in {folder}. This looks like a StarCraft install: its tilesets are "
                "packed inside the game's CASC archive. Extract the TileSet folder first (for example "
                "with CascView), then link the folder you extracted to.")
    return (f"No tileset files in {folder}. Point this at the folder holding the extracted files "
            "(jungle.cv5, jungle.vf4, ...).")


# ================================================================ generator runs
def build_args(s, out_dir, tileset_dir):
    """Settings -> bw_mapgen.py arguments. Raises ValueError on bad input."""
    a = ["--out", out_dir, "--tileset-dir", tileset_dir]
    mode = s.get("seedMode", "search")
    if mode == "code":
        code = str(s.get("code", "")).strip()
        G.parse_code(code)                                     # raises ValueError if malformed
        a.append("--code=" + code)
    else:
        tileset = s.get("tileset", "jungle")
        if tileset not in TILESETS:
            raise ValueError(f"unknown tileset {tileset!r}")
        players = sorted({int(p) for p in s.get("players", [])})
        if not players or any(not 2 <= p <= 8 for p in players):
            raise ValueError("pick at least one player count from 2 to 8")
        a += ["--tileset", tileset, "--players", *map(str, players)]
        a += ["--expansions", str(int(s.get("expansions", 0)))]
        wall = s.get("naturalWall", "random")
        if wall not in ("random", "cliff", "lake", "moat"):
            raise ValueError("natural wall must be random, cliff, lake or moat")
        a += ["--natural-wall", wall]
        if mode == "exact":
            seed = str(s.get("seed", "")).strip()
            if not seed:
                raise ValueError("type a seed (a number or any text)")
            a.append("--seed=" + seed)                         # "=": a seed may start with "-"
        else:
            start = "random" if mode == "random" else str(int(s.get("seedStart", 1)))
            a += ["--seed-start", start, "--keep", str(max(1, int(s.get("keep", 1)))),
                  "--target", str(float(s.get("target", 10)))]
            if s.get("tries"):
                a += ["--tries", str(max(1, int(s["tries"])))]
    a += ["--jobs", str(max(1, int(s.get("jobs") or (os.cpu_count() or 1))))]
    name = str(s.get("name", G.NAME_TEMPLATE))
    desc = str(s.get("description", G.DESCRIPTION_TEMPLATE))
    # "--name=..." so a name starting with "-" (like -=Kurse=-) isn't read as an option
    a += ["--name=" + name, "--description=" + desc]
    if not s.get("codeInDescription", True):
        a.append("--no-code-in-description")
    return a


OLD_DEFAULT_NAME = "Random {tileset} ({players}p)"        # saved by earlier versions: now means blank


def preview_texts(name, desc, with_code):
    """What the sample map (6 players, seed 20) would be called. -> (name, description, file
    name); the name and file name are blank until a name is typed."""
    n = G.fill_template(name, **SAMPLE).strip()
    d = G.fill_template(desc, name=n, **SAMPLE).strip()
    if with_code and SAMPLE["code"] not in d:
        if d and d[-1] not in ".!?":
            d += "."
        d = (d + " " if d else "") + f"Code {SAMPLE['code']} (bw_mapgen {G.GENERATOR_VERSION})."
    return n, d, (G.map_file_stem(SAMPLE["players"], n) + ".scm") if n else ""


def run_folder_name(name, when):
    """A run's folder: the map name (placeholders left out), then the date and time."""
    blank = {f: "" for f in G.TEMPLATE_FIELDS}
    return f"{G.file_safe(G.fill_template(name, **blank), fallback='Maps')} {when:%Y-%m-%d %H%M%S}"


class Job:
    """One bw_mapgen.py run in a subprocess (its own process group, so cancelling also
    stops the generator's worker processes)."""

    def __init__(self, args, out_dir):
        self.args, self.out_dir = args, out_dir
        self.log = collections.deque(maxlen=5000)
        self.returncode = None
        self.cancelled = False
        self.proc = subprocess.Popen([sys.executable, "-u", GENERATOR] + args, cwd=HERE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                     encoding="utf-8", errors="replace", bufsize=1, start_new_session=True)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            self.log.append(line.rstrip("\n"))

    @property
    def running(self):
        if self.returncode is None:
            self.returncode = self.proc.poll()
        return self.returncode is None

    def cancel(self):
        if not self.running:
            return
        self.cancelled = True
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            self.returncode = self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(self.proc.pid, signal.SIGKILL)

    def results(self):
        path = os.path.join(self.out_dir, "maps.json")
        if not os.path.isfile(path):
            return []
        with open(path) as f:
            maps = json.load(f)
        for m in maps:
            m["paths"] = {os.path.splitext(f)[1][1:]: os.path.join(self.out_dir, f) for f in m.get("files", [])}
        return maps


def summarize(log):
    """Progress from the generator's output: (player count, seeds tried, best spread, maps kept)."""
    count, tried, best, kept = None, 0, None, 0
    for line in log:
        s = line.strip()
        if line[:1].isdigit() and " players" in line:
            count, tried, best = line.split()[0], 0, None
        elif s.startswith("seed "):
            tried += 1
            if ", spread " in s:
                try:
                    v = float(s.split(", spread ")[1].split("%")[0])
                    best = v if best is None else min(best, v)
                except ValueError:
                    pass
        elif s.startswith("kept "):
            kept += 1
    return count, tried, best, kept


def load_config():
    try:
        with open(CONFIG) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    try:
        os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
        with open(CONFIG, "w") as f:
            json.dump(cfg, f, indent=1)
    except OSError:
        pass


def open_path(path):
    """Open a file or folder with the desktop's default program."""
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    try:
        subprocess.Popen([opener, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True
    except OSError:
        return False


def install_desktop_entry():
    """Write ~/.local/share/applications/scbw-mapgen.desktop so the app is in the menu."""
    apps = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "applications")
    os.makedirs(apps, exist_ok=True)
    path = os.path.join(apps, "scbw-mapgen.desktop")
    with open(path, "w") as f:
        f.write("[Desktop Entry]\nType=Application\nName=SCBW-MapGen\n"
                "Comment=Random StarCraft: Brood War maps\n"
                f'Exec="{sys.executable}" "{os.path.abspath(__file__)}"\n'
                f"Path={HERE}\nTerminal=false\nCategories=Game;StrategyGame;\n")
    return path


# ================================================================ the window
def run_app(tileset_dir, maps_dir):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter.scrolledtext import ScrolledText
    root = tk.Tk()
    has_dnd, dnd_off = False, "drag and drop needs: pip install tkinterdnd2"
    want = os.environ.get("SCBW_MAPGEN_DND", "auto").lower()     # auto, 0 (off) or 1 (force on)
    try:
        from tkinterdnd2 import DND_FILES, TkinterDnD
    except Exception:
        pass
    else:
        if want in ("0", "off", "no"):
            dnd_off = "drag and drop is off (SCBW_MAPGEN_DND=0)"
        elif want not in ("1", "on", "yes") and G.tk_bundles_x11(root):
            dnd_off = "drag and drop is off: this Python's Tk has X11 built in, which it would crash"
        else:
            try:
                TkinterDnD.require(root)
                has_dnd = True
            except Exception as e:                      # tkdnd won't load here
                dnd_off = f"drag and drop is off: {e}"
    try:
        from PIL import Image, ImageTk
    except ImportError:                                 # previews only; generation still works
        Image = ImageTk = None

    cfg = load_config()
    root.title(f"SCBW-MapGen  ·  generator {G.GENERATOR_VERSION}")
    root.geometry("1280x900")
    root.minsize(1000, 700)
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")
    style.configure("Head.TLabel", font=("TkDefaultFont", 11, "bold"))
    style.configure("Sub.TLabel", foreground="#666")
    style.configure("Ok.TLabel", foreground="#1f8a4c")
    style.configure("Bad.TLabel", foreground="#c0392b")
    style.configure("Warn.TLabel", foreground="#a06b00")
    style.configure("Accent.TButton", font=("TkDefaultFont", 10, "bold"))

    S = {"job": None, "results": [], "photo": None, "last_lines": -1}
    root.columnconfigure(0, weight=1, uniform="col")
    root.columnconfigure(1, weight=1, uniform="col")
    root.rowconfigure(0, weight=1)
    left = ttk.Frame(root, padding=(12, 12, 6, 12))
    right = ttk.Frame(root, padding=(6, 12, 12, 12))
    left.grid(row=0, column=0, sticky="nsew")
    right.grid(row=0, column=1, sticky="nsew")
    left.columnconfigure(0, weight=1)
    right.columnconfigure(0, weight=1)

    def section(parent, row, title, sub=None, expand=False):
        f = ttk.LabelFrame(parent, padding=10, labelwidget=ttk.Label(parent, text=title, style="Head.TLabel"))
        f.grid(row=row, column=0, sticky="nsew", pady=(0, 10))
        f.columnconfigure(0, weight=1)
        if expand:
            parent.rowconfigure(row, weight=1)
        if sub:
            ttk.Label(f, text=sub, style="Sub.TLabel", wraplength=560, justify="left").grid(
                row=0, column=0, columnspan=4, sticky="w", pady=(0, 6))
        return f

    def set_msg(label, text, kind=""):
        label.configure(text=text, style={"ok": "Ok.TLabel", "bad": "Bad.TLabel", "warn": "Warn.TLabel"}.get(kind, "TLabel"))

    # ------------------------------------------------------------ 1 tileset files
    f1 = section(left, 0, "1 · Tileset files",
                 "Maps are drawn with StarCraft's own tiles. Each tileset needs five files "
                 "(.cv5 .vf4 .vx4ex .vr4 .wpe) from your copy of the game.")
    ttk.Label(f1, text="Folder with the extracted or downloaded files (subfolders are searched too)").grid(
        row=1, column=0, columnspan=4, sticky="w")
    folder = tk.StringVar(value=cfg.get("lastFolder", os.path.expanduser("~/Downloads")))
    row = ttk.Frame(f1)
    row.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(2, 6))
    row.columnconfigure(0, weight=1)
    folder_entry = ttk.Entry(row, textvariable=folder)
    folder_entry.grid(row=0, column=0, sticky="ew")
    ttk.Button(row, text="Browse…", command=lambda: browse_folder()).grid(row=0, column=1, padx=(6, 0))
    ttk.Button(row, text="Link folder", command=lambda: link_folder()).grid(row=0, column=2, padx=(6, 0))
    ttk.Button(row, text="Check setup", command=lambda: show_check()).grid(row=0, column=3, padx=(6, 0))

    drop = tk.Label(f1, height=3, relief="groove", bd=2, fg="#555", cursor="hand2",
                    text=("Drop tileset files or folders here\n(or click to pick files)" if has_dnd else
                          f"Click to pick tileset files\n({dnd_off})"))
    drop.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(0, 6))
    link_msg = ttk.Label(f1, text="", wraplength=560, justify="left")
    link_msg.grid(row=4, column=0, columnspan=4, sticky="w")

    cols = ("tileset",) + EXTS + ("status",)
    tree = ttk.Treeview(f1, columns=cols, show="headings", height=7, selectmode="none")
    for c in cols:
        tree.heading(c, text=c if c in ("tileset", "status") else "." + c)
        tree.column(c, width=120 if c == "tileset" else 70 if c == "status" else 56,
                    anchor="w" if c == "tileset" else "center", stretch=c == "tileset")
    tree.tag_configure("ready", foreground="#1f8a4c")
    tree.tag_configure("missing", foreground="#888")
    tree.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(6, 2))
    ttk.Label(f1, text=f"Files are kept in {tileset_dir}", style="Sub.TLabel").grid(
        row=6, column=0, columnspan=4, sticky="w")

    # ------------------------------------------------------------ 2 settings
    f2 = section(left, 1, "2 · Map settings")
    grid2 = ttk.Frame(f2)
    grid2.grid(row=1, column=0, sticky="ew")
    for i in range(3):
        grid2.columnconfigure(i, weight=1)
    tileset_var = tk.StringVar()
    ttk.Label(grid2, text="Tileset").grid(row=0, column=0, sticky="w")
    tileset_box = ttk.Combobox(grid2, textvariable=tileset_var, state="readonly", width=22)
    tileset_box.grid(row=1, column=0, sticky="ew", padx=(0, 8))
    wall_labels = {"random": "Random per map", "cliff": "Cliff", "lake": "Lake on one flank", "moat": "Moat"}
    wall_var = tk.StringVar(value=wall_labels[cfg.get("settings", {}).get("naturalWall", "random")])
    ttk.Label(grid2, text="Natural walls").grid(row=0, column=1, sticky="w")
    wall_box = ttk.Combobox(grid2, textvariable=wall_var, values=list(wall_labels.values()), state="readonly")
    wall_box.grid(row=1, column=1, sticky="ew", padx=(0, 8))
    exp_labels = ["3 (main, natural, third)", "4 (+ a 4th base)", "5 (+ 4th and 5th)"]
    exp_var = tk.StringVar(value=exp_labels[int(cfg.get("settings", {}).get("expansions", 0))])
    ttk.Label(grid2, text="Bases per player").grid(row=0, column=2, sticky="w")
    exp_box = ttk.Combobox(grid2, textvariable=exp_var, values=exp_labels, state="readonly")
    exp_box.grid(row=1, column=2, sticky="ew")

    ttk.Label(f2, text="Players").grid(row=2, column=0, sticky="w", pady=(8, 0))
    pframe = ttk.Frame(f2)
    pframe.grid(row=3, column=0, sticky="w")
    saved_players = cfg.get("settings", {}).get("players", [5, 6, 7, 8])
    player_vars = {}
    for n in range(2, 9):
        v = tk.BooleanVar(value=n in saved_players)
        player_vars[n] = v
        ttk.Checkbutton(pframe, text=str(n), variable=v).pack(side="left", padx=(0, 10))

    ttk.Label(f2, text="Seeds").grid(row=4, column=0, sticky="w", pady=(8, 0))
    mode = tk.StringVar(value=cfg.get("settings", {}).get("seedMode", "search"))
    mframe = ttk.Frame(f2)
    mframe.grid(row=5, column=0, sticky="w")
    for val, text in (("search", "Search"), ("random", "Random start"), ("exact", "Exact seed"), ("code", "Map code")):
        ttk.Radiobutton(mframe, text=text, value=val, variable=mode, command=lambda: update_mode()).pack(
            side="left", padx=(0, 12))

    s0 = cfg.get("settings", {})
    seed_start = tk.StringVar(value=str(s0.get("seedStart", 1)))
    tries = tk.StringVar(value=str(s0.get("tries") or ""))
    keep = tk.StringVar(value=str(s0.get("keep", 1)))
    target = tk.StringVar(value=str(s0.get("target", 10)))
    jobs = tk.StringVar(value=str(s0.get("jobs") or os.cpu_count() or 1))
    seed = tk.StringVar(value=str(s0.get("seed", "")))
    code = tk.StringVar(value=str(s0.get("code", "")))
    out_dir = tk.StringVar(value=cfg.get("mapsDir", maps_dir))

    search_frame = ttk.Frame(f2)
    for i, (label, var) in enumerate((("First seed", seed_start), ("Seeds to try (blank = auto)", tries),
                                      ("Maps per player count", keep), ("Stop at rush spread (%)", target))):
        search_frame.columnconfigure(i, weight=1)
        ttk.Label(search_frame, text=label).grid(row=0, column=i, sticky="w")
        e = ttk.Entry(search_frame, textvariable=var, width=10)
        e.grid(row=1, column=i, sticky="ew", padx=(0, 8))
        if var is seed_start:
            seed_start_entry = e
    exact_frame = ttk.Frame(f2)
    exact_frame.columnconfigure(0, weight=1)
    ttk.Label(exact_frame, text="Seed (a number or any text)").grid(row=0, column=0, sticky="w")
    ttk.Entry(exact_frame, textvariable=seed).grid(row=1, column=0, sticky="ew")
    code_frame = ttk.Frame(f2)
    code_frame.columnconfigure(0, weight=1)
    ttk.Label(code_frame, text="Map code, e.g. jungle-7p-174-x2 (rebuilds that exact map; "
                               "players, tileset and options come from the code)").grid(row=0, column=0, sticky="w")
    ttk.Entry(code_frame, textvariable=code).grid(row=1, column=0, sticky="ew")
    for fr in (search_frame, exact_frame, code_frame):
        fr.grid(row=6, column=0, sticky="ew", pady=(6, 0))

    bottom = ttk.Frame(f2)
    bottom.grid(row=7, column=0, sticky="ew", pady=(8, 0))
    bottom.columnconfigure(1, weight=1)
    ttk.Label(bottom, text="Parallel jobs").grid(row=0, column=0, sticky="w")
    ttk.Label(bottom, text="Output folder (each run gets its own subfolder)").grid(row=0, column=1, sticky="w", padx=(8, 0))
    ttk.Spinbox(bottom, from_=1, to=(os.cpu_count() or 1) * 2, textvariable=jobs, width=6).grid(row=1, column=0, sticky="w")
    orow = ttk.Frame(bottom)
    orow.grid(row=1, column=1, sticky="ew", padx=(8, 0))
    orow.columnconfigure(0, weight=1)
    ttk.Entry(orow, textvariable=out_dir).grid(row=0, column=0, sticky="ew")
    ttk.Button(orow, text="Browse…", command=lambda: browse_out()).grid(row=0, column=1, padx=(6, 0))

    # ------------------------------------------------------------ 3 name & description
    f3 = section(right, 0, "3 · Name & description",
                 "Used as you type them: the name goes in the game's lobby, the map and preview "
                 "files, (players)Name.scm, the run's folder and the results list; the description "
                 "goes in the lobby.")
    ttk.Label(f3, text="Map name (required)").grid(row=1, column=0, sticky="w")
    saved_name = s0.get("name", G.NAME_TEMPLATE)
    name_var = tk.StringVar(value="" if saved_name == OLD_DEFAULT_NAME else saved_name)
    name_entry = ttk.Entry(f3, textvariable=name_var)
    name_entry.grid(row=2, column=0, sticky="ew")
    ttk.Label(f3, text="Description (optional)").grid(row=3, column=0, sticky="w", pady=(6, 0))
    desc_text = tk.Text(f3, height=3, wrap="word", undo=True, font="TkDefaultFont", relief="solid", bd=1)
    desc_text.insert("1.0", s0.get("description", ""))
    desc_text.grid(row=4, column=0, sticky="ew")
    ttk.Label(f3, style="Sub.TLabel", wraplength=560, justify="left",
              text="Optional extras: {players}, {seed}, {tileset}, {bases} or {rush} are filled in for "
                   "each map, and {name} puts the map's name in the description. Everything else is "
                   "used exactly as typed."
              ).grid(row=5, column=0, sticky="w", pady=(4, 0))
    with_code = tk.BooleanVar(value=s0.get("codeInDescription", True))
    ttk.Checkbutton(f3, text="Add the map code to the description (so the map can be rebuilt exactly)",
                    variable=with_code, command=lambda: update_preview()).grid(row=6, column=0, sticky="w", pady=(6, 0))
    pv = ttk.Frame(f3, padding=8, relief="groove")
    pv.grid(row=7, column=0, sticky="ew", pady=(6, 0))
    pv.columnconfigure(0, weight=1)
    ttk.Label(pv, text="Example, for a 6-player map with seed 20:", style="Sub.TLabel").grid(row=0, column=0, sticky="w")
    pv_name = ttk.Label(pv, text="", font=("TkDefaultFont", 10, "bold"), wraplength=560)
    pv_name.grid(row=1, column=0, sticky="w")
    pv_desc = ttk.Label(pv, text="", wraplength=560, justify="left")
    pv_desc.grid(row=2, column=0, sticky="w")
    pv_file = ttk.Label(pv, text="", style="Sub.TLabel", wraplength=560)
    pv_file.grid(row=3, column=0, sticky="w", pady=(3, 0))
    text_msg = ttk.Label(f3, text="", wraplength=560, justify="left")
    text_msg.grid(row=8, column=0, sticky="w")

    # ------------------------------------------------------------ 4 generate & results
    f4 = section(right, 1, "4 · Generate", expand=True)
    f4.rowconfigure(4, weight=1)
    brow = ttk.Frame(f4)
    brow.grid(row=1, column=0, sticky="ew")
    brow.columnconfigure(0, weight=1)
    gen_btn = ttk.Button(brow, text="Generate maps", style="Accent.TButton", command=lambda: generate())
    gen_btn.grid(row=0, column=0, sticky="ew")
    cancel_btn = ttk.Button(brow, text="Cancel", command=lambda: cancel())
    folder_btn = ttk.Button(brow, text="Open run folder",
                            command=lambda: S["job"] and open_path(S["job"].out_dir))
    status = ttk.Label(f4, text="", wraplength=560, justify="left")
    status.grid(row=2, column=0, sticky="w", pady=(6, 2))
    bar = ttk.Progressbar(f4, mode="indeterminate")
    nb = ttk.Notebook(f4)
    nb.grid(row=4, column=0, sticky="nsew", pady=(4, 0))
    res_tab = ttk.Frame(nb, padding=6)
    log_tab = ttk.Frame(nb, padding=6)
    nb.add(res_tab, text="Maps")
    nb.add(log_tab, text="Log")
    log_tab.rowconfigure(0, weight=1)
    log_tab.columnconfigure(0, weight=1)
    log_box = ScrolledText(log_tab, height=10, font=("TkFixedFont", 9), wrap="none", state="disabled")
    log_box.grid(row=0, column=0, sticky="nsew")

    res_tab.columnconfigure(0, weight=1)
    rcols = ("name", "code", "rush", "spread", "walls")
    res_tree = ttk.Treeview(res_tab, columns=rcols, show="headings", height=4, selectmode="browse")
    for c, w in zip(rcols, (200, 150, 60, 60, 70)):
        res_tree.heading(c, text=c.capitalize())
        res_tree.column(c, width=w, anchor="w", stretch=c in ("name", "code"))
    res_tree.grid(row=0, column=0, sticky="ew")
    abtns = ttk.Frame(res_tab)
    abtns.grid(row=1, column=0, sticky="w", pady=(6, 0))
    for text, what in (("Show map file", "folder"), ("Open preview image", "png"),
                       ("Copy map code", "code"), ("Save map as…", "save")):
        ttk.Button(abtns, text=text, command=lambda w=what: act(w)).pack(side="left", padx=(0, 6))
    res_tab.rowconfigure(1, weight=0)
    res_tab.rowconfigure(2, weight=1)
    detail = ttk.Frame(res_tab)
    detail.grid(row=2, column=0, sticky="nsew", pady=(6, 0))
    detail.columnconfigure(1, weight=1)
    detail.rowconfigure(0, weight=1)
    img_label = ttk.Label(detail, text="Generated maps appear here.", anchor="center")
    img_label.grid(row=0, column=0, sticky="nw")
    info = ttk.Frame(detail, padding=(10, 0, 0, 0))
    info.grid(row=0, column=1, sticky="nw")
    info_text = ttk.Label(info, text="", wraplength=280, justify="left")
    info_text.grid(row=0, column=0, sticky="w")

    # ------------------------------------------------------------ behaviour
    def refresh_tilesets():
        ts = tileset_state(tileset_dir)
        tree.delete(*tree.get_children())
        for t, v in ts.items():
            tree.insert("", "end", values=(v["nice"], *("✔" if v["files"][e] else "·" for e in EXTS),
                                           "ready" if v["complete"] else "missing"),
                        tags=("ready" if v["complete"] else "missing",))
        names = [f"{v['nice']} (.{v['format']})" + ("" if v["complete"] else " — files missing") for v in ts.values()]
        tileset_box.configure(values=names)
        want = S.get("tileset") or s0.get("tileset", "jungle")
        if not ts.get(want, {}).get("complete"):
            want = next((t for t in ts if ts[t]["complete"]), want)
        tileset_box.current(TILESETS.index(want))
        S["ts"] = ts
        update_gen_state()

    def selected_tileset():
        i = tileset_box.current()
        return TILESETS[i] if i >= 0 else "jungle"

    def on_tileset(_=None):
        S["tileset"] = selected_tileset()
        update_gen_state()
    tileset_box.bind("<<ComboboxSelected>>", on_tileset)

    def report(copied, already, skipped, hints):
        parts = []
        if copied:
            parts.append(f"Copied {len(copied)} file(s): {', '.join(copied)}")
        if already:
            parts.append(f"Already up to date: {len(already)} file(s)")
        if skipped:
            parts.append(f"Skipped {len(skipped)} other file(s)")
        if not copied and not already:
            parts += hints or ["No tileset files found (expected names like jungle.cv5)."]
            set_msg(link_msg, "\n".join(parts), "warn")
        else:
            set_msg(link_msg, "\n".join(parts), "ok")
        refresh_tilesets()

    def link_folder():
        path = os.path.abspath(os.path.expanduser(folder.get().strip().strip('"').strip("'")))
        if not os.path.isdir(path):
            return set_msg(link_msg, f"No such folder: {path}", "bad")
        cfg["lastFolder"] = path
        save_config(cfg)
        set_msg(link_msg, "Searching…")
        root.update_idletasks()
        copied, already, _ = scan_and_link(path, tileset_dir)
        report(copied, already, [], [no_files_hint(path)])

    def browse_folder():
        start = folder.get() if os.path.isdir(folder.get()) else os.path.expanduser("~")
        path = filedialog.askdirectory(parent=root, initialdir=start, title="Folder with the tileset files")
        if path:
            folder.set(path)
            link_folder()

    def pick_files(_=None):
        paths = filedialog.askopenfilenames(
            parent=root, title="Tileset files", initialdir=folder.get() if os.path.isdir(folder.get()) else None,
            filetypes=[("StarCraft tileset files", "*.cv5 *.CV5 *.vf4 *.VF4 *.vx4ex *.VX4EX *.vr4 *.VR4 *.wpe *.WPE"),
                       ("All files", "*")])
        if paths:
            report(*add_paths(list(paths), tileset_dir))
    drop.bind("<Button-1>", pick_files)

    def on_drop(event):
        drop.configure(bg=root.cget("bg"))
        paths = list(root.tk.splitlist(event.data))
        report(*add_paths(paths, tileset_dir))
        return event.action
    if has_dnd:
        for w in (drop, left, right):                   # the drop area, and anywhere else in the window
            w.drop_target_register(DND_FILES)
            w.dnd_bind("<<Drop>>", on_drop)
        drop.dnd_bind("<<DropEnter>>", lambda e: (drop.configure(bg="#dbeeff"), e.action)[1])
        drop.dnd_bind("<<DropLeave>>", lambda e: (drop.configure(bg=root.cget("bg")), e.action)[1])

    def browse_out():
        path = filedialog.askdirectory(parent=root, initialdir=out_dir.get(), title="Where to put the maps")
        if path:
            out_dir.set(path)

    def update_mode():
        m = mode.get()
        for fr, show in ((search_frame, m in ("search", "random")), (exact_frame, m == "exact"), (code_frame, m == "code")):
            fr.grid() if show else fr.grid_remove()
        seed_start_entry.configure(state="disabled" if m == "random" else "normal")
        state = "disabled" if m == "code" else "readonly"
        for box in (tileset_box, wall_box, exp_box):
            box.configure(state=state)
        for child in pframe.winfo_children():
            child.configure(state="disabled" if m == "code" else "normal")
        update_gen_state()

    def update_preview(*_):
        name, desc = name_var.get(), desc_text.get("1.0", "end-1c")
        n, d, f = preview_texts(name, desc, with_code.get())
        pv_name.configure(text=n or "(type a map name)")
        pv_desc.configure(text=d or "(no description)")
        pv_file.configure(text=("File: " + f) if f else "")
        warn = []
        if any(ord(c) > 255 for c in name + desc):
            warn.append("StarCraft can't show some of these characters; they'll appear as '?'.")
        set_msg(text_msg, "\n".join(warn), "warn" if warn else "")
    name_var.trace_add("write", update_preview)
    desc_text.bind("<<Modified>>", lambda e: (update_preview(), desc_text.edit_modified(False)))

    def update_gen_state():
        job = S["job"]
        running = job is not None and job.running
        ts = S.get("ts", {}).get(selected_tileset(), {})
        ready = mode.get() == "code" or ts.get("complete")
        gen_btn.configure(state="disabled" if running or not ready else "normal")
        if not running and not ready and S.get("ts") is not None and job is None:
            set_msg(status, "Link the tileset files first (section 1).", "warn")

    def settings():
        inv = {v: k for k, v in wall_labels.items()}
        return dict(tileset=selected_tileset(), naturalWall=inv.get(wall_var.get(), "random"),
                    expansions=exp_labels.index(exp_var.get()) if exp_var.get() in exp_labels else 0,
                    players=[n for n, v in player_vars.items() if v.get()], seedMode=mode.get(),
                    seedStart=seed_start.get().strip() or 1, tries=tries.get().strip() or None,
                    keep=keep.get().strip() or 1, target=target.get().strip() or 10,
                    jobs=jobs.get().strip() or None, seed=seed.get(), code=code.get(),
                    name=name_var.get(), description=desc_text.get("1.0", "end-1c"),
                    codeInDescription=with_code.get())

    def generate():
        s = settings()
        if not s["name"].strip():
            name_entry.focus_set()
            return set_msg(status, "Type a name for the map first (section 3).", "bad")
        if s["seedMode"] != "code" and not S["ts"][s["tileset"]]["complete"]:
            return set_msg(status, "That tileset's files are missing (section 1).", "bad")
        base = os.path.abspath(os.path.expanduser(out_dir.get().strip() or maps_dir))
        run_dir = os.path.join(base, run_folder_name(s["name"], datetime.datetime.now()))
        try:
            args = build_args(s, run_dir, tileset_dir)
            os.makedirs(run_dir, exist_ok=True)
        except (ValueError, OSError) as e:
            return set_msg(status, str(e), "bad")
        cfg["settings"], cfg["mapsDir"] = s, base
        save_config(cfg)
        S["job"], S["results"], S["last_lines"] = Job(args, run_dir), [], -1
        res_tree.delete(*res_tree.get_children())
        show_detail(None)
        cancel_btn.grid(row=0, column=1, padx=(6, 0))
        folder_btn.grid_remove()
        bar.grid(row=3, column=0, sticky="ew")
        bar.start(12)
        nb.select(log_tab)
        update_gen_state()
        poll()

    def cancel():
        if S["job"]:
            S["job"].cancel()

    def poll():
        job = S["job"]
        lines = list(job.log)
        if len(lines) != S["last_lines"]:
            S["last_lines"] = len(lines)
            log_box.configure(state="normal")
            log_box.delete("1.0", "end")
            log_box.insert("end", "\n".join(lines))
            log_box.see("end")
            log_box.configure(state="disabled")
        count, tried, best, kept = summarize(lines)
        if job.running:
            set_msg(status, (f"{count} players: {tried} seed(s) tried" +
                             (f", best rush spread so far {best}%" if best is not None else "") +
                             f" · {kept} map(s) kept") if count else "Starting…")
            root.after(500, poll)
            return
        bar.stop()
        bar.grid_remove()
        cancel_btn.grid_remove()
        folder_btn.grid(row=0, column=1, padx=(6, 0))
        S["results"] = job.results()
        if job.cancelled:
            set_msg(status, f"Cancelled · {len(S['results'])} map(s) finished", "warn")
        elif job.returncode == 0:
            set_msg(status, f"Done · {len(S['results'])} map(s) in {job.out_dir}", "ok")
        else:
            set_msg(status, f"Stopped with an error (code {job.returncode}) — see the Log tab", "bad")
        for i, m in enumerate(S["results"]):
            res_tree.insert("", "end", iid=str(i), values=(m.get("name", ""), m["code"], m["rush"],
                                                           f"{m['spread']}%", m.get("natural wall", "")))
        if S["results"]:
            nb.select(res_tab)
            res_tree.selection_set("0")
        update_gen_state()

    def current():
        sel = res_tree.selection()
        return S["results"][int(sel[0])] if sel else None

    def show_detail(m):
        S["shown"] = m
        if not m:
            img_label.configure(image="", text="Generated maps appear here.")
            info_text.configure(text="")
            return
        png = m["paths"].get("png")
        if png and Image is not None and os.path.isfile(png):
            if S.get("img_path") != png:
                with Image.open(png) as im:
                    S["img"], S["img_path"] = im.copy(), png
            # as big as the space left beside the text allows
            side = max(140, min(detail.winfo_width() - 300, detail.winfo_height() - 4, 520))
            im = S["img"].copy()
            im.thumbnail((side, side))
            S["photo"] = ImageTk.PhotoImage(im)
            img_label.configure(image=S["photo"], text="")
        else:
            img_label.configure(image="", text="(no preview)")
        info_text.configure(text=(
            f"{m.get('name', '')}\n{m['code']}\n\n"
            f"{m['size']}×{m['size']} · {m.get('bases per player', 3)} bases each\n"
            f"Rush {m['rush']} tiles, spread {m['spread']}%\n"
            f"Natural {m['natural']} tiles · {m.get('natural wall', '')} naturals\n"
            f"{m.get('centre', '')} centre\n\n{m.get('description', '')}"))
    res_tree.bind("<<TreeviewSelect>>", lambda e: show_detail(current()))

    def on_resize(_):
        if S.get("shown") and S.get("resize_after") is None:
            def redo():
                S["resize_after"] = None
                show_detail(S.get("shown"))
            S["resize_after"] = root.after(150, redo)
    S["resize_after"] = None
    detail.bind("<Configure>", on_resize)

    def act(what):
        m = current()
        if not m:
            return
        mapfile = m["paths"].get("scm") or m["paths"].get("scx")
        if what == "folder":
            open_path(os.path.dirname(mapfile or S["job"].out_dir))
        elif what == "png" and m["paths"].get("png"):
            open_path(m["paths"]["png"])
        elif what == "code":
            root.clipboard_clear()
            root.clipboard_append(m["code"])
            set_msg(status, f"Copied {m['code']}", "ok")
        elif what == "save" and mapfile:
            ext = os.path.splitext(mapfile)[1]
            dest = filedialog.asksaveasfilename(parent=root, defaultextension=ext,
                                                initialfile=os.path.basename(mapfile),
                                                filetypes=[("StarCraft map", "*" + ext)])
            if dest:
                shutil.copyfile(mapfile, dest)
                set_msg(status, f"Saved {dest}", "ok")

    def show_check():
        result = G.check_environment(tileset_dir, tk_root=root)
        win = tk.Toplevel(root)
        win.title("SCBW-MapGen · setup check")
        win.transient(root)
        txt = ScrolledText(win, width=100, height=26, wrap="word", font=("TkFixedFont", 9))
        txt.pack(fill="both", expand=True, padx=10, pady=(10, 4))
        for tag, colour in (("ok", "#1f8a4c"), ("fail", "#c0392b"), ("note", "#a06b00"), ("head", "#000")):
            txt.tag_configure(tag, foreground=colour)
        txt.tag_configure("head", font=("TkFixedFont", 9, "bold"))
        for line in G.format_check(result).splitlines():
            kind = ("ok" if line.startswith("  ✔") else "fail" if line.startswith("  ✘") else
                    "note" if line.startswith("  •") else "head" if line and not line.startswith(" ") else "")
            txt.insert("end", line + "\n", kind)
        txt.configure(state="disabled")
        bar_ = ttk.Frame(win)
        bar_.pack(fill="x", padx=10, pady=(0, 10))
        def copy():
            root.clipboard_clear()
            root.clipboard_append("\n".join(result["hints"]))
        ttk.Button(bar_, text="Copy install commands", command=copy,
                   state="normal" if result["hints"] else "disabled").pack(side="left")
        ttk.Button(bar_, text="Close", command=win.destroy).pack(side="right")
        S["check_window"] = win

    def on_close():
        job = S["job"]
        if job and job.running:
            if not messagebox.askyesno("SCBW-MapGen", "Maps are still being generated. Stop and quit?", parent=root):
                return
            job.cancel()
        root.destroy()
    root.protocol("WM_DELETE_WINDOW", on_close)

    refresh_tilesets()
    update_mode()
    update_preview()
    if not G.check_environment(tileset_dir, tk_root=root)["generator_ready"]:
        set_msg(status, "Some packages the generator needs are missing: press Check setup (section 1).", "bad")
    root.app = dict(state=S, folder=folder, seed=seed, code=code, mode=mode, name=name_var, desc=desc_text,
                    players=player_vars, out_dir=out_dir, link=link_folder, generate=generate, cancel=cancel,
                    update_mode=update_mode, drop=drop, has_dnd=has_dnd, status=status, link_msg=link_msg,
                    pv_name=pv_name, pv_desc=pv_desc, res_tree=res_tree, info_text=info_text,
                    nb=nb, res_tab=res_tab, on_drop=on_drop, show_check=show_check)    # handles for scripted tests
    return root


def main(argv=None):
    p = argparse.ArgumentParser(description="Desktop front end for bw_mapgen.py")
    p.add_argument("--tileset-dir", default=G.FOLDER, help="where tileset files are kept")
    p.add_argument("--maps-dir", default=os.path.join(HERE, "maps"), help="default output folder")
    p.add_argument("--install-desktop-entry", action="store_true",
                   help="add SCBW-MapGen to your desktop's applications menu, then exit")
    p.add_argument("--check", action="store_true",
                   help="check this machine's setup, print install commands for anything missing, and exit")
    args = p.parse_args(argv)
    if args.check:
        result = G.check_environment(os.path.abspath(args.tileset_dir))
        print(G.format_check(result, color=sys.stdout.isatty()))
        sys.exit(0 if result["app_ready"] else 1)
    if args.install_desktop_entry:
        print("wrote", install_desktop_entry())
        return
    import importlib.util
    if importlib.util.find_spec("tkinter") is None:            # no window possible: say what to install
        print(G.format_check(G.check_environment(os.path.abspath(args.tileset_dir)), color=sys.stdout.isatty()))
        sys.exit(1)
    root = run_app(os.path.abspath(args.tileset_dir), os.path.abspath(args.maps_dir))
    root.mainloop()


if __name__ == "__main__":
    main()
