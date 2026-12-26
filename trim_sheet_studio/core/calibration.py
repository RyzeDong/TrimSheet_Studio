"""Metric UV diagnostic texture, generated in texture space."""

import numpy as np


_GLYPHS = ("010101111101101", "110101110101110", "011100100100011", "110101101101110")


def paint_region(buf, reg, density):
    h, w = buf.shape[:2]
    if h <= 0 or w <= 0:
        return
    pixels = buf[:, :, :3]
    x = np.arange(w, dtype=np.float32)[None, :] / density
    y = np.arange(h, dtype=np.float32)[:, None] / density
    role = reg.get("rules", {}).get("role")
    if reg.get("rules", {}).get("fixed_height"):
        grain = np.sin(212 * y + np.sin(13 * x) + 0.4 * np.sin(x * 50))
        light = 0.93 + 0.055 * grain + 0.02 * np.cos(120 * x)
        light[(y[:, 0] < 0.009) | (y[:, 0] > h / density - 0.012)] *= 0.76
    elif role == "TILE_UV":
        light = 0.98 + 0.018 * np.sin(133 * x + 62 * y) * np.sin(77 * y)
    else:
        light = 0.98 + 0.018 * np.cos(13 * x) + 0.015 * np.sin(16 * y)
    pixels[:] = light[..., None] * np.array(reg["color"][:3], dtype=np.float32)
    np.clip(pixels, 0.0, 1.0, out=pixels)
    # Round each absolute coordinate only once. Non-integer pixels per step do not accumulate.
    for axis, size in ((pixels, h), (pixels.transpose(1, 0, 2), w)):
        for i in range(1, int(size * 20 / density) + 1):
            p = round(i * density / 20)
            axis[p : p + max(1, round(density / 450))] *= 0.80 if i % 5 == 0 else 0.90
    # Asymmetric letters and small arrow, one per metre.
    s = max(1, min(round(density * 0.012), h // 9, w // 10))
    for i in range(max(1, int(w / density + 0.5))):
        x0 = round(min(w, density) * (i + 0.5)) - 3 * s
        y0 = (h - 5 * s) // 2
        if x0 < 0 or y0 < 0 or x0 + 9 * s > w:
            continue
        for j, val in enumerate(_GLYPHS[i % 4]):
            if val == "1":
                u, v = x0 + (j % 3) * s, y0 + (4 - j // 3) * s
                pixels[v : v + s, u : u + s] *= 0.53
        for j, n in enumerate((1, 1, 5, 3, 1)):
            u, v = x0 + (6 - n // 2) * s, y0 + j * s
            pixels[v : v + s, u : u + n * s] *= 0.69
    buf[:, :, 3] = 1.0
