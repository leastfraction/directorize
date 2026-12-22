#!/usr/bin/env python3
"""
directorize_gui.py -- tkinter front-end for directorize.py.

A desktop equivalent of directorize-builder.html: pick options with native
file/folder/color dialogs, watch the generated command update live, copy it
for pasting into a terminal, or press Run to launch directorize.py directly
and watch its output in the log box. Includes a small aspect-ratio
calculator for working out --size values.

Launch:
  python directorize_gui.py

Requires: Python 3.10+, tkinter (Linux Mint/Ubuntu: sudo apt install python3-tk),
and Pillow >= 9.2 (used by directorize.py; only needed here to read source
image dimensions for the aspect-ratio calculator).

Copyright (c) 2026 Jason Donnelly (leastfraction)
SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import math
import os
import queue
import shlex
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import colorchooser, filedialog, ttk
from tkinter.scrolledtext import ScrolledText

try:
    from PIL import Image
except ImportError:  # pragma: no cover - Pillow is optional for the GUI itself
    Image = None  # type: ignore[assignment]

SCRIPT_PATH = Path(__file__).resolve().parent / "directorize.py"

BUILTIN_PALETTES: tuple[tuple[str, str], ...] = (
    ("mac-system", "256, Classic Mac OS / Director System CLUT"),
    ("mac-16", "16, Classic Mac OS 4-bit"),
    ("websafe", "216, 6x6x6 web-safe cube"),
    ("win-system", "256, Windows 95/98 system / halftone"),
    ("win-16", "16, Windows 3.x / VGA"),
    ("cga-0", "4, CGA palette 0 high: green/red/yellow"),
    ("cga-1", "4, CGA palette 1 high: cyan/magenta/white"),
    ("c64", "16, Commodore 64 (Colodore)"),
    ("apple2", "16, Apple II lo-res / double hi-res"),
    ("gameboy", "4, DMG Game Boy green"),
    ("gray-4", "4, Macintosh 2-bit grayscale"),
    ("gray-16", "16, Macintosh 4-bit grayscale"),
)
PALETTE_ADAPTIVE = "Adaptive (median cut)"
PALETTE_CUSTOM = "Custom palette file..."
PALETTE_CHOICES = (
    (PALETTE_ADAPTIVE,)
    + tuple(f"{name} ({desc})" for name, desc in BUILTIN_PALETTES)
    + (PALETTE_CUSTOM,)
)

DITHER_CHOICES = ("none", "fs", "bayer4", "bayer8", "pattern")
BIT1_DITHER_CHOICES = ("none", "atkinson", "fs", "stucki", "bayer4", "bayer8", "pattern")
FIT_CHOICES = ("stretch", "contain", "cover")
EXT_CHOICES = ("", ".png", ".gif", ".bmp", ".tif", ".tiff")
AUTO = "auto"

IMAGE_FILETYPES = [
    ("Images", "*.png *.jpg *.jpeg *.gif *.bmp *.tif *.tiff *.webp"),
    ("All files", "*.*"),
]
OUTPUT_FILETYPES = [
    ("PNG", "*.png"),
    ("GIF", "*.gif"),
    ("BMP", "*.bmp"),
    ("TIFF", "*.tif *.tiff"),
    ("All files", "*.*"),
]
PALETTE_FILETYPES = [
    ("Palettes", "*.act *.png *.gif *.bmp *.jpg *.jpeg *.tif *.tiff *.webp"),
    ("All files", "*.*"),
]


# --------------------------------------------------------------------------
# Pure helper functions (no Tk needed; unit-testable)
# --------------------------------------------------------------------------

def palette_key(choice: str) -> str:
    """Map a palette dropdown label to 'adaptive', 'custom', or a built-in name."""
    choice = choice.strip()
    if not choice or choice == PALETTE_ADAPTIVE:
        return "adaptive"
    if choice == PALETTE_CUSTOM:
        return "custom"
    return choice.split()[0]


def palette_label(name: str) -> str:
    """Map a built-in palette name to its dropdown label."""
    for n, desc in BUILTIN_PALETTES:
        if n == name:
            return f"{n} ({desc})"
    raise KeyError(name)


def normalize_hex(text: str) -> str | None:
    """Return '#rrggbb' for a valid 3- or 6-digit hex color, else None."""
    s = text.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        return None
    try:
        int(s, 16)
    except ValueError:
        return None
    return "#" + s.lower()


def _to_int(text: str) -> int | None:
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        return None


def _to_float(text: str) -> float | None:
    try:
        v = float(str(text).strip())
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _fmt_num(v: float) -> str:
    """Format a float the way a person would type it (1.0 -> '1', 0.50 -> '0.5')."""
    return str(int(v)) if float(v).is_integer() else repr(round(v, 6))


def simplified_ratio(w: int, h: int) -> str:
    """Human-friendly aspect ratio, e.g. 1920x1080 -> '16:9', 300x200 -> '3:2'.

    Falls back to 'W.WW:1' when the reduced terms are awkwardly large.
    """
    if w <= 0 or h <= 0:
        return "-"
    g = math.gcd(w, h)
    a, b = w // g, h // g
    if a <= 40 and b <= 40:
        return f"{a}:{b}"
    return f"{w / h:.2f}:1"


def height_for_width(src_w: int, src_h: int, target_w: int) -> int:
    """Target height that preserves src_w:src_h for the given target width."""
    return max(1, int(math.floor(target_w * src_h / src_w + 0.5)))


def width_for_height(src_w: int, src_h: int, target_h: int) -> int:
    """Target width that preserves src_w:src_h for the given target height."""
    return max(1, int(math.floor(target_h * src_w / src_h + 0.5)))


def scaled_size(src_w: int, src_h: int, factor: float) -> tuple[int, int]:
    """Scale source dimensions by factor, rounding to whole pixels (min 1)."""
    return (
        max(1, int(math.floor(src_w * factor + 0.5))),
        max(1, int(math.floor(src_h * factor + 0.5))),
    )


def read_image_size(path: str | os.PathLike[str]) -> tuple[int, int] | None:
    """Return display dimensions (EXIF orientation applied) or None."""
    if Image is None:
        return None
    try:
        with Image.open(path) as im:
            w, h = im.size
            try:
                orientation = im.getexif().get(0x0112, 1)
            except Exception:
                orientation = 1
            if orientation in (5, 6, 7, 8):
                w, h = h, w
            return int(w), int(h)
    except Exception:
        return None


def default_options() -> dict[str, object]:
    """GUI option values matching directorize.py's CLI defaults."""
    return {
        "batch": False,
        "input": "",
        "output": "",
        "open": False,
        "recursive": False,
        "ext": "",
        "shared_palette": False,
        "golden": "",
        "bit1": False,
        "palette": "adaptive",
        "palette_file": "",
        "colors": "256",
        "kmeans": "0",
        "per_frame_palette": False,
        "dither": AUTO,
        "bit1_dither": AUTO,
        "dither_pattern": "",
        "threshold": "128",
        "gamma": "1",
        "blur": "0",
        "posterize": "0",
        "invert": False,
        "transparent_white": False,
        "transparent_black": False,
        "alt_black_on": False,
        "alt_black": "#001a00",
        "alt_white_on": False,
        "alt_white": "#33ff33",
        "bg_on": False,
        "bg_color": "#000000",
        "size": "",
        "fit": "stretch",
        "upscale": "1",
    }


def build_args(opts: dict[str, object], script: str | os.PathLike[str] = SCRIPT_PATH) -> list[str]:
    """Build the directorize.py argument vector (without the Python executable).

    Only non-default options are emitted, and options that have no effect in
    the active mode (as directorize.py itself reports) are left out.
    """
    o = {**default_options(), **opts}
    args: list[str] = [str(script)]
    inp = str(o["input"]).strip()
    out = str(o["output"]).strip()
    if inp:
        args.append(inp)
    if out:
        args += ["-o", out]

    bit1 = bool(o["bit1"])
    batch = bool(o["batch"])
    pattern = str(o["dither_pattern"]).strip()

    size = str(o["size"]).strip().lower().replace("\u00d7", "x").replace(" ", "")
    if size:
        args += ["--size", size]
        if o["fit"] != "stretch":
            args += ["--fit", str(o["fit"])]
    upscale_text = str(o["upscale"]).strip()
    upscale = _to_int(upscale_text)
    if upscale is None and upscale_text:
        args += ["--upscale", upscale_text]
    elif upscale is not None and upscale != 1:
        args += ["--upscale", str(upscale)]

    palette = str(o["palette"])
    fixed_palette = False
    if bit1:
        args.append("--1bit")
    else:
        if palette == "custom":
            pf = str(o["palette_file"]).strip()
            if pf:
                args += ["--palette", pf]
                fixed_palette = True
        elif palette != "adaptive":
            args += ["--palette", palette]
            fixed_palette = True

        if not fixed_palette:
            if _to_int(str(o["colors"])) != 256:
                args += ["--colors", str(o["colors"]).strip()]
            if _to_int(str(o["kmeans"])) != 0:
                args += ["--kmeans", str(o["kmeans"]).strip()]
            if o["per_frame_palette"]:
                args.append("--per-frame-palette")

        dither = str(o["dither"])
        if dither != AUTO and not (dither == "pattern" and pattern):
            args += ["--dither", dither]
        if _to_int(str(o["posterize"])) != 0:
            args += ["--posterize", str(o["posterize"]).strip()]

    if pattern:
        args += ["--dither-pattern", pattern]

    if bit1:
        d1 = str(o["bit1_dither"])
        if d1 != AUTO and not (d1 == "pattern" and pattern):
            args += ["--1bit-dither", d1]
        if _to_int(str(o["threshold"])) != 128:
            args += ["--threshold", str(o["threshold"]).strip()]
        if o["invert"]:
            args.append("--invert")
        if o["transparent_white"]:
            args.append("--transparent-white")
        elif o["transparent_black"]:
            args.append("--transparent-black")
        if o["alt_black_on"]:
            args += ["--alt-black", normalize_hex(str(o["alt_black"])) or str(o["alt_black"]).strip()]
        if o["alt_white_on"]:
            args += ["--alt-white", normalize_hex(str(o["alt_white"])) or str(o["alt_white"]).strip()]

    gamma_text = str(o["gamma"]).strip()
    gamma = _to_float(gamma_text)
    if gamma is None:
        if gamma_text:
            args += ["--gamma", gamma_text]
    elif gamma != 1.0:
        args += ["--gamma", _fmt_num(gamma)]
    blur_text = str(o["blur"]).strip()
    if blur_text and _to_float(blur_text) != 0.0:
        args += ["--blur", blur_text]
    if o["bg_on"]:
        args += ["--bg-color", normalize_hex(str(o["bg_color"])) or str(o["bg_color"]).strip()]

    if batch:
        if o["recursive"]:
            args.append("--recursive")
        if str(o["ext"]).strip():
            args += ["--ext", str(o["ext"]).strip()]
        if o["shared_palette"] and not bit1 and not fixed_palette:
            args.append("--shared-palette")

    golden = str(o["golden"]).strip()
    if golden:
        args += ["--golden", golden]
    if o["open"]:
        args.append("--open")
    return args


def full_command(opts: dict[str, object], script: str | os.PathLike[str] = SCRIPT_PATH,
                 python: str = sys.executable) -> list[str]:
    """Full argv used to launch directorize.py."""
    return [python] + build_args(opts, script)


def format_command(argv: list[str], windows: bool | None = None) -> str:
    """Shell-quote argv for display/copying on the current OS."""
    if windows is None:
        windows = sys.platform.startswith("win")
    return subprocess.list2cmdline(argv) if windows else shlex.join(argv)


def validate_options(opts: dict[str, object]) -> list[str]:
    """Return human-readable notes about missing or conflicting options."""
    o = {**default_options(), **opts}
    notes: list[str] = []
    if not str(o["input"]).strip():
        notes.append("Choose an input " + ("folder." if o["batch"] else "file."))
    if not str(o["output"]).strip():
        notes.append("Choose an output " + ("folder." if o["batch"] else "file."))
    size = str(o["size"]).strip().lower().replace("\u00d7", "x").replace(" ", "")
    if size:
        parts = size.split("x")
        if len(parts) != 2 or not all((_to_int(p) or 0) > 0 for p in parts):
            notes.append("--size must look like WxH, e.g. 640x480.")
    if not o["bit1"] and o["palette"] == "custom" and not str(o["palette_file"]).strip():
        notes.append("Choose a custom palette file.")
    for key, label in (("alt_black", "--alt-black"), ("alt_white", "--alt-white")):
        if o["bit1"] and o[key + "_on"] and normalize_hex(str(o[key])) is None:
            notes.append(f"{label} must be a #RRGGBB hex color.")
    if o["bg_on"] and normalize_hex(str(o["bg_color"])) is None:
        notes.append("--bg-color must be a #RRGGBB hex color.")
    pattern = str(o["dither_pattern"]).strip()
    mode = o["bit1_dither"] if o["bit1"] else o["dither"]
    if mode == "pattern" and not pattern:
        notes.append("'pattern' dithering needs a --dither-pattern tile.")
    return notes


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

class ColorField:
    """Checkbox + hex entry + swatch + native color picker for one color flag."""

    def __init__(self, parent: tk.Misc, app: "DirectorizeGUI", key: str, label: str,
                 default: str) -> None:
        self.app = app
        self.key = key
        self.on = tk.BooleanVar(value=False)
        self.value = tk.StringVar(value=default)
        self.check = ttk.Checkbutton(parent, text=label, variable=self.on,
                                     command=app.on_change)
        self.entry = ttk.Entry(parent, textvariable=self.value, width=9)
        self.swatch = tk.Label(parent, width=3, relief="groove", background=default)
        self.button = ttk.Button(parent, text="Pick\u2026", width=6, command=self.pick)
        self.widgets: list[tk.Widget] = [self.check, self.entry, self.button]
        self.value.trace_add("write", lambda *_: self.refresh())
        self.refresh()

    def grid(self, row: int, col: int = 0) -> None:
        self.check.grid(row=row, column=col, sticky="w", padx=(0, 6), pady=2)
        self.entry.grid(row=row, column=col + 1, sticky="w", pady=2)
        self.swatch.grid(row=row, column=col + 2, sticky="w", padx=4, pady=2)
        self.button.grid(row=row, column=col + 3, sticky="w", pady=2)

    def refresh(self) -> None:
        color = normalize_hex(self.value.get())
        try:
            self.swatch.configure(background=color or "#ffffff",
                                  text="" if color else "?")
        except tk.TclError:
            pass
        self.app.on_change()

    def pick(self) -> None:
        initial = normalize_hex(self.value.get()) or "#000000"
        _rgb, hexval = colorchooser.askcolor(color=initial, parent=self.app.root,
                                             title="Choose color")
        if hexval:
            self.value.set(hexval.lower())
            self.on.set(True)
            self.app.on_change()

    def set_enabled(self, enabled: bool) -> None:
        for w in self.widgets:
            w.configure(state="normal" if enabled else "disabled")


class DirectorizeGUI:
    def __init__(self, root: tk.Tk, script_path: Path = SCRIPT_PATH) -> None:
        self.root = root
        self.script_path = Path(script_path)
        self.proc: subprocess.Popen[str] | None = None
        self.log_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._suspend = False
        self._arc_lock = False
        self._status_after: str | None = None
        self._poll_after: str | None = None

        root.title("Directorize")
        root.minsize(760, 520)

        self.vars: dict[str, tk.Variable] = {}
        self._make_vars()
        self._build_layout()
        self._wire_traces()
        self.on_io_mode()

        if not self.script_path.is_file():
            self.append_log(
                f"warning: directorize.py not found at {self.script_path}\n", "err"
            )
        if Image is None:
            self.append_log(
                "note: Pillow not found; the calculator cannot read image sizes "
                "automatically (type Source W and H manually).\n"
            )
        self._poll_after = self.root.after(80, self._poll_log)
        root.bind("<Destroy>", self._on_destroy, add="+")

    def _on_destroy(self, event: tk.Event) -> None:
        """Cancel pending timers when the window closes."""
        if event.widget is not self.root:
            return
        for aid in self.root.tk.call("after", "info"):
            try:
                self.root.after_cancel(aid)
            except tk.TclError:
                pass

    # ---- variables -------------------------------------------------------
    def _make_vars(self) -> None:
        d = default_options()
        bool_keys = {
            "batch", "open", "recursive", "shared_palette", "bit1", "per_frame_palette",
            "invert", "transparent_white", "transparent_black",
        }
        skip = {"alt_black_on", "alt_black", "alt_white_on", "alt_white", "bg_on", "bg_color"}
        for k, v in d.items():
            if k in skip:
                continue
            if k in bool_keys:
                self.vars[k] = tk.BooleanVar(value=bool(v))
            else:
                self.vars[k] = tk.StringVar(value=str(v))
        self.vars["mode"] = tk.StringVar(value="8bit")
        self.vars["io_mode"] = tk.StringVar(value="single")
        self.vars["palette_choice"] = tk.StringVar(value=PALETTE_ADAPTIVE)

        self.src_w = tk.StringVar()
        self.src_h = tk.StringVar()
        self.tgt_w = tk.StringVar()
        self.tgt_h = tk.StringVar()
        self.ratio_text = tk.StringVar(value="Ratio: -")
        self.live_sync = tk.BooleanVar(value=False)

    def v(self, key: str) -> tk.Variable:
        return self.vars[key]

    # ---- layout ----------------------------------------------------------
    def _build_layout(self) -> None:
        root = self.root
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)

        outer = ttk.Frame(root)
        outer.grid(row=0, column=0, sticky="nsew")
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(0, weight=1)

        self.canvas = tk.Canvas(outer, highlightthickness=0, borderwidth=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(outer, orient="vertical", command=self.canvas.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        self.canvas.configure(yscrollcommand=vsb.set)
        self.vsb = vsb

        body = ttk.Frame(self.canvas, padding=(10, 4, 10, 2))
        self._body_id = self.canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>", lambda e: self.canvas.configure(
            scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(
            self._body_id, width=e.width))
        root.bind_all("<MouseWheel>", self._on_mousewheel)
        root.bind_all("<Button-4>", lambda e: self._scroll_units(-3, e))
        root.bind_all("<Button-5>", lambda e: self._scroll_units(3, e))

        body.columnconfigure(0, weight=1, uniform="col")
        body.columnconfigure(1, weight=1, uniform="col")

        self._build_io(body).grid(row=0, column=0, columnspan=2, sticky="nsew", pady=3)
        self._build_mode(body).grid(row=1, column=0, sticky="nsew", pady=3, padx=(0, 4))
        self._build_resize(body).grid(row=1, column=1, sticky="nsew", pady=3, padx=(4, 0))
        self._build_dither(body).grid(row=2, column=0, columnspan=2, sticky="nsew", pady=3)

        bottom = ttk.Frame(root, padding=(10, 4, 10, 8))
        bottom.grid(row=1, column=0, sticky="ew")
        bottom.columnconfigure(0, weight=3, uniform="bottom")
        bottom.columnconfigure(1, weight=2, uniform="bottom")
        self._build_command(bottom)

        root.update_idletasks()
        req_w = max(body.winfo_reqwidth() + vsb.winfo_reqwidth() + 4, 900)
        req_h = body.winfo_reqheight() + bottom.winfo_reqheight() + 4
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w = min(req_w, sw - 40)
        h = min(req_h, sh - 90)
        root.geometry(f"{w}x{h}")

    def _scroll_units(self, n: int, event: tk.Event | None = None) -> None:
        if event is not None and isinstance(event.widget, tk.Text):
            return
        self.canvas.yview_scroll(n, "units")

    def _on_mousewheel(self, event: tk.Event) -> None:
        if isinstance(event.widget, tk.Text):
            return
        self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def _combo(self, parent: tk.Misc, key: str, values, width: int = 12) -> ttk.Combobox:
        return ttk.Combobox(parent, textvariable=self.v(key), values=values,
                            width=width, state="readonly")

    def _build_io(self, parent: tk.Misc) -> ttk.LabelFrame:
        f = ttk.LabelFrame(parent, text="Input / Output", padding=6)
        f.columnconfigure(1, weight=1)
        mode = ttk.Frame(f)
        mode.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))
        ttk.Label(mode, text="Mode:").pack(side="left", padx=(0, 6))
        ttk.Radiobutton(mode, text="Single file", value="single",
                        variable=self.v("io_mode"),
                        command=self.on_io_mode).pack(side="left")
        ttk.Radiobutton(mode, text="Batch folder", value="batch",
                        variable=self.v("io_mode"),
                        command=self.on_io_mode).pack(side="left", padx=(10, 0))

        self.input_label = ttk.Label(f, text="Input file")
        self.input_label.grid(row=1, column=0, sticky="w", pady=2)
        ttk.Entry(f, textvariable=self.v("input")).grid(
            row=1, column=1, sticky="ew", padx=6, pady=2)
        ttk.Button(f, text="Browse\u2026", command=self.browse_input).grid(
            row=1, column=2, sticky="e", pady=2)

        self.output_label = ttk.Label(f, text="Output file")
        self.output_label.grid(row=2, column=0, sticky="w", pady=2)
        ttk.Entry(f, textvariable=self.v("output")).grid(
            row=2, column=1, sticky="ew", padx=6, pady=2)
        self.output_btn = ttk.Button(f, text="Save as\u2026", command=self.browse_output)
        self.output_btn.grid(row=2, column=2, sticky="e", pady=2)

        ttk.Checkbutton(
            f, text="Open created file when done (first file only on batch)  [--open]",
            variable=self.v("open"),
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 2))

        self.batch_frame = ttk.LabelFrame(f, text="Batch options", padding=4)
        self.batch_frame.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        cb1 = ttk.Checkbutton(self.batch_frame, text="Recursive (mirror subfolders) [--recursive]",
                              variable=self.v("recursive"))
        cb1.pack(side="left")
        cb2 = ttk.Checkbutton(self.batch_frame, text="Shared palette [--shared-palette]",
                              variable=self.v("shared_palette"))
        cb2.pack(side="left", padx=(14, 0))
        lbl = ttk.Label(self.batch_frame, text="Output extension [--ext]:")
        lbl.pack(side="left", padx=(14, 4))
        ext = ttk.Combobox(self.batch_frame, textvariable=self.v("ext"),
                           values=EXT_CHOICES, width=7, state="readonly")
        ext.pack(side="left")
        self.shared_check = cb2
        self.ext_combo = ext
        self.batch_widgets: list[tk.Widget] = [cb1, cb2, ext]

        g = ttk.Frame(f)
        g.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        g.columnconfigure(1, weight=1)
        ttk.Label(g, text="Golden reference (optional) [--golden]").grid(row=0, column=0, sticky="w")
        ttk.Entry(g, textvariable=self.v("golden")).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(g, text="Browse\u2026", command=self.browse_golden).grid(row=0, column=2)
        return f

    def _build_mode(self, parent: tk.Misc) -> ttk.LabelFrame:
        f = ttk.LabelFrame(parent, text="Mode & Palette", padding=6)
        f.columnconfigure(1, weight=1)
        m = ttk.Frame(f)
        m.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))
        ttk.Radiobutton(m, text="8-bit indexed color", value="8bit", variable=self.v("mode"),
                        command=self.on_mode).pack(side="left")
        ttk.Radiobutton(m, text="1-bit black & white [--1bit]", value="1bit",
                        variable=self.v("mode"), command=self.on_mode).pack(side="left", padx=(10, 0))

        ttk.Label(f, text="Palette [--palette]").grid(row=1, column=0, sticky="w", pady=2)
        self.palette_combo = ttk.Combobox(f, textvariable=self.v("palette_choice"),
                                         values=PALETTE_CHOICES, width=34, state="readonly")
        self.palette_combo.grid(row=1, column=1, columnspan=2, sticky="ew", padx=(6, 0), pady=2)
        self.palette_combo.bind("<<ComboboxSelected>>", lambda e: self.update_states())

        ttk.Label(f, text="Palette file").grid(row=2, column=0, sticky="w", pady=2)
        self.palette_file_entry = ttk.Entry(f, textvariable=self.v("palette_file"))
        self.palette_file_entry.grid(row=2, column=1, sticky="ew", padx=6, pady=2)
        self.palette_file_btn = ttk.Button(f, text="Browse .act\u2026", command=self.browse_palette)
        self.palette_file_btn.grid(row=2, column=2, sticky="e", pady=2)

        ttk.Label(f, text="Colors [--colors]").grid(row=3, column=0, sticky="w", pady=2)
        self.colors_spin = ttk.Spinbox(f, from_=1, to=256, textvariable=self.v("colors"), width=6)
        self.colors_spin.grid(row=3, column=1, sticky="w", padx=6, pady=2)
        ttk.Label(f, text="K-means passes [--kmeans]").grid(row=4, column=0, sticky="w", pady=2)
        self.kmeans_spin = ttk.Spinbox(f, from_=0, to=50, textvariable=self.v("kmeans"), width=6)
        self.kmeans_spin.grid(row=4, column=1, sticky="w", padx=6, pady=2)
        self.per_frame_check = ttk.Checkbutton(
            f, text="Per-frame palette for animated GIFs [--per-frame-palette]",
            variable=self.v("per_frame_palette"))
        self.per_frame_check.grid(row=5, column=0, columnspan=3, sticky="w", pady=2)
        self.widgets_8bit_palette: list[tk.Widget] = [
            self.palette_combo, self.colors_spin, self.kmeans_spin, self.per_frame_check,
        ]
        return f

    def _build_resize(self, parent: tk.Misc) -> ttk.LabelFrame:
        f = ttk.LabelFrame(parent, text="Resize & Aspect Ratio", padding=6)
        f.columnconfigure(1, weight=1)
        ttk.Label(f, text="Size WxH [--size]").grid(row=0, column=0, sticky="w", pady=2)
        ttk.Entry(f, textvariable=self.v("size"), width=12).grid(
            row=0, column=1, sticky="w", padx=6, pady=2)
        ttk.Label(f, text="(blank = keep original)").grid(row=0, column=2, columnspan=2, sticky="w")

        ttk.Label(f, text="Fit [--fit]").grid(row=1, column=0, sticky="w", pady=2)
        self._combo(f, "fit", FIT_CHOICES, 10).grid(row=1, column=1, sticky="w", padx=6, pady=2)
        ttk.Label(f, text="Upscale [--upscale]").grid(row=1, column=2, sticky="e", pady=2)
        ttk.Spinbox(f, from_=1, to=16, textvariable=self.v("upscale"), width=5).grid(
            row=1, column=3, sticky="w", padx=6, pady=2)

        calc = ttk.LabelFrame(f, text="Aspect ratio calculator", padding=6)
        calc.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(8, 0))
        ttk.Label(calc, text="Source").grid(row=0, column=0, sticky="w")
        ttk.Entry(calc, textvariable=self.src_w, width=7).grid(row=0, column=1, padx=3)
        ttk.Label(calc, text="x").grid(row=0, column=2)
        ttk.Entry(calc, textvariable=self.src_h, width=7).grid(row=0, column=3, padx=3)
        ttk.Label(calc, textvariable=self.ratio_text).grid(
            row=0, column=4, columnspan=3, sticky="w", padx=(8, 0))

        ttk.Label(calc, text="Target").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(calc, textvariable=self.tgt_w, width=7).grid(row=1, column=1, padx=3, pady=(4, 0))
        ttk.Label(calc, text="x").grid(row=1, column=2, pady=(4, 0))
        ttk.Entry(calc, textvariable=self.tgt_h, width=7).grid(row=1, column=3, padx=3, pady=(4, 0))
        ttk.Label(calc, text="(edit either side; the other follows)").grid(
            row=1, column=4, columnspan=3, sticky="w", padx=(8, 0), pady=(4, 0))

        q = ttk.Frame(calc)
        q.grid(row=2, column=0, columnspan=7, sticky="w", pady=(6, 0))
        ttk.Button(q, text="50%", width=5, command=lambda: self.quick_scale(0.5)).pack(side="left")
        ttk.Button(q, text="25%", width=5, command=lambda: self.quick_scale(0.25)).pack(side="left", padx=3)
        ttk.Button(q, text="W=640", width=6, command=lambda: self.quick_width(640)).pack(side="left", padx=3)
        ttk.Button(q, text="W=320", width=6, command=lambda: self.quick_width(320)).pack(side="left", padx=3)
        ttk.Button(q, text="Apply to --size", command=self.apply_size).pack(side="left", padx=(10, 3))
        ttk.Checkbutton(q, text="Live sync", variable=self.live_sync,
                        command=self.on_live_sync).pack(side="left", padx=(4, 0))

        self.src_w.trace_add("write", lambda *_: self.on_source_change())
        self.src_h.trace_add("write", lambda *_: self.on_source_change())
        self.tgt_w.trace_add("write", lambda *_: self.on_target_change("w"))
        self.tgt_h.trace_add("write", lambda *_: self.on_target_change("h"))
        return f

    def _build_dither(self, parent: tk.Misc) -> ttk.LabelFrame:
        f = ttk.LabelFrame(parent, text="Dithering & Tone", padding=6)
        for c in (1, 3, 5):
            f.columnconfigure(c, weight=1)

        ttk.Label(f, text="8-bit dither [--dither]").grid(row=0, column=0, sticky="w", pady=2)
        self.dither_combo = self._combo(f, "dither", (AUTO,) + DITHER_CHOICES, 9)
        self.dither_combo.grid(row=0, column=1, sticky="w", padx=6, pady=2)
        ttk.Label(f, text="1-bit dither [--1bit-dither]").grid(row=0, column=2, sticky="e", pady=2)
        self.bit1_combo = self._combo(f, "bit1_dither", (AUTO,) + BIT1_DITHER_CHOICES, 9)
        self.bit1_combo.grid(row=0, column=3, sticky="w", padx=6, pady=2)
        ttk.Label(f, text="Threshold [--threshold]").grid(row=0, column=4, sticky="e", pady=2)
        self.threshold_spin = ttk.Spinbox(f, from_=0, to=255, textvariable=self.v("threshold"), width=6)
        self.threshold_spin.grid(row=0, column=5, sticky="w", padx=6, pady=2)

        ttk.Label(f, text="Pattern tile [--dither-pattern]").grid(row=1, column=0, sticky="w", pady=2)
        ttk.Entry(f, textvariable=self.v("dither_pattern")).grid(
            row=1, column=1, columnspan=3, sticky="ew", padx=6, pady=2)
        ttk.Button(f, text="Browse\u2026", command=self.browse_pattern).grid(
            row=1, column=4, sticky="w", pady=2)

        ttk.Label(f, text="Gamma [--gamma]").grid(row=2, column=0, sticky="w", pady=2)
        ttk.Entry(f, textvariable=self.v("gamma"), width=8).grid(row=2, column=1, sticky="w", padx=6, pady=2)
        ttk.Label(f, text="Blur [--blur]").grid(row=2, column=2, sticky="e", pady=2)
        ttk.Entry(f, textvariable=self.v("blur"), width=8).grid(row=2, column=3, sticky="w", padx=6, pady=2)
        ttk.Label(f, text="Posterize [--posterize]").grid(row=2, column=4, sticky="e", pady=2)
        self.posterize_spin = ttk.Spinbox(f, from_=0, to=7, textvariable=self.v("posterize"), width=6)
        self.posterize_spin.grid(row=2, column=5, sticky="w", padx=6, pady=2)

        one = ttk.LabelFrame(f, text="1-bit options", padding=6)
        one.grid(row=3, column=0, columnspan=4, sticky="nsew", pady=(8, 0), padx=(0, 4))
        self.invert_check = ttk.Checkbutton(one, text="Invert black & white [--invert]",
                                            variable=self.v("invert"))
        self.invert_check.grid(row=0, column=0, columnspan=2, sticky="w", pady=2)
        self.tw_check = ttk.Checkbutton(one, text="Transparent white [--transparent-white]",
                                        variable=self.v("transparent_white"),
                                        command=lambda: self.on_transparency("transparent_white"))
        self.tw_check.grid(row=1, column=0, columnspan=2, sticky="w", pady=2)
        self.tb_check = ttk.Checkbutton(one, text="Transparent black [--transparent-black]",
                                        variable=self.v("transparent_black"),
                                        command=lambda: self.on_transparency("transparent_black"))
        self.tb_check.grid(row=1, column=2, columnspan=2, sticky="w", padx=(12, 0), pady=2)
        self.alt_black = ColorField(one, self, "alt_black", "Alt black [--alt-black]", "#001a00")
        self.alt_black.grid(row=2)
        self.alt_white = ColorField(one, self, "alt_white", "Alt white [--alt-white]", "#33ff33")
        self.alt_white.grid(row=3)
        self.widgets_1bit: list[tk.Widget] = [self.invert_check, self.tw_check, self.tb_check]

        bgf = ttk.LabelFrame(f, text="Background", padding=6)
        bgf.grid(row=3, column=4, columnspan=2, sticky="nsew", pady=(8, 0), padx=(4, 0))
        self.bg = ColorField(bgf, self, "bg_color", "Flatten transparency [--bg-color]", "#000000")
        self.bg.grid(row=0)
        return f

    def _build_command(self, parent: ttk.Frame) -> None:
        box = ttk.LabelFrame(parent, text="Command Preview & Execution", padding=6)
        box.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.cmd_text = tk.Text(box, height=2, wrap="char", font="TkFixedFont",
                                background="#111827", foreground="#d1fae5",
                                insertbackground="#d1fae5", relief="flat")
        self.cmd_text.grid(row=0, column=0, sticky="ew")
        self.cmd_text.configure(state="disabled")

        bar = ttk.Frame(box)
        bar.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self.copy_btn = ttk.Button(bar, text="Copy Command", command=self.copy_command)
        self.copy_btn.pack(side="left")
        ttk.Button(bar, text="Reset", command=self.reset).pack(side="left", padx=6)
        self.run_btn = ttk.Button(bar, text="Run", command=self.run)
        self.run_btn.pack(side="left")
        self.stop_btn = ttk.Button(bar, text="Stop", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        self.status = ttk.Label(bar, text="")
        self.status.pack(side="left", padx=10)

        self.notes = ttk.Label(box, text="", foreground="#b45309")
        self.notes.grid(row=2, column=0, sticky="w", pady=(4, 0))

        logf = ttk.LabelFrame(parent, text="Output log", padding=4)
        logf.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        logf.columnconfigure(0, weight=1)
        logf.rowconfigure(0, weight=1)
        self.log = ScrolledText(logf, height=5, width=40, wrap="word", font="TkFixedFont", state="disabled")
        self.log.grid(row=0, column=0, sticky="nsew")
        self.log.tag_configure("err", foreground="#b91c1c")
        self.log.tag_configure("ok", foreground="#15803d")
        ttk.Button(logf, text="Clear", width=6, command=self.clear_log).grid(
            row=1, column=0, sticky="e", pady=(3, 0))

    # ---- wiring ----------------------------------------------------------
    def _wire_traces(self) -> None:
        for key, var in self.vars.items():
            var.trace_add("write", lambda *_, k=key: self.on_var_change(k))

    def on_var_change(self, key: str) -> None:
        if self._suspend:
            return
        if key == "input" and self.v("io_mode").get() == "single":
            self.load_source_dims(str(self.v("input").get()))
        if key in ("mode", "io_mode", "palette_choice"):
            self.update_states()
        else:
            self.on_change()

    def on_change(self) -> None:
        if self._suspend or not hasattr(self, "cmd_text"):
            return
        self.refresh_command()

    # ---- option collection ----------------------------------------------
    def collect(self) -> dict[str, object]:
        o: dict[str, object] = {}
        for k, var in self.vars.items():
            if k in ("mode", "io_mode", "palette_choice"):
                continue
            o[k] = var.get()
        o["bit1"] = self.v("mode").get() == "1bit"
        o["batch"] = self.v("io_mode").get() == "batch"
        o["palette"] = palette_key(self.v("palette_choice").get())
        o["alt_black_on"] = self.alt_black.on.get()
        o["alt_black"] = self.alt_black.value.get()
        o["alt_white_on"] = self.alt_white.on.get()
        o["alt_white"] = self.alt_white.value.get()
        o["bg_on"] = self.bg.on.get()
        o["bg_color"] = self.bg.value.get()
        return o

    def current_command(self) -> list[str]:
        return full_command(self.collect(), self.script_path)

    def refresh_command(self) -> None:
        opts = self.collect()
        text = format_command(full_command(opts, self.script_path))
        self.cmd_text.configure(state="normal")
        self.cmd_text.delete("1.0", "end")
        self.cmd_text.insert("1.0", text)
        self.cmd_text.configure(state="disabled")
        self.notes.configure(text="  ".join(validate_options(opts)))

    # ---- state / enabling ------------------------------------------------
    def on_mode(self) -> None:
        self.update_states()

    def on_io_mode(self) -> None:
        batch = self.v("io_mode").get() == "batch"
        self.input_label.configure(text="Input folder" if batch else "Input file")
        self.output_label.configure(text="Output folder" if batch else "Output file")
        self.output_btn.configure(text="Browse\u2026" if batch else "Save as\u2026")
        self.update_states()

    def on_transparency(self, changed: str) -> None:
        other = "transparent_black" if changed == "transparent_white" else "transparent_white"
        if self.v(changed).get():
            self.v(other).set(False)
        self.on_change()

    @staticmethod
    def _enable(widgets, enabled: bool) -> None:
        for w in widgets:
            if isinstance(w, ttk.Combobox):
                w.configure(state="readonly" if enabled else "disabled")
            else:
                w.configure(state="normal" if enabled else "disabled")

    def update_states(self) -> None:
        bit1 = self.v("mode").get() == "1bit"
        batch = self.v("io_mode").get() == "batch"
        choice = palette_key(self.v("palette_choice").get())
        self._enable(self.widgets_8bit_palette, not bit1)
        self._enable([self.palette_file_entry, self.palette_file_btn],
                     (not bit1) and choice == "custom")
        if not bit1 and choice != "adaptive":
            self._enable([self.colors_spin, self.kmeans_spin, self.per_frame_check], False)
        self._enable([self.dither_combo, self.posterize_spin], not bit1)
        self._enable([self.bit1_combo, self.threshold_spin], bit1)
        self._enable(self.widgets_1bit, bit1)
        self.alt_black.set_enabled(bit1)
        self.alt_white.set_enabled(bit1)
        self._enable(self.batch_widgets, batch)
        if batch and (bit1 or choice != "adaptive"):
            self._enable([self.shared_check], False)
        self.on_change()

    # ---- browsing --------------------------------------------------------
    def _initial_dir(self, key: str) -> str | None:
        p = str(self.v(key).get()).strip()
        if p:
            path = Path(p)
            d = path if path.is_dir() else path.parent
            if d.is_dir():
                return str(d)
        return None

    def browse_input(self) -> None:
        if self.v("io_mode").get() == "batch":
            p = filedialog.askdirectory(title="Choose input folder", parent=self.root,
                                        initialdir=self._initial_dir("input"))
        else:
            p = filedialog.askopenfilename(title="Choose input image", parent=self.root,
                                           filetypes=IMAGE_FILETYPES,
                                           initialdir=self._initial_dir("input"))
        if p:
            self.v("input").set(os.path.normpath(p))
            if not str(self.v("output").get()).strip():
                self.suggest_output(Path(p))

    def suggest_output(self, src: Path) -> None:
        suffix = "_1bit" if self.v("mode").get() == "1bit" else "_8bit"
        if self.v("io_mode").get() == "batch":
            self.v("output").set(str(src.parent / (src.name + suffix)))
        else:
            ext = src.suffix.lower() if src.suffix.lower() in (".png", ".gif", ".bmp", ".tif", ".tiff") else ".png"
            self.v("output").set(str(src.with_name(src.stem + suffix + ext)))

    def browse_output(self) -> None:
        if self.v("io_mode").get() == "batch":
            p = filedialog.askdirectory(title="Choose output folder", parent=self.root,
                                        initialdir=self._initial_dir("output"))
        else:
            inp = str(self.v("input").get()).strip()
            stem = Path(inp).stem if inp else "output"
            p = filedialog.asksaveasfilename(
                title="Save output as", parent=self.root, defaultextension=".png",
                initialfile=f"{stem}_8bit.png", filetypes=OUTPUT_FILETYPES,
                initialdir=self._initial_dir("output") or self._initial_dir("input"))
        if p:
            self.v("output").set(os.path.normpath(p))

    def browse_palette(self) -> None:
        p = filedialog.askopenfilename(title="Choose palette (.act or image)", parent=self.root,
                                       filetypes=PALETTE_FILETYPES)
        if p:
            self.v("palette_file").set(os.path.normpath(p))

    def browse_pattern(self) -> None:
        p = filedialog.askopenfilename(title="Choose dither pattern tile", parent=self.root,
                                       filetypes=IMAGE_FILETYPES)
        if p:
            self.v("dither_pattern").set(os.path.normpath(p))

    def browse_golden(self) -> None:
        if self.v("io_mode").get() == "batch":
            p = filedialog.askdirectory(title="Choose golden reference folder", parent=self.root)
        else:
            p = filedialog.askopenfilename(title="Choose golden reference image", parent=self.root,
                                           filetypes=IMAGE_FILETYPES)
        if p:
            self.v("golden").set(os.path.normpath(p))

    # ---- aspect ratio calculator ----------------------------------------
    def load_source_dims(self, path: str) -> None:
        path = path.strip()
        if not path or not Path(path).is_file():
            return
        dims = read_image_size(path)
        if dims is None:
            return
        w, h = dims
        if (self.src_w.get(), self.src_h.get()) != (str(w), str(h)):
            self.src_w.set(str(w))
            self.src_h.set(str(h))

    def _source(self) -> tuple[int, int] | None:
        w, h = _to_int(self.src_w.get()), _to_int(self.src_h.get())
        if w and h and w > 0 and h > 0:
            return w, h
        return None

    def on_source_change(self) -> None:
        src = self._source()
        if src is None:
            self.ratio_text.set("Ratio: -")
            return
        w, h = src
        self.ratio_text.set(f"Ratio: {simplified_ratio(w, h)}  ({w / h:.3f}:1)")
        if not self.tgt_w.get().strip() and not self.tgt_h.get().strip():
            self._arc_lock = True
            self.tgt_w.set(str(w))
            self.tgt_h.set(str(h))
            self._arc_lock = False
        else:
            tw = _to_int(self.tgt_w.get())
            self.on_target_change("w" if tw and tw > 0 else "h")

    def on_target_change(self, side: str) -> None:
        if self._arc_lock:
            return
        src = self._source()
        if src is None:
            return
        sw, sh = src
        self._arc_lock = True
        try:
            if side == "w":
                tw = _to_int(self.tgt_w.get())
                if tw and tw > 0:
                    self.tgt_h.set(str(height_for_width(sw, sh, tw)))
            else:
                th = _to_int(self.tgt_h.get())
                if th and th > 0:
                    self.tgt_w.set(str(width_for_height(sw, sh, th)))
        finally:
            self._arc_lock = False
        if self.live_sync.get():
            self.apply_size(silent=True)

    def quick_scale(self, factor: float) -> None:
        src = self._source()
        if src is None:
            self.set_status("Enter source W and H first")
            return
        w, h = scaled_size(src[0], src[1], factor)
        self._arc_lock = True
        self.tgt_w.set(str(w))
        self.tgt_h.set(str(h))
        self._arc_lock = False
        if self.live_sync.get():
            self.apply_size(silent=True)

    def quick_width(self, width: int) -> None:
        src = self._source()
        if src is None:
            self.set_status("Enter source W and H first")
            return
        self._arc_lock = True
        self.tgt_w.set(str(width))
        self.tgt_h.set(str(height_for_width(src[0], src[1], width)))
        self._arc_lock = False
        if self.live_sync.get():
            self.apply_size(silent=True)

    def apply_size(self, silent: bool = False) -> None:
        tw, th = _to_int(self.tgt_w.get()), _to_int(self.tgt_h.get())
        if not tw or not th or tw <= 0 or th <= 0:
            if not silent:
                self.set_status("Calculator target W and H must be positive whole numbers")
            return
        self.v("size").set(f"{tw}x{th}")
        if not silent:
            self.set_status(f"--size set to {tw}x{th}")

    def on_live_sync(self) -> None:
        if self.live_sync.get():
            self.apply_size(silent=True)

    # ---- buttons ---------------------------------------------------------
    def set_status(self, text: str, clear_after_ms: int | None = 2500) -> None:
        self.status.configure(text=text)
        if self._status_after is not None:
            try:
                self.root.after_cancel(self._status_after)
            except tk.TclError:
                pass
            self._status_after = None
        if clear_after_ms:
            self._status_after = self.root.after(
                clear_after_ms, lambda: self.status.configure(text=""))

    def copy_command(self) -> None:
        text = self.cmd_text.get("1.0", "end-1c")
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update_idletasks()
        self.copy_btn.configure(text="Copied!")
        self.root.after(1400, lambda: self.copy_btn.configure(text="Copy Command"))

    def reset(self) -> None:
        self._suspend = True
        try:
            d = default_options()
            for k, var in self.vars.items():
                if k in d:
                    var.set(d[k])
            self.v("mode").set("8bit")
            self.v("io_mode").set("single")
            self.v("palette_choice").set(PALETTE_ADAPTIVE)
            for cf, default in ((self.alt_black, "#001a00"), (self.alt_white, "#33ff33"),
                                (self.bg, "#000000")):
                cf.on.set(False)
                cf.value.set(default)
            self._arc_lock = True
            for sv in (self.src_w, self.src_h, self.tgt_w, self.tgt_h):
                sv.set("")
            self._arc_lock = False
            self.live_sync.set(False)
        finally:
            self._suspend = False
        self.ratio_text.set("Ratio: -")
        self.on_io_mode()
        self.set_status("Reset to defaults")

    # ---- running ---------------------------------------------------------
    def append_log(self, text: str, tag: str | None = None) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", text, tag or ())
        self.log.see("end")
        self.log.configure(state="disabled")

    def clear_log(self) -> None:
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def run(self) -> None:
        if self.proc is not None:
            return
        opts = self.collect()
        problems = [n for n in validate_options(opts)
                    if n.startswith("Choose an input") or n.startswith("Choose an output")]
        if problems:
            self.set_status(" ".join(problems), 4000)
            return
        if not self.script_path.is_file():
            self.append_log(f"directorize.py not found at {self.script_path}\n", "err")
            self.set_status("directorize.py not found", 4000)
            return
        argv = full_command(opts, self.script_path)
        self.append_log("$ " + format_command(argv) + "\n")
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        kwargs: dict[str, object] = {}
        if sys.platform.startswith("win"):
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self.proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(self.script_path.parent),
                env=env,
                **kwargs,  # type: ignore[arg-type]
            )
        except OSError as exc:
            self.proc = None
            self.append_log(f"Could not start directorize.py: {exc}\n", "err")
            self.set_status("Launch failed", 4000)
            return
        self.run_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.set_status("Running\u2026", None)
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()

    def _reader(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            self.log_queue.put(("line", line))
        proc.stdout.close()
        code = proc.wait()
        self.log_queue.put(("done", code))

    def _poll_log(self) -> None:
        try:
            while True:
                kind, payload = self.log_queue.get_nowait()
                if kind == "line":
                    line = str(payload)
                    low = line.lower()
                    tag = "err" if ("error" in low or "mismatch" in low or "traceback" in low) else None
                    self.append_log(line, tag)
                elif kind == "done":
                    code = int(payload)  # type: ignore[call-overload]
                    self.proc = None
                    self.run_btn.configure(state="normal")
                    self.stop_btn.configure(state="disabled")
                    if code == 0:
                        self.append_log("Finished: exit code 0 (success)\n", "ok")
                        self.set_status("Done (exit 0)", 6000)
                    else:
                        self.append_log(f"Finished: exit code {code} (failed)\n", "err")
                        self.set_status(f"Failed (exit {code})", 6000)
        except queue.Empty:
            pass
        try:
            if self.root.winfo_exists():
                self._poll_after = self.root.after(80, self._poll_log)
        except tk.TclError:
            pass

    def stop(self) -> None:
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.append_log("(stopped by user)\n", "err")
            except OSError:
                pass


def main() -> int:
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"Could not open a window: {exc}", file=sys.stderr)
        return 1
    try:
        ttk.Style(root).theme_use("vista" if sys.platform.startswith("win") else "clam")
    except tk.TclError:
        pass
    DirectorizeGUI(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
