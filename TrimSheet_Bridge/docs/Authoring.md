# 0.8.6 人工与 Agent 制作约定

## Studio

按 `sheet_uuid` 定位图组，按区块 UUID 和加工线 ID 定位对象。禁止直接覆写 Image 自定义属性。完整接口与批次示例见仓库 `trim_sheet_studio/ai_bridge/SKILL.md`。

1. 首次用 `enable_processing(image_name)`。用 `list_processing_targets`、`get_processing_marks` 获取有效范围、邻接区块、现存加工线、锁和待复核项。
2. `preview_processing_patch` 先预检。把同一批操作、相同修订、预检摘要及唯一操作 ID 交给 `apply_processing_patch`。重试复用原 ID。遇到冲突停止，保留手工标记，需显式跳过时检查 `skipped`。同一 ID 改内容、旧修订或非法操作会拒绝整批提交。
3. 加工线使用区块内左下原点 UV。`REGION` 支持 `H_LINE`、`V_LINE`、`LINE`、`ARC`、`CIRCLE`、`RECT`、`ROUND_RECT`。`BORDER` 对应单侧边沿，`SHARED` 对应共边。`t0` 至 `t1` 左闭右开。深度、距离与线宽用毫米。`kind` 取 `GAP`、`BEVEL`、`GAP_BEVEL` 或 `NONE`，积灰取 `AUTO`、`ADD`、`EXCLUDE` 或 `ONLY`。以 [2.0 Schema](../src/trimsheet_bridge/schemas/edges-2.0.json) 和 [共享几何校验](../src/trimsheet_bridge/marks.py) 为准。
4. 核对继承结果。只自动保留可以验证的映射，拆段保留来源。失去共边、无法无损缩放、碰撞及锁定冲突交给美术复核。提交不会自动修改 SD，日常发布由美术点击「同步到 SD」。

## Designer

把 MCP 客户端的命令设为安装了两只 wheel 的 Python 绝对路径，参数使用 `["-I", "-m", "trimsheet_bridge.mcp"]`，传输方式为 stdio。原版服务入口仍可用，新增复查工具由上述入口提供。不需要开放任意 Python 执行。

- 按实例与完整工程路径定位，再用图标识找当前句柄。使用 `sd_list_instances`、`sd_list_packages` 和 `sd_check_trim_sheet(graph_id, instance_id)`，后者接收加工图句柄。仅当 `status=VERIFIED`、`sheet_uuid` 和 `revision` 符合预期时继续。默认摘要包含差异、输入输出数、法线方向、待保存状态和材质图句柄。异常时查看 `issues`，不用把全图传给 AI。
- `TS_Process_<key>` 由 Bridge 管理。保留输入、输出、内部连线和 `TS_Material_<key>` 里的加工图实例。SD 重启后重新解析句柄。已有工程使用专用图对，是否接到已有作品由美术决定。同步不会重排、重建材质图，也不会替换已占用的用户输入。
- 使用 `sd_get_graph_summary` 取得材质图最新修订。先核对节点、引脚和配方。用 `sd_build_graph_batch(dry_run=True)` 预检，拒绝未验证项，再以相同修订和唯一操作 ID 提交。超时先查 `sd_get_operation_status`。写入后保留节点和连线摘要，再检查关键输出。材质合格与否由美术结合渲染图判断。
- `region_id` 是离散区域码，禁止当亮度或颜色插值。`gap` 是缝底，`bevel` 是坡面。`height` 来自线性 L16 高度图，65535 为表面，黑端深度见清单。高度已含工艺形状，不再次扣缝。`normal`、`ao` 直接供材质使用。
- `curvature`、`convexity`、`concavity` 供边缘与凹陷处理。掉漆可用凸边、坡面和噪声限制。`dust_mask` 合并反相 AO、凹陷、缝隙和手工增强权重，最后扣除排除权重。排除区按距离衰减。未使用的灰尘通道每次补零。缺少世界方向时不推断向上表面。

## 检修板样例

[service_panel.py](../examples/service_panel.py) 对新材质图创建涂层、掉漆、积灰、粗糙度和金属度。只在空闲的 Base Color、Roughness 和 Metallic 入口上运行一次，已连接的三个几何输出保持原样。

```powershell
& $py -I examples/service_panel.py --graph <加工图句柄>
& $py -I examples/service_panel.py --graph <加工图句柄> --commit --render panel.png
& $py -I examples/service_panel.py --graph <加工图句柄> --preview-only --render after.png
```

在 Bridge 目录执行，将尖括号及内容替换为本次实例的实际值。多实例时加 `--instance`。示例默认预检，只有 `--commit` 写入。`--preview-only` 跳过构图，便于第二次同步后复拍。
