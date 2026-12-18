# directorize.py

A period-authentic Python CLI image processor for recreating early-1990s **Macromedia Director / CD-ROM (8-bit indexed color)** and **classic 1-bit Macintosh** graphics.

Rather than applying a modern "retro" filter, `directorize.py` mirrors the actual 1993–95 authoring pipeline: EXIF normalization (or sequential animated GIF frame compositing), single-pass bicubic scaling (like Photoshop 3.x), gamma-encoded sRGB processing, Heckbert median-cut palette generation (or exact period CLUT mapping), and classic dithering algorithms—Floyd–Steinberg, Bill Atkinson (1984), Stucki (1981), ordered Bayer 4×4 / 8×8, or your own custom dither pattern tiles.

Supports single images, **animated GIFs** (every frame processed with timing, loop count, and transparency preserved), and **folder batch processing** (with optional DeBabelizer-style shared SuperPalette).

## Requirements

- Python **3.10+**
- Pillow **>= 9.2** (`pip install pillow`) — zero other dependencies.
- *(Optional)* Pin your Pillow version in CI if using `--golden` so quantizer output stays bit-identical across runs.

---

## Quick Usage

```bash
# 8-bit adaptive Macromedia Director look at 640x480
python directorize.py photo.jpg -o bg.png --size 640x480 --fit cover

# Classic Mac OS 256-color System CLUT with ordered Bayer 4x4 dithering
python directorize.py photo.jpg -o bg.png --palette mac-system --dither bayer4

# Classic Mac OS 4-bit 16-color palette, upscaled 2x crisp nearest-neighbor
python directorize.py photo.jpg -o bg.png --palette mac-16 --upscale 2

# Animated GIF with zero-shimmer Bayer 4x4 dithering and shared global palette
python directorize.py sprite.gif -o sprite_dir.gif --dither bayer4

# Classic 1-bit MacPaint look (Atkinson dithering + Mac 1.8 gamma)
python directorize.py photo.jpg -o macpaint.png --1bit --1bit-dither atkinson --gamma 1.8

# 1-bit Stucki dithering with Director "Background Transparent" white ink
python directorize.py photo.jpg -o ink.png --1bit --1bit-dither stucki --transparent-white

# Green CRT phosphor look (recolored 1-bit)
python directorize.py photo.jpg -o crt.png --1bit --1bit-dither bayer4 --alt-black "#001a00" --alt-white "#33ff33"

# Colored ink on a transparent background
python directorize.py logo.png -o red_ink.png --1bit --alt-black "#cc0000" --transparent-white

# Custom dither pattern tile (auto-selects 'pattern' dither mode)
python directorize.py photo.jpg -o custom.png --1bit --dither-pattern tile.png

# Batch process a folder with one shared cast-wide palette
python directorize.py frames/ -o out_frames/ --recursive --ext .png --shared-palette
```

Output format is inferred from the `-o` file extension (or `--ext` in batch mode). Non-GIF outputs are tagged at `72x72 DPI`; GIFs are saved with `optimize=False` to preserve exact LZW palette indices.

---

## Arguments

### Required

| Argument | Default | Range / Values | What it does |
| :--- | :--- | :--- | :--- |
| `input` | *(required)* | File or directory path | Source image (PNG, JPG, GIF, BMP, TIFF, WebP), animated GIF, or directory for batch mode. |
| `-o`, `--output` | *(required)* | File or directory path | Output file path, or output directory when `input` is a directory. Parent directories are created automatically. |

### Sizing, Scaling & Pre-Pass

| Argument | Default | Range / Values | What it does |
| :--- | :--- | :--- | :--- |
| `--size WxH` | *(none)* | Positive ints `WxH` (e.g. `640x480`, `512x342`) | Resizes to native stage resolution with single-pass bicubic interpolation before dithering. |
| `--fit MODE` | `stretch` | `stretch`, `contain`, `cover` | Controls aspect ratio when `--size` is used: `stretch` fills exact `WxH`, `contain` pads to fit, `cover` crops to fill. |
| `--upscale N` | `1` | Integer `>= 1` | Applies crisp nearest-neighbor integer upscaling *after* quantization/dithering so dither patterns stay razor-sharp on modern displays. |
| `--gamma F` | `1.0` | Float `> 0` (e.g. `1.8`) | Applies display-space gamma curve `v^(1/gamma)` before dithering (works in both 8-bit and 1-bit modes; `1.8` matches classic Mac monitors). |
| `--blur F` | `0.0` | Float `>= 0` | Pre-pass Gaussian blur radius to soften photographic micro-detail before color reduction or thresholding. |
| `--posterize N` | `0` | Integer `0`–`7` (`0` = off) | Pre-pass flat color reduction to `2^N` colors via undithered median cut for a hand-painted look. Ignored in `--1bit` mode. |

### 8-Bit Indexed Color Mode (Default)

| Argument | Default | Range / Values | What it does |
| :--- | :--- | :--- | :--- |
| `--colors N` | `256` | Integer `1`–`256` | Palette size in adaptive median-cut mode (reserves 1 slot automatically when preserving binary transparency). Ignored when `--palette` or `--1bit` is used. |
| `--dither MODE` | `fs` *(or `pattern` if `--dither-pattern` is given)* | `none`, `fs`, `bayer4`, `bayer8`, `pattern` | 8-bit dithering method: `none` (flat nearest-color), `fs` (raster-order Floyd–Steinberg), `bayer4` / `bayer8` (ordered Bayer matrix—zero shimmer on animated GIFs), or `pattern` (custom tile via `--dither-pattern`). Ignored in `--1bit` mode. |
| `--palette SPEC` | *(none)* | `mac-system`, `mac-16`, `websafe`, or file path | Maps onto a fixed CLUT instead of an adaptive palette: `mac-system` (exact Classic Mac OS / Director 256-color System CLUT), `mac-16` (exact Classic Mac OS 4-bit `clut` ID 4), `websafe` (216-color 6×6×6 cube), a Photoshop `.act` (768- or 772-byte, honoring declared color count), an indexed image (reused verbatim), or any image (quantized to 256 colors). Cannot be combined with `--1bit`. |
| `--kmeans N` | `0` | Integer `>= 0` (typical `0`–`5`) | K-means refinement passes on the median-cut palette (`0` = plain Heckbert median cut). Ignored with `--palette` or `--1bit`. |
| `--bg-color #RRGGBB` | *(none)* | 6-digit hex color (e.g. `#000000`) | Flattens transparent PNG/GIF input onto a solid stage color instead of preserving binary transparency. |
| `--per-frame-palette` | *(off)* | Flag | For 8-bit adaptive animated GIFs, builds an independent palette per frame instead of the default single shared global palette. Ignored with `--palette` or `--1bit`. |

### 1-Bit Black & White Mode

| Argument | Default | Range / Values | What it does |
| :--- | :--- | :--- | :--- |
| `--1bit` | *(off)* | Flag | Switches to true 1-bit black-and-white output (`mode="1"`, or 2-color `mode="P"` when a transparency flag or `--alt-black` / `--alt-white` is set) from ITU-R 601 grayscale. |
| `--1bit-dither MODE` | `none` *(or `pattern` if `--dither-pattern` is given)* | `none`, `atkinson`, `fs`, `stucki`, `bayer4`, `bayer8`, `pattern` | 1-bit conversion method: `none` (hard threshold), `atkinson` (1984 MacPaint / HyperCard 6/8 error diffusion), `fs` (raster Floyd–Steinberg), `stucki` (1981 3-row kernel, divisor 42), `bayer4` / `bayer8` (ordered Bayer), or `pattern` (custom tile via `--dither-pattern`). Ignored outside `--1bit` mode. |
| `--threshold N` | `128` | Integer `0`–`255` | Grayscale cutoff / midpoint for `--1bit` mode (higher values produce a darker image). Ignored outside `--1bit` mode. |
| `--invert` | *(off)* | Flag | Swaps black and white after 1-bit dithering. Ignored outside `--1bit` mode. |
| `--transparent-white` | *(off)* | Flag | Saves 1-bit output as a crisp 2-color indexed PNG/GIF (`0=black, 1=white`) with white set as transparent (Director "Background Transparent" ink). Cannot be combined with `--transparent-black` or `.bmp` output. |
| `--transparent-black` | *(off)* | Flag | Same as `--transparent-white`, but makes black pixels transparent (white ink on dark backgrounds). Cannot be combined with `--transparent-white` or `.bmp` output. |
| `--alt-black #RRGGBB` | *(black)* | 6-digit hex color (e.g. `#001a00`) | In `--1bit` mode, replaces black (index `0`) with a custom color. Output becomes a 2-color indexed `mode="P"` image with palette `[alt-black, alt-white]` (white stays `#FFFFFF` if `--alt-white` is unset). Works with `--invert`, the transparency flags, `--upscale`, animated GIFs, batch mode, and `.bmp` (when transparency is off). Ignored outside `--1bit` mode (a note is printed to `stderr`). |
| `--alt-white #RRGGBB` | *(white)* | 6-digit hex color (e.g. `#33ff33`) | In `--1bit` mode, replaces white (index `1`) with a custom color; black stays `#000000` if `--alt-black` is unset. With `--transparent-white`, the recolored "white" index is the transparent one. Ignored outside `--1bit` mode (a note is printed to `stderr`). |

### Custom Dither Patterns

| Argument | Default | Range / Values | What it does |
| :--- | :--- | :--- | :--- |
| `--dither-pattern PATH` | *(none)* | Image file path (any `WxH`) | Loads a custom repeating dither tile (e.g. 4×4, 8×8, 12×12, or any dimensions). Automatically selects `pattern` dithering unless `--dither` / `--1bit-dither` is explicitly set to another mode. |

### Folder Batch Processing & Verification

| Argument | Default | Range / Values | What it does |
| :--- | :--- | :--- | :--- |
| `--recursive` | *(off)* | Flag | Batch mode: scans subdirectories recursively and mirrors the folder structure under `-o`. |
| `--ext EXT` | *(keep original)* | e.g. `.png`, `.gif`, `.bmp` | Batch mode: converts all output files to the specified extension. |
| `--shared-palette` | *(off)* | Flag | Batch 8-bit adaptive mode: builds one master median-cut SuperPalette across all images in the folder before remapping each file (DeBabelizer / Director cast-wide CLUT). Ignored with `--palette` or `--1bit`. |
| `--golden PATH` | *(none)* | File path (or directory in batch mode) | Verifies dimensions, mode, pixel data, and palette against a reference image (or matching relative paths in a reference directory). Prints mismatches to `stderr` and exits with code `1` on failure. |

---
## HTML Builder App

directorize-builder.html allows you to build a correctly-formatted terminal command by simply selecting the desired options. Copy-paste the resulting command into terminal.

## How Custom Dither Patterns (`--dither-pattern`) Work

Pass any small image file (4×4, 8×8, 12×12, or any custom `WxH`). `directorize.py` inspects the tile's grayscale values and handles both styles automatically:

1. **Pure 2-level B&W tiles** (black = dithered pixels, white = solid/remaining pixels):
   - **In `--1bit` mode:** Deep shadows (below `threshold - 64`) stay solid black, bright highlights (at/above `threshold + 64`) stay solid white, and midtones render your exact repeating B&W tile (black tile pixels become black, white tile pixels remain white). Adjusting `--threshold` shifts the midtone band darker or lighter.
   - **In 8-bit mode:** Exact palette colors stay solid, while color transitions between adjacent palette entries split into your exact B&W pattern (darker color on black tile pixels, lighter color on white tile pixels).
2. **Grayscale height-map tiles** (>2 unique grayscale values, like Aseprite threshold maps or custom Bayer/halftone/blue-noise matrices):
   - Treated directly as a repeating ordered threshold matrix (0–255), producing smooth multi-step ordered halftones in both 1-bit and 8-bit modes with zero frame-to-frame shimmer on animated GIFs.
