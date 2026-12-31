# Trim Sheet Studio — AI 协作与架构交接手册（常青文档）

新接手的 AI 或开发者请按顺序阅读：
1. 本文件（`AGENTS.md`）：模块边界、领域不变量、测试与打包命令、协作规范。
2. `开发日志/更新日志.md`：版本索引与最近 2 个版本的交付摘要。
3. 需要追溯某历史版本的完整修改细节或复测数据时，按需打开 `开发日志/archive/<版本号>.md`，**无需通读全部历史日志**。

---

## 1. 目录结构与模块边界

```text
TrimSheet_Studio/
├── AGENTS.md                        # 本文件（常青架构与协作规范）
├── build_trim_zip.py                # 确定性打包与版本/日志一致性校验
├── trim_sheet_studio/               # 插件源码（打包进 dist/trim_sheet_studio-<ver>.zip）
│   ├── schema/                      # 纯 Python：规则、布局 Schema (1.3)、属性名、预设
│   ├── core/                        # 核心业务层（严禁循环导入）
│   │   ├── gap_solver.py            # 纯 Python：空白矩形求解与磁吸对齐
│   │   ├── period_math.py           # 纯 Python：周期取样、零漂移锚定与斜接断点计算
│   │   ├── trim_modeling_math.py    # 纯 Python：快速转折、弦长圆管展开、内外边界环分类与框体配方
│   │   ├── circle_math.py        # 纯 Python 圆环、圆片与拟合数学
│   │   ├── circle_uv.py          # 连通面岛解析、径向切线与圆形 UV 同步，不依赖建模入口
│   │   ├── circle_modeling.py    # 圆形建模及环圆匹配
│   │   ├── calibration.py           # 纯 Python + NumPy：标定贴图绘制
│   │   ├── quad_slicer.py           # 底层四边面环带切分、Follow Strip、闭合圆管环带与安全拆线
│   │   ├── slice_engine.py          # 高层切分/同步协调器（重导出 quad_slicer）
│   │   ├── modeling_preflight.py    # 建模预检、矩形收口识别、连通岛拆分、冲突边检测、提交前守卫与共享网格管理
│   │   ├── trim_modeling.py         # BMesh 快速转折、卷成圆管、Trim 实体化与公制世界倒角
│   │   ├── transaction.py           # BMesh 草稿、整组提交与失败回滚
│   │   ├── edit_mesh.py             # 在原 EditMesh 内重建拓扑、复制属性、恢复选择历史
│   │   ├── assembly.py              # 跨物体高度关联 / RUN 连续铺设 / BFS 锁传播
│   │   ├── policy.py                # 无头规则发布层（禁止 import ui/viewport/properties）
│   │   └── ...                      # placement, layout_service, health_checker 等
│   ├── viewport/                    # 3D/UV/底图叠加绘制（dock_layout 负责纯几何布局）
│   ├── operators/                   # Blender Operators（含 Ctrl+Z 撤销栈保护与 Redo Panel 浮窗）
│   ├── ui/                          # 3D 主面板、3×2 六按钮快速建模子面板（停靠图下方）与 UV 面板
│   ├── ai_bridge/                   # 17 个纯 JSON API（api.py ↔ mcp_tools.json 双向同步）
│   └── registration.py              # 集中注册、快捷键、@persistent load_pre 与 policy 钩子
├── tests_tss/                       # 纯 Python 单元测试 + Blender 自动化回归套件
├── dist/                            # 历史与当前发布安装包（保留旧版便于回退）
└── 开发日志/
    ├── 更新日志.md                   # 主索引 + 最近 2 版摘要（保持精简 <250 行）
    └── archive/                     # 分版本详单（0.6.0.md, 0.6.1.md, 0.6.2.md, 0.6.3.md...）
```

### 硬性架构约束（由 `tests_tss/test_unit_pure.py` 自动守护）
- **纯 Python 模块隔离**：`schema/*`、`core/gap_solver.py`、`core/period_math.py`、`core/trim_modeling_math.py`、`core/circle_math.py`、`core/calibration.py` 禁止导入 `bpy`、`bmesh`、`gpu`、`blf`、`mathutils`。
- **无头核心层**：`core/policy.py` 禁止导入 `properties`、`viewport`、`ui`；发布后的 UI/视口刷新一律通过 `registration.py` 中的 `register_post_publish_hook` 挂载。
- **单向依赖 DAG**：底层切分留在 `core/quad_slicer.py`，禁止重新引入 `slice_engine ↔ assembly` 循环导入。
- **AI Bridge 双向契约**：增删改 `ai_bridge/api.py` 的公开函数名、参数列表、必填项或默认值时，必须同步更新 `ai_bridge/mcp_tools.json`（保留 `additionalProperties: false`）与 `ai_bridge/SKILL.md`。

---

## 2. 必须保留的领域物理与测试不变量

修改核心算法或视口代码前，务必确认不破坏以下不变量：
1. **定高裁剪物理（`core/period_math.py::sampling_spans`）**：`fixed_height` + `STRICT_CROP` 必须按贴图原高 `physical_size_m[1]` 计算取样跨度，而非规则覆盖高度 `height_m`，以实现原生像素密度裁剪而非压扁。
2. **有效密度 vs 内边距补偿（`core/health_checker.py`）**：`density_px_per_m` 始终报告扣除内边距后的真实有效像素密度；仅在判定 `off_target` / `aspect_stretch` 时对两轴分别做内边距补偿。
3. **3D 叠加层独立性（`viewport/overlay_3d.py`）**：不要用 Blender 原生 `space.overlay.show_overlays` 屏蔽插件绘制（`test_mapping_gui.py` 会关闭原生叠加层，但仍要求显示异常警示）。
4. **测试可插桩符号**：保留 `core.transaction._write` 与 `core.layout_service.generate_blockout_image` 可被直接 monkey-patch（`test_rules.py` 与 `test_assets.py` 依赖它们测试事务回滚与改名零重绘）。
5. **Blender 4.2+ 扩展 `bl_info` 行为**：Blender 4.2+ Extensions 安装至 `bl_ext.*` 后会移除模块上的 `bl_info` 属性；版本校验应以 `blender_manifest.toml` 为准，仅在 `hasattr(addon, "bl_info")` 时检查元组。

---

### 编辑模式与快速建模

- `transaction._write(obj, bm)` 保持可插桩。编辑模式调用 `edit_mesh.write_edit_mesh`，保留原网格 ID、UV 通道与选择历史。不要通过临时 Mesh 或 `live.clear()` 重载编辑网格。新增属性层应在获取元素引用之前完成。`copy_from` 会使目标 Python 引用失效，恢复选区时重新读取元素。
- F9 可在依赖图更新前进入 `execute`。依赖实际尺寸的操作在入口用 `operators.evaluated_active_object(context)` 刷新世界变换。避免在逐面计算或绘制回调里更新视图层。
- 快速转折保留 `tss.strip_turn`，开口时选中新端边，闭合时选中两面共用的接缝。卷成圆管、增加厚度、Trim 倒角选中结果面。四者通过 `select_modeling_result` 和 `_finish_modeling` 对齐选区、活动元素与 Blender 选择模式。
- 正交方角 + 末端内切默认按外沿总长计量，新增直段扣一次带宽。`include_corner=False` 沿用净延伸。矩形收口仅沿当前四边面链查找起边，复用起边方角的两个顶点，禁止全局按距离合并。`closure_mode` 支持 `AUTO`、`CLOSE`、`OPEN`，只影响本次转折。
- 加厚和倒角在建模阶段只映射 UV，调用 `stage_sync` 时关闭拆线与切线。显式“更新模型与UV”保留规则切线。长条转折与圆管继续支持按周期切分。

- 圆形操作使用米制几何与 `unit_scale` 转换游标。替换面岛复用 `remove_replaced_island`，只删除本次产生的孤立元素。部分选面同步应沿同一类型、生成区和绑定解析完整面岛，禁止局部重置相位。
- 闭环吸附保留中径半径，`tss_ring_periods` 记录目标周期数，0 表示未记录或未吸附。半径或有效周期变化后按实时弦长更新。新增回归在 `tests_tss/test_v085_circle_safety.py`。

## 3. 构建与测试命令

- **快速纯 Python 单元测试（<0.2s，无需 Blender）**：
  ```bash
  python3 -m unittest tests_tss/test_unit_pure.py -v
  ```
- **打包确定性 ZIP（自动校验 `__init__.py`、`blender_manifest.toml` 与日志一致性）**：
  ```bash
  python3 build_trim_zip.py
  ```
- **完整 Blender 回归（干净仓库自动在临时目录生成快速样本，不污染工作区）**：
  ```bash
  python3 tests_tss/run_checks.py "<Blender 可执行文件路径>" --gui
  ```
  - `test_v072_editmode_integrity.py` 检查属性、撤销、选区、加厚与倒角。`test_v073_quick_turn.py` 检查外沿尺寸、闭合拓扑、UV 和误焊保护。`--gui` 还会执行 `test_quick_turn_gui.py`，从真实 F9 面板修改第二次转折和第三次闭合后的方向。用 `--report <临时报告目录> --strict-screenshots` 留存并检查截图。
  - 可用环境变量 `TSS_SAMPLES_DIR` 复用已生成的样本目录。
  - 在无头 Linux/云端运行 `--gui` 时，使用 `Xvfb + openbox` 并对 Blender 5.x 传入 `--gpu-backend opengl`：
    ```bash
    xvfb-run -a -s "-screen 0 1600x1200x24 +extension GLX +render -noreset" bash -c \
      'openbox >/dev/null 2>&1 & OB=$!; trap "kill $OB 2>/dev/null || true" EXIT; sleep 0.3; \
       LIBGL_ALWAYS_SOFTWARE=1 python3 tests_tss/run_checks.py "<blender>" --gui --gpu-backend opengl'
    ```

---

## 4. 版本发布与多 AI 协作规范

1. **三层日志更新步骤**：
   - 新版本开发开始时，在 `开发日志/archive/<目标版本>.md` 新建详单，首节使用 `## <起始版本> → <目标版本>`，注明状态（`开发中` / `已完成验证`）、可核实的 AI 产品与模型名称、修改内容与思路、实测命令与结果、给下一位 AI 的注意事项、限制与回退方法。
   - 在 `开发日志/更新日志.md` 的索引表顶部新增一行指向 `archive/<目标版本>.md`，并更新“最近版本速览”（**仅保留最近 2 个版本的精简摘要**，更早版本留在索引表与 `archive/` 中，保持主日志长期精简）。
   - 多人或多 AI 接力同一版本时，在对应 `archive/<版本>.md` 内分别注明日期与执行者，**保留历史正文与原作者署名，绝不替他人署名**。
2. **仓库卫生与发布纪律**：
   - 禁止向仓库提交个人本机绝对路径（如 `C:\Users\...`、`E:\...`、`/home/...`）、临时 `samples/` 目录或 `__pycache__`。
   - 同步更新 `trim_sheet_studio/__init__.py` 与 `trim_sheet_studio/blender_manifest.toml` 版本号；保留 `dist/` 中的历史版本安装包。
   - 未经用户确认，不要擅自推送破坏性变更或覆盖未保存的用户场景。
