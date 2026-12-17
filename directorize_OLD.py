#!/usr/bin/env python3
"""
directorize.py -- period-authentic early-90s Macromedia Director / CD-ROM look.

Pipeline (each step matches the 1993-95 authoring workflow, not a modern
"retro" filter):

  1. Resize to native stage resolution (640x480 for Cosmology of Kyoto) with
     single-pass bicubic, the same class of interpolation Photoshop 3 used
     (including its aliasing on large downscales).
  2. Optional pre-pass to soften photographic detail toward a painted look.
  3. Color quantization to <= 256 colors:
       - "adaptive": median-cut palette (Heckbert 1982), the algorithm family
         behind Photoshop's "Adaptive" and DeBabelizer's conversions, then
         Floyd-Steinberg (1975) error diffusion in raster scan order.
       - "clut": map onto an EXACT period palette loaded from a file. Extract
         master palettes from real game PICT resources (GraphicConverter,
         ResEdit, or a resource tool) and save as .act / .png / .gif to make
         your photo share the game's literal color vocabulary.
  4. Save as indexed-color PNG or GIF (GIF being the period container).

  1-BIT MODE (--1bit): the same pipeline, ending in a hard threshold instead
  of quantization - true black & white, no halftones, exactly how 1-bit Mac
  displays (512x342 compact Macs, later 640x480) and pre-dither scan software
  (ThunderScan, Digital Darkroom) worked. Grayscale conversion uses ITU-R 601
  weights (0.299/0.587/0.114), the same NTSC-derived weights period tools
  used; the threshold level is a slider like Photoshop's Threshold dialog
  (default 128). Save as 1-bit PNG, BMP, or TIFF.

Authenticity notes:
  - All quantization/dithering happens in gamma-encoded sRGB values, exactly
    like period tools (no linearization; ColorSync-era Macs assumed gamma 1.8).
  - Pillow's median cut (libImaging/Quant.c) descends from 1990s
    implementations, so its palette construction is era-adjacent, not a
    modern perceptual quantizer (pngquant/libimagequant) which would look
    "too clean".
  - Floyd-Steinberg here is raster-order with clamped error, matching
    Photoshop 3.x (serpentine scanning is a later refinement; it is not used).
  - The one thing code cannot replicate bit-exactly is Adobe's closed-source
    1993 palette tuner. Differences are subtle and largely masked by dithering.
    If you need forensic exactness, do the final conversion in Basilisk II
    (System 7.1 + Photoshop 3 / DeBabelizer) and use this tool for CI/batching.

Usage:
  python directorize.py photo.jpg -o bg.png
  python directorize.py photo.jpg -o bg.png --size 640x400 --colors 256
  python directorize.py photo.jpg -o bg.png --palette cok_master.act
  python directorize.py photo.jpg -o bg.gif --format gif --dither fs
  python directorize.py photo.jpg -o lineart.png --1bit --size 640x480
  python directorize.py photo.jpg -o lineart.png --1bit --threshold 140 --gamma 1.8
  python directorize.py photo.jpg -o bg.png --golden goldens/bg.png

Golden-image CI testing:
  Keep golden outputs in the repo and compare pixel + palette hashes, then pin
  Pillow so quantizer behavior can never drift between CI runs:

      # .github/workflows/render.yml
      - uses: actions/setup-python@v5
        with:
          python-version: '3.12'
      - run: pip install "pillow==11.2.1"
      - run: |
          python directorize.py assets/entry.jpg -o build/entry.png --size 640x480
          python directorize.py assets/entry.jpg -o build/entry.png \
                 --golden goldens/entry.png
      - uses: actions/upload-artifact@v4
        with:
          name: backgrounds
          path: build/

Requires: Pillow >= 9.2 (Image.Dither / Image.Quantize enums). Test with 11.x.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

from PIL import Image, ImageFilter

RASTER_FS = Image.Dither.FLOYDSTEINBERG
NO_DITHER = Image.Dither.NONE
MEDIAN_CUT = Image.Quantize.MEDIANCUT

DITHER_CHOICES = {"none": NO_DITHER, "fs": RASTER_FS}


def load_clut(path: Path) -> Image.Image:
    """Load a period palette as a 1x1 P-mode reference image.

    Accepts Photoshop .act (772/770-byte classic format), or any indexed
    image (.png/.gif) whose palette should be reused verbatim. A full-color
    image is also accepted: it is quantized first and its derived palette is
    then used as the master CLUT (useful for extracting a palette from a
    screenshot of the reference game).
    """
    data = path.read_bytes()
    if path.suffix.lower() == ".act":
        count = min(256, len(data) // 3)
        clut = Image.new("P", (1, 1))
        clut.putpalette(list(data[: count * 3]))
        return clut

    src = Image.open(path)
    if src.mode != "P":
        src = src.convert("RGB").quantize(
            colors=256, method=MEDIAN_CUT, dither=NO_DITHER
        )
    clut = Image.new("P", (1, 1))
    clut.putpalette(src.getpalette())
    return clut


def map_to_clut(rgb: Image.Image, clut: Image.Image, dither: Image.Dither) -> Image.Image:
    """Remap RGB pixels onto a fixed palette with optional error diffusion.

    This is the period 'convert to indexed with target palette' operation.
    """
    return rgb.quantize(palette=clut, dither=dither)


def adaptive_quantize(
    rgb: Image.Image, colors: int, dither: Image.Dither, kmeans: int
) -> Image.Image:
    """Median-cut palette built from this image, then remap with dithering."""
    pal_img = rgb.quantize(
        colors=colors, method=MEDIAN_CUT, kmeans=kmeans, dither=NO_DITHER
    )
    clut = Image.new("P", (1, 1))
    clut.putpalette(pal_img.getpalette())
    return map_to_clut(rgb, clut, dither)


def threshold_1bit(
    rgb: Image.Image, level: int, blur_radius: float, gamma: float
) -> Image.Image:
    """Hard threshold to true 1-bit black & white, no dither, no halftones.

    Period behavior: pre-dither tools (ThunderScan, Digital Darkroom) and
    Photoshop's Threshold dialog worked on a grayscale image and cut it at a
    fixed level, default 128. There was no dithering anywhere in the 1-bit
    display path - the screen simply turned a pixel on or off.

    Gamma: values stay in display-gamma space, as on a 1-bit Mac. Pass
    --gamma 1.8 to pre-brighten midtones, emulating how an image mastered for
    a modern sRGB pipeline reads on a classic Mac's 1.8-gamma display.
    """
    gray = rgb.convert("L")  # ITU-R 601 / NTSC luminance weights, as period tools
    if blur_radius > 0:
        # Blur the grayscale (not RGB) here: a pre-threshold smoothing pass,
        # the analog of doing levels + slight soften before cutting.
        gray = gray.filter(ImageFilter.GaussianBlur(blur_radius))
    if gamma != 1.0:
        gray = gray.point(lambda v: round(255.0 * (v / 255.0) ** (1.0 / gamma)))
    lut = [255 if v >= level else 0 for v in range(256)]
    return gray.point(lut).convert("1")


def soften_toward_painted(rgb: Image.Image, levels: int, radius: float) -> Image.Image:
    """Optional pre-pass: reduce photographic micro-detail so forms survive
    8-bit reduction the way hand-painted source art did. Posterization here
    is only a pre-pass; the real color limiting still happens in the
    indexed-color step."""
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
    clut_path: Path | None,
    posterize_levels: int,
    blur_radius: float,
    kmeans: int,
    bit1: bool = False,
    threshold_level: int = 128,
    gamma: float = 1.0,
) -> tuple[Image.Image, str]:
    img = Image.open(src)
    rgb = img.convert("RGB")

    if size is not None:
        # Single-pass bicubic: authentic to Photoshop 3.x interpolation.
        rgb = rgb.resize(size, Image.Resampling.BICUBIC)

    if bit1:
        # 1-bit path: the blur belongs inside threshold_1bit (on grayscale);
        # posterizing RGB first would fight the hard threshold.
        out = threshold_1bit(rgb, threshold_level, blur_radius, gamma)
    else:
        if posterize_levels or blur_radius:
            rgb = soften_toward_painted(rgb, posterize_levels, blur_radius)
        if clut_path is not None:
            out = map_to_clut(rgb, load_clut(clut_path), dither)
        else:
            out = adaptive_quantize(rgb, colors, dither, kmeans)

    save_kwargs = {"dpi": (72, 72)}  # period display geometry
    if dst.suffix.lower() == ".gif":
        save_kwargs["optimize"] = False  # keep exact LZW indices
    dst.parent.mkdir(parents=True, exist_ok=True)
    out.save(dst, **save_kwargs)

    digest = hashlib.sha256(out.tobytes() + bytes(out.getpalette() or b"")).hexdigest()
    return out, digest


def compare_golden(out: Image.Image, golden_path: Path) -> list[str]:
    problems: list[str] = []
    golden = Image.open(golden_path)
    if golden.size != out.size:
        problems.append(f"size mismatch: {golden.size} != {out.size}")
        return problems
    if golden.mode != out.mode:
        golden = golden.convert(out.mode)
    if list(golden.getdata()) != list(out.getdata()):
        problems.append("pixel data differs from golden image")
    gp, op = golden.getpalette(), out.getpalette()
    if gp != op:
        problems.append("palette differs from golden image")
    return problems


def parse_size(text: str) -> tuple[int, int]:
    w, _, h = text.lower().partition("x")
    return int(w), int(h)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("input", type=Path)
    ap.add_argument("-o", "--output", type=Path, required=True)
    ap.add_argument("--size", type=parse_size, default=None,
                    help="e.g. 640x480 (Cosmology of Kyoto) or 640x400")
    ap.add_argument("--colors", type=int, default=256,
                    help="palette size for adaptive mode (default 256)")
    ap.add_argument("--dither", choices=sorted(DITHER_CHOICES), default="fs",
                    help="Floyd-Steinberg (period default) or none")
    ap.add_argument("--palette", type=Path, default=None,
                    help="fixed CLUT: .act, indexed .png/.gif, or any image")
    ap.add_argument("--posterize", type=int, default=0, metavar="LEVELS",
                    help="pre-pass bit reduction, 1-7 (painted-look helper)")
    ap.add_argument("--blur", type=float, default=0.0, metavar="PX",
                    help="pre-pass Gaussian radius to melt photographic detail")
    ap.add_argument("--kmeans", type=int, default=0,
                    help="median-cut refinement passes (0 = plain Heckbert)")
    ap.add_argument("--1bit", dest="bit1", action="store_true",
                    help="true 1-bit black & white: hard threshold, no halftones")
    ap.add_argument("--threshold", type=int, default=128, metavar="0-255",
                    help="1-bit threshold level, like Photoshop's dialog (128)")
    ap.add_argument("--gamma", type=float, default=1.0, metavar="G",
                    help="gamma applied before 1-bit threshold (1.8 = classic Mac)")
    ap.add_argument("--golden", type=Path, default=None,
                    help="fail non-zero if output deviates from this file")
    args = ap.parse_args(argv)

    if args.bit1 and args.palette is not None:
        ap.error("--palette does not apply in 1-bit mode")

    out, digest = process(
        src=args.input,
        dst=args.output,
        size=args.size,
        colors=args.colors,
        dither=DITHER_CHOICES[args.dither],
        clut_path=args.palette,
        posterize_levels=args.posterize,
        blur_radius=args.blur,
        kmeans=args.kmeans,
        bit1=args.bit1,
        threshold_level=args.threshold,
        gamma=args.gamma,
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
