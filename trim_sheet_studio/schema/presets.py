# -*- coding: utf-8 -*-
"""Built-in industry-standard Trim Sheet layout presets."""

from .layout_schema import normalize_layout


def get_preset_layout(preset_key, image_name="", resolution=(2048, 2048), texel_density=512.0):
    """Return a normalized layout dictionary for a built-in preset."""
    res = [int(resolution[0]), int(resolution[1])]
    td = float(texel_density)

    if preset_key == "MIXED_TEST_BLOCKS":
        # Ideal for testing local sub-region auto-slicing (0.5m, 1.0m, 0.25m blocks) + full-width strip
        raw = {
            "image_name": image_name,
            "resolution": res,
            "texel_density_px_per_m": td,
            "default_padding_px": 2,
            "grid_snap_px": 32,
            "regions": [
                {
                    "id": 1,
                    "name": "砖墙块 (0.5m)",
                    "color": [0.20, 0.56, 0.92, 0.40],
                    "rect_uv": [0.0, 0.0, 0.125, 0.25],  # 256px x 512px -> 0.5m x 1.0m @ 512px/m
                    "tile_mode": "TILE_U",
                    "ai_meta": {
                        "semantic_role": "wall_body",
                        "material_tag": "brick",
                        "preferred_normal": "VERTICAL",
                        "height_range_m": [0.5, 1.5],
                        "notes": "0.5m周期局部砖墙区块，水平延展时每0.5m自动切线折叠",
                    },
                },
                {
                    "id": 2,
                    "name": "石材踢脚 (0.5m)",
                    "color": [0.92, 0.48, 0.18, 0.40],
                    "rect_uv": [0.125, 0.0, 0.25, 0.125],  # 256px x 256px -> 0.5m x 0.5m
                    "tile_mode": "TILE_U",
                    "ai_meta": {
                        "semantic_role": "wall_base",
                        "material_tag": "stone",
                        "preferred_normal": "VERTICAL",
                        "height_range_m": [0.25, 0.6],
                        "notes": "0.5m周期石材踢脚线，与砖墙块周期一致便于环带统一切线",
                    },
                },
                {
                    "id": 3,
                    "name": "金属腰线 (1.0m)",
                    "color": [0.24, 0.78, 0.48, 0.40],
                    "rect_uv": [0.25, 0.0, 0.50, 0.125],  # 512px x 256px -> 1.0m x 0.5m
                    "tile_mode": "TILE_U",
                    "ai_meta": {
                        "semantic_role": "trim_molding",
                        "material_tag": "metal",
                        "preferred_normal": "VERTICAL",
                        "height_range_m": [0.2, 0.6],
                        "notes": "1.0m周期金属腰线，与0.5m踢脚线上下焊接时按GCD(1.0,0.5)=0.5m统一切线",
                    },
                },
                {
                    "id": 4,
                    "name": "细压条 (0.25m)",
                    "color": [0.72, 0.36, 0.88, 0.40],
                    "rect_uv": [0.50, 0.0, 0.5625, 0.0625],  # 128px x 128px -> 0.25m x 0.25m
                    "tile_mode": "TILE_U",
                    "ai_meta": {
                        "semantic_role": "bevel_edge",
                        "material_tag": "metal",
                        "preferred_normal": "ANY",
                        "height_range_m": [0.05, 0.3],
                        "notes": "0.25m细压边/倒角条",
                    },
                },
                {
                    "id": 5,
                    "name": "双向格栅 (0.5x0.5m)",
                    "color": [0.92, 0.78, 0.18, 0.40],
                    "rect_uv": [0.50, 0.125, 0.625, 0.25],  # 256px x 256px -> 0.5m x 0.5m
                    "tile_mode": "TILE_UV",
                    "ai_meta": {
                        "semantic_role": "grate_tile",
                        "material_tag": "metal",
                        "preferred_normal": "ANY",
                        "height_range_m": [0.3, 3.0],
                        "notes": "U/V双向自动切网格折叠区块",
                    },
                },
                {
                    "id": 6,
                    "name": "独立门板 (不切线)",
                    "color": [0.18, 0.78, 0.82, 0.40],
                    "rect_uv": [0.625, 0.0, 0.875, 0.25],  # 512px x 512px -> 1.0m x 1.0m
                    "tile_mode": "FIT_LOCKED",
                    "ai_meta": {
                        "semantic_role": "panel",
                        "material_tag": "wood",
                        "preferred_normal": "VERTICAL",
                        "height_range_m": [0.5, 2.5],
                        "notes": "独立面板块，永不切线，整体贴合边界",
                    },
                },
                {
                    "id": 7,
                    "name": "通栏石檐 (免切线)",
                    "color": [0.90, 0.30, 0.46, 0.40],
                    "rect_uv": [0.0, 0.75, 1.0, 0.875],  # 2048px x 256px -> full U span
                    "tile_mode": "TILE_U",
                    "ai_meta": {
                        "semantic_role": "cornice",
                        "material_tag": "stone",
                        "preferred_normal": "VERTICAL",
                        "height_range_m": [0.25, 0.6],
                        "notes": "全宽通栏条带，U轴自由平铺不加线",
                    },
                },
            ],
        }
        return normalize_layout(raw)

    def _fmt_m(frac_v):
        val = round(abs(float(frac_v)) * float(res[1]) / max(1.0, td), 4)
        return f"{val:.1f}m" if abs(val - round(val, 1)) < 1e-4 else f"{val:g}m"

    if preset_key == "ULTIMATE_TRIM":
        # Classic Insomniac-inspired full-width horizontal strips (power-of-two height gradient)
        raw = {
            "image_name": image_name,
            "resolution": res,
            "texel_density_px_per_m": td,
            "default_padding_px": 2,
            "grid_snap_px": 32,
            "regions": [
                {"id": 1, "name": f"宽面板带 ({_fmt_m(0.25)})", "rect_uv": [0.0, 0.0, 1.0, 0.25], "tile_mode": "TILE_U",
                 "ai_meta": {"semantic_role": "wall_body", "material_tag": "concrete", "preferred_normal": "VERTICAL"}},
                {"id": 2, "name": f"中墙裙带 ({_fmt_m(0.125)})", "rect_uv": [0.0, 0.25, 1.0, 0.375], "tile_mode": "TILE_U",
                 "ai_meta": {"semantic_role": "wall_base", "material_tag": "concrete", "preferred_normal": "VERTICAL"}},
                {"id": 3, "name": f"门窗框带 ({_fmt_m(0.125)})", "rect_uv": [0.0, 0.375, 1.0, 0.50], "tile_mode": "TILE_U",
                 "ai_meta": {"semantic_role": "frame", "material_tag": "metal", "preferred_normal": "ANY"}},
                {"id": 4, "name": f"腰线装饰 ({_fmt_m(0.0625)})", "rect_uv": [0.0, 0.50, 1.0, 0.5625], "tile_mode": "TILE_U",
                 "ai_meta": {"semantic_role": "trim_molding", "material_tag": "stone", "preferred_normal": "VERTICAL"}},
                {"id": 5, "name": f"倒角边条 ({_fmt_m(0.0625)})", "rect_uv": [0.0, 0.5625, 1.0, 0.625], "tile_mode": "TILE_U",
                 "ai_meta": {"semantic_role": "bevel_edge", "material_tag": "metal", "preferred_normal": "ANY"}},
                {"id": 6, "name": f"细管线带 ({_fmt_m(0.03125)})", "rect_uv": [0.0, 0.625, 1.0, 0.65625], "tile_mode": "TILE_U",
                 "ai_meta": {"semantic_role": "pipe", "material_tag": "metal", "preferred_normal": "ANY"}},
                {"id": 7, "name": "独立面板 A", "rect_uv": [0.0, 0.75, 0.25, 1.0], "tile_mode": "FIT_LOCKED",
                 "ai_meta": {"semantic_role": "panel", "material_tag": "metal", "preferred_normal": "ANY"}},
                {"id": 8, "name": "独立面板 B", "rect_uv": [0.25, 0.75, 0.50, 1.0], "tile_mode": "FIT_LOCKED",
                 "ai_meta": {"semantic_role": "panel", "material_tag": "metal", "preferred_normal": "ANY"}},
                {"id": 9, "name": "连续纹样", "rect_uv": [0.50, 0.75, 0.75, 1.0], "tile_mode": "TILE_UV",
                 "ai_meta": {"semantic_role": "panel", "material_tag": "generic", "preferred_normal": "ANY"}},
                {"id": 10, "name": "通风口/小件", "rect_uv": [0.75, 0.75, 1.0, 1.0], "tile_mode": "FIT_LOCKED",
                 "ai_meta": {"semantic_role": "vent_decal", "material_tag": "metal", "preferred_normal": "ANY"}},
            ],
        }
        return normalize_layout(raw)

    if preset_key == "SIMPLE_ARCH":
        # Simple 4-strip architectural layout
        raw = {
            "image_name": image_name,
            "resolution": res,
            "texel_density_px_per_m": td,
            "default_padding_px": 2,
            "grid_snap_px": 32,
            "regions": [
                {"id": 1, "name": f"墙体主块 ({_fmt_m(0.5)})", "rect_uv": [0.0, 0.0, 0.25, 0.5], "tile_mode": "TILE_U"},
                {"id": 2, "name": f"踢脚线 ({_fmt_m(0.25)})", "rect_uv": [0.25, 0.0, 0.375, 0.25], "tile_mode": "TILE_U"},
                {"id": 3, "name": f"装饰腰线 ({_fmt_m(0.125)})", "rect_uv": [0.375, 0.0, 0.4375, 0.125], "tile_mode": "TILE_U"},
                {"id": 4, "name": "通栏屋檐 (免切线)", "rect_uv": [0.0, 0.75, 1.0, 1.0], "tile_mode": "TILE_U"},
            ],
        }
        return normalize_layout(raw)

    raise ValueError(f"未知的布局模板: {preset_key}")


VALID_PRESETS = ("MIXED_TEST_BLOCKS", "ULTIMATE_TRIM", "SIMPLE_ARCH")

PRESET_ITEMS = [
    ("MIXED_TEST_BLOCKS", "标准混合测试模板（含0.5m/1.0m/0.25m区块+通栏）", "包含多种局部切线区块、双向格栅、独立门板与通栏石檐，最适合上手与实测"),
    ("ULTIMATE_TRIM", "经典全能条带模板（Insomniac 风格）", "底部通栏条带，顶部第 9 格四方连续，其余单块"),
    ("SIMPLE_ARCH", "精简建筑 4 分区", "主墙 + 踢脚线 + 腰线 + 通栏屋檐"),
]
