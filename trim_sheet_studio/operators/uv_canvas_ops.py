# -*- coding: utf-8 -*-
"""
Interactive Photoshop/Figma-style UV Canvas Region Editor + One-Click Layout Helpers:
- Drag region body to move (magnetic snap to neighbor edges & pixel grid)
- Drag any of 8 handles (4 corners + 4 edges) to resize
- Drag on empty canvas to draw a brand new region directly
- Double-click empty gap to auto-fill exact empty space between neighbors!
- Single-key shortcuts: W (full width), H (split left/right), V (split top/bottom),
  Shift+D (duplicate), X/Del (delete), Alt (bypass snap), Right-click/ESC (exit)
- Middle-mouse pan, scroll zoom, and N-panel clicks pass straight through!
"""

import time
import bpy
from bpy.props import EnumProperty, IntProperty

from ..core.layout_service import (
    get_layout,
    add_region,
    update_region,
    remove_region,
    find_empty_gap_rect,
    find_largest_empty_gap,
    split_region,
    duplicate_region,
    snap_value_with_guides,
    auto_refresh_blockout_if_needed,
)
from ..schema.layout_schema import get_region_by_id
from ..properties import sync_edit_props_from_active
from ..viewport.uv_interact_state import UV_EDIT_STATE, reset_uv_edit_state
from ..viewport.batch_cache import mark_dirty
from ..utils.uv_compat import tag_redraw_all

HANDLE_HIT_PX = 9.0
EDGE_HIT_PX = 7.0
SNAP_SCREEN_PX = 10.0


def _find_window_region(area):
    if area is None:
        return None
    for r in area.regions:
        if r.type == "WINDOW":
            return r
    return None


def _mouse_in_region(event, region):
    if region is None:
        return False
    return (
        region.x <= event.mouse_x <= region.x + region.width
        and region.y <= event.mouse_y <= region.y + region.height
    )


def _mouse_to_uv(event, region):
    mx = event.mouse_x - region.x
    my = event.mouse_y - region.y
    u, v = region.view2d.region_to_view(mx, my)
    return (float(u), float(v)), (float(mx), float(my))


def _pixels_per_uv(region):
    x0, y0 = region.view2d.view_to_region(0.0, 0.0, clip=False)
    x1, y1 = region.view2d.view_to_region(1.0, 1.0, clip=False)
    return max(1.0, abs(x1 - x0)), max(1.0, abs(y1 - y0))


def _hit_test_handles(mx, my, rect_uv, region):
    """Test whether screen point (mx, my) hits any of 8 handles/edges or body of `rect_uv`."""
    u0, v0, u1, v1 = rect_uv
    x0, y0 = region.view2d.view_to_region(u0, v0, clip=False)
    x1, y1 = region.view2d.view_to_region(u1, v1, clip=False)
    lx, rx = min(x0, x1), max(x0, x1)
    by, ty = min(y0, y1), max(y0, y1)

    # 1. Corners first
    corners = (
        ("BL", lx, by),
        ("BR", rx, by),
        ("TL", lx, ty),
        ("TR", rx, ty),
    )
    for tag, cx, cy in corners:
        if abs(mx - cx) <= HANDLE_HIT_PX and abs(my - cy) <= HANDLE_HIT_PX:
            return tag

    # 2. Edges
    if by - EDGE_HIT_PX <= my <= ty + EDGE_HIT_PX:
        if abs(mx - lx) <= EDGE_HIT_PX:
            return "L"
        if abs(mx - rx) <= EDGE_HIT_PX:
            return "R"
    if lx - EDGE_HIT_PX <= mx <= rx + EDGE_HIT_PX:
        if abs(my - by) <= EDGE_HIT_PX:
            return "B"
        if abs(my - ty) <= EDGE_HIT_PX:
            return "T"

    # 3. Body interior
    if lx <= mx <= rx and by <= my <= ty:
        return "BODY"
    return "NONE"


def _hit_test_all_regions(mx, my, layout, active_rid, region):
    """Prioritize active region handles, then test other regions top-down (smaller areas first)."""
    regions = layout.get("regions", [])
    active_reg = get_region_by_id(layout, active_rid)
    if active_reg is not None:
        h = _hit_test_handles(mx, my, active_reg["rect_uv"], region)
        if h != "NONE":
            return int(active_reg["id"]), h

    # Test smallest regions first so small blocks inside/near big strips remain clickable
    ordered = sorted(
        regions,
        key=lambda r: (r["rect_uv"][2] - r["rect_uv"][0]) * (r["rect_uv"][3] - r["rect_uv"][1]),
    )
    for r in ordered:
        rid = int(r["id"])
        if rid == active_rid:
            continue
        h = _hit_test_handles(mx, my, r["rect_uv"], region)
        if h != "NONE":
            return rid, h
    return 0, "NONE"


def _collect_neighbor_lines(layout, exclude_rid):
    us = [0.0, 1.0]
    vs = [0.0, 1.0]
    for r in layout.get("regions", []):
        if int(r["id"]) == int(exclude_rid):
            continue
        u0, v0, u1, v1 = r["rect_uv"]
        us.extend((u0, u1))
        vs.extend((v0, v1))
    return us, vs


def _format_hud(rect_uv, layout):
    res_w, res_h = layout["resolution"]
    td = max(1.0, float(layout["texel_density_px_per_m"]))
    u0, v0, u1, v1 = rect_uv
    x_px = int(round(u0 * res_w))
    y_px = int(round(v0 * res_h))
    w_px = max(1, int(round((u1 - u0) * res_w)))
    h_px = max(1, int(round((v1 - v0) * res_h)))
    return f"宽 {w_px}px ({w_px/td:.2f}m) × 高 {h_px}px ({h_px/td:.2f}m)  |  位置 ({x_px}, {y_px})"


def _cursor_for_handle(handle):
    return {
        "BODY": "HAND",
        "L": "MOVE_X",
        "R": "MOVE_X",
        "B": "MOVE_Y",
        "T": "MOVE_Y",
        "BL": "SCROLL_XY",
        "BR": "SCROLL_XY",
        "TL": "SCROLL_XY",
        "TR": "SCROLL_XY",
    }.get(handle, "CROSSHAIR")


class TSS_OT_uv_canvas_edit(bpy.types.Operator):
    bl_idname = "tss.uv_canvas_edit"
    bl_label = "在画布上拖拉分区"
    bl_description = (
        "进入像 PS/Figma 一样的鼠标直拖模式：拖内部移动、拖白点改尺寸、"
        "空白处拉框新建、双击空白一键严丝合缝填满空隙（右键或 ESC 退出）"
    )
    bl_options = {"REGISTER"}

    def _finish(self, context, msg=None):
        reset_uv_edit_state()
        if context.window:
            context.window.cursor_modal_restore()
        if getattr(self, "_area", None):
            try:
                self._area.header_text_set(None)
            except Exception:
                pass
        tag_redraw_all(context)
        if msg:
            self.report({"INFO"}, msg)
        return {"FINISHED"}

    def invoke(self, context, event):
        if UV_EDIT_STATE["active"]:
            # Toggle off if clicked again while active
            UV_EDIT_STATE["active"] = False
            tag_redraw_all(context)
            return {"FINISHED"}

        area = context.area
        if area is None or area.type != "IMAGE_EDITOR":
            self.report({"WARNING"}, "请在 UV 编辑器中点击「在画布上拖拉分区」")
            return {"CANCELLED"}

        self._area = area
        self._region = _find_window_region(area)
        if self._region is None:
            return {"CANCELLED"}

        props = context.scene.tss_settings
        props.show_uv_overlay = True
        sync_edit_props_from_active(context.scene)

        reset_uv_edit_state()
        UV_EDIT_STATE["active"] = True

        self._drag_rid = 0
        self._drag_handle = "NONE"
        self._drag_start_uv = (0.0, 0.0)
        self._orig_rect_uv = (0.0, 0.0, 0.25, 0.25)
        self._last_blank_click_time = 0.0
        self._last_blank_click_px = (0.0, 0.0)

        area.header_text_set(
            "画布拖拉模式：拖内部移动 | 拖白点改大小 | 空白处拉框新建 | 双击空白自动填满 | "
            "W 撑满全宽 | H/V 均分 | Shift+D 复制 | X 删除 | Alt 关吸附 | 右键/ESC 退出"
        )
        context.window_manager.modal_handler_add(self)
        tag_redraw_all(context)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        # Allow external toggle-off
        if not UV_EDIT_STATE["active"]:
            return self._finish(context, "已退出画布拖拉模式")

        # Validate area/region still alive
        area = getattr(self, "_area", None)
        region = _find_window_region(area)
        if area is None or region is None or area.type != "IMAGE_EDITOR":
            return self._finish(context)
        self._region = region

        # Exit on ESC or Right-Click (when not mid-drag, or cancel drag first)
        if event.type in {"ESC", "RIGHTMOUSE"} and event.value == "PRESS":
            if UV_EDIT_STATE["drag_mode"] != "NONE":
                # Cancel current drag gracefully without exiting mode
                UV_EDIT_STATE["drag_mode"] = "NONE"
                UV_EDIT_STATE["preview_rect_uv"] = None
                UV_EDIT_STATE["snap_guides_u"] = []
                UV_EDIT_STATE["snap_guides_v"] = []
                UV_EDIT_STATE["hud_text"] = ""
                tag_redraw_all(context)
                return {"RUNNING_MODAL"}
            return self._finish(context, "已退出画布拖拉模式")

        # Always pass navigation events through so user can freely zoom & pan!
        if event.type in {
            "MIDDLEMOUSE", "WHEELUPMOUSE", "WHEELDOWNMOUSE",
            "TRACKPADPAN", "TRACKPADZOOM", "NDOF_MOTION",
        }:
            return {"PASS_THROUGH"}

        props = context.scene.tss_settings
        in_canvas = _mouse_in_region(event, region)

        # Let N-panel / Header / other regions work seamlessly when mouse is outside canvas!
        if not in_canvas and UV_EDIT_STATE["drag_mode"] == "NONE":
            if context.window:
                context.window.cursor_modal_restore()
            return {"PASS_THROUGH"}

        layout = get_layout(scene=context.scene)
        active_rid = int(props.active_region_id)
        res_w, res_h = layout["resolution"]
        grid_px = int(props.grid_snap_px)

        # Single-key shortcuts while hovering canvas & not dragging
        if UV_EDIT_STATE["drag_mode"] == "NONE" and event.value == "PRESS":
            if event.type == "W" and active_rid > 0:
                reg = get_region_by_id(layout, active_rid)
                if reg:
                    _, v0, _, v1 = reg["rect_uv"]
                    update_region(layout, active_rid, {"rect_uv": [0.0, v0, 1.0, v1]}, scene=context.scene)
                    sync_edit_props_from_active(context.scene)
                    auto_refresh_blockout_if_needed(scene=context.scene)
                    mark_dirty()
                    tag_redraw_all(context)
                    self.report({"INFO"}, f"已将 #{active_rid} 横向撑满全宽")
                return {"RUNNING_MODAL"}

            if event.type in {"H", "V"} and active_rid > 0:
                direction = "HORIZONTAL" if event.type == "H" else "VERTICAL"
                _saved, new_r = split_region(layout, active_rid, direction=direction, scene=context.scene)
                if new_r:
                    props.active_region_id = int(new_r["id"])
                    sync_edit_props_from_active(context.scene)
                    auto_refresh_blockout_if_needed(scene=context.scene)
                    mark_dirty()
                    tag_redraw_all(context)
                    self.report({"INFO"}, "已均分为两块")
                return {"RUNNING_MODAL"}

            if event.type == "D" and event.shift and active_rid > 0:
                _saved, new_r = duplicate_region(layout, active_rid, scene=context.scene)
                if new_r:
                    props.active_region_id = int(new_r["id"])
                    sync_edit_props_from_active(context.scene)
                    auto_refresh_blockout_if_needed(scene=context.scene)
                    mark_dirty()
                    tag_redraw_all(context)
                    self.report({"INFO"}, f"已复制出分区 #{new_r['id']}")
                return {"RUNNING_MODAL"}

            if event.type in {"X", "DEL"} and active_rid > 0:
                saved = remove_region(layout, active_rid, scene=context.scene)
                props.active_region_id = int(saved["regions"][0]["id"]) if saved["regions"] else 0
                sync_edit_props_from_active(context.scene)
                auto_refresh_blockout_if_needed(scene=context.scene)
                mark_dirty()
                tag_redraw_all(context)
                self.report({"INFO"}, f"已删除分区 #{active_rid}")
                return {"RUNNING_MODAL"}

        # Mouse coordinates in UV & region-local pixels
        (mu, mv), (mx, my) = _mouse_to_uv(event, region)
        ppu_x, ppu_y = _pixels_per_uv(region)
        snap_tol_u = SNAP_SCREEN_PX / ppu_x
        snap_tol_v = SNAP_SCREEN_PX / ppu_y

        # Hover update when idle
        if event.type == "MOUSEMOVE" and UV_EDIT_STATE["drag_mode"] == "NONE":
            hit_rid, hit_h = _hit_test_all_regions(mx, my, layout, active_rid, region)
            UV_EDIT_STATE["hover_region_id"] = hit_rid
            UV_EDIT_STATE["hover_handle"] = hit_h
            if context.window:
                context.window.cursor_modal_set(_cursor_for_handle(hit_h))
            tag_redraw_all(context)
            return {"RUNNING_MODAL"}

        # Left-click press: select / start drag / double-click empty gap to auto-fill / drag-create
        if event.type == "LEFTMOUSE" and event.value == "PRESS":
            hit_rid, hit_h = _hit_test_all_regions(mx, my, layout, active_rid, region)
            if hit_rid > 0:
                props.active_region_id = hit_rid
                sync_edit_props_from_active(context.scene)
                reg = get_region_by_id(layout, hit_rid)
                self._drag_rid = hit_rid
                self._drag_handle = hit_h
                self._drag_start_uv = (mu, mv)
                self._orig_rect_uv = tuple(reg["rect_uv"])
                UV_EDIT_STATE["drag_mode"] = "MOVE" if hit_h == "BODY" else "RESIZE"
                UV_EDIT_STATE["preview_rect_uv"] = self._orig_rect_uv
                UV_EDIT_STATE["hud_text"] = _format_hud(self._orig_rect_uv, layout)
                UV_EDIT_STATE["hud_pos_px"] = (mx + 14.0, my + 16.0)
                tag_redraw_all(context)
                return {"RUNNING_MODAL"}

            # Clicked in empty UV space [0, 1]^2
            if 0.0 <= mu <= 1.0 and 0.0 <= mv <= 1.0:
                now = time.monotonic()
                dt = now - self._last_blank_click_time
                dist = ((mx - self._last_blank_click_px[0]) ** 2 + (my - self._last_blank_click_px[1]) ** 2) ** 0.5
                self._last_blank_click_time = now
                self._last_blank_click_px = (mx, my)

                # Double-click on empty gap -> Auto-fill exact gap!
                if dt < 0.38 and dist < 10.0:
                    gap = find_empty_gap_rect(layout, mu, mv)
                    if gap is not None:
                        _saved, new_r = add_region(layout, rect_uv=list(gap), scene=context.scene)
                        if new_r:
                            props.active_region_id = int(new_r["id"])
                            sync_edit_props_from_active(context.scene)
                            auto_refresh_blockout_if_needed(scene=context.scene)
                            mark_dirty()
                            tag_redraw_all(context)
                            self.report({"INFO"}, f"已严丝合缝填满空白区 -> 新建 #{new_r['id']}")
                    return {"RUNNING_MODAL"}

                # Single click & drag in empty space -> Drag-to-Create new region!
                nbr_u, nbr_v = _collect_neighbor_lines(layout, exclude_rid=-1)
                su, _ = snap_value_with_guides(mu, nbr_u, snap_tol_u, res_w, grid_px, disable_snap=event.alt)
                sv, _ = snap_value_with_guides(mv, nbr_v, snap_tol_v, res_h, grid_px, disable_snap=event.alt)
                self._drag_rid = 0
                self._drag_handle = "CREATE"
                self._drag_start_uv = (su, sv)
                UV_EDIT_STATE["drag_mode"] = "CREATE"
                UV_EDIT_STATE["preview_rect_uv"] = (su, sv, su, sv)
                UV_EDIT_STATE["hud_pos_px"] = (mx + 14.0, my + 16.0)
                tag_redraw_all(context)
                return {"RUNNING_MODAL"}

            return {"RUNNING_MODAL"}

        # Dragging update (MOVE / RESIZE / CREATE)
        if event.type == "MOUSEMOVE" and UV_EDIT_STATE["drag_mode"] != "NONE":
            disable_snap = bool(event.alt)
            guides_u = []
            guides_v = []

            if UV_EDIT_STATE["drag_mode"] == "MOVE":
                du = mu - self._drag_start_uv[0]
                dv = mv - self._drag_start_uv[1]
                ou0, ov0, ou1, ov1 = self._orig_rect_uv
                w = ou1 - ou0
                h = ov1 - ov0
                raw_u0 = max(0.0, min(1.0 - w, ou0 + du))
                raw_v0 = max(0.0, min(1.0 - h, ov0 + dv))
                raw_u1 = raw_u0 + w
                raw_v1 = raw_v0 + h

                nbr_u, nbr_v = _collect_neighbor_lines(layout, exclude_rid=self._drag_rid)
                # Dual-edge magnetic snap preserving exact width & height!
                su0, gu0 = snap_value_with_guides(raw_u0, nbr_u, snap_tol_u, res_w, grid_px, disable_snap)
                su1, gu1 = snap_value_with_guides(raw_u1, nbr_u, snap_tol_u, res_w, grid_px, disable_snap)
                if gu0 is not None and (gu1 is None or abs(raw_u0 - gu0) <= abs(raw_u1 - gu1)):
                    nu0 = max(0.0, min(1.0 - w, gu0))
                    guides_u.append(gu0)
                elif gu1 is not None:
                    nu0 = max(0.0, min(1.0 - w, gu1 - w))
                    guides_u.append(gu1)
                else:
                    nu0 = max(0.0, min(1.0 - w, su0))

                sv0, gv0 = snap_value_with_guides(raw_v0, nbr_v, snap_tol_v, res_h, grid_px, disable_snap)
                sv1, gv1 = snap_value_with_guides(raw_v1, nbr_v, snap_tol_v, res_h, grid_px, disable_snap)
                if gv0 is not None and (gv1 is None or abs(raw_v0 - gv0) <= abs(raw_v1 - gv1)):
                    nv0 = max(0.0, min(1.0 - h, gv0))
                    guides_v.append(gv0)
                elif gv1 is not None:
                    nv0 = max(0.0, min(1.0 - h, gv1 - h))
                    guides_v.append(gv1)
                else:
                    nv0 = max(0.0, min(1.0 - h, sv0))

                rect = (round(nu0, 6), round(nv0, 6), round(nu0 + w, 6), round(nv0 + h, 6))

            elif UV_EDIT_STATE["drag_mode"] == "RESIZE":
                u0, v0, u1, v1 = self._orig_rect_uv
                nbr_u, nbr_v = _collect_neighbor_lines(layout, exclude_rid=self._drag_rid)
                min_u = max(0.004, 8.0 / float(res_w))
                min_v = max(0.004, 8.0 / float(res_h))
                hnd = self._drag_handle

                if "L" in hnd:
                    val, g = snap_value_with_guides(mu, nbr_u, snap_tol_u, res_w, grid_px, disable_snap)
                    u0 = min(u1 - min_u, max(0.0, val))
                    if g is not None: guides_u.append(g)
                if "R" in hnd:
                    val, g = snap_value_with_guides(mu, nbr_u, snap_tol_u, res_w, grid_px, disable_snap)
                    u1 = max(u0 + min_u, min(1.0, val))
                    if g is not None: guides_u.append(g)
                if "B" in hnd:
                    val, g = snap_value_with_guides(mv, nbr_v, snap_tol_v, res_h, grid_px, disable_snap)
                    v0 = min(v1 - min_v, max(0.0, val))
                    if g is not None: guides_v.append(g)
                if "T" in hnd:
                    val, g = snap_value_with_guides(mv, nbr_v, snap_tol_v, res_h, grid_px, disable_snap)
                    v1 = max(v0 + min_v, min(1.0, val))
                    if g is not None: guides_v.append(g)

                rect = (round(u0, 6), round(v0, 6), round(u1, 6), round(v1, 6))

            else:  # CREATE
                nbr_u, nbr_v = _collect_neighbor_lines(layout, exclude_rid=-1)
                su, gu = snap_value_with_guides(mu, nbr_u, snap_tol_u, res_w, grid_px, disable_snap)
                sv, gv = snap_value_with_guides(mv, nbr_v, snap_tol_v, res_h, grid_px, disable_snap)
                if gu is not None: guides_u.append(gu)
                if gv is not None: guides_v.append(gv)
                au, av = self._drag_start_uv
                rect = (min(au, su), min(av, sv), max(au, su), max(av, sv))

            UV_EDIT_STATE["preview_rect_uv"] = rect
            UV_EDIT_STATE["snap_guides_u"] = guides_u
            UV_EDIT_STATE["snap_guides_v"] = guides_v
            UV_EDIT_STATE["hud_text"] = _format_hud(rect, layout)
            UV_EDIT_STATE["hud_pos_px"] = (mx + 14.0, my + 16.0)
            tag_redraw_all(context)
            return {"RUNNING_MODAL"}

        # Release Left-Click -> Commit drag!
        if event.type == "LEFTMOUSE" and event.value == "RELEASE" and UV_EDIT_STATE["drag_mode"] != "NONE":
            mode = UV_EDIT_STATE["drag_mode"]
            rect = UV_EDIT_STATE["preview_rect_uv"]
            UV_EDIT_STATE["drag_mode"] = "NONE"
            UV_EDIT_STATE["preview_rect_uv"] = None
            UV_EDIT_STATE["snap_guides_u"] = []
            UV_EDIT_STATE["snap_guides_v"] = []
            UV_EDIT_STATE["hud_text"] = ""

            if rect is not None:
                u0, v0, u1, v1 = rect
                if mode in ("MOVE", "RESIZE") and self._drag_rid > 0:
                    update_region(layout, self._drag_rid, {"rect_uv": [u0, v0, u1, v1]}, scene=context.scene)
                    sync_edit_props_from_active(context.scene)
                    auto_refresh_blockout_if_needed(scene=context.scene)
                    mark_dirty()
                elif mode == "CREATE":
                    if (u1 - u0) >= 0.01 and (v1 - v0) >= 0.01:
                        _saved, new_r = add_region(layout, rect_uv=[u0, v0, u1, v1], scene=context.scene)
                        if new_r:
                            props.active_region_id = int(new_r["id"])
                            sync_edit_props_from_active(context.scene)
                            auto_refresh_blockout_if_needed(scene=context.scene)
                            mark_dirty()
                            self.report({"INFO"}, f"已拉框新建分区 #{new_r['id']}")

            tag_redraw_all(context)
            return {"RUNNING_MODAL"}

        return {"RUNNING_MODAL"}


class TSS_OT_select_active_region(bpy.types.Operator):
    bl_idname = "tss.select_active_region"
    bl_label = "选中此分区"
    bl_description = "选中该分区并在画布上高亮（无需弹窗，下方属性实时生效）"
    bl_options = {"REGISTER"}

    region_id: IntProperty(name="分区 ID", default=1)

    def execute(self, context):
        props = context.scene.tss_settings
        props.active_region_id = int(self.region_id)
        sync_edit_props_from_active(context.scene)
        tag_redraw_all(context)
        return {"FINISHED"}


class TSS_OT_fill_largest_gap(bpy.types.Operator):
    bl_idname = "tss.fill_largest_gap"
    bl_label = "填满最大空白"
    bl_description = "自动探测贴图里最大的未占用空白区域，并新建一个严丝合缝的分区填满它"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        layout = get_layout(scene=context.scene)
        gap = find_largest_empty_gap(layout)
        if gap is None:
            self.report({"WARNING"}, "贴图已经被分区填满了，没有剩余空白区")
            return {"CANCELLED"}
        _saved, new_r = add_region(layout, rect_uv=list(gap), scene=context.scene)
        if new_r:
            context.scene.tss_settings.active_region_id = int(new_r["id"])
            sync_edit_props_from_active(context.scene)
            auto_refresh_blockout_if_needed(scene=context.scene)
            mark_dirty()
            tag_redraw_all(context)
            pw, ph = new_r["physical_size_m"]
            self.report({"INFO"}, f"已严丝合缝填满空白 -> #{new_r['id']} ({pw:g}×{ph:g}m)")
        return {"FINISHED"}


class TSS_OT_stretch_full_width(bpy.types.Operator):
    bl_idname = "tss.stretch_full_width"
    bl_label = "撑满全宽（变通栏）"
    bl_description = "将当前选中分区一键左右拉满至 0~100% 全宽（变为免切线通栏条带）"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        props = context.scene.tss_settings
        rid = int(props.active_region_id)
        layout = get_layout(scene=context.scene)
        reg = get_region_by_id(layout, rid)
        if reg is None:
            self.report({"WARNING"}, "请先选中一个分区")
            return {"CANCELLED"}
        _, v0, _, v1 = reg["rect_uv"]
        update_region(layout, rid, {"rect_uv": [0.0, v0, 1.0, v1]}, scene=context.scene)
        sync_edit_props_from_active(context.scene)
        auto_refresh_blockout_if_needed(scene=context.scene)
        mark_dirty()
        tag_redraw_all(context)
        self.report({"INFO"}, f"已将 #{rid} 横向撑满全宽")
        return {"FINISHED"}


class TSS_OT_split_region(bpy.types.Operator):
    bl_idname = "tss.split_region"
    bl_label = "均分切两半"
    bl_description = "把当前选中的分区精准一分为二"
    bl_options = {"REGISTER", "UNDO"}

    direction: EnumProperty(
        name="切分方向",
        items=[
            ("HORIZONTAL", "左右均分", "切成左半块和右半块"),
            ("VERTICAL", "上下均分", "切成下半块和上半块"),
        ],
        default="HORIZONTAL",
    )

    @classmethod
    def description(cls, context, properties):
        if properties.direction == "HORIZONTAL":
            return "把当前分区左右均分成两块"
        return "把当前分区上下均分成两块"

    def execute(self, context):
        props = context.scene.tss_settings
        rid = int(props.active_region_id)
        layout = get_layout(scene=context.scene)
        _saved, new_r = split_region(layout, rid, direction=self.direction, scene=context.scene)
        if new_r is None:
            self.report({"WARNING"}, "请先选中一个分区")
            return {"CANCELLED"}
        props.active_region_id = int(new_r["id"])
        sync_edit_props_from_active(context.scene)
        auto_refresh_blockout_if_needed(scene=context.scene)
        mark_dirty()
        tag_redraw_all(context)
        self.report({"INFO"}, f"已均分为 #{rid} 和 #{new_r['id']}")
        return {"FINISHED"}


class TSS_OT_duplicate_region(bpy.types.Operator):
    bl_idname = "tss.duplicate_region"
    bl_label = "复制当前分区"
    bl_description = "复制一份与当前分区同样尺寸的新分区"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        props = context.scene.tss_settings
        rid = int(props.active_region_id)
        layout = get_layout(scene=context.scene)
        _saved, new_r = duplicate_region(layout, rid, scene=context.scene)
        if new_r is None:
            self.report({"WARNING"}, "请先选中一个分区")
            return {"CANCELLED"}
        props.active_region_id = int(new_r["id"])
        sync_edit_props_from_active(context.scene)
        auto_refresh_blockout_if_needed(scene=context.scene)
        mark_dirty()
        tag_redraw_all(context)
        self.report({"INFO"}, f"已复制出新分区 #{new_r['id']}")
        return {"FINISHED"}


CLASSES = (
    TSS_OT_uv_canvas_edit,
    TSS_OT_select_active_region,
    TSS_OT_fill_largest_gap,
    TSS_OT_stretch_full_width,
    TSS_OT_split_region,
    TSS_OT_duplicate_region,
)
