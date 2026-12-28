# TrimSheet Studio 0.7.2 修复交接单（编辑模式底层同步与建模工具深度审计）

> **交接基线**：`main` 分支 `fc446c8`（`0.7.1`，当前工作区无未提交代码改动）  
> **目标版本**：`0.7.2`  
> **用户环境**：Windows · Blender `5.3.1`（同时需兼容回归 `4.2.23 LTS` / `4.5.18 LTS` / `5.2.6 LTS` / `5.3.1`）  
> **给下一位 AI（GPT）的阅读顺序**：先读仓库根目录 `AGENTS.md`（架构铁律与测试命令），再读本文档，按第 4 节方案落地修复与验证。合并发布 `0.7.2` 后可将本文档归档或删除，并按三层日志规范写入 `开发日志/archive/0.7.2.md` 与 `开发日志/更新日志.md`。

---

## 1. 用户原话与现象定性

### 1.1 用户反馈
> “发现了新的问题，我在转折后，试图手动编辑模型，这个模型却无法正常编辑，只是预览变了。请你认真审核此类相关功能，不要再让我每一个小版本都来纠正你这些低级问题了好吗？”

### 1.2 截图取证分析（Windows · Blender 5.3.1）
- 场景：1 块 `3m × 1m` 蓝色棋盘格 Trim 条带平面，执行 `条带转折`（默认 `末端内切 INSET`，`延伸长度 = 1.0m`），得到 `2m×1m` 主条带 + `1m×1m` 拐角方格 + `1m×1m` 转折条带。
- 随后用户在编辑模式下拖曳转折条带的末端边（沿 `-Y` 拉长约 `2m`，总长变 `3m`）：
  1. **移动 Gizmo** 与插件的 **红色健康异常高亮框**（`viewport/batch_cache.py` 读取 `bmesh.from_edit_mesh(obj.data)`）均已同步延伸到最左端（`3m` 处），证明底层 `em->bm` 顶点坐标已经移动；
  2. **但视口渲染的蓝色贴图面片本体（含边线框）原地停留在 `1m×1m` 未跟随更新**，红框伸出部分透出 Blender 深灰地板网格（零实体面片渲染）。
- 用户核心诉求：不仅是修补 `条带转折` 单点，而是**彻底审计并根治所有编辑模式网格写入、撤销/F9 重做、选区同步与全部 4 个快速建模工具的同类隐患**。

---

## 2. 已实测复现的 4 类根因与低级 Bug

以下问题均已在仓库 `fc446c8` 上通过 Blender `4.2.23` / `4.5.18` / `5.2.6` / `5.3.1` 实测确认（含真窗口 GUI 截图与无头脚本）：

### 问题 1（P0 · 最核心根因）：`core/transaction.py::_write` 在编辑模式下破坏 `BMEditMesh` 与撤销栈
- **位置**：`trim_sheet_studio/core/transaction.py` 第 104–129 行
- **现状问题代码**：
  ```python
  temp = bpy.data.meshes.new(".tss_stage")
  try:
      bm.to_mesh(temp)
      live = bmesh.from_edit_mesh(mesh)
      live.clear()
      live.from_mesh(temp)
      live.normal_update()
      bmesh.update_edit_mesh(mesh, loop_triangles=True, destructive=True)
      if active_uv and active_uv in mesh.uv_layers:
          mesh.uv_layers.active = mesh.uv_layers[active_uv]
      if render_uv and render_uv in mesh.uv_layers:
          mesh.uv_layers[render_uv].active_render = True
      mesh.update_tag()
      obj.update_tag(refresh={"DATA"})
  finally:
      bpy.data.meshes.remove(temp)
  ```
- **已验证的 4 重破坏后果**：
  1. **破坏 EditMesh 原生撤销栈，强迫退化为整场景 Memfile 撤销**：
     - 实测在编辑模式下只要执行 `bpy.data.meshes.new` + `remove`，`Ctrl+Z` 就会触发整场景 Memfile 重载（原 `Object` RNA 引用立即抛出 `ReferenceError: StructRNA of type Object has been removed`），而纯原地 `bmesh` 修改则保持原生 EditMesh Undo（`same_ptr=True`、`stale_ref=False`）。
  2. **F9 浮窗调参时 `obj.matrix_world` 退化为未刷新的单位矩阵（已在 4.2.23 与 5.3.1 GUI 截图 100% 复现！）**：
     - 点击左下角 `条带转折` F9 浮窗任意参数（如切换 `向左/向上`）触发 `ED_undo_operator_repeat`，Memfile 重载后立即调用 `execute()` 时 depsgraph 尚未重算 `obj.matrix_world`：
     - **现象 A**：带非零位置 `(1.5, 0.5, 0)` 的物体，红色 3D 预览框直接飞到 `(0, 0, 0)`，**预览与模型本体彻底分离错位**；
     - **现象 B**：带未应用非均匀缩放（如 `scale = (3.0, 1.0, 1.0)`）的物体，`turn_trim_strip` 读到 `scale=(1,1,1)` 误判为已正方形（`already_square=True`），直接把 1m 宽条带算成 3m 宽畸形大板！
  3. **`live.clear()` 直接清空 `live.select_mode` 为 `set()`（0）并摧毁 `BMEditMesh` 底层池**：
     - 实测 `4.2.23`、`4.5.18`、`5.2.6` 在边模式下执行 `strip_turn` 后 `bm.select_mode == set()`（因为 `modeling_ops.py:539` 重设 `mesh_select_mode = (False, True, False)` 数值未变成为空操作）；在 `5.3.1` 中 `assign_region`、`apply_trim_sync`、`trim_solidify` 执行后 `bm.select_mode` 同样被清零为 `set()`。
     - `live.clear()` 同时清空了 `select_history`、`faces.active`，并在 `bmesh.update_edit_mesh` 之前销毁重建了 `em->bm` 内存池与 CustomData，再叠加编辑模式下修改 `mesh.uv_layers.active` 与冗余 `mesh.update_tag()`/`obj.update_tag(refresh={"DATA"})`，在 Windows 5.3.1（尤其 Vulkan/真 GPU 驱动下的 `MeshBatchCache`）存在极高视口绘制缓存脱节/冻结风险。
  4. **补充发现**：在编辑模式下调用 `obj.data.materials.append(mat)`（`commit_group` 首次自动赋材质时）也会触发一次 Memfile Undo，因此在操作入口也必须兜底刷新 `view_layer`，防止 F9 重做读到过期 `matrix_world`。

---

### 问题 2（P0 · 顺带查出的严重几何 Bug）：`增加厚度`（`solidify_trim_faces`）会把单面切碎成 190 个面
- **位置**：`trim_sheet_studio/core/trim_modeling.py` 第 2039–2058 行
- **实测复现**：
  - `3.0m × 1.0m` 单面平面，分配 `MIXED_TEST_BLOCKS` 分区 `#3`（`1.0m × 0.5m`, `TILE_U`, 默认 `strip_scale_mode="KEEP_ASPECT"`, `keep_uv_in_01=True`），执行 `bpy.ops.tss.trim_solidify(thickness_m=0.1)`。
  - **实测结果**：期望 6 个面（1 正面 + 4 侧壁 + 1 背面），**实际变成了 `192` 顶点 / `190` 个面**！
- **根因**：
  - `solidify_trim_faces` 对 `new_rim_faces + new_back_faces` 直接调用 `_sync_or_fallback_uv(..., keep_uv_in_01=True)` → `stage_sync`；
  - `0.10m` 厚的侧壁在 `KEEP_ASPECT` 下相对于 `0.50m` 带宽被等比缩到 `0.2×`，导致 U 周期缩成 `0.20m`，`stage_sync` 为保 `UV ∈ [0,1]` 把 `3m` 侧壁连切 15 刀，且每条环带切线直接穿透封闭盒体的正面与背面，将整块模型切得粉碎！
  - 同时，切片后原先保存的 `new_rim_faces + new_back_faces` 引用不全，选区也随之残缺。

---

### 问题 3（P1 · 选区清空 Bug）：`Trim 倒角`（`bevel_trim_edges`）执行后把新倒角面全部反选清空
- **位置**：`trim_sheet_studio/core/trim_modeling.py` 第 571–595 行，`operators/modeling_ops.py` 第 287–336 行
- **根因**：
  - 用户在 **边模式** 下执行 `Trim 倒角`，代码先清零所有 `v/e/f.select = False`，接着只设 `nf.select = True`（未设 `bm.select_mode = {"FACE"}`、未用 `select_set(True)`），然后调用 `bm.select_flush_mode()`；
  - 因为 `bm.select_mode` 仍是 `{"EDGE"}` 且所有边都是 `False`，`select_flush_mode()` 直接把所有 `nf.select` 反刷成 `False`，操作结束后**编辑区选区彻底为空**！
  - 且 `TSS_OT_trim_bevel.execute()` 未同步 `context.tool_settings.mesh_select_mode`。

---

### 问题 4（P1 · 全套建模工具选区与模式收尾不规范）
- **位置**：
  - `turn_trim_strip`（`core/trim_modeling.py:1252-1264`、`operators/modeling_ops.py:538-541`）
  - `wrap_strip_to_tube`（`core/trim_modeling.py:1549-1561`、`operators/modeling_ops.py:638-648`）
  - `solidify_trim_faces`（`core/trim_modeling.py:2062-2075`、`operators/modeling_ops.py:804-824`）
  - `bevel_trim_edges`（`core/trim_modeling.py:571-595`、`operators/modeling_ops.py:321-335`）
- **共性缺陷**：
  1. 均使用 `.select = True/False` 而非 `.select_set(True/False)`，不维护 BMesh 内部 `totvertsel / totedgesel / totfacesel` 计数；
  2. 均未写入 `bm.select_history`（且选面时未设 `bm.faces.active`），操作后缺少活跃元素（影响 Active Element 轴心、白边高亮与原生建模连续操作）；
  3. `strip_to_tube`、`trim_solidify`、`trim_bevel` 在编辑模式选中新面后，没有同步更新 `context.tool_settings.mesh_select_mode = (False, False, True)`，导致面板仍停留在边/点模式。

---

## 3. 已验证的技术细节与跨版本 API 差异（Blender 4.2 ~ 5.3）

排查中已实测以下关键事实，可直接复用、无需重复踩坑：

1. **纯原地 `BMesh` 同步可行性与性能**：
   - 在 `live = bmesh.from_edit_mesh(mesh)` 上用 `bmesh.ops.delete(live, geom=list(live.verts), context="VERTS")`（**严禁调用 `live.clear()`**，也**严禁新建/删除 `bpy.data.meshes`**），再原地拷贝顶点/边/面/循环与全部自定义层：
   - **实测性能（50×50 = 2500 面 + 顶点组 + Byte Color + 12 个 `tss_*` 层 + UV）**：
     - Blender `4.2.23`: `56.6 ms`
     - Blender `4.5.18`: `44.2 ms`
     - Blender `5.2.6`: `40.8 ms`
     - Blender `5.3.1`: `39.3 ms`
   - **撤销验证**：4 个版本下 `sm_after={'EDGE'}`、`undo_stale_ref=False`、`same_ptr=True`（100% 原生 EditMesh Undo！）。
2. **跨版本 `BMesh` Layer API 差异（必须兼容）**：
   - **`deform` 与 `skin` 层是匿名层**（`keys() == ['']`），不可用 `new(name)`，需通过 `s_grp.active` + `d_grp.active or d_grp.verify()` 配对；
   - **Blender `4.2` / `4.5`**：无 `bool` 层，有 `edges/faces.layers.freestyle`；UV 选择在 `BMLoopUV` 上（`pin_uv`, `select`, `select_edge`, `uv`）；`BMLoop` 无 `uv_select_*`；
   - **Blender `5.2` / `5.3`**：新增 `bool` 层，移除 `freestyle` 层；`BMLoopUV` 仅保留 `pin_uv`, `uv`，UV 选择迁移到 `BMLoop` 上（`uv_select_vert`, `uv_select_edge`）；
   - **`dst.loops.layers.uv.active` 为只读属性**：因为不再调用 `live.clear()`，原有活跃 UV 层和 `active_render` 会自动保留，无需也不应在编辑模式里去改 `mesh.uv_layers.active`（除非确认新建了 UV 层且原 mesh 无 UV）。
3. **测试兼容性红线（详见 `AGENTS.md`）**：
   - `tests_tss/test_rules.py`（第 104–113 行）会 monkey-patch `trim_sheet_studio.core.transaction._write` 测试回滚，**必须保留 `_write(obj, bm)` 的模块级函数签名与由 `commit_group` 调用的结构**。
   - 若某网格存在 `bmesh` 无法直接枚举的特殊只读属性（如用户自定义非 UV 的 `FLOAT2`/`INT8`/`QUATERNION` 泛型属性，可在 `mesh.attributes` 里检测），可保留安全判定：绝大多数网格（含所有标准属性/顶点组/UV/颜色/`tss_*`）一律走**纯原地 BMesh 同步**，绝不触发 `bpy.data.meshes.new/remove` 和 `live.clear()`。

---

## 4. 建议修改方案（供 GPT 直接执行）

### 4.1 重构 `trim_sheet_studio/core/transaction.py`
1. **将 `_write(obj, bm)` 的编辑模式分支改为纯原地 BMesh 同步**：
   - 去掉 `bpy.data.meshes.new(".tss_stage")`、`bpy.data.meshes.remove(temp)`、`live.clear()`、`live.from_mesh(temp)`；
   - 保留 `live` 现有层与 `select_mode`，按第 3 节跨版本规则配对并创建 `bm` 新增层，用 `bmesh.ops.delete(live, geom=list(live.verts), context="VERTS")` 清空旧元素后，原地重建点/边/面与全部层数据（含 `deform`/`skin`/`uv`/`bool`/`freestyle`/`seam`/`smooth`/`hide`/`material_index` 等）；
   - 用 `select_set(True)` 恢复点/边/面选中态（保证 `totvertsel / totedgesel / totfacesel` 精确），同步恢复 `live.select_mode`（若为空则从 `bpy.context.tool_settings.mesh_select_mode` 兜底）、`live.faces.active` 与 `live.select_history`；
   - 仅调用 `live.normal_update()` + `bmesh.update_edit_mesh(mesh, loop_triangles=True, destructive=True)`，删除多余的 `mesh.uv_layers.active = ...` 与重复 `mesh.update_tag()`/`obj.update_tag(refresh={"DATA"})`（或仅在有外部依赖需要时做最小必要更新并实测验证视口立即刷新）。
2. **新增 `ensure_evaluated_transform(obj)` 或在 `metric_matrix` / 操作符入口兜底刷新 `view_layer`**：
   - 防止当首次 `obj.data.materials.append(mat)` 触发 Memfile Undo 后，F9 重做期间读到过期的单位 `obj.matrix_world`（例如比较 `obj.matrix_world` 与 `obj.matrix_basis` 在无父级/约束时是否失步，或在建模/同步操作符 `execute()` 开头安全调用 `context.view_layer.update()`）。

### 4.2 修复 `trim_sheet_studio/core/trim_modeling.py` 与 `operators/modeling_ops.py`
1. **统一编辑模式选区收尾工具函数**（消除 4 个工具各自手写）：
   - 选前清空：`select_set(False)` + `bm.select_history.clear()` + `bm.faces.active = None`；
   - 设 `bm.select_mode = {"EDGE"}`（`turn_trim_strip`）或 `{"FACE"}`（`bevel_trim_edges`、`wrap_strip_to_tube`、`solidify_trim_faces`）；
   - 用 `elem.select_set(True)` 选中目标，并将主元素加入 `bm.select_history.add(elem)`（选面时同步设 `bm.faces.active`），最后 `bm.select_flush_mode()`；
   - 在 `modeling_ops.py` 对应 4 个 Operator 提交成功后，若在编辑模式，同步 `context.tool_settings.mesh_select_mode`（`strip_turn` → 边模式，`strip_to_tube` / `trim_solidify` / `trim_bevel` → 面模式）。
2. **修复 `solidify_trim_faces` 薄侧壁切碎正面/背面的 190 面爆炸问题**：
   - 加厚建模阶段（`solidify_trim_faces`）本身是“生成等厚实体 + 匹配 UV”，**不应在侧壁上因 `KEEP_ASPECT` 比例缩小而自动切线并穿透切碎原有正面与背面**！
   - 方案建议：对 `solidify_trim_faces` 中的新侧壁面（及背面），采用**纯 UV 映射不切线**（`map_quad_face_uv` / `map_non_quad_face_uv`，不触发穿透环带切片 `stage_sync`），仅当用户后续主动点击“更新模型与UV”时才按用户规则切线；同时检查 `turn_trim_strip`、`wrap_strip_to_tube`、`bevel_trim_edges` 的 `_sync_or_fallback_uv` 是否存在同类穿透切片风险（`bevel_trim_edges` 窄倒角面也应确认不会把相邻大面切碎！）。
3. **顺带检查全套其余编辑模式操作符**：
   - `assign_region`、`apply_trim_sync`、`clear_autocuts`、`transform_orient`、`snap_rotate`、`mirror_trim`、`assembly` 均经由 `commit_group` → `_write`，统一受益于 `_write` 修复；需核对它们在编辑模式操作后的 `bm.select_mode`、`select_history`、`Ctrl+Z` 与手动 `G/R/S/E` 编辑均无异常。

### 4.3 补充自动化回归测试（建议加在 `tests_tss/test_v071_modeling_safety.py` 或新建 `test_v072_editmode_integrity.py`）
1. **纯 EditMesh Undo & 指针稳定测试**：在编辑模式下执行 `strip_turn` / `trim_solidify` / `strip_to_tube` / `trim_bevel` / `apply_trim_sync`（已有材质时），验证：
   - 操作后 `bm.select_mode` 非空且与 `tool_settings.mesh_select_mode` 一致；
   - `bm.select_history` 非空（存在活跃元素）；
   - `trim_bevel` 后新倒角面确实处于选中态（不再全空）；
   - 紧接执行手动 `transform.translate` / `mesh.extrude_edges_move` / `mesh.select_more` 后，Live `BMesh` 顶点坐标与 `obj.evaluated_get(depsgraph).to_mesh()` 顶点坐标 **100% 一致**；
   - 执行 `bpy.ops.ed.undo()` 后 `obj.as_pointer()` 未失效（原生 EditMesh Undo，非 Memfile 重载）。
2. **F9 重做 + 非零位姿/未应用缩放测试**：带 `location=(1.5, 0.5, 0)` 与未应用 `scale=(3, 1, 1)` 的条带执行 `strip_turn` 后触发重做（撤销 + 切方向重执行），验证几何宽度仍为 `1.0m`（非 `3.0m`）且 `batch_cache` 预览坐标与模型世界坐标完全重合。
3. **`solidify_trim_faces` 不切碎测试**：`3m × 1m` 单面（分区 `#3`, `KEEP_ASPECT`, `keep_uv_in_01=True`）加厚 `0.10m`，断言总面数仍为 `6`（非 `190`）且所有面 UV 有效、无退化、无三面共边。

### 4.4 验证、打包与日志要求（遵循 `AGENTS.md`）
- 跑全套验证：`tests_tss/test_unit_pure.py` + `tests_tss/run_checks.py "<blender>" --gui`（至少覆盖 `4.2.23`、`4.5.18`、`5.2.6`、`5.3.1`），并检查 3D 视口截图与性能基准不回归。
- 升级版本至 `0.7.2`（`trim_sheet_studio/__init__.py`、`trim_sheet_studio/blender_manifest.toml`），运行 `python3 build_trim_zip.py` 生成 `dist/trim_sheet_studio-0.7.2.zip`（保留所有历史版本 ZIP）。
- 按三层日志规范归档旧摘要、写 `开发日志/archive/0.7.2.md`、更新 `开发日志/更新日志.md` 与 `AGENTS.md`，清理个人绝对路径后提交推送。
