# Trim Sheet Studio 0.8.6

在 Blender 里划分 Trim Sheet 区块、映射 UV、编辑加工线。需要制作材质时，可从 Studio 把缝隙、倒角、高度和积灰遮罩同步到 Substance 3D Designer。日常同步不需要 AI。

| 使用方式 | 安装与入口 |
| --- | --- |
| 只用 Blender | 从磁盘安装 [Studio 0.8.6 ZIP](dist/trim_sheet_studio-0.8.6.zip)。在 UV 编辑器按 N，打开「Trim 贴图」。旧图组可继续使用原流程。 |
| 离线构建贴图 | 在「加工线」启用当前图组，保存 .blend，在「Substance 3D Designer」点「离线导出」。用 [Bridge](TrimSheet_Bridge/README.md) 构建版本包。 |
| 同步到 Designer | 安装 [配套文件](dist/bridge-0.8.6/)，按 [三端安装与恢复指南](TrimSheet_Bridge/README.md) 设置解释器和工程路径。 |
| AI 批量制作 | 先读 [Studio API](trim_sheet_studio/ai_bridge/SKILL.md)，再读 [SD 制作规范](TrimSheet_Bridge/docs/Authoring.md)。 |

**首次同步后，请在 Designer 保存新建的图。** 后续同步前，Bridge 会自动保存整个目标工程的未保存修改。请把 .sbs 和同目录下的 .tss 一起保留。

[版本记录](开发日志/更新日志.md) · [0.8.6 验收](TrimSheet_Bridge/docs/Verification.md) · [旧版 0.8.5](dist/trim_sheet_studio-0.8.5.zip)
