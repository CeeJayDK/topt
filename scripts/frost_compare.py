"""The frosted-glass settings of fx/TOPT_Blur.fx against its normal blur at the same size.

    python -m scripts.frost_compare

Cost: the model (topt.cost), marginal over a plain composite pass. The frosted blur's passes are
BLUR_FROST_SHARE % narrower and take the size class of that width; its final pass reads the noise
texture once more (BLUR_NOISE 1, IGN, reads nothing).
Quality: the emulated passes and the shader's scatter on a synthetic picture (1/f texture, hard edges,
small bright lamps), against an exact Gaussian of the same sigma, in 8-bit levels RMS: as it is ("raw")
and after a Gaussian of 1 px ("seen", roughly the eye's own blur of fine grain). Shape: the frosted blur's
error with the grain fully averaged out (blur convolved with the disk). Animated: the average of FRAMES
frames, what the eye might average at 60 fps. Writes results/frost.md.
"""
from __future__ import annotations

import json
import math
from dataclasses import replace
from multiprocessing import Pool
from pathlib import Path

import numpy as np
from PIL import Image
from scipy.ndimage import gaussian_filter, map_coordinates
from scipy.signal import fftconvolve

from scripts import make_effect as ME
from scripts.movienight_cost import class_for
from topt.cost import CORE, RESOLUTIONS, pipeline_cost
from topt.sim import Pipeline, run, run_pass

ROOT = Path(__file__).resolve().parent.parent
RMAX = math.ceil(ME.TRUNC * ME.SL_MAX)
SIZES = (4, 8, 16, 32, 64)
SHARES = (10, 30, 50)
GPU_ROWS = ("GTX 1660", "RTX 3060", "RTX 4070", "RX 6600", "RX 7900 XTX", "Arc B580", "UHD 630")
FRAMES = 4
# Shader ALUs x boost clock (instructions / s), for the worst-case price of a few more instructions.
ALU_RATE = {"GTX 1660": 2.51e12, "RTX 3060": 6.4e12, "RTX 4070": 14.6e12, "RX 6600": 4.46e12, "RX 7900 XTX": 15.4e12,
            "Arc B580": 6.8e12, "UHD 630": 0.22e12}
# Vector instructions per pixel of the final pass, RDNA3 ISA (RGA 2.14, gfx1100), BLUR_SIZE 16, settings baked in.
ISA = [("normal blur", 61), ("frost, blue noise, still", 68), ("frost, blue noise, animated", 73),
       ("frost, IGN, still", 73), ("frost, IGN, animated", 78)]
ANIMATE = 5
R2 = np.array([0.7548776662, 0.5698402910])
N = 1152                      # divisible by every class's factor up to 64
QUALITY_GPU = "GTX 1660"      # whose size classes the quality test uses


def tables() -> dict:
    return json.loads((ROOT / "results" / "topt_blur_tables.json").read_text())


def blur(gpu: str, sigma: float, tabs: dict) -> tuple:
    """(class label, pipeline) TOPT_Blur runs for a sigma on screen (the class from its whole-number part)."""
    name, sep, _ = class_for(gpu, max(2, int(sigma)), tabs)
    C, B, lo, hi = tabs["info"][name][:4]
    sl = min(hi, max(lo, math.sqrt(max(sigma * sigma - C, 0.0) / B)))
    return name + (" sep" if sep else ""), ME.pipeline(name, sl, RMAX, sep)


def cost(gpu: str, pl: Pipeline, res: str, noise_reads: int) -> float:
    last = replace(pl.passes[-1], taps=tuple(pl.passes[-1].taps) + ((0.0, 0.0, 0.0),) * noise_reads)
    return pipeline_cost(Pipeline(pl.method, pl.params, pl.passes[:-1] + [last]), *RESOLUTIONS[res], gpu=CORE[gpu])["us"]


def picture() -> np.ndarray:
    rng = np.random.default_rng(1)
    f = np.hypot(*np.meshgrid(np.fft.fftfreq(N), np.fft.fftfreq(N)))
    f[0, 0] = 1.0
    p = np.fft.ifft2(np.fft.fft2(rng.normal(size=(N, N))) / f).real
    y, x = np.mgrid[0:N, 0:N]
    a = 90 + 22 * p / p.std()
    a[x > 640] -= 45
    a[(y > 700) & (x < 420)] += 70
    for _ in range(120):
        cy, cx = rng.integers(20, N - 20, 2)
        a[(x - cx) ** 2 + (y - cy) ** 2 < rng.integers(2, 6) ** 2] = 250
    return np.clip(a, 0, 255) / 255


def noise(kind: str) -> np.ndarray:
    y, x = np.mgrid[0:N, 0:N] + 0.0
    if kind == "blue":
        b = np.asarray(Image.open(ROOT / "fx" / "Textures" / "topt_bn64_RGBA8.png"))[..., :2] / 255.0
        return np.tile(b, (N // 64, N // 64, 1)) * (255 / 256) + 0.5 / 256
    ign = lambda px, py: (52.9829189 * ((0.06711056 * px + 0.00583715 * py) % 1)) % 1
    return np.stack([ign(x, y), ign(x + 47, y + 17)], -1)


def scatter(low: np.ndarray, p, u: np.ndarray, radius: float) -> np.ndarray:
    """The final pass's upsample at positions moved inside the disk."""
    y, x = np.mgrid[0:N, 0:N]
    r, a = np.sqrt(u[..., 1]) * radius, 6.2831853 * u[..., 0]
    k = low.shape[0] / N
    ly, lx = (y + 0.5 + np.sin(a) * r) * k - 0.5, (x + 0.5 + np.cos(a) * r) * k - 0.5
    return sum(w * map_coordinates(low, [ly + dy, lx + dx], order=1, mode="reflect") for dx, dy, w in p.taps)


def disk(radius: float) -> np.ndarray:
    n = int(radius) + 2
    o = (np.arange(8) + 0.5) / 8 - 0.5
    y, x = np.mgrid[-n:n + 1, -n:n + 1]
    k = sum(((y + a) ** 2 + (x + b) ** 2 <= radius * radius).astype(float) for a in o for b in o)
    return k / k.sum()


def rms(img: np.ndarray, ref: np.ndarray) -> tuple:
    e = (img - ref) * 255
    m = 200                   # away from the borders
    s = lambda d: float(np.sqrt((d[m:-m, m:-m] ** 2).mean()))
    return s(e), s(gaussian_filter(e, 1.0))


def quality(size: int) -> list:
    tabs, img = tables(), picture()
    ref = gaussian_filter(img, size, truncate=6)
    label, pl = blur(QUALITY_GPU, size, tabs)
    raw, seen = rms(run(pl, img, quantize_bits=10), ref)
    rows = [f"| {size} | normal | {label} | - | {raw:.1f} | {raw:.1f} / {seen:.1f} | - | - | - |"]
    for share in SHARES:
        keep = 1 - share / 100
        label, pl = blur(QUALITY_GPU, size * keep, tabs)
        radius = 2 * size * math.sqrt(1 - keep * keep)
        low = run(Pipeline("", {}, pl.passes[:-1]), img[:, :], quantize_bits=10)
        full = run_pass(pl.passes[-1], low, img.shape)
        n = int(radius) + 2
        shape = rms(fftconvolve(np.pad(full, n, "symmetric"), disk(radius), "valid"), ref)[0]
        cells = []
        for kind in ("blue", "IGN"):
            u = noise(kind)
            still = scatter(low, pl.passes[-1], u, radius)
            avg = sum(scatter(low, pl.passes[-1], (u + t * R2) % 1, radius) for t in range(FRAMES)) / FRAMES
            cells += ["{:.1f} / {:.1f}".format(*rms(still, ref)), "{:.1f} / {:.1f}".format(*rms(avg, ref))]
        rows.append(f"| {size} | frost {share} % (R {radius:.0f}) | {label} | {radius:.1f} | {shape:.1f} | " + " | ".join(cells) + " |")
    return rows


def main():
    tabs = tables()
    lines = ["# TOPT_Blur: frosted glass against the normal blur", "",
             "Generated by `scripts/frost_compare.py` (cost model and emulation, not timed on hardware).", "",
             "## Cost (us over a plain composite pass; difference to the normal blur in brackets)", "",
             "With the default dither and the blue-noise texture (one more read; IGN saves it: last column, 30 %).",
             "Animating the noise adds no reads or passes, only a few instructions: see below.", ""]
    for res in ("1080p", "4k"):
        scale = RESOLUTIONS[res][1] / 1080
        lines += [f"### {res}", "", "| GPU | size | normal | " + " | ".join(f"frost {s} %" for s in SHARES) + " | IGN 30 % |",
                  "|---|---:|---:|" + "---:|" * (len(SHARES) + 1)]
        for g in GPU_ROWS:
            for size in SIZES:
                sig = size * scale
                base = cost(g, blur(g, sig, tabs)[1], res, 1)
                f = [cost(g, blur(g, sig * (1 - s / 100), tabs)[1], res, 2) for s in SHARES]
                f.append(cost(g, blur(g, sig * 0.7, tabs)[1], res, 1))
                lines.append(f"| {g} | {size} | {base:.0f} | " + " | ".join(f"{v:.0f} ({v - base:+.0f})" for v in f) + " |")
        lines.append("")
    lines += ["## Instructions of the final pass", "", "RDNA3 vector instructions per pixel (RGA, size 16, performance mode).", "",
              "| setting | instructions |", "|---|---:|"] + [f"| {a} | {b} |" for a, b in ISA] + [
              "", f"Animating adds {ANIMATE}. Worst case, if the pass were limited by its instructions (us); where memory or the",
              "texture units limit it, as the model expects, it costs less or nothing:", "",
              "| GPU | 1080p | 4K |", "|---|---:|---:|"]
    lines += [f"| {g} | {ANIMATE * 1920 * 1080 / ALU_RATE[g] * 1e6:.1f} | {ANIMATE * 3840 * 2160 / ALU_RATE[g] * 1e6:.1f} |" for g in GPU_ROWS]
    lines += ["", "## Quality (RMS error against an exact Gaussian of the same sigma, 8-bit levels, 1080p)", "",
              f"raw / seen (after a Gaussian of 1 px). Animated: the average of {FRAMES} frames. Classes of the {QUALITY_GPU}.", "",
              "| size | blur | class | disk radius | shape | blue, still | blue, animated | IGN, still | IGN, animated |",
              "|---:|---|---|---:|---:|---:|---:|---:|---:|"]
    with Pool(4) as pool:
        for rows in pool.map(quality, SIZES[:4], chunksize=1):
            lines += rows
    (ROOT / "results" / "frost.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
