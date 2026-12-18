#!/usr/bin/env python3
"""
directorize.py -- period-authentic early-90s Macromedia Director / CD-ROM
and classic 1-bit Macintosh image processor.

Pipeline (each step matches the 1993-95 authoring workflow, not a modern
"retro" filter):

  1. Normalize EXIF orientation (or composite animated GIF frames in order)
     and resize to native stage resolution (e.g. 640x480 for Cosmology of
     Kyoto) with single-pass bicubic interpolation, the same class
     Photoshop 3 used (including its aliasing on large downscales).
     Optional --fit mode avoids unwanted stretching.
  2. Optional gamma adjustment (e.g. --gamma 1.8 for classic Mac display
     gamma) and pre-pass smoothing / color flattening toward a painted look.
  3. Color quantization to <= 256 colors:
       - "adaptive": median-cut palette (Heckbert 1982), the algorithm family
         behind Photoshop's "Adaptive" and DeBabelizer's conversions, then
         Floyd-Steinberg (1975) error diffusion, ordered Bayer (4x4 / 8x8),
         or a custom tile pattern (--dither-pattern).
       - "clut": map onto an EXACT period palette loaded from a file
         (.act / .png / .gif / any image) or a built-in palette:
         mac-system (256-color), mac-16 (4-bit 16-color), or websafe (216).
  4. Optional post-dither integer nearest-neighbor upscale (--upscale N)
     so dither patterns remain razor-sharp on modern displays.
  5. Save as indexed-color PNG, GIF (including animated GIFs), or 1-bit
     PNG/GIF/BMP/TIFF (format inferred from -o extension or --ext).

  1-BIT MODE (--1bit): the same pipeline in ITU-R 601 grayscale
  (0.299/0.587/0.114), ending in hard threshold (default), 1984 Bill
  Atkinson dithering (atkinson), raster-order Floyd-Steinberg (fs),
  1981 Stucki (stucki), ordered Bayer (bayer4 / bayer8), or a custom
  tile pattern (pattern). Supports --invert, --transparent-white, and
  --transparent-black (classic Director "Background Transparent" ink), plus
  --alt-black / --alt-white to recolor black/white as a 2-color indexed image
  (e.g. green CRT phosphor or colored ink).

  BATCH MODE: pass a directory as input and an output directory as -o
  (with optional --recursive, --ext, and --shared-palette for a
  DeBabelizer SuperPalette / Director cast-wide CLUT).

Usage:
  python directorize.py photo.jpg -o bg.png
  python directorize.py photo.jpg -o bg.png --size 640x480 --fit cover --colors 256
  python directorize.py photo.jpg -o bg.png --palette mac-system --dither bayer4
  python directorize.py photo.jpg -o bg.png --palette mac-16 --upscale 2
  python directorize.py anim.gif -o out.gif --dither bayer4
  python directorize.py photo.jpg -o macpaint.png --1bit --1bit-dither atkinson --gamma 1.8
  python directorize.py photo.jpg -o ink.png --1bit --1bit-dither stucki --transparent-white
  python directorize.py photo.jpg -o crt.png --1bit --1bit-dither bayer4 --alt-black '#001a00' --alt-white '#33ff33'
  python directorize.py photo.jpg -o custom.png --1bit --dither-pattern tile.png
  python directorize.py frames/ -o out_frames/ --ext .png --shared-palette

Requires: Python 3.10+ and Pillow >= 9.2 (Image.Dither / Image.Quantize enums).
Pin Pillow in CI if using --golden so quantizer behavior never drifts.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import sys
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageFilter, ImageOps

RASTER_FS = Image.Dither.FLOYDSTEINBERG
NO_DITHER = Image.Dither.NONE
MEDIAN_CUT = Image.Quantize.MEDIANCUT

DITHER_CHOICES = ("none", "fs", "bayer4", "bayer8", "pattern")
BIT1_DITHER_CHOICES = ("none", "atkinson", "fs", "stucki", "bayer4", "bayer8", "pattern")
FIT_CHOICES = ("stretch", "contain", "cover")
BUILTIN_PALETTES = ("mac-system", "mac-16", "websafe")
SUPPORTED_INPUT_EXTS = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp"}
)

# Exact Classic Mac OS 4-bit 16-color System CLUT (clut resource ID 4,
# 16-bit QuickDraw channels truncated to 8-bit sRGB).
MAC_16_RGB: tuple[tuple[int, int, int], ...] = (
    (255, 255, 255),  # 0:  White       #FFFFFF
    (252, 243,   5),  # 1:  Yellow      #FCF305
    (255, 100,   2),  # 2:  Orange      #FF6402
    (221,   8,   6),  # 3:  Red         #DD0806
    (242,   8, 132),  # 4:  Magenta     #F20884
    ( 70,   0, 165),  # 5:  Purple      #4600A5
    (  0,   0, 212),  # 6:  Blue        #0000D4
    (  2, 171, 234),  # 7:  Cyan        #02ABEA
    ( 31, 183,  20),  # 8:  Green       #1FB714
    (  0, 100,  17),  # 9:  Dark Green  #006411
    ( 86,  44,   5),  # 10: Brown       #562C05
    (144, 113,  58),  # 11: Tan         #90713A
    (192, 192, 192),  # 12: Light Gray  #C0C0C0
    (128, 128, 128),  # 13: Medium Gray #808080
    ( 64,  64,  64),  # 14: Dark Gray   #404040
    (  0,   0,   0),  # 15: Black       #000000
)


def _build_bayer_matrix(n: int) -> tuple[tuple[int, ...], ...]:
    """Generate canonical recursive n x n Bayer matrix (n = 2, 4, 8, ...)."""
    mat = [[0]]
    size = 1
    while size < n:
        nxt = [[0] * (size * 2) for _ in range(size * 2)]
        for y in range(size):
            for x in range(size):
                v = 4 * mat[y][x]
                nxt[y][x] = v
                nxt[y][x + size] = v + 2
                nxt[y + size][x] = v + 3
                nxt[y + size][x + size] = v + 1
        mat = nxt
        size *= 2
    return tuple(tuple(row) for row in mat)


BAYER4_MATRIX = _build_bayer_matrix(4)
BAYER8_MATRIX = _build_bayer_matrix(8)


@dataclass(frozen=True)
class DitherPattern:
    """Custom ordered dither tile loaded from an image file.

    is_binary=True:  2-level B&W tile (black < 128 = dithered, white >= 128 = solid/remaining).
    is_binary=False: grayscale threshold map (0..255 height map, like Bayer).
    """

    width: int
    height: int
    values: tuple[int, ...]  # row-major grayscale values 0..255
    is_binary: bool


def load_dither_pattern(path: Path) -> DitherPattern:
    """Load any WxH image file as a custom dither pattern tile."""
    with Image.open(path) as img:
        gray = ImageOps.exif_transpose(img).convert("L")
    w, h = gray.size
    if w <= 0 or h <= 0:
        raise ValueError(f"Invalid dither pattern dimensions: {w}x{h}")
    vals = tuple(gray.tobytes())
    is_binary = len(set(vals)) <= 2
    return DitherPattern(width=w, height=h, values=vals, is_binary=is_binary)


def _tile_image(tile: Image.Image, target_size: tuple[int, int]) -> Image.Image:
    """Fast O(log W + log H) tiling of a small L-mode tile to target_size."""
    tw, th = tile.size
    w, h = target_size
    cur = tile
    cw, ch = tw, th
    while cw < w:
        nxt_w = min(cw * 2, w)
        canvas = Image.new(cur.mode, (nxt_w, ch))
        canvas.paste(cur, (0, 0))
        canvas.paste(cur, (cw, 0))
        cur = canvas
        cw = nxt_w
    while ch < h:
        nxt_h = min(ch * 2, h)
        canvas = Image.new(cur.mode, (cw, nxt_h))
        canvas.paste(cur, (0, 0))
        canvas.paste(cur, (0, ch))
        cur = canvas
        ch = nxt_h
    if cw != w or ch != h:
        cur = cur.crop((0, 0, w, h))
    return cur


def _bayer_centered_offsets(
    matrix: tuple[tuple[int, ...], ...],
) -> tuple[int, int, list[float]]:
    """Return (tw, th, centered_offsets in (-0.5, +0.5)) for a Bayer matrix."""
    th = len(matrix)
    tw = len(matrix[0])
    denom = float(tw * th)
    offsets = [(matrix[y][x] + 0.5) / denom - 0.5 for y in range(th) for x in range(tw)]
    return tw, th, offsets


def _pattern_centered_offsets(pattern: DitherPattern) -> tuple[int, int, list[float]]:
    """Return (tw, th, centered_offsets in [-0.5, +0.5]) for a DitherPattern."""
    if pattern.is_binary:
        # White (>= 128) = +0.5 (remaining/lighter), Black (< 128) = -0.5 (dithered/darker).
        offsets = [0.5 if v >= 128 else -0.5 for v in pattern.values]
    else:
        offsets = [(v + 0.5) / 256.0 - 0.5 for v in pattern.values]
    return pattern.width, pattern.height, offsets


def build_mac_system_palette() -> Image.Image:
    """Build the exact Classic Mac OS / Macromedia Director 256-color System CLUT.

    Layout (256 entries):
      - Indices 0..214: 6x6x6 RGB cube descending from 0xFF to 0x00, excluding black.
      - Indices 215..224: 10-step red ramp   (0xEE..0x11, 0, 0).
      - Indices 225..234: 10-step green ramp (0, 0xEE..0x11, 0).
      - Indices 235..244: 10-step blue ramp  (0, 0, 0xEE..0x11).
      - Indices 245..254: 10-step gray ramp  (0xEE..0x11 repeated).
      - Index 255: pure black (0, 0, 0).
    """
    cube = (255, 204, 153, 102, 51, 0)
    ramp = (238, 221, 187, 170, 136, 119, 85, 68, 34, 17)
    entries: list[int] = []

    for r in cube:
        for g in cube:
            for b in cube:
                if r == 0 and g == 0 and b == 0:
                    continue
                entries.extend((r, g, b))

    for v in ramp:
        entries.extend((v, 0, 0))
    for v in ramp:
        entries.extend((0, v, 0))
    for v in ramp:
        entries.extend((0, 0, v))
    for v in ramp:
        entries.extend((v, v, v))
    entries.extend((0, 0, 0))

    clut = Image.new("P", (1, 1))
    clut.putpalette(entries)
    return clut


def build_mac_16_palette() -> Image.Image:
    """Build the exact Classic Mac OS 4-bit 16-color System CLUT (clut ID 4)."""
    entries: list[int] = []
    for r, g, b in MAC_16_RGB:
        entries.extend((r, g, b))
    clut = Image.new("P", (1, 1))
    clut.putpalette(entries)
    return clut


def build_websafe_palette() -> Image.Image:
    """Build the exact 216-color 6x6x6 Web-Safe RGB cube (0xFF..0x00)."""
    cube = (255, 204, 153, 102, 51, 0)
    entries: list[int] = []
    for r in cube:
        for g in cube:
            for b in cube:
                entries.extend((r, g, b))
    clut = Image.new("P", (1, 1))
    clut.putpalette(entries)
    return clut


def load_clut(spec: str) -> Image.Image:
    """Load a period palette as a 1x1 P-mode reference image.

    Accepts built-in keywords ('mac-system', 'mac-16', 'websafe'),
    Photoshop .act (768-byte or 772-byte classic format, honoring the
    16-bit big-endian color count at bytes 768..769 when present), any
    indexed image (.png/.gif) whose palette is reused verbatim, or any
    full-color image (quantized to 256 colors).
    """
    low = spec.lower()
    if low == "mac-system":
        return build_mac_system_palette()
    if low == "mac-16":
        return build_mac_16_palette()
    if low == "websafe":
        return build_websafe_palette()

    path = Path(spec)
    if path.suffix.lower() == ".act":
        data = path.read_bytes()
        if len(data) < 3:
            raise ValueError(f"ACT palette file is too small: {path}")
        if len(data) >= 770:
            declared = int.from_bytes(data[768:770], "big")
            count = declared if 1 <= declared <= 256 else min(256, len(data) // 3)
        else:
            count = min(256, len(data) // 3)
        clut = Image.new("P", (1, 1))
        clut.putpalette(list(data[: count * 3]))
        return clut

    with Image.open(path) as src:
        if src.mode != "P":
            quantized = ImageOps.exif_transpose(src).convert("RGB").quantize(
                colors=256, method=MEDIAN_CUT, dither=NO_DITHER
            )
            palette = quantized.getpalette()
        else:
            palette = src.getpalette()

    if not palette:
        raise ValueError(f"No palette found in {path}")
    clut = Image.new("P", (1, 1))
    clut.putpalette(palette)
    return clut


def _palette_color_count(clut: Image.Image) -> int:
    pal = clut.getpalette()
    return len(pal) // 3 if pal else 256


def apply_gamma(img: Image.Image, gamma: float) -> Image.Image:
    """Apply display-space gamma curve v^(1/gamma) via a 256-entry LUT."""
    if gamma == 1.0:
        return img
    inv = 1.0 / gamma
    lut = [round(255.0 * ((v / 255.0) ** inv)) for v in range(256)]
    return img.point(lut * len(img.getbands()))


def resize_image(
    img: Image.Image,
    size: tuple[int, int],
    fit: str,
    pad_color: tuple[int, ...] = (0, 0, 0),
) -> Image.Image:
    """Single-pass bicubic scaling matching Photoshop 3.x interpolation."""
    if fit == "stretch":
        return img.resize(size, Image.Resampling.BICUBIC)
    if fit == "contain":
        return ImageOps.pad(
            img, size, method=Image.Resampling.BICUBIC, color=pad_color
        )
    if fit == "cover":
        return ImageOps.fit(img, size, method=Image.Resampling.BICUBIC)
    raise ValueError(f"Unknown fit mode: {fit}")


def _apply_ordered_rgb_offset(
    rgb: Image.Image,
    tw: int,
    th: int,
    centered_offsets: list[float],
    palette_count: int,
) -> Image.Image:
    """Fast C-speed tiled ordered dither pre-offset on an RGB image."""
    levels = max(2.0, palette_count ** (1.0 / 3.0))
    spread = max(24.0, min(96.0, 255.0 / levels))

    pos_bytes = bytearray(tw * th)
    neg_bytes = bytearray(tw * th)
    for i, off in enumerate(centered_offsets):
        delta = round(off * spread)
        if delta > 0:
            pos_bytes[i] = min(255, delta)
        elif delta < 0:
            neg_bytes[i] = min(255, -delta)

    pos_tile = Image.frombytes("L", (tw, th), bytes(pos_bytes))
    neg_tile = Image.frombytes("L", (tw, th), bytes(neg_bytes))
    pos_full = _tile_image(pos_tile, rgb.size)
    neg_full = _tile_image(neg_tile, rgb.size)

    pos_rgb = Image.merge("RGB", (pos_full, pos_full, pos_full))
    neg_rgb = Image.merge("RGB", (neg_full, neg_full, neg_full))
    return ImageChops.subtract(ImageChops.add(rgb, pos_rgb), neg_rgb)


def map_to_clut(
    rgb: Image.Image,
    clut: Image.Image,
    dither_mode: str,
    pattern: DitherPattern | None = None,
) -> Image.Image:
    """Remap RGB pixels onto a fixed palette with optional dithering."""
    if dither_mode == "none":
        return rgb.quantize(palette=clut, dither=NO_DITHER)
    if dither_mode == "fs":
        return rgb.quantize(palette=clut, dither=RASTER_FS)

    if dither_mode == "bayer4":
        tw, th, offsets = _bayer_centered_offsets(BAYER4_MATRIX)
    elif dither_mode == "bayer8":
        tw, th, offsets = _bayer_centered_offsets(BAYER8_MATRIX)
    elif dither_mode == "pattern":
        if pattern is None:
            raise ValueError("pattern dithering requires --dither-pattern")
        tw, th, offsets = _pattern_centered_offsets(pattern)
    else:
        raise ValueError(f"Unknown 8-bit dither mode: {dither_mode}")

    shifted = _apply_ordered_rgb_offset(
        rgb, tw, th, offsets, _palette_color_count(clut)
    )
    return shifted.quantize(palette=clut, dither=NO_DITHER)


def build_shared_clut_from_frames(
    frames: list[tuple[Image.Image, Image.Image | None]],
    colors: int,
    kmeans: int,
    max_sample_pixels: int = 262_144,
) -> Image.Image:
    """Build one median-cut CLUT across a list of (rgb, trans_mask) frames.

    Only opaque pixels are sampled, deterministically stride-sampled when
    the total exceeds max_sample_pixels.
    """
    total_pixels = sum(rgb.width * rgb.height for rgb, _ in frames)
    stride = max(1, total_pixels // max_sample_pixels)
    sampled = bytearray()

    for rgb, trans_mask in frames:
        raw = rgb.tobytes()
        if trans_mask is None:
            if stride == 1:
                sampled.extend(raw)
            else:
                step = stride * 3
                for off in range(0, len(raw), step):
                    sampled.extend(raw[off : off + 3])
        else:
            mask_bytes = trans_mask.tobytes()
            for idx in range(0, len(mask_bytes), stride):
                if mask_bytes[idx] == 0:  # 0 = opaque, 255 = transparent
                    off = idx * 3
                    sampled.extend(raw[off : off + 3])

    n_px = len(sampled) // 3
    if n_px == 0:
        # Fully transparent image(s): fallback to a minimal black palette.
        clut = Image.new("P", (1, 1))
        clut.putpalette([0, 0, 0])
        return clut

    side = max(1, int(math.isqrt(n_px)))
    rows = (n_px + side - 1) // side
    pad_px = side * rows - n_px
    if pad_px:
        sampled.extend(sampled[:3] * pad_px)

    sample_img = Image.frombytes("RGB", (side, rows), bytes(sampled))
    pal_img = sample_img.quantize(
        colors=colors, method=MEDIAN_CUT, kmeans=kmeans, dither=NO_DITHER
    )
    clut = Image.new("P", (1, 1))
    clut.putpalette(pal_img.getpalette())
    return clut


def adaptive_quantize(
    rgb: Image.Image,
    colors: int,
    dither_mode: str,
    kmeans: int,
    pattern: DitherPattern | None = None,
    trans_mask: Image.Image | None = None,
) -> Image.Image:
    """Median-cut palette built from this image, then remap with dithering."""
    if trans_mask is None:
        pal_img = rgb.quantize(
            colors=colors, method=MEDIAN_CUT, kmeans=kmeans, dither=NO_DITHER
        )
        if dither_mode == "none":
            return pal_img
        clut = Image.new("P", (1, 1))
        clut.putpalette(pal_img.getpalette())
        return map_to_clut(rgb, clut, dither_mode, pattern)

    clut = build_shared_clut_from_frames([(rgb, trans_mask)], colors, kmeans)
    return map_to_clut(rgb, clut, dither_mode, pattern)


def _apply_transparency_to_p_frames(
    p_frames: list[Image.Image],
    trans_masks: list[Image.Image | None],
) -> tuple[list[Image.Image], int | None]:
    """Reserve a palette index for binary transparency across P-mode frames.

    If a palette has fewer than 256 entries, appends a fresh slot for
    transparency. If all 256 entries are present, reuses an unused index
    (or falls back to index 255 if every index is used).
    """
    if not any(m is not None for m in trans_masks):
        return p_frames, None

    # All frames sharing a palette have the same palette length; handle per-frame
    # palettes by finding a safe index for each frame, or a shared index when
    # palettes match.
    first_pal = p_frames[0].getpalette() or []
    same_palette = all((f.getpalette() or []) == first_pal for f in p_frames)

    if same_palette:
        n_colors = len(first_pal) // 3
        if n_colors < 256:
            trans_idx = n_colors
            new_pal = list(first_pal) + [0, 0, 0]
        else:
            used = [False] * 256
            for f, m in zip(p_frames, trans_masks):
                hist = f.histogram()
                for i in range(256):
                    if hist[i] > 0:
                        used[i] = True
            unused = [i for i in range(255, -1, -1) if not used[i]]
            trans_idx = unused[0] if unused else 255
            new_pal = list(first_pal)

        out_frames: list[Image.Image] = []
        for f, m in zip(p_frames, trans_masks):
            nf = f.copy()
            nf.putpalette(new_pal)
            if m is not None:
                nf.paste(trans_idx, mask=m)
            nf.info["transparency"] = trans_idx
            out_frames.append(nf)
        return out_frames, trans_idx

    # Per-frame palettes: choose index 255 (or appended slot) per frame.
    out_frames = []
    first_trans_idx: int | None = None
    for f, m in zip(p_frames, trans_masks):
        pal = list(f.getpalette() or [])
        n_colors = len(pal) // 3
        if n_colors < 256:
            t_idx = n_colors
            pal.extend((0, 0, 0))
        else:
            hist = f.histogram()
            unused = [i for i in range(255, -1, -1) if hist[i] == 0]
            t_idx = unused[0] if unused else 255
        if first_trans_idx is None:
            first_trans_idx = t_idx
        nf = f.copy()
        nf.putpalette(pal)
        if m is not None:
            nf.paste(t_idx, mask=m)
        nf.info["transparency"] = t_idx
        out_frames.append(nf)
    return out_frames, first_trans_idx


def _dither_1bit_raster(
    gray: Image.Image, level: int, mode: str
) -> Image.Image:
    """Raster-order 1-bit error diffusion (Atkinson 1984, FS 1975, Stucki 1981)."""
    w, h = gray.size
    buf = [float(p) for p in gray.tobytes()]
    out = bytearray(w * h)

    if mode == "atkinson":
        for y in range(h):
            row = y * w
            row1 = row + w
            row2 = row + 2 * w
            has_y1 = y + 1 < h
            has_y2 = y + 2 < h
            for x in range(w):
                idx = row + x
                old = buf[idx]
                if old < 0.0:
                    old = 0.0
                elif old > 255.0:
                    old = 255.0
                new = 255.0 if old >= level else 0.0
                out[idx] = 255 if new else 0
                err = (old - new) * 0.125  # 1/8 to 6 neighbors = 6/8 total
                if x + 1 < w:
                    buf[idx + 1] += err
                if x + 2 < w:
                    buf[idx + 2] += err
                if has_y1:
                    if x > 0:
                        buf[row1 + x - 1] += err
                    buf[row1 + x] += err
                    if x + 1 < w:
                        buf[row1 + x + 1] += err
                if has_y2:
                    buf[row2 + x] += err
    elif mode == "stucki":
        # Stucki (1981), divisor 42:
        #       *  8  4
        # 2  4  8  4  2
        # 1  2  4  2  1
        inv42 = 1.0 / 42.0
        for y in range(h):
            row = y * w
            row1 = row + w
            row2 = row + 2 * w
            has_y1 = y + 1 < h
            has_y2 = y + 2 < h
            for x in range(w):
                idx = row + x
                old = buf[idx]
                if old < 0.0:
                    old = 0.0
                elif old > 255.0:
                    old = 255.0
                new = 255.0 if old >= level else 0.0
                out[idx] = 255 if new else 0
                e = (old - new) * inv42
                if x + 1 < w:
                    buf[idx + 1] += e * 8.0
                if x + 2 < w:
                    buf[idx + 2] += e * 4.0
                if has_y1:
                    if x > 1:
                        buf[row1 + x - 2] += e * 2.0
                    if x > 0:
                        buf[row1 + x - 1] += e * 4.0
                    buf[row1 + x] += e * 8.0
                    if x + 1 < w:
                        buf[row1 + x + 1] += e * 4.0
                    if x + 2 < w:
                        buf[row1 + x + 2] += e * 2.0
                if has_y2:
                    if x > 1:
                        buf[row2 + x - 2] += e
                    if x > 0:
                        buf[row2 + x - 1] += e * 2.0
                    buf[row2 + x] += e * 4.0
                    if x + 1 < w:
                        buf[row2 + x + 1] += e * 2.0
                    if x + 2 < w:
                        buf[row2 + x + 2] += e
    else:  # raster-order Floyd-Steinberg with clamped pixel value
        for y in range(h):
            row = y * w
            row1 = row + w
            has_y1 = y + 1 < h
            for x in range(w):
                idx = row + x
                old = buf[idx]
                if old < 0.0:
                    old = 0.0
                elif old > 255.0:
                    old = 255.0
                new = 255.0 if old >= level else 0.0
                out[idx] = 255 if new else 0
                err = old - new
                if x + 1 < w:
                    buf[idx + 1] += err * (7.0 / 16.0)
                if has_y1:
                    if x > 0:
                        buf[row1 + x - 1] += err * (3.0 / 16.0)
                    buf[row1 + x] += err * (5.0 / 16.0)
                    if x + 1 < w:
                        buf[row1 + x + 1] += err * (1.0 / 16.0)

    bw_l = Image.frombytes("L", (w, h), bytes(out))
    return bw_l.convert("1", dither=NO_DITHER)


def _dither_1bit_ordered(
    gray: Image.Image,
    level: int,
    dither_mode: str,
    pattern: DitherPattern | None = None,
) -> Image.Image:
    """Fast C-speed ordered 1-bit dithering (Bayer 4x4, Bayer 8x8, or custom tile).

    For Bayer and grayscale height-map patterns: each tile cell defines a
    normalized threshold shifted by (level - 128).
    For 2-level B&W tiles: shadows below (level - 64) stay black, highlights
    at/above (level + 64) stay white, and midtones render the exact B&W tile
    (black tile pixels become black / dithered; white tile pixels remain white).
    """
    shift = level - 128
    if dither_mode == "bayer4":
        tw, th = 4, 4
        denom = 16.0
        tile_vals = [
            max(0, min(255, round(((BAYER4_MATRIX[y][x] + 0.5) / denom) * 255.0 + shift)))
            for y in range(th)
            for x in range(tw)
        ]
    elif dither_mode == "bayer8":
        tw, th = 8, 8
        denom = 64.0
        tile_vals = [
            max(0, min(255, round(((BAYER8_MATRIX[y][x] + 0.5) / denom) * 255.0 + shift)))
            for y in range(th)
            for x in range(tw)
        ]
    elif dither_mode == "pattern":
        if pattern is None:
            raise ValueError("pattern dithering requires --dither-pattern")
        tw, th = pattern.width, pattern.height
        if pattern.is_binary:
            low = max(0, min(255, level - 64))
            high = max(0, min(255, level + 64))
            # White tile pixel (>= 128) -> low threshold (remains white in midtones).
            # Black tile pixel (< 128)  -> high threshold (becomes black/dithered in midtones).
            tile_vals = [low if v >= 128 else high for v in pattern.values]
        else:
            tile_vals = [
                max(0, min(255, round(v + shift))) for v in pattern.values
            ]
    else:
        raise ValueError(f"Unknown ordered 1-bit dither mode: {dither_mode}")

    tile_img = Image.frombytes("L", (tw, th), bytes(tile_vals))
    thresh_full = _tile_image(tile_img, gray.size)
    # Exact pixel-wise (gray >= thresh_full) in C:
    # subtract(gray, thresh_full, offset=1) > 0 iff gray >= thresh_full.
    diff = ImageChops.subtract(gray, thresh_full, scale=1, offset=1)
    bw_l = diff.point([0] + [255] * 255)
    return bw_l.convert("1", dither=NO_DITHER)


def threshold_1bit(
    rgb: Image.Image,
    level: int,
    blur_radius: float,
    gamma: float,
    dither_mode: str = "none",
    pattern: DitherPattern | None = None,
    invert: bool = False,
    transparent_white: bool = False,
    transparent_black: bool = False,
    alt_black: tuple[int, int, int] | None = None,
    alt_white: tuple[int, int, int] | None = None,
) -> tuple[Image.Image, int | None]:
    """Convert to 1-bit B&W (or 2-color indexed P with transparency / alt colors)."""
    gray = rgb.convert("L")  # ITU-R 601 / NTSC luminance weights, as period tools
    if blur_radius > 0:
        gray = gray.filter(ImageFilter.GaussianBlur(blur_radius))
    if gamma != 1.0:
        gray = apply_gamma(gray, gamma)

    if dither_mode == "none":
        lut = [255 if v >= level else 0 for v in range(256)]
        bw = gray.point(lut).convert("1", dither=NO_DITHER)
    elif dither_mode in ("atkinson", "fs", "stucki"):
        bw = _dither_1bit_raster(gray, level, dither_mode)
    elif dither_mode in ("bayer4", "bayer8", "pattern"):
        bw = _dither_1bit_ordered(gray, level, dither_mode, pattern)
    else:
        raise ValueError(f"Unknown 1-bit dither mode: {dither_mode}")

    if invert:
        bw = ImageChops.invert(bw)

    recolor = alt_black is not None or alt_white is not None
    if recolor or transparent_white or transparent_black:
        # 2-color indexed P image: index 0 = black role, index 1 = white role.
        idx_l = bw.convert("L").point([0] + [1] * 255)
        p_img = Image.frombytes("P", bw.size, idx_l.tobytes())
        black_rgb = alt_black if alt_black is not None else (0, 0, 0)
        white_rgb = alt_white if alt_white is not None else (255, 255, 255)
        p_img.putpalette([*black_rgb, *white_rgb])
        if transparent_white or transparent_black:
            trans_idx = 1 if transparent_white else 0
            p_img.info["transparency"] = trans_idx
            return p_img, trans_idx
        return p_img, None

    return bw, None


def soften_toward_painted(
    rgb: Image.Image, levels: int, radius: float
) -> Image.Image:
    """Optional pre-pass: reduce photographic micro-detail so forms survive
    8-bit reduction the way hand-painted source art did."""
    out = rgb
    if radius > 0:
        out = out.filter(ImageFilter.GaussianBlur(radius))
    if 0 < levels < 8:
        out = out.quantize(
            colors=2**levels, method=MEDIAN_CUT, dither=NO_DITHER
        ).convert("RGB")
    return out


def _flatten_rgba(
    rgba: Image.Image, bg_color: tuple[int, int, int]
) -> Image.Image:
    bg = Image.new("RGBA", rgba.size, (*bg_color, 255))
    return Image.alpha_composite(bg, rgba).convert("RGB")


def _extract_source_frames(
    src: Path,
) -> tuple[list[Image.Image], list[int], int, bool]:
    """Load single image or animated GIF as composited RGBA frames.

    Returns (rgba_frames, durations_ms, loop, is_animated).
    """
    with Image.open(src) as img:
        n_frames = getattr(img, "n_frames", 1)
        is_animated = bool(getattr(img, "is_animated", False) and n_frames > 1)
        if not is_animated:
            frame = ImageOps.exif_transpose(img).convert("RGBA")
            return [frame], [], 0, False

        loop = int(img.info.get("loop", 0))
        frames: list[Image.Image] = []
        durations: list[int] = []
        for i in range(n_frames):
            img.seek(i)
            durations.append(int(img.info.get("duration", 100)))
            frames.append(img.convert("RGBA"))
        return frames, durations, loop, True


def _prepare_rgb_and_mask(
    rgba: Image.Image,
    size: tuple[int, int] | None,
    fit: str,
    bg_color: tuple[int, int, int] | None,
    preserve_alpha: bool,
    default_flat_bg: tuple[int, int, int] = (0, 0, 0),
) -> tuple[Image.Image, Image.Image | None]:
    """Resize and separate an RGBA frame into (rgb, trans_mask_or_None).

    trans_mask is an L-mode image where 255 = transparent and 0 = opaque,
    or None if the frame has no transparency (or was flattened).
    """
    alpha = rgba.getchannel("A")
    has_trans = alpha.getextrema()[0] < 128

    if bg_color is not None or not preserve_alpha or not has_trans:
        flat_bg = bg_color if bg_color is not None else default_flat_bg
        rgb = _flatten_rgba(rgba, flat_bg) if has_trans else rgba.convert("RGB")
        if size is not None:
            rgb = resize_image(rgb, size, fit, pad_color=flat_bg)
        return rgb, None

    # Preserve binary transparency across resize.
    work = rgba
    if size is not None:
        work = resize_image(work, size, fit, pad_color=(0, 0, 0, 0))
    resized_alpha = work.getchannel("A")
    # 255 where transparent (alpha < 128), 0 where opaque (alpha >= 128).
    trans_mask = resized_alpha.point([255 if v < 128 else 0 for v in range(256)])
    if trans_mask.getextrema()[1] == 0:
        return work.convert("RGB"), None
    # Composite onto black for RGB values (transparent pixels will be overwritten).
    rgb = _flatten_rgba(work, (0, 0, 0))
    return rgb, trans_mask


def _prepare_8bit_frames(
    src: Path,
    size: tuple[int, int] | None,
    fit: str,
    gamma: float,
    posterize_levels: int,
    blur_radius: float,
    bg_color: tuple[int, int, int] | None,
) -> tuple[list[tuple[Image.Image, Image.Image | None]], list[int], int, bool]:
    rgba_frames, durations, loop, is_animated = _extract_source_frames(src)
    prepared: list[tuple[Image.Image, Image.Image | None]] = []
    for rgba in rgba_frames:
        rgb, trans_mask = _prepare_rgb_and_mask(
            rgba,
            size=size,
            fit=fit,
            bg_color=bg_color,
            preserve_alpha=(bg_color is None),
        )
        if gamma != 1.0:
            rgb = apply_gamma(rgb, gamma)
        if posterize_levels or blur_radius:
            rgb = soften_toward_painted(rgb, posterize_levels, blur_radius)
        prepared.append((rgb, trans_mask))
    return prepared, durations, loop, is_animated


def _upscale_frame(img: Image.Image, upscale: int) -> Image.Image:
    if upscale <= 1:
        return img
    w, h = img.size
    up = img.resize((w * upscale, h * upscale), Image.Resampling.NEAREST)
    if "transparency" in img.info:
        up.info["transparency"] = img.info["transparency"]
    return up


def _compute_digest(frames: list[Image.Image]) -> str:
    h = hashlib.sha256()
    for f in frames:
        h.update(f.tobytes())
        pal = f.getpalette()
        if pal:
            h.update(bytes(pal))
    return h.hexdigest()


def _save_output(
    frames: list[Image.Image],
    dst: Path,
    is_animated: bool,
    durations: list[int],
    loop: int,
    trans_idx: int | None,
) -> None:
    ext = dst.suffix.lower()
    dst.parent.mkdir(parents=True, exist_ok=True)

    if is_animated and len(frames) > 1:
        save_kwargs: dict[str, object] = {
            "save_all": True,
            "append_images": frames[1:],
            "duration": durations,
            "loop": loop,
        }
        if ext == ".gif":
            save_kwargs["optimize"] = False
            if trans_idx is not None:
                save_kwargs["transparency"] = trans_idx
                save_kwargs["disposal"] = 2
        elif ext == ".png":
            save_kwargs["dpi"] = (72, 72)
            if trans_idx is not None:
                save_kwargs["transparency"] = trans_idx
                save_kwargs["disposal"] = 1  # APNG dispose to background
        else:
            print(
                f"note: {ext} does not support animation; saving first frame only",
                file=sys.stderr,
            )
            single_kwargs: dict[str, object] = {"dpi": (72, 72)}
            if trans_idx is not None and ext != ".bmp":
                single_kwargs["transparency"] = trans_idx
            frames[0].save(dst, **single_kwargs)
            return
        frames[0].save(dst, **save_kwargs)
        return

    save_kwargs = {}
    if ext == ".gif":
        save_kwargs["optimize"] = False  # keep exact LZW indices
    else:
        save_kwargs["dpi"] = (72, 72)  # period display geometry
    if trans_idx is not None and ext != ".bmp":
        save_kwargs["transparency"] = trans_idx
    frames[0].save(dst, **save_kwargs)


def process(
    src: Path,
    dst: Path,
    size: tuple[int, int] | None,
    colors: int,
    dither_mode: str,
    clut_spec: str | None,
    posterize_levels: int,
    blur_radius: float,
    kmeans: int,
    bit1: bool = False,
    threshold_level: int = 128,
    gamma: float = 1.0,
    fit: str = "stretch",
    bit1_dither: str = "none",
    pattern: DitherPattern | None = None,
    upscale: int = 1,
    invert: bool = False,
    transparent_white: bool = False,
    transparent_black: bool = False,
    alt_black: tuple[int, int, int] | None = None,
    alt_white: tuple[int, int, int] | None = None,
    bg_color: tuple[int, int, int] | None = None,
    per_frame_palette: bool = False,
    preloaded_clut: Image.Image | None = None,
) -> tuple[list[Image.Image], str, bool]:
    """Process one image (or animated GIF) and write to dst.

    Returns (output_frames, sha256_digest, is_animated).
    """
    if bit1:
        rgba_frames, durations, loop, is_animated = _extract_source_frames(src)
        if bg_color is not None:
            flat_bg = bg_color
        elif transparent_black:
            flat_bg = (0, 0, 0)
        else:
            flat_bg = (255, 255, 255)

        out_frames: list[Image.Image] = []
        trans_idx: int | None = None
        for rgba in rgba_frames:
            rgb, _ = _prepare_rgb_and_mask(
                rgba,
                size=size,
                fit=fit,
                bg_color=flat_bg,
                preserve_alpha=False,
                default_flat_bg=flat_bg,
            )
            frame_out, t_idx = threshold_1bit(
                rgb,
                level=threshold_level,
                blur_radius=blur_radius,
                gamma=gamma,
                dither_mode=bit1_dither,
                pattern=pattern,
                invert=invert,
                transparent_white=transparent_white,
                transparent_black=transparent_black,
                alt_black=alt_black,
                alt_white=alt_white,
            )
            if t_idx is not None:
                trans_idx = t_idx
            out_frames.append(_upscale_frame(frame_out, upscale))

        _save_output(out_frames, dst, is_animated, durations, loop, trans_idx)
        return out_frames, _compute_digest(out_frames), is_animated

    # 8-bit mode
    prepared, durations, loop, is_animated = _prepare_8bit_frames(
        src=src,
        size=size,
        fit=fit,
        gamma=gamma,
        posterize_levels=posterize_levels,
        blur_radius=blur_radius,
        bg_color=bg_color,
    )
    has_any_trans = any(m is not None for _, m in prepared)
    pal_colors = min(colors, 255) if has_any_trans else colors

    clut: Image.Image | None = preloaded_clut
    if clut is None and clut_spec is not None:
        clut = load_clut(clut_spec)
    elif clut is None and is_animated and not per_frame_palette:
        clut = build_shared_clut_from_frames(prepared, pal_colors, kmeans)

    p_frames: list[Image.Image] = []
    trans_masks: list[Image.Image | None] = []
    for rgb, trans_mask in prepared:
        if clut is not None:
            mapped = map_to_clut(rgb, clut, dither_mode, pattern)
        else:
            mapped = adaptive_quantize(
                rgb, pal_colors, dither_mode, kmeans, pattern, trans_mask
            )
        p_frames.append(mapped)
        trans_masks.append(trans_mask)

    p_frames, trans_idx = _apply_transparency_to_p_frames(p_frames, trans_masks)
    out_frames = [_upscale_frame(f, upscale) for f in p_frames]

    _save_output(out_frames, dst, is_animated, durations, loop, trans_idx)
    return out_frames, _compute_digest(out_frames), is_animated


def compare_golden(out_frames: list[Image.Image], golden_path: Path) -> list[str]:
    problems: list[str] = []
    if not golden_path.exists():
        return [f"golden file not found: {golden_path}"]
    with Image.open(golden_path) as golden:
        g_n = getattr(golden, "n_frames", 1)
        if g_n != len(out_frames):
            problems.append(f"frame count mismatch: {g_n} != {len(out_frames)}")
            return problems
        for idx, out in enumerate(out_frames):
            if g_n > 1:
                golden.seek(idx)
            tag = f"frame {idx}: " if g_n > 1 else ""
            if golden.size != out.size:
                problems.append(f"{tag}size mismatch: {golden.size} != {out.size}")
                continue
            # Pillow's GIF decoder decodes frames 1+ of animated GIFs as RGB/RGBA
            # even when saved from P-mode frames; compare composited RGBA for those.
            if g_n > 1 and idx > 0 and golden.mode in ("RGB", "RGBA") and out.mode == "P":
                if golden.convert("RGBA").tobytes() != out.convert("RGBA").tobytes():
                    problems.append(f"{tag}pixel data differs from golden image")
                continue
            if golden.mode != out.mode:
                problems.append(f"{tag}mode mismatch: {golden.mode} != {out.mode}")
                continue
            if golden.tobytes() != out.tobytes():
                problems.append(f"{tag}pixel data differs from golden image")
            gp, op = golden.getpalette(), out.getpalette()
            # GIF pads short palettes (e.g. 2-color 1-bit output) with zero
            # entries on load; compare zero-padded to the same length.
            if gp is not None and op is not None and len(gp) != len(op):
                n = max(len(gp), len(op))
                gp = list(gp) + [0] * (n - len(gp))
                op = list(op) + [0] * (n - len(op))
            if gp != op:
                problems.append(f"{tag}palette differs from golden image")
    return problems


def parse_size(text: str) -> tuple[int, int]:
    w_s, sep, h_s = text.lower().partition("x")
    if not sep:
        raise argparse.ArgumentTypeError(
            f"invalid size {text!r}: expected WxH (e.g. 640x480)"
        )
    try:
        w, h = int(w_s), int(h_s)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid size {text!r}: width and height must be integers"
        ) from exc
    if w <= 0 or h <= 0:
        raise argparse.ArgumentTypeError(
            f"invalid size {text!r}: width and height must be positive"
        )
    return w, h


def parse_int_range(lo: int, hi: int, name: str):
    def _parse(text: str) -> int:
        try:
            val = int(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"{name} must be an integer, got {text!r}"
            ) from exc
        if not (lo <= val <= hi):
            raise argparse.ArgumentTypeError(
                f"{name} must be between {lo} and {hi}, got {val}"
            )
        return val

    return _parse


def parse_nonneg_int(name: str):
    def _parse(text: str) -> int:
        try:
            val = int(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"{name} must be an integer, got {text!r}"
            ) from exc
        if val < 0:
            raise argparse.ArgumentTypeError(f"{name} must be >= 0, got {val}")
        return val

    return _parse


def parse_positive_int(name: str):
    def _parse(text: str) -> int:
        try:
            val = int(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"{name} must be an integer, got {text!r}"
            ) from exc
        if val < 1:
            raise argparse.ArgumentTypeError(f"{name} must be >= 1, got {val}")
        return val

    return _parse


def parse_nonneg_float(name: str):
    def _parse(text: str) -> float:
        try:
            val = float(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"{name} must be a number, got {text!r}"
            ) from exc
        if not math.isfinite(val) or val < 0.0:
            raise argparse.ArgumentTypeError(
                f"{name} must be a finite number >= 0, got {text!r}"
            )
        return val

    return _parse


def parse_positive_float(name: str):
    def _parse(text: str) -> float:
        try:
            val = float(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"{name} must be a number, got {text!r}"
            ) from exc
        if not math.isfinite(val) or val <= 0.0:
            raise argparse.ArgumentTypeError(
                f"{name} must be a finite number > 0, got {text!r}"
            )
        return val

    return _parse


def parse_hex_color(text: str) -> tuple[int, int, int]:
    s = text.strip()
    if s.startswith("#"):
        s = s[1:]
    if len(s) != 6:
        raise argparse.ArgumentTypeError(
            f"invalid --bg-color {text!r}: expected #RRGGBB"
        )
    try:
        r = int(s[0:2], 16)
        g = int(s[2:4], 16)
        b = int(s[4:6], 16)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid --bg-color {text!r}: expected #RRGGBB"
        ) from exc
    return r, g, b


def parse_ext(text: str) -> str:
    s = text.strip().lower()
    if not s:
        raise argparse.ArgumentTypeError("--ext cannot be empty")
    if not s.startswith("."):
        s = "." + s
    if s not in SUPPORTED_INPUT_EXTS:
        raise argparse.ArgumentTypeError(
            f"unsupported --ext {text!r}: expected one of {', '.join(sorted(SUPPORTED_INPUT_EXTS))}"
        )
    return s


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Period-authentic Macromedia Director (8-bit) and classic Mac (1-bit) image processor."
    )
    ap.add_argument("input", type=Path, help="Input image file or directory (batch mode)")
    ap.add_argument(
        "-o",
        "--output",
        type=Path,
        required=True,
        help="Output file path (or output directory when input is a directory)",
    )
    ap.add_argument(
        "--size",
        type=parse_size,
        help="Native stage size WxH, e.g. 640x480 (single-pass bicubic)",
    )
    ap.add_argument(
        "--fit",
        choices=FIT_CHOICES,
        default="stretch",
        help="How --size handles aspect ratio: stretch (default), contain, or cover",
    )
    ap.add_argument(
        "--upscale",
        type=parse_positive_int("--upscale"),
        default=1,
        help="Post-dither integer nearest-neighbor scale factor >= 1 (default: 1)",
    )
    ap.add_argument(
        "--colors",
        type=parse_int_range(1, 256, "--colors"),
        default=256,
        help="Palette size in adaptive 8-bit mode, 1-256 (default: 256)",
    )
    ap.add_argument(
        "--dither",
        choices=DITHER_CHOICES,
        default=None,
        help="8-bit dithering: fs (default), none, bayer4, bayer8, or pattern",
    )
    ap.add_argument(
        "--palette",
        help=(
            "Fixed CLUT: built-in 'mac-system', 'mac-16', or 'websafe', "
            "or a file path (.act / .png / .gif / any image)"
        ),
    )
    ap.add_argument(
        "--dither-pattern",
        type=Path,
        help="Custom dither pattern tile image (B&W or grayscale, any WxH)",
    )
    ap.add_argument(
        "--posterize",
        type=parse_int_range(0, 7, "--posterize"),
        default=0,
        help="Pre-pass flat color reduction to 2^N colors via median cut (1-7; 0=off)",
    )
    ap.add_argument(
        "--blur",
        type=parse_nonneg_float("--blur"),
        default=0.0,
        help="Pre-pass Gaussian blur radius >= 0 (default: 0)",
    )
    ap.add_argument(
        "--kmeans",
        type=parse_nonneg_int("--kmeans"),
        default=0,
        help="K-means refinement passes on median-cut palette >= 0 (default: 0)",
    )
    ap.add_argument(
        "--1bit",
        dest="bit1",
        action="store_true",
        help="True 1-bit black & white mode (ITU-R 601 grayscale)",
    )
    ap.add_argument(
        "--1bit-dither",
        dest="bit1_dither",
        choices=BIT1_DITHER_CHOICES,
        default=None,
        help=(
            "1-bit conversion method: none (default hard threshold), atkinson "
            "(1984 MacPaint), fs, stucki (1981), bayer4, bayer8, or pattern"
        ),
    )
    ap.add_argument(
        "--threshold",
        type=parse_int_range(0, 255, "--threshold"),
        default=128,
        help="1-bit grayscale threshold 0-255 (default: 128; higher = darker)",
    )
    ap.add_argument(
        "--invert",
        action="store_true",
        help="Invert black and white in --1bit mode",
    )
    ap.add_argument(
        "--transparent-white",
        action="store_true",
        help="In --1bit mode, save 2-color indexed PNG/GIF with white as transparent",
    )
    ap.add_argument(
        "--transparent-black",
        action="store_true",
        help="In --1bit mode, save 2-color indexed PNG/GIF with black as transparent",
    )
    ap.add_argument(
        "--alt-black",
        type=parse_hex_color,
        help="In --1bit mode, replace black with #RRGGBB (2-color indexed output)",
    )
    ap.add_argument(
        "--alt-white",
        type=parse_hex_color,
        help="In --1bit mode, replace white with #RRGGBB (2-color indexed output)",
    )
    ap.add_argument(
        "--gamma",
        type=parse_positive_float("--gamma"),
        default=1.0,
        help="Display-space gamma curve v^(1/gamma) > 0 (e.g. 1.8 for classic Mac)",
    )
    ap.add_argument(
        "--bg-color",
        type=parse_hex_color,
        help="Flatten transparent input onto solid #RRGGBB stage color instead of preserving transparency",
    )
    ap.add_argument(
        "--per-frame-palette",
        action="store_true",
        help="In 8-bit adaptive animated GIF mode, build an independent palette per frame instead of one shared global palette",
    )
    ap.add_argument(
        "--recursive",
        action="store_true",
        help="Batch mode: recurse into subdirectories and mirror folder structure",
    )
    ap.add_argument(
        "--ext",
        type=parse_ext,
        help="Batch mode: convert output files to this extension (e.g. .png, .gif)",
    )
    ap.add_argument(
        "--shared-palette",
        action="store_true",
        help="Batch 8-bit adaptive mode: build one master SuperPalette across all images in the folder",
    )
    ap.add_argument(
        "--golden",
        type=Path,
        help="Reference image (or directory in batch mode) to verify pixel+palette identity",
    )
    return ap


def _collect_batch_files(src_dir: Path, recursive: bool) -> list[Path]:
    it = src_dir.rglob("*") if recursive else src_dir.iterdir()
    return sorted(
        p for p in it if p.is_file() and p.suffix.lower() in SUPPORTED_INPUT_EXTS
    )


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if not args.input.exists():
        ap.error(f"input path does not exist: {args.input}")

    is_batch = args.input.is_dir()

    # Resolve dither defaults (auto-selecting 'pattern' when --dither-pattern is given).
    dither_explicit = args.dither is not None
    bit1_dither_explicit = args.bit1_dither is not None
    dither_mode = (
        args.dither
        if dither_explicit
        else ("pattern" if args.dither_pattern is not None else "fs")
    )
    bit1_dither = (
        args.bit1_dither
        if bit1_dither_explicit
        else ("pattern" if args.dither_pattern is not None else "none")
    )

    # Hard validation errors.
    if args.bit1 and args.palette is not None:
        ap.error("--palette does not apply in 1-bit mode")
    if args.transparent_white and args.transparent_black:
        ap.error("--transparent-white and --transparent-black cannot be used together")
    if (args.bit1 and bit1_dither == "pattern") or (
        not args.bit1 and dither_mode == "pattern"
    ):
        if args.dither_pattern is None:
            ap.error("--dither-pattern is required when using 'pattern' dithering")

    if args.bit1 and (args.transparent_white or args.transparent_black):
        if not is_batch and args.output.suffix.lower() == ".bmp":
            ap.error("BMP format does not support transparency; use .png or .gif")
        if is_batch and args.ext == ".bmp":
            ap.error("BMP format does not support transparency; use .png or .gif")

    # Load custom dither pattern once if provided.
    pattern: DitherPattern | None = None
    if args.dither_pattern is not None:
        if not args.dither_pattern.is_file():
            ap.error(f"dither pattern file not found: {args.dither_pattern}")
        pattern = load_dither_pattern(args.dither_pattern)

    # Warn about flags that have no effect in the active mode.
    if args.bit1:
        ignored = []
        if args.colors != 256:
            ignored.append("--colors")
        if dither_explicit:
            ignored.append("--dither (use --1bit-dither)")
        if args.posterize != 0:
            ignored.append("--posterize")
        if args.kmeans != 0:
            ignored.append("--kmeans")
        if args.per_frame_palette:
            ignored.append("--per-frame-palette")
        if args.shared_palette:
            ignored.append("--shared-palette")
        if ignored:
            print(
                f"note: ignored in --1bit mode: {', '.join(ignored)}",
                file=sys.stderr,
            )
    else:
        ignored = []
        if args.threshold != 128:
            ignored.append("--threshold")
        if bit1_dither_explicit:
            ignored.append("--1bit-dither")
        if args.invert:
            ignored.append("--invert")
        if args.transparent_white:
            ignored.append("--transparent-white")
        if args.transparent_black:
            ignored.append("--transparent-black")
        if args.alt_black is not None:
            ignored.append("--alt-black")
        if args.alt_white is not None:
            ignored.append("--alt-white")
        if args.palette is not None:
            if args.colors != 256:
                ignored.append("--colors")
            if args.kmeans != 0:
                ignored.append("--kmeans")
            if args.per_frame_palette:
                ignored.append("--per-frame-palette")
            if args.shared_palette:
                ignored.append("--shared-palette")
        if ignored:
            print(f"note: ignored in 8-bit mode: {', '.join(ignored)}", file=sys.stderr)

    if not is_batch:
        batch_ignored = []
        if args.recursive:
            batch_ignored.append("--recursive")
        if args.ext is not None:
            batch_ignored.append("--ext")
        if args.shared_palette:
            batch_ignored.append("--shared-palette")
        if batch_ignored:
            print(
                f"note: ignored for single-file input: {', '.join(batch_ignored)}",
                file=sys.stderr,
            )

        out_frames, digest, is_anim = process(
            src=args.input,
            dst=args.output,
            size=args.size,
            colors=args.colors,
            dither_mode=dither_mode,
            clut_spec=args.palette,
            posterize_levels=args.posterize,
            blur_radius=args.blur,
            kmeans=args.kmeans,
            bit1=args.bit1,
            threshold_level=args.threshold,
            gamma=args.gamma,
            fit=args.fit,
            bit1_dither=bit1_dither,
            pattern=pattern,
            upscale=args.upscale,
            invert=args.invert,
            transparent_white=args.transparent_white,
            transparent_black=args.transparent_black,
            alt_black=args.alt_black,
            alt_white=args.alt_white,
            bg_color=args.bg_color,
            per_frame_palette=args.per_frame_palette,
        )
        frame_note = f"  frames={len(out_frames)}" if is_anim else ""
        print(
            f"wrote {args.output}  mode={out_frames[0].mode}  size={out_frames[0].size}{frame_note}  sha256={digest}"
        )

        if args.golden is not None:
            problems = compare_golden(out_frames, args.golden)
            if problems:
                for p in problems:
                    print(f"GOLDEN MISMATCH: {p}", file=sys.stderr)
                return 1
            print("golden check passed")
        return 0

    # Batch directory mode
    files = _collect_batch_files(args.input, args.recursive)
    if not files:
        ap.error(f"no supported image files found in {args.input}")

    pairs: list[tuple[Path, Path]] = []
    for src_file in files:
        rel = src_file.relative_to(args.input)
        dst_file = args.output / rel
        if args.ext is not None:
            dst_file = dst_file.with_suffix(args.ext)
        if args.bit1 and (args.transparent_white or args.transparent_black):
            if dst_file.suffix.lower() == ".bmp":
                ap.error(
                    f"BMP format does not support transparency ({dst_file}); use --ext .png or --ext .gif"
                )
        pairs.append((src_file, dst_file))

    shared_clut: Image.Image | None = None
    if not args.bit1:
        if args.palette is not None:
            shared_clut = load_clut(args.palette)
        elif args.shared_palette:
            all_prepared: list[tuple[Image.Image, Image.Image | None]] = []
            any_trans = False
            for src_file, _ in pairs:
                prep, _, _, _ = _prepare_8bit_frames(
                    src=src_file,
                    size=args.size,
                    fit=args.fit,
                    gamma=args.gamma,
                    posterize_levels=args.posterize,
                    blur_radius=args.blur,
                    bg_color=args.bg_color,
                )
                if any(m is not None for _, m in prep):
                    any_trans = True
                all_prepared.extend(prep)
            pal_colors = min(args.colors, 255) if any_trans else args.colors
            shared_clut = build_shared_clut_from_frames(
                all_prepared, pal_colors, args.kmeans
            )

    golden_failures = 0
    for src_file, dst_file in pairs:
        out_frames, digest, is_anim = process(
            src=src_file,
            dst=dst_file,
            size=args.size,
            colors=args.colors,
            dither_mode=dither_mode,
            clut_spec=args.palette,
            posterize_levels=args.posterize,
            blur_radius=args.blur,
            kmeans=args.kmeans,
            bit1=args.bit1,
            threshold_level=args.threshold,
            gamma=args.gamma,
            fit=args.fit,
            bit1_dither=bit1_dither,
            pattern=pattern,
            upscale=args.upscale,
            invert=args.invert,
            transparent_white=args.transparent_white,
            transparent_black=args.transparent_black,
            alt_black=args.alt_black,
            alt_white=args.alt_white,
            bg_color=args.bg_color,
            per_frame_palette=args.per_frame_palette,
            preloaded_clut=shared_clut,
        )
        frame_note = f"  frames={len(out_frames)}" if is_anim else ""
        print(
            f"wrote {dst_file}  mode={out_frames[0].mode}  size={out_frames[0].size}{frame_note}  sha256={digest}"
        )
        if args.golden is not None:
            rel_out = dst_file.relative_to(args.output)
            problems = compare_golden(out_frames, args.golden / rel_out)
            if problems:
                golden_failures += 1
                for p in problems:
                    print(f"GOLDEN MISMATCH ({rel_out}): {p}", file=sys.stderr)

    if args.golden is not None:
        if golden_failures:
            return 1
        print(f"golden check passed ({len(pairs)} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
