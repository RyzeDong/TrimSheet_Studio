# TrimSheet Bridge 0.8.6

与 Trim Sheet Studio 0.8.6 配套。Bridge 在独立的 Python 环境里运行。只用 Studio 时无需安装 Bridge。以下 PowerShell 命令从联合仓库根目录执行。

## 安装

1. 在 Blender 里通过「从磁盘安装」选择 `dist/trim_sheet_studio-0.8.6.zip`。本版实测 4.2.23、4.5.18、5.2.6、5.3.1。
2. 在独立环境中安装 Bridge。下面使用 Python 3.12，最低为 3.10。离线构建只需第一只 wheel 与其依赖，在线同步还需第二只 wheel。首次通过 pip 安装 NumPy、Pillow、jsonschema、MCP 等依赖通常需要联网。

```powershell
py -3.12 -m venv .venv
$py = (Resolve-Path .venv/Scripts/python.exe).Path
$dist = 'dist/bridge-0.8.6'
& $py -m pip install "$dist/trimsheet_bridge-0.8.6-py3-none-any.whl"
& $py -m pip install "$dist/sd_mcp_server-0.4.0-py3-none-any.whl"
& $py -I -m trimsheet_bridge --version
```

完全离线安装时，在相同平台和 Python 版本的联网环境执行 `& $py -m pip download --dest wheelhouse "$dist/trimsheet_bridge-0.8.6-py3-none-any.whl" "$dist/sd_mcp_server-0.4.0-py3-none-any.whl"`，将 wheelhouse 一并带到目标机器，再执行 `& $py -m pip install --no-index --find-links wheelhouse trimsheet-bridge==0.8.6 sd-mcp-server==0.4.0`。

3. 备份原版 `sd_mcp_bridge`，在 Designer 插件管理器安装 `dist/bridge-0.8.6/sd_mcp_bridge.sdplugin`，确保只有这一份同名插件启用。它保留上游 0.5.3 的插件名和清单版本，新增的 Trim Sheet 面板显示 0.8.6。在线同步无需开启 Python 执行选项。若管理器拒绝同版本覆盖，先卸载旧插件再安装。重启 Designer。
4. 在 Blender 插件首选项中选择上面 `$py` 的绝对路径。自动化环境可用 `TSS_BRIDGE_PYTHON`。工程默认放在用户文档目录的 `SubstanceDesignerMCP` 文件夹，先建好文件夹。自定义根目录时，在启动 Blender、Designer、MCP 前给三者设置相同的 `SD_MCP_ALLOWED_ROOTS`，Windows 多路径用分号分隔。自定义 `SD_MCP_STATE_DIR` 时也须一致。
5. 在 UV 编辑器 → Trim 贴图 → 加工线，选择「启用图组加工」。切到「Substance 3D Designer」测试连接。多个实例时从目标 Designer 的 MCP Bridge 面板复制实例 ID。实例重启后重新选择。使用 `& $py -I -m trimsheet_bridge probe` 可以独立诊断。

## 从画线到同步

- 在区块内、单侧边界或共边上建立加工线。支持水平线、竖直线、任意直线、圆、圆弧、矩形和圆角矩形。按毫米调整缝宽、倒角、深度和积灰范围，拖动控制点后点「应用加工线」。Esc 取消拖动。网格编辑模式使用加工面板自己的单步撤销和重做。
- 人工可锁定标记，AI 预检和提交使用同一几何规则。布局改变后，不能无损继承的记录留在复核列表，解决后再导出。复制图组后在副本上「分配新身份」，再单独绑定。
- 选择「绑定工程」，勾选新建并指定尚不存在的 .sbs，或取消勾选选择已有文件。指定图组后缀、法线方向与初始强度。已有工程会增加一对独立的图，已有材质不会被自动接管。新后缀用于建立新图对，重用旧后缀时图组身份、尺寸、法线设置必须一致。解绑只清除 Blender 关联。
- 点击「同步到 SD」。预检通过后先保存**整个**目标工程并核对修订，再构建、更新输入和校验。首次成功后请在 SD 保存新图，并保存 .blend 中的绑定。后续同步无需重建节点。操作中可以继续改 Studio，面板会提示新快照待同步。取消在安全边界生效。
- Designer 中在 MCP Bridge 面板刷新图组、定位加工图或复查。`VERIFIED` 表示已核对当前工程中的数据和连接，是否仍需手动存盘另看「待保存」。SD 图尺寸限各轴为 2 的幂且不超过 4096。跨贴图周期边界的加工、互相覆盖的实体轮廓会被拒绝。

## 离线和调试

「离线导出」在 .blend 同级 `TrimSheet/exports/<sheet_uuid>/` 下生成配对快照。下例用附带的旧样本演示显式迁移。新快照直接用 `validate`、`build`。

```powershell
Set-Location TrimSheet_Bridge
New-Item -ItemType Directory -Force build | Out-Null
& $py -I -m trimsheet_bridge convert --layout seed/bridge/layout.json --edges seed/bridge/edges.json --out build/edges.json
& $py -I -m trimsheet_bridge validate --layout seed/bridge/layout.json --edges build/edges.json
& $py -I -m trimsheet_bridge build --layout seed/bridge/layout.json --edges build/edges.json --out build/demo
```

`seed/bridge/build_coupon.py` 会写回所在目录，重建基准前复制整个样本目录。保留 1.0 与 2.0 校验分支，`0.1-draft` 仅支持原基准。版本包包含输入、清单、四张基础图及已启用的灰尘遮罩。重复构建会逐文件验证旧包。

在线 CLI 使用 `sync --project <文件.sbs> --key <后缀> --layout <layout.json> --edges <edges.json> --out <目录>`。仅新建时传 `--create`。可指定 `--instance`、`--normal-format DirectX|OpenGL`、`--intensity`、`--operation-id <UUID>`。用 `check --project <文件.sbs> --key <后缀>` 核对已打开的目标，或用 `status --project <文件.sbs> --operation-id <UUID>` 查原任务。超时先查操作结果，不要盲目重试。

## 恢复

工程同级 `.tss/<工程名>/` 下有 `exports`、`packages`、`jobs`、`recovery` 和各加工图的 `inputs`、`state.json`。保持这些路径完整。历史不会自动删除。

1. `FAILED` 时查看错误与任务记录。`MISMATCH` 先检查断线、替换资源、实例和图组。`RESTORED` 表示已重新核对旧输入与输出。`RECOVERY_REQUIRED` 表示需要检查，特别是首次建图中断、并发编辑或宿主掉线。
2. 先另存当前人工修改，关闭原件。打开 `recovery/<操作 ID>/saved/` 下的工程，保留旁边的 .tss，核对旧图和像素。若同步前有未保存编辑，`before/` 另存原磁盘版本。备份只复制 Bridge 管理的外链，其他手工外链需要另外保留。原件与副本可能共用包 UID，请分开打开。
3. 要原位恢复，先保留现状，再在 SD 关闭时把选定的 .sbs、对应的 `TS_Process_*/inputs` 和状态一起恢复。状态内的 `project` 必须指向实际文件，变更路径后应在副本上核对再绑定。首次建图失败时可打开同步前副本，用新后缀重新绑定。降级前另存新版 .blend，恢复旧版 Studio、原 SD 插件与服务端，使用同步前副本。旧版不编辑新增加工记录。

## 开发入口

[AI 和 SD 图约定](docs/Authoring.md) · [实测、限制及复现](docs/Verification.md) · [原始任务拆解](docs/Studio_Bridge_0.8.6_Plan.md)

SD 适配基于 [mcp-substance-designer 的 843d170](https://github.com/Ayia-Anna/mcp-substance-designer/tree/843d17026c5880993f5224dd60c3b13955db0dcf)。上游插件和服务端使用 MIT 许可，发行目录包含许可原文。`python -m trimsheet_bridge.adapter <上游检出目录> <输出目录>` 从未修改的上游构建同名适配插件。新增服务端工具由 `python -m trimsheet_bridge.mcp` 注册。适配器不写入上游仓库。
