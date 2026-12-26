"""Compact region editor and explicit assembly tools."""

import json
import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, StringProperty

from ..schema.layout_schema import get_region_by_id
from ..schema.rules import ROLES, HINTS, CROP_ITEMS, REPEAT_ITEMS, preset, effective_rules
from ..schema.mesh_attrs import ensure_bmesh_layers
from ..core.layout_service import get_layout, find_image_by_sheet_id
from ..core.placement import cancel
from ..core.assembly import link_regions, unlink_regions, links, store_links
from ..core.transaction import draft, metric_matrix, commit_group
from ..core.policy import apply_rules, publish
from ..viewport.overlay_picker_3d import hit_test_dock_map, is_dock_visible_in_region
from ..viewport.batch_cache import mark_dirty


def _preset(self, context):
    if not getattr(self, "initialized", False):
        return
    values = preset(self.role)
    for k, v in values.items():
        if k != "role" and k not in self.locks.split(","):
            setattr(self, k, v)


class TSS_OT_rule_editor(bpy.types.Operator):
    bl_idname = "tss.region_rules"
    bl_label = "区块规则"
    bl_options = {"REGISTER", "UNDO"}

    rid: IntProperty(options={"HIDDEN"})
    image_name: StringProperty(options={"HIDDEN"})
    locks: StringProperty(options={"HIDDEN"})
    initialized: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    role: EnumProperty(
        name="铺设方式", items=[(k, v, HINTS[k]) for k, v in ROLES.items()], update=_preset
    )
    fixed_height: BoolProperty(
        name="固定条带高度", description="按区块高度或指定高度生成横条。首次需要切分时先预览"
    )
    unlock_fixed_height: BoolProperty(name="解除固定条带高度锁")
    height_m: FloatProperty(
        name="高度（米）", description="0 表示沿用区块的物理高度", min=0.0, precision=4
    )
    stretch: BoolProperty(name="允许纵向伸缩")
    crop: EnumProperty(name="铺不整时", items=CROP_ITEMS, default="STRICT_CROP")
    repeat: EnumProperty(name="图案方向", items=REPEAT_ITEMS)
    unlock_role: BoolProperty(name="解除铺设方式锁")
    unlock_height_m: BoolProperty(name="解除高度锁")
    unlock_stretch: BoolProperty(name="解除伸缩锁")
    unlock_crop: BoolProperty(name="解除裁切锁")
    unlock_repeat: BoolProperty(name="解除图案方向锁")

    def invoke(self, context, event):
        sc = context.scene
        props = sc.tss_settings
        if (
            context.area.type != "VIEW_3D"
            or not props.active_image
            or not is_dock_visible_in_region(context.region, sc)
        ):
            return {"PASS_THROUGH"}
        layout = get_layout(scene=sc)
        part, rid = hit_test_dock_map(
            event.mouse_region_x,
            event.mouse_region_y,
            context.region,
            layout,
            show_ruler=props.show_dock_ruler,
        )
        if part != "MAP" or rid <= 0:
            return {"PASS_THROUGH"}
        reg = get_region_by_id(layout, rid)
        self.initialized = False
        self.rid, self.image_name = rid, props.active_image.name
        self.locks = ",".join(reg["locks"])
        for k, v in effective_rules(reg, props).items():
            setattr(self, k, v)
        for k in ("role", "fixed_height", "height_m", "stretch", "crop", "repeat"):
            setattr(self, "unlock_" + k, False)
        self.initialized = True
        return context.window_manager.invoke_props_dialog(self, width=340)

    def fields(self):
        if self.role == "FIT_LOCKED":
            return ["role"]
        fields = ["role"]
        if self.role == "TILE_U":
            fields.append("fixed_height")
            if self.fixed_height:
                fields.append("height_m")
        if self.role == "TILE_UV":
            fields.append("stretch")
        return fields + ["crop", "repeat"]

    def draw(self, context):
        img = bpy.data.images.get(self.image_name)
        region = get_region_by_id(get_layout(img), self.rid) if img else None
        if region:
            w, h = region["physical_size_m"]
            self.layout.label(text=f"#{self.rid}   {region['name']}    ·    {w:g} × {h:g} m")
        for k in self.fields():
            row = self.layout.row(align=True)
            row.prop(self, k)
            if k in self.locks.split(","):
                name = "unlock_" + k
                row.prop(
                    self,
                    name,
                    text="",
                    icon="UNLOCKED" if getattr(self, name) else "LOCKED",
                    toggle=True,
                )
        if self.role == "TILE_U" and self.fixed_height:
            if region:
                self.layout.label(text=f"横向重复，高度为 0 时使用区块高度 {h * 100:g} cm")
        elif self.role == "FIT_LOCKED" and region:
            self.layout.label(text=f"独立面将以中心缩放到 {w:g} × {h:g} m", icon="FULLSCREEN_ENTER")
        else:
            self.layout.label(text=HINTS[self.role])
        if self.role != "FIT_LOCKED":
            if (
                self.role == "TILE_U"
                and not self.fixed_height
                and region
                and not region.get("rules")
                and w >= 10 * h
            ):
                self.layout.label(text="确认后按现有高度铺设，关闭旧版细条切分提示")
            example = {
                "STRICT_CROP": "保留 2 块和 0.3 块",
                "FIT_NEAREST": "缩放 2 块铺满",
                "FIT_CEIL": "压缩 3 块铺满",
                "FIT_FLOOR": "拉伸 2 块铺满",
            }
            self.layout.label(text="例如能铺 2.3 块时，" + example[self.crop])
            self.layout.label(
                text="相邻图案方向相同" if self.repeat == "REPEAT" else "沿平铺方向每隔一块翻转一次"
            )
        for key in self.locks.split(","):
            if key and key not in self.fields():
                self.layout.prop(self, "unlock_" + key)
        self.layout.label(text="保存后自动更新关联模型", icon="INFO")

    def execute(self, context):
        try:
            img = bpy.data.images.get(self.image_name)
            if not img:
                raise ValueError("原图组不存在")
            reg = get_region_by_id(get_layout(img), self.rid)
            if not reg:
                raise ValueError("原区块已删除")
            old = effective_rules(reg, context.scene.tss_settings)
            changes = {}
            original = old["role"]
            if self.role != original:
                changes["role"] = self.role
            if self.role == original == "TILE_U" and not reg.get("rules"):
                # Explicitly opting out also disables the old automatic thin-strip proposal.
                changes["fixed_height"] = self.fixed_height
            defaults = old if self.role == original else preset(self.role)
            for k in self.fields()[1:]:
                if not self.initialized and not self.properties.is_property_set(k):
                    continue
                value = getattr(self, k)
                if k == "height_m" and abs(value - defaults[k]) < 1e-6:
                    continue
                if value != defaults[k]:
                    changes[k] = value
            unlock = [k for k in reg["locks"] if getattr(self, "unlock_" + k)]
            if not changes and not unlock and self.role != "FIT_LOCKED":
                return {"CANCELLED"}
            r = apply_rules(img, self.rid, changes, manual=True, unlock=unlock)
            if r["skipped"]:
                self.report(
                    {"WARNING"},
                    f"更新 {len(r['updated'])} 件，跳过 {len(r['skipped'])} 组。"
                    + r["skipped"][0]["reason"],
                )
            else:
                self.report({"INFO"}, f"已保存，更新 {len(r['updated'])} 件")
            return {"FINISHED"}
        except Exception as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}


class TSS_OT_cancel_assignment(bpy.types.Operator):
    bl_idname = "tss.cancel_assignment"
    bl_label = "取消条带预览"

    def execute(self, context):
        cancel(context.active_object)
        mark_dirty(immediate=True)
        return {"FINISHED"}


def selected_entries(context, kind):
    entries = []
    targets = context.objects_in_mode if context.mode == "EDIT_MESH" else context.selected_objects
    for obj in targets:
        if obj.type != "MESH":
            continue
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            zones = {}
            for f in bm.faces:
                if obj.mode == "EDIT" and not f.select:
                    continue
                if not f[layers["tss_region_id"]]:
                    continue
                zone = f[layers["tss_zone"]]
                if not zone:
                    raise ValueError("旧区域请重新分配后再建立关联")
                sid, rid = f[layers["tss_sheet_id"]], f[layers["tss_region_id"]]
                p = metric_matrix(obj) @ f.calc_center_median()
                key = (p.z, p.x, p.y) if kind == "HEIGHT" else (p.x, p.y, p.z)
                zones[zone] = (key, obj, zone, sid, rid)
            entries.extend(zones.values())
    if not entries:
        raise ValueError("请选择已分配的面或物体")
    return sorted(entries, key=lambda x: x[0])


class TSS_OT_assembly(bpy.types.Operator):
    bl_idname = "tss.assembly"
    bl_label = "设置模型关联"
    bl_options = {"REGISTER", "UNDO"}

    action: EnumProperty(
        items=[
            (k, k, "")
            for k in ("HEIGHT", "RUN", "UNHEIGHT", "UNRUN", "LOCK", "UNLOCK", "RATIO", "RETRY")
        ]
    )
    reverse: BoolProperty(name="反向铺设", default=False)

    def execute(self, context):
        try:
            if self.action in {"LOCK", "UNLOCK", "RATIO"}:
                obj = context.active_object
                if not obj or obj.mode != "EDIT":
                    raise ValueError("请进入编辑模式选边或面")
                with draft(obj) as bm:
                    layers = ensure_bmesh_layers(bm)
                    count = 0
                    if self.action == "RATIO":
                        zones = {f[layers["tss_zone"]] for f in bm.faces if f.select}
                        by_zone = {}
                        for f in bm.faces:
                            z = f[layers["tss_zone"]]
                            if z and z in zones:
                                by_zone.setdefault(z, []).append(f)
                        for group in by_zone.values():
                            points = [(metric_matrix(obj) @ v.co).z for f in group for v in f.verts]
                            for f in group:
                                f[layers["tss_design_height"]] = max(points) - min(points)
                            count += 1
                    else:
                        for e in bm.edges:
                            if e.select:
                                e[layers["tss_lock"]] = int(self.action == "LOCK")
                                count += 1
                    if not count:
                        raise ValueError("没有有效选择")
                    commit_group([(obj, bm, ())])
            else:
                kind = self.action.removeprefix("UN")
                entries = selected_entries(context, kind)
                pairs = [(obj, z) for _, obj, z, _, _ in entries]
                original = links()
                if self.action.startswith("UN"):
                    removed = unlink_regions(kind, pairs)
                    if not removed:
                        raise ValueError("所选区域没有此类关联")
                    ids = {uid for row in removed for uid, zone in row["members"]}
                    pairs.extend((o, 0) for o in bpy.data.objects if o.get("tss_member_id") in ids)
                elif kind != "RETRY":
                    link_regions(kind, pairs, self.reverse)
                try:
                    _, obj, z, sid, rid = entries[0]
                    img = find_image_by_sheet_id(sid)
                    if not img:
                        raise ValueError("图组不存在")
                    if kind == "RETRY":
                        results = []
                        for sheet in {entry[3] for entry in entries}:
                            image = find_image_by_sheet_id(sheet)
                            if image:
                                affected = {entry[4] for entry in entries if entry[3] == sheet}
                                r = publish(
                                    image, get_layout(image), affected, restrict={o for o, _ in pairs}
                                )
                                results.extend(r["skipped"])
                        result = {"skipped": results}
                    else:
                        result = publish(img, get_layout(img), {rid}, restrict={o for o, _ in pairs})
                    if result["skipped"]:
                        self.report({"WARNING"}, result["skipped"][0]["reason"])
                except Exception:
                    store_links(original)
                    raise
            mark_dirty(immediate=True)
            return {"FINISHED"}
        except Exception as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}


class TSS_OT_locate(bpy.types.Operator):
    bl_idname = "tss.locate_conflict"
    bl_label = "定位冲突物体"
    name: StringProperty()

    def execute(self, context):
        o = context.view_layer.objects.get(self.name)
        if not o or o.hide_get() or context.mode != "OBJECT":
            self.report({"WARNING"}, "请在物体模式中显示该对象后定位")
            return {"CANCELLED"}
        bpy.ops.object.select_all(action="DESELECT")
        o.select_set(True)
        context.view_layer.objects.active = o
        return {"FINISHED"}


class TSS_MT_assembly(bpy.types.Menu):
    bl_label = "选择区域后操作"
    bl_idname = "TSS_MT_assembly"

    def draw(self, context):
        ui = self.layout
        for key, label in (
            ("HEIGHT", "关联上下区域"),
            ("UNHEIGHT", "解除几何关联"),
            ("RUN", "连续铺设（按 X、Y 顺序）"),
            ("RUN", "连续铺设（反向）"),
            ("UNRUN", "解除连续铺设"),
            ("LOCK", "锁定选中边"),
            ("UNLOCK", "解除锁边"),
            ("RATIO", "记住选区设计比例"),
            ("RETRY", "重新同步选区所在组"),
        ):
            op = ui.operator("tss.assembly", text=label)
            op.action = key
            op.reverse = "反向" in label
        for row in json.loads(context.scene.get("tss_conflicts", "[]")):
            ui.label(text=row["reason"], icon="ERROR")
            for name in row["objects"]:
                ui.operator("tss.locate_conflict", text=name).name = name


CLASSES = (TSS_OT_rule_editor, TSS_OT_cancel_assignment, TSS_OT_assembly, TSS_OT_locate, TSS_MT_assembly)
