# -*- coding: utf-8 -*-
"""Shared transient state between UV Canvas interactive modal operator and UV GPU overlay."""

UV_EDIT_STATE = {
    "active": False,
    "hover_region_id": 0,
    "hover_handle": "NONE",   # NONE, BODY, L, R, B, T, BL, BR, TL, TR
    "drag_mode": "NONE",      # NONE, MOVE, RESIZE, CREATE
    "preview_rect_uv": None,  # (u0, v0, u1, v1) while dragging/creating
    "snap_guides_u": [],      # list[float] active vertical magnetic snap lines
    "snap_guides_v": [],      # list[float] active horizontal magnetic snap lines
    "hud_text": "",           # live dimension tooltip text
    "hud_pos_px": None,       # (x, y) in region pixel coordinates
}


def reset_uv_edit_state():
    UV_EDIT_STATE["active"] = False
    UV_EDIT_STATE["hover_region_id"] = 0
    UV_EDIT_STATE["hover_handle"] = "NONE"
    UV_EDIT_STATE["drag_mode"] = "NONE"
    UV_EDIT_STATE["preview_rect_uv"] = None
    UV_EDIT_STATE["snap_guides_u"] = []
    UV_EDIT_STATE["snap_guides_v"] = []
    UV_EDIT_STATE["hud_text"] = ""
    UV_EDIT_STATE["hud_pos_px"] = None
