#!/usr/bin/env python3
"""
directorize.py -- period-authentic early-90s Macromedia Director / CD-ROM
and classic 1-bit Macintosh image processor.

Pipeline (each step matches the 1993-95 authoring workflow, not a modern
"retro" filter):

  1. Normalize EXIF orientation and resize to native stage resolution
     (e.g. 640x480 for Cosmology of Kyoto) with single-pass bicubic
     interpolation, the same class Photoshop 3 used (including its aliasing
     on large downscales). Optional --fit mode avoids unwanted stretching.
  2. Optional gamma adjustment (e.g. --gamma 1.8 for classic Mac display
     gamma) and pre-pass smoothing / color flattening toward a painted look.
  3. Color quantization to <= 256 colors:
       - "adaptive": median-cut palette (Heckbert 1982), the algorithm family
         behind Photoshop's "Adaptive" and DeBabelizer's conversions, then
         Floyd-Steinberg (1975) error diffusion in raster scan order.
       - "clut": map onto an EXACT period palette loaded from a file
         (.act / .png / .gif / any image) or the built-in Classic Mac OS /
         Macromedia Director 256-color System palette (--palette mac-system).
  4. Save as indexed-color PNG or GIF (format inferred from -o extension).

  1-BIT MODE (--1bit): the same pipeline in ITU-R 601 grayscale
  (0.299/0.587/0.114), ending in either a hard threshold (default, matching
  ThunderScan / Digital Darkroom / Photoshop Threshold), authentic 1984
  Bill Atkinson dithering (--1bit-dither atkinson, MacPaint / HyperCard),
  or raster-order Floyd-Steinberg (--1bit-dither fs). Save as 1-bit PNG,
  BMP, or TIFF.

Authenticity notes:
  - All quantization/dithering happens in gamma-encoded sRGB values, exactly
    like period tools (no linearization; ColorSync-era Macs assumed gamma 1.8).
  - Pillow's median cut (libImaging/Quant.c) descends from 1990s
    implementations, so its palette construction is era-adjacent, not a
    modern perceptual quantizer (pngquant/libimagequant) which would look
    "too clean".
  - Floyd-Steinberg here is raster-order with clamped error, matching
    Photoshop 3.x (serpentine scanning is a later refinement; it is not used).
  - Atkinson 1-bit dithering propagates 6/8 of the error (1/8 to each of 6
    neighbors in raster order), preserving crisp highlights and shadows just
    like classic MacPaint and HyperCard.

Usage:
  python directorize.py photo.jpg -o bg.png
  python directorize.py photo.jpg -o bg.png --size 640x480 --fit cover --colors 256
  python directorize.py photo.jpg -o bg.png --palette mac-system
  python directorize.py photo.jpg -o bg.png --palette cok_master.act
  python directorize.py photo.jpg -o bg.gif --dither fs
  python directorize.py photo.jpg -o lineart.png --1bit --size 640x480
  python directorize.py photo.jpg -o macpaint.png --1bit --1bit-dither atkinson --gamma 1.8
  python directorize.py photo.jpg -o bg.png --golden goldens/bg.png

Requires: Python 3.10+ and Pillow >= 9.2 (Image.Dither / Image.Quantize enums).
Pin Pillow in CI if using --golden so quantizer behavior never drifts.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import sys
from pathlib import Path

from PIL import Image, ImageFilter, ImageOps

RASTER_FS = Image.Dither.FLOYDSTEINBERG
NO_DITHER = Image.Dither.NONE
MEDIAN_CUT = Image.Quantize.MEDIANCUT

DITHER_CHOICES = {"none": NO_DITHER, "fs": RASTER_FS}
BIT1_DITHER_CHOICES = ("none", "atkinson", "fs")
FIT_CHOICES = ("stretch", "contain", "cover")
BUILTIN_PALETTES = ("mac-system",)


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


def load_clut(spec: str) -> Image.Image:
    """Load a period palette as a 1x1 P-mode reference image.

    Accepts built-in keyword 'mac-system', Photoshop .act (768-byte or
    772-byte classic format, honoring the 16-bit big-endian color count at
    bytes 768..769 when present), any indexed image (.png/.gif) whose palette
    is reused verbatim, or any full-color image (quantized to 256 colors).
    """
    if spec.lower() == "mac-system":
        return build_mac_system_palette()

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


def apply_gamma(img: Image.Image, gamma: float) -> Image.Image:
    """Apply display-space gamma curve v^(1/gamma) via a 256-entry LUT."""
    if gamma == 1.0:
        return img
    inv = 1.0 / gamma
    lut = [round(255.0 * ((v / 255.0) ** inv)) for v in range(256)]
    return img.point(lut * len(img.getbands()))


def resize_image(
    rgb: Image.Image, size: tuple[int, int], fit: str
) -> Image.Image:
    """Single-pass bicubic scaling matching Photoshop 3.x interpolation."""
    if fit == "stretch":
        return rgb.resize(size, Image.Resampling.BICUBIC)
    if fit == "contain":
        return ImageOps.pad(
            rgb, size, method=Image.Resampling.BICUBIC, color=(0, 0, 0)
        )
    if fit == "cover":
        return ImageOps.fit(rgb, size, method=Image.Resampling.BICUBIC)
    raise ValueError(f"Unknown fit mode: {fit}")


def map_to_clut(
    rgb: Image.Image, clut: Image.Image, dither: Image.Dither
) -> Image.Image:
    """Remap RGB pixels onto a fixed palette with optional error diffusion."""
    return rgb.quantize(palette=clut, dither=dither)


def adaptive_quantize(
    rgb: Image.Image, colors: int, dither: Image.Dither, kmeans: int
) -> Image.Image:
    """Median-cut palette built from this image, then remap with dithering."""
    pal_img = rgb.quantize(
        colors=colors, method=MEDIAN_CUT, kmeans=kmeans, dither=NO_DITHER
    )
    if dither == NO_DITHER:
        return pal_img
    clut = Image.new("P", (1, 1))
    clut.putpalette(pal_img.getpalette())
    return map_to_clut(rgb, clut, dither)


def _dither_1bit_raster(
    gray: Image.Image, level: int, mode: str
) -> Image.Image:
    """Raster-order 1-bit error diffusion (Atkinson 1984 or Floyd-Steinberg)."""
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


def threshold_1bit(
    rgb: Image.Image,
    level: int,
    blur_radius: float,
    gamma: float,
    dither_mode: str = "none",
) -> Image.Image:
    """Convert to true 1-bit black & white via hard threshold, Atkinson, or FS."""
    gray = rgb.convert("L")  # ITU-R 601 / NTSC luminance weights, as period tools
    if blur_radius > 0:
        gray = gray.filter(ImageFilter.GaussianBlur(blur_radius))
    if gamma != 1.0:
        gray = apply_gamma(gray, gamma)
    if dither_mode == "none":
        lut = [255 if v >= level else 0 for v in range(256)]
        return gray.point(lut).convert("1", dither=NO_DITHER)
    return _dither_1bit_raster(gray, level, dither_mode)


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


def process(
    src: Path,
    dst: Path,
    size: tuple[int, int] | None,
    colors: int,
    dither: Image.Dither,
    clut_spec: str | None,
    posterize_levels: int,
    blur_radius: float,
    kmeans: int,
    bit1: bool = False,
    threshold_level: int = 128,
    gamma: float = 1.0,
    fit: str = "stretch",
    bit1_dither: str = "none",
) -> tuple[Image.Image, str]:
    with Image.open(src) as img:
        rgb = ImageOps.exif_transpose(img).convert("RGB")

    if size is not None:
        rgb = resize_image(rgb, size, fit)

    if bit1:
        out = threshold_1bit(rgb, threshold_level, blur_radius, gamma, bit1_dither)
    else:
        if gamma != 1.0:
            rgb = apply_gamma(rgb, gamma)
        if posterize_levels or blur_radius:
            rgb = soften_toward_painted(rgb, posterize_levels, blur_radius)
        if clut_spec is not None:
            out = map_to_clut(rgb, load_clut(clut_spec), dither)
        else:
            out = adaptive_quantize(rgb, colors, dither, kmeans)

    save_kwargs: dict[str, object] = {}
    ext = dst.suffix.lower()
    if ext == ".gif":
        save_kwargs["optimize"] = False  # keep exact LZW indices
    else:
        save_kwargs["dpi"] = (72, 72)  # period display geometry

    dst.parent.mkdir(parents=True, exist_ok=True)
    out.save(dst, **save_kwargs)

    digest = hashlib.sha256(
        out.tobytes() + bytes(out.getpalette() or b"")
    ).hexdigest()
    return out, digest


def compare_golden(out: Image.Image, golden_path: Path) -> list[str]:
    problems: list[str] = []
    with Image.open(golden_path) as golden:
        if golden.size != out.size:
            problems.append(f"size mismatch: {golden.size} != {out.size}")
            return problems
        if golden.mode != out.mode:
            problems.append(f"mode mismatch: {golden.mode} != {out.mode}")
            return problems
        if golden.tobytes() != out.tobytes():
            problems.append("pixel data differs from golden image")
        gp, op = golden.getpalette(), out.getpalette()
        if gp != op:
            problems.append("palette differs from golden image")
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


def int_range(lo: int, hi: int, name: str):
    def _parse(text: str) -> int:
        try:
            val = int(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{name} must be an integer") from exc
        if not (lo <= val <= hi):
            raise argparse.ArgumentTypeError(f"{name} must be between {lo} and {hi}")
        return val
    return _parse


def non_negative_int(text: str) -> int:
    try:
        val = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("value must be an integer") from exc
    if val < 0:
        raise argparse.ArgumentTypeError("value must be >= 0")
    return val


def non_negative_float(text: str) -> float:
    try:
        val = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("value must be a number") from exc
    if not math.isfinite(val) or val < 0.0:
        raise argparse.ArgumentTypeError("value must be a finite number >= 0")
    return val


def positive_float(text: str) -> float:
    try:
        val = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("value must be a number") from exc
    if not math.isfinite(val) or val <= 0.0:
        raise argparse.ArgumentTypeError("value must be a finite number > 0")
    return val


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("input", type=Path)
    ap.add_argument("-o", "--output", type=Path, required=True)
    ap.add_argument(
        "--size",
        type=parse_size,
        default=None,
        help="target dimensions WxH, e.g. 640x480 (Cosmology of Kyoto) or 512x342",
    )
    ap.add_argument(
        "--fit",
        choices=FIT_CHOICES,
        default="stretch",
        help="how --size handles aspect ratio: stretch (default), contain, or cover",
    )
    ap.add_argument(
        "--colors",
        type=int_range(1, 256, "--colors"),
        default=256,
        help="palette size for adaptive 8-bit mode, 1-256 (default 256)",
    )
    ap.add_argument(
        "--dither",
        choices=sorted(DITHER_CHOICES),
        default="fs",
        help="8-bit dithering: fs (Floyd-Steinberg, default) or none",
    )
    ap.add_argument(
        "--palette",
        type=str,
        default=None,
        help="fixed CLUT: 'mac-system', .act, indexed .png/.gif, or any image",
    )
    ap.add_argument(
        "--posterize",
        type=int_range(0, 7, "--posterize"),
        default=0,
        metavar="0-7",
        help="pre-pass color flattening to 2^N total colors, 1-7 (0 = off)",
    )
    ap.add_argument(
        "--blur",
        type=non_negative_float,
        default=0.0,
        metavar="PX",
        help="pre-pass Gaussian blur radius >= 0 to soften photographic detail",
    )
    ap.add_argument(
        "--kmeans",
        type=non_negative_int,
        default=0,
        help="median-cut refinement passes >= 0 (0 = plain Heckbert)",
    )
    ap.add_argument(
        "--1bit",
        dest="bit1",
        action="store_true",
        help="true 1-bit black & white mode (classic Mac)",
    )
    ap.add_argument(
        "--1bit-dither",
        dest="bit1_dither",
        choices=BIT1_DITHER_CHOICES,
        default="none",
        help="1-bit mode method: none (hard threshold, default), atkinson, or fs",
    )
    ap.add_argument(
        "--threshold",
        type=int_range(0, 255, "--threshold"),
        default=128,
        metavar="0-255",
        help="1-bit cutoff level, like Photoshop's Threshold dialog (default 128)",
    )
    ap.add_argument(
        "--gamma",
        type=positive_float,
        default=1.0,
        metavar="G",
        help="display-space gamma > 0 applied before quantization/threshold (1.8 = classic Mac)",
    )
    ap.add_argument(
        "--golden",
        type=Path,
        default=None,
        help="fail non-zero if output deviates from this reference file",
    )
    args = ap.parse_args(argv)

    if args.bit1 and args.palette is not None:
        ap.error("--palette does not apply in 1-bit mode")

    # Warn about flags that have no effect in the active mode.
    if args.bit1:
        ignored = []
        if args.colors != 256:
            ignored.append("--colors")
        if args.dither != "fs":
            ignored.append("--dither (use --1bit-dither)")
        if args.posterize != 0:
            ignored.append("--posterize")
        if args.kmeans != 0:
            ignored.append("--kmeans")
        if ignored:
            print(
                f"note: ignored in --1bit mode: {', '.join(ignored)}",
                file=sys.stderr,
            )
    else:
        ignored = []
        if args.threshold != 128:
            ignored.append("--threshold")
        if args.bit1_dither != "none":
            ignored.append("--1bit-dither")
        if args.palette is not None:
            if args.colors != 256:
                ignored.append("--colors")
            if args.kmeans != 0:
                ignored.append("--kmeans")
        if ignored:
            print(f"note: ignored in 8-bit mode: {', '.join(ignored)}", file=sys.stderr)

    out, digest = process(
        src=args.input,
        dst=args.output,
        size=args.size,
        colors=args.colors,
        dither=DITHER_CHOICES[args.dither],
        clut_spec=args.palette,
        posterize_levels=args.posterize,
        blur_radius=args.blur,
        kmeans=args.kmeans,
        bit1=args.bit1,
        threshold_level=args.threshold,
        gamma=args.gamma,
        fit=args.fit,
        bit1_dither=args.bit1_dither,
    )
    print(f"wrote {args.output}  mode={out.mode}  size={out.size}  sha256={digest}")

    if args.golden is not None:
        problems = compare_golden(out, args.golden)
        if problems:
            for p in problems:
                print(f"GOLDEN MISMATCH: {p}", file=sys.stderr)
            return 1
        print("golden check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
