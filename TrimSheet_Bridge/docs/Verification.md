# 0.8.6 验收记录

2027-01-01 · Windows · Python 3.12.9 · Designer 16.1.1 · sd_mcp_bridge 0.5.3 + 0.8.6 适配器 · sd-mcp-server 0.4.0。使用隔离目录和临时用户配置。下表区分实际宿主验证和故障模拟。

| 用例 | 验证结果 |
| --- | --- |
| T01、T05 | 离线套件与同步故障注入共 103 项通过。旧试片四张图逐像素一致，1.0、2.0 Schema 均在 wheel 中。 |
| T02 | 从 Blender 新建与绑定既有 .sbs 均通过。中文和空格路径、同名异目录、同包两个图组均已实测。原 Wall_B 的图摘要不变。 |
| T03 | Blender 5.3.1 从 4 mm 改为 8 mm，重复 8 mm，再回 4 mm。重复同步没有切换输入。原图 gap 像素摘要前十位依次为 `e0d8979779`、`afaea7cf4f`、`afaea7cf4f`、`e0d8979779`。材质实例与加工图的在用输出匹配。 |
| T04 | 实机未保存粗糙度 0.423 写入同步前副本，旧盘版本另存。Windows 读写竞争曾触发旧输入恢复，已增加短暂重试，进度文件不再决定同步成败。旧输入经实图复核。新实例单独打开 8 mm 副本返回 VERIFIED。只读、空间不足、拒绝保存、超时、并发编辑和取消用自动测试注入。 |
| T06–T08 | 四版 Blender 均通过加工数据、人工保护、批量预检、七轮廓、拆分继承、复核、复制、存盘重开和画布后台专项。4.2.23 与 5.3.1 额外验证真实拖点、Esc 和撤销。网格编辑模式提供单步加工撤销。 |
| T09 | 验证重名路径、重复操作、项目互斥、包 UID 冲突和多图组隔离。本机 Designer 第二实例启动被宿主拒绝，多窗口并行、同步中强行关闭程序和全部断网时序未穷举。 |
| T10 | 从适配包加载插件并挂接面板。断开 gap 连线报告 `PROCESS_TOPOLOGY`，错换贴图报告 `RESOURCE:gap`，恢复后通过。DirectX 与 OpenGL 在同一坡面上绿色方向相反，其余九个加工输出摘要相同。MCP 与 CLI 已读取同一检查结果。面板按钮未逐一人工点击。 |
| T11 | 真实 MCP 预检和提交 17 个节点、25 条连线。完成后材质共 24 个节点、28 条连接。再同步后节点、连接与手调参数保持一致，Base Color 和 Roughness 像素均随缝宽改变。 |
| T12 | 4.2.23、4.5.18、5.2.6 分别通过 26 组，5.3.1 含 GUI 共 31 组，严格检查 6 张截图。两只 wheel 在干净环境安装并通过同步，SD 适配包解压后由隔离会话加载，未测试插件管理器点击安装。5.3.1 同一配置回装 0.8.5 通过。原 SD 插件与服务端重开检修板后可渲染。 |

### 材质对照

[Blender 加工线画布截图](processing.png) · [输入与六张数据图](../examples/panel/) · [原图像素摘要](panel-evidence.json)

固定正视平面、studio 灯光、512 像素、2 倍超采样，粗糙度控制值 0.423。左侧为回到 4 mm 后重开工程的渲染，右侧为 8 mm。渲染保留原始画面。

| 4 mm | 8 mm |
| --- | --- |
| ![4 mm 检修板](panel-4mm.png) | ![8 mm 检修板](panel-8mm.png) |

### 复现

从仓库根目录执行 `python build_trim_zip.py`、`python tests_tss/run_checks.py "<Blender>" --gui --report "<临时目录>" --strict-screenshots`。后台矩阵省略 `--gui` 和 `--strict-screenshots`。在 Bridge 子目录安装 `.[test]` 后执行 `python -m pytest -q`。

端到端复现仅使用隔离工程。在 Designer 允许的根目录下建立空目录，设置 `TSS_LIVE_FIXTURE` 为该目录，`TSS_BRIDGE_PYTHON` 为已安装双 wheel 的解释器，然后执行 `<Blender> --background --factory-startup --python-exit-code 1 --python tests_tss/live_v086_sd.py`。第一次新建 .blend 和 .sbs，在此期间运行 [材质案例](Authoring.md) 后再执行同一条 Blender 命令验证往返。若需绑定已有文件，首次使用另一个空目录，放入测试专用的 `检修板 A.sbs` 并设置 `TSS_LIVE_EXISTING=1`。测试会保存这个文件。
