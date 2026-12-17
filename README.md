# directorize.py

`directorize.py` processes images to replicate the period-authentic look of early-1990s Macromedia Director / CD-ROM graphics (1993–95 era, such as *Cosmology of Kyoto*) and classic 1-bit Macintosh displays (MacPaint, HyperCard, ThunderScan). Rather than simulating a retro look with modern post-processing, it mirrors the actual authoring pipeline of the era: single-pass bicubic scaling, gamma-encoded sRGB median-cut quantization (or remapping to a fixed CLUT such as the Classic Mac 256-color System palette), and raster-order Floyd–Steinberg or 1984 Bill Atkinson error diffusion.

**Requirements:** Python 3.10+ and `Pillow >= 9.2` (tested with `11.x`; pin your Pillow version if using `--golden` in CI).

---

## Quick Usage

```bash
# Default 256-color adaptive palette with Floyd-Steinberg dithering
python directorize.py photo.jpg -o bg.png

# Resize to 640x480 stage resolution without stretching, limit to 64 colors
python directorize.py photo.jpg -o bg.png --size 640x480 --fit cover --colors 64

# Map onto the built-in Classic Mac OS / Director 256-color System palette
python directorize.py photo.jpg -o bg.png --palette mac-system

# Map onto a fixed period palette (.act, indexed .png/.gif, or any image)
python directorize.py photo.jpg -o bg.png --palette cok_master.act

# Soften photographic detail before quantizing, apply classic Mac gamma, save as GIF
python directorize.py photo.jpg -o bg.gif --blur 1.2 --posterize 5 --gamma 1.8

# 1-bit black & white mode: hard threshold (ThunderScan / Photoshop Threshold)
python directorize.py photo.jpg -o lineart.png --1bit --size 640x480 --threshold 140 --gamma 1.8

# 1-bit black & white mode: 1984 Bill Atkinson dithering (MacPaint / HyperCard)
python directorize.py photo.jpg -o macpaint.png --1bit --1bit-dither atkinson --size 512x342 --fit cover

# Verify output against a golden reference image (for CI)
python directorize.py photo.jpg -o bg.png --golden goldens/bg.png
```

Output format (`.png`, `.gif`, `.bmp`, `.tiff`, etc.) is inferred from the `-o` / `--output` file extension. Non-GIF outputs are saved at 72 DPI; EXIF orientation is normalized automatically.

---

## Arguments

### Required

| Argument | Description |
| :--- | :--- |
| `input` | Path to the source image (any format Pillow can open). EXIF orientation is applied and the image is converted to RGB. |
| `-o`, `--output` | Path to write the processed image. Parent directories are created automatically. |

### Scaling, Gamma & Pre-Pass

| Argument | Default | Range / Values | What it does |
| :--- | :--- | :--- | :--- |
| `--size WxH` | *(none — keep original)* | Positive integers, e.g. `640x480`, `512x342` | Resizes the image to exact pixel dimensions using single-pass bicubic interpolation. |
| `--fit MODE` | `stretch` | `stretch`, `contain`, `cover` | Controls how `--size` handles aspect ratio: `stretch` forces exact `WxH`, `contain` letterboxes with black, and `cover` center-crops to fill `WxH`. |
| `--gamma G` | `1.0` | `> 0.0` (float, e.g. `1.8` for classic Mac) | Applies a display-space gamma curve (`v^(1/G)`) before quantization (8-bit) or thresholding/dithering (1-bit). Values `> 1.0` brighten midtones; `< 1.0` darken them. |
| `--blur PX` | `0.0` | `>= 0.0` (float, typical `0.5`–`3.0`) | Applies a Gaussian blur before quantization (or before thresholding/dithering in `--1bit` mode) to soften photographic detail toward a painted or cleaner line-art look. `0.0` disables it. |
| `--posterize N` | `0` | `0`–`7` (`0` = off) | Pre-pass color flattening (8-bit mode only). Runs an undithered median-cut pass to `2^N` total colors (`2` to `128`) before the main quantization step to simplify gradients into broader tonal shapes. |

### 8-Bit Indexed Color Mode (Default)

| Argument | Default | Range / Values | What it does |
| :--- | :--- | :--- | :--- |
| `--colors N` | `256` | `1`–`256` (int) | Number of colors in the generated adaptive median-cut palette. Ignored when `--palette` or `--1bit` is used. |
| `--dither MODE` | `fs` | `fs`, `none` | Controls 8-bit palette remapping. `fs` applies raster-order Floyd–Steinberg error diffusion; `none` maps each pixel directly to its nearest palette entry. Ignored in `--1bit` mode. |
| `--palette SPEC` | *(none)* | `mac-system` or file path (`.act`, `.png`, `.gif`, or any image) | Maps the image onto a fixed Color Lookup Table (CLUT) instead of an adaptive palette. Use `mac-system` for the exact Classic Mac OS / Macromedia Director 256-color System CLUT, a Photoshop `.act` file (768- or 772-byte), an indexed image (reused verbatim), or any full-color image (quantized to 256 colors). Cannot be combined with `--1bit`. |
| `--kmeans N` | `0` | `>= 0` (int, typical `0`–`5`) | Number of k-means refinement passes applied to the median-cut palette (`0` = plain Heckbert median cut). Ignored when `--palette` or `--1bit` is used. |

### 1-Bit Black & White Mode

| Argument | Default | Range / Values | What it does |
| :--- | :--- | :--- | :--- |
| `--1bit` | *(off)* | Flag | Switches to true 1-bit black-and-white output (`mode="1"`) from ITU-R 601 grayscale. |
| `--1bit-dither MODE` | `none` | `none`, `atkinson`, `fs` | Selects the 1-bit conversion method: `none` is a hard threshold with no halftones (ThunderScan / Photoshop Threshold); `atkinson` is 1984 Bill Atkinson error diffusion (MacPaint / HyperCard, propagates 6/8 of error for crisp whites and blacks); `fs` is raster-order 1-bit Floyd–Steinberg. Ignored outside `--1bit` mode. |
| `--threshold N` | `128` | `0`–`255` (int) | Grayscale cutoff for `--1bit` mode (pixels `>= N` become white, `< N` become black). Higher values produce a darker image. Ignored outside `--1bit` mode. |

### Verification / CI

| Argument | Default | Range / Values | What it does |
| :--- | :--- | :--- | :--- |
| `--golden PATH` | *(none)* | File path | Compares the output's dimensions, image mode, pixel data, and palette against a reference image. Prints mismatches to `stderr` and exits with code `1` if they differ. |
