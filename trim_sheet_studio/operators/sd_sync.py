"""Per-Image bindings and non-blocking, explicit synchronization with Designer."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, StringProperty

from ..core import processing
from ..core.layout_service import get_active_trim_image, get_layout
from ..utils.uv_compat import tag_redraw_all

_ADDON = __package__.rsplit(".", 1)[0]
_job = None
_STATUS = processing.STATUS
_STAGES = {
    "PREFLIGHT": "检查工程", "SAVE": "保存工程与恢复副本", "BUILD": "构建版本包",
    "APPLY": "更新受管输入", "VERIFY": "核验原图像素", "VERIFIED": "核验通过",
    "MISMATCH": "发现差异", "CANCELLED": "已取消", "FAILED": "操作失败",
    "READY": "连接成功", "RESTORED": "已恢复旧输入", "RECOVERY_REQUIRED": "请检查恢复副本",
}


def _binding(image):
    return json.loads(image.get(processing.BINDING, "{}"))


def _stamp(image):
    # Undo followed by a different edit can produce the same edit_revision.
    return processing.digest(image[processing.KEY].encode("utf8"))


def _python(context):
    addon = context.preferences.addons.get(_ADDON)
    value = (addon.preferences.bridge_python if addon else "") or os.getenv("TSS_BRIDGE_PYTHON")
    if not value or not Path(value).is_absolute() or not Path(value).is_file():
        raise ValueError("请在插件首选项中指定安装了 Bridge 的 Python")
    return value


class TSS_Preferences(bpy.types.AddonPreferences):
    bl_idname = _ADDON

    bridge_python: StringProperty(name="Bridge Python", subtype="FILE_PATH",
                                  description="独立环境中的 Python 可执行文件，需安装 trimsheet-bridge 与 sd-mcp-server")

    def draw(self, context):
        self.layout.prop(self, "bridge_python")
        self.layout.label(text="请使用绝对路径。离线加工和导出无需 Designer。")


class TSS_OT_sd_binding(bpy.types.Operator):
    bl_idname = "tss.sd_binding"
    bl_label = "SD 工程绑定"
    bl_options = {"UNDO", "INTERNAL"}

    project: StringProperty(name="工程", subtype="FILE_PATH")
    create: BoolProperty(name="首次同步时新建 .sbs", default=True)
    instance: StringProperty(name="实例 ID", description="仅一个 SD 实例时可留空，多窗口时从 SD 面板复制")
    key: StringProperty(name="图组后缀", description="加工图与材质图共用的英文字母、数字或下划线")
    normal_format: EnumProperty(name="法线", items=(("DirectX", "DirectX", ""), ("OpenGL", "OpenGL", "")))
    intensity: FloatProperty(name="初始法线强度", default=3.0, min=0.001, max=100)
    unbind: BoolProperty(default=False, options={"SKIP_SAVE"})

    def invoke(self, context, event):
        image = get_active_trim_image(context.scene)
        if not image or not image.get(processing.KEY):
            return {"CANCELLED"}
        try:
            st = processing.identify(image)
            self.key = st["sheet_uuid"].replace("-", "")[:16]
            self.project = str(Path.home() / "Documents" / "SubstanceDesignerMCP" / (self.key + ".sbs"))
            for k, v in _binding(image).items():
                if k in ("project", "create", "instance", "key", "normal_format", "intensity"):
                    setattr(self, k, v)
        except ValueError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(self, width=460)

    def draw(self, context):
        ui = self.layout
        if self.unbind:
            ui.label(text="仅解除当前图组的关联，保留工程、历史和贴图。")
            return
        ui.prop(self, "create")
        for prop in ("project", "instance", "key", "normal_format", "intensity"):
            ui.prop(self, prop)
        ui.label(text="TS_Process_" + self.key + "  /  TS_Material_" + self.key)
        ui.label(text="同步前自动保存整个工程。已有工程将增加独立图对。")

    def execute(self, context):
        image = get_active_trim_image(context.scene)
        try:
            if _job:
                raise ValueError("请等待任务结束")
            state = processing.identify(image)
            if not self.unbind:
                project = Path(bpy.path.abspath(self.project)).resolve()
                if project.suffix.lower() != ".sbs" or not project.parent.is_dir():
                    raise ValueError("请选择有效目录下的 .sbs 文件")
                if self.create and project.exists():
                    raise ValueError("工程已存在，请取消新建")
                if not self.create and not project.is_file():
                    raise ValueError("未找到已有工程")
                key = self.key or state["sheet_uuid"].replace("-", "")[:16]
                if not re.fullmatch(r"[A-Za-z0-9_]{1,48}", key):
                    raise ValueError("后缀仅支持 1–48 位字母、数字或下划线")
                binding = dict(project=str(project), key=key, create=self.create, instance=self.instance.strip(),
                               sheet_uuid=state["sheet_uuid"], normal_format=self.normal_format,
                               intensity=round(self.intensity, 6))
                image[processing.BINDING] = processing.encode(binding)
            elif processing.BINDING in image:
                del image[processing.BINDING]
            if _STATUS in image:
                del image[_STATUS]
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        tag_redraw_all()
        return {"FINISHED"}


def _finish(job, result):
    image = job["image"]
    if image.get(processing.BINDING) != job["binding"]:
        return
    binding = _binding(image)
    if result.get("status") == "VERIFIED" and result.get("sheet_uuid") != binding.get("sheet_uuid"):
        result = dict(status="MISMATCH", error="图组身份不一致")
    if job["action"] == "sync" and result.get("pre_saved"):
        binding["create"] = False
        if result.get("status") == "VERIFIED":
            binding["verified_snapshot"] = job["snapshot"]
        image[processing.BINDING] = processing.encode(binding)
    image[_STATUS] = processing.encode(result)


def _poll():
    global _job
    job = _job
    if not job:
        return None
    if job["process"].poll() is None:
        try:
            job["progress"] = json.loads(job["report"].read_bytes())
        except (ValueError, OSError):
            pass
        tag_redraw_all()
        return 0.3
    _job = None
    try:
        job["stream"].close()
        text = job["log"].read_text(encoding="utf8", errors="replace").strip()
        try:
            result = json.loads(text.splitlines()[-1])
        except (ValueError, IndexError):
            result = dict(status="FAILED", error=text[-350:] or "Bridge 无响应")
        _finish(job, result)
    except (ReferenceError, OSError, TypeError, ValueError):
        pass  # Image was deleted, replaced or unloaded while the worker was running.
    finally:
        tag_redraw_all()
    return None


def reset():
    global _job
    if bpy.app.timers.is_registered(_poll):
        bpy.app.timers.unregister(_poll)
    if _job:
        job, _job = _job, None
        job["stream"].close()
        try:
            job["cancel"].touch()
        except OSError:
            pass


def _start(context, image, action):
    global _job
    if _job:
        raise ValueError("已有同步任务")
    binding = _binding(image)
    state = processing.state_for(image, get_layout(image))
    if action != "probe" and binding.get("sheet_uuid") != state["sheet_uuid"]:
        raise ValueError("请重新绑定当前图组")
    command = [_python(context), "-I", "-m", "trimsheet_bridge", action]
    if binding.get("instance"):
        command.extend(["--instance", binding["instance"]])
    operation = uuid.uuid4().hex
    folder = Path(tempfile.gettempdir()) / "trim_sheet_studio" / operation
    folder.mkdir(parents=True)
    if action in ("sync", "check"):
        project = Path(binding["project"])
        if not project.is_absolute() or project.suffix.lower() != ".sbs":
            raise ValueError("请重新选择工程")
        command.extend(["--project", str(project), "--key", binding["key"]])
    if action == "sync":
        out = project.parent / ".tss" / project.stem
        if out.resolve() != out:
            raise ValueError("请重新选择工程")
        pair = processing.export_pair(image, get_layout(image), out)
        command.extend(["--layout", str(pair / "layout.json"), "--edges", str(pair / "edges.json"),
                        "--out", str(out), "--normal-format", binding["normal_format"],
                        "--intensity", str(binding["intensity"]), "--operation-id", operation,
                        "--progress", str(folder / "progress.json"), "--cancel", str(folder / "cancel")])
        if binding["create"]:
            command.append("--create")
    log = folder / "bridge.log"
    stream = log.open("wb")
    try:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                                cwd=folder, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        stream.close()
        raise
    _job = dict(process=proc, stream=stream, image=image, log=log, action=action, snapshot=_stamp(image),
                binding=image.get(processing.BINDING), report=folder / "progress.json", progress={},
                cancel=folder / "cancel", operation_id=operation)
    bpy.app.timers.register(_poll, first_interval=0.2)


class TSS_OT_sd_task(bpy.types.Operator):
    bl_idname = "tss.sd_task"
    bl_label = "SD 工程操作"
    bl_options = {"INTERNAL"}
    action: EnumProperty(items=(("sync", "同步到 SD", ""), ("check", "复查", ""),
                                ("probe", "测试连接", ""), ("cancel", "取消", ""), ("export", "导出", "")))

    def execute(self, context):
        try:
            image = get_active_trim_image(context.scene)
            if self.action == "cancel":
                if _job:
                    _job["cancel"].touch()
            elif self.action == "export":
                if not bpy.data.filepath:
                    raise ValueError("请先保存 .blend 文件")
                pair = processing.export_pair(image, get_layout(image), Path(bpy.data.filepath).parent / "TrimSheet")
                self.report({"INFO"}, str(pair))
            else:
                _start(context, image, self.action)
        except (OSError, KeyError, ValueError, TypeError, RuntimeError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        tag_redraw_all()
        return {"FINISHED"}


class TSS_PT_sd_binding(bpy.types.Panel):
    bl_label = "Substance 3D Designer"
    bl_space_type = "IMAGE_EDITOR"
    bl_region_type = "UI"
    bl_category = "Trim 贴图"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        ui = self.layout
        image = get_active_trim_image(context.scene)
        if not image or not image.get(processing.KEY):
            ui.label(text="先在加工线面板启用当前图组")
            return
        try:
            binding = _binding(image)
            result = json.loads(image.get(_STATUS, "{}"))
        except ValueError:
            ui.label(text="加工记录损坏，请先恢复备份", icon="ERROR")
            return
        col = ui.column()
        col.enabled = not _job
        row = col.row(align=True)
        row.operator("tss.sd_binding", text="重新绑定" if binding else "绑定工程").unbind = False
        if binding:
            row.operator("tss.sd_binding", text="解绑").unbind = True
        row = col.row(align=True)
        row.operator("tss.sd_task", text="测试连接").action = "probe"
        row.operator("tss.sd_task", text="离线导出").action = "export"
        if binding:
            col.label(text=Path(binding["project"]).name + (" · 新建" if binding["create"] else ""))
            col.label(text="TS_Process_" + binding["key"])
            col.label(text="同步前将保存整个 SD 工程", icon="INFO")
            row = col.row(align=True)
            row.operator("tss.sd_task", text="同步到 SD", icon="FILE_REFRESH").action = "sync"
            row.operator("tss.sd_task", text="复查").action = "check"
            if _stamp(image) != binding.get("verified_snapshot"):
                col.label(text="当前图组待同步")
        if _job:
            ui.label(text="任务执行中 · " + _job["operation_id"][:8])
            if _job["action"] == "sync":
                ui.operator("tss.sd_task", text="安全取消").action = "cancel"
            result = _job["progress"]
        if result:
            status = result.get("status", "")
            ui.label(text=_STAGES.get(status, status) + "  " + result.get("instance", ""))
            if result.get("pre_saved"):
                ui.label(text="同步前工程已保存")
            if result.get("needs_save"):
                ui.label(text="SD 有待保存的改动", icon="INFO")
            if result.get("verified_revision"):
                ui.label(text=f"已验证 r{result['verified_revision']} · {result['outputs']} 个输出")
            message = result.get("error") or " ".join(result.get("issues", []))
            for i in range(0, min(240, len(message)), 32):
                ui.label(text=message[i:i+32])
            if result.get("recovery") and status != "VERIFIED":
                ui.label(text="恢复目录 · " + result["operation_id"][:12])
                ui.operator("wm.path_open", text="查看恢复副本").filepath = result["recovery"]


CLASSES = (TSS_Preferences, TSS_OT_sd_binding, TSS_OT_sd_task, TSS_PT_sd_binding)
