# Wisp · 项目约定

## 用户背景与沟通风格

- 用户是编程小白，负责当“导演”（决定体验和方向），代理负责实现与排障。解释方案时尽量用通俗大白话，少堆术语，不要一次输出冗长墙文。
- 用户**对学习过程中的等待延迟非常敏感**：绝不能在 AE/Blender/Houdini 操作的每一步都发全屏截图给云端模型等 2~5 秒。大模型主要在**导入视频的后台备课/审稿阶段**及极少数疑难兜底时调用；同时支持用户在点击「检查这一步」（`Alt+K`）时按需仅发送最小脱敏差异给 AI 做原理解释（离线自动降级为本地解释），仍严禁每步持续传屏。

## 严格边界（勿越界）

- **不要修改 `E:\MagicDream`**（后续 `v0.4.0` 再考虑导出 `.mdpack` 联动，当前只跑通 Wisp 自身流程）。
- **不要修改 AE 插件目录或注册表**（用户已明确表示暂不修理）。
- **不要读取或打印任何 API Key / Token**。模型授权 Key 仅由用户通过 Wisp 内置「模型连接设置」自行填写并存入本机 Windows 系统凭据库（按 URL 隔离、默认严格锁定当前渠道），代理绝不代查、代填或打印任何凭据。
- **验收事实红线**：不得把代理自身模型读字幕/看视频或代理手写步骤当成 Wisp 自动备课验收；教程闭环验收必须由用户配置的 Wisp 模型链路实际产出，并基于未手修步骤实机验证。

## 已验证的本机环境

- 操作系统：Windows 11（PowerShell 5.1，注意不要用 `&&` 链式命令）。
- 虚拟环境：`E:\Wisp\.venv`（Python 3.12.14，由 `uv` 管理，已装 `httpx`、`pillow`、`numpy`、`opencv-python`、`rapidocr-onnxruntime`、`yt-dlp`、`mss`、`pynput`、`pyperclip`）。
- 全局工具：`ffmpeg` 已在 PATH 中；`yt-dlp` 在 `.\.venv\Scripts\yt-dlp.exe`。
- 目标软件（闭环原型首通）：**SideFX Houdini（`22.0.368`）**——已首个完整跑通「只读 MCP 桥 + 一键练习场 + 折叠抽屉接力 + 前后快照核验」闭环原型（通过子进程临时环境变量挂桥，不改 Houdini 全局配置或私人工程）。
- 目标软件（既有环境记录与后续横向扩展）：**Adobe After Effects 2025（`25.5`，中文版）**，位于 `E:\ae\Adobe After Effects 2025\Support Files\AfterFX.exe`，**已安装 FX Console**。
  - 注：用户口头上有时称它为 AE 2024，实测本机仅存 AE 2025 本体。
  - 注：用户注册表 `InstallPath` 仍指向旧空壳 `E:\a0\...`，且 `Trapcode` 有多份共存；Wisp 作为外部独立悬浮窗运行，不依赖 AE 插件安装渠道。
- 模型网关：不再强依赖 `3425` 聚合渠道；现支持通过 Wisp 内置「模型连接设置」直连本机 WB 网关（`http://127.0.0.1:8788/v1`），Key 存 Windows 系统凭据库、按 URL 隔离、默认严格锁定当前渠道，且仅用 `cn:` 模型。
  - 常用 `cn:` 模型配置：主力备课/助教 `cn:deepseek-v4.1-flash`、交叉审稿 `cn:kimi-k3.1-pro`、自动识别 `cn:glm-5.3-flash`。
  - 历史说明：早期 Step 0/1 曾验证过 `magpie` 聚合网关 `http://127.0.0.1:3425/v1`，当前默认以 Wisp 内置直连设置为准。
- 本地 OCR 调优参数：初始化 `RapidOCR(use_cls=False, intra_op_num_threads=8, det_limit_side_len=640)` 并预热一次，实测 `350×330` 局部小图约 **127ms**、误差 ~1px（默认冷启动会高达 1.6s+，务必保留该调优）。

## 架构铁律

- 动作模型保持**跨软件通用**（`hotkey` / `quick_search` / `ocr_text` / `icon` / `hint`），软件差异写入 `profiles/*.json`，禁止把 AE 专属逻辑写死在通用内核里，以便后续扩展 Blender 和 Houdini。
- 悬浮窗（Step 2）必须设置 `WS_EX_NOACTIVATE`（永不抢焦点）与 `WS_EX_TRANSPARENT`（鼠标穿透），确保亮灯时不关闭 AE 的右键/下拉菜单。
- 教程数据优先针对 **1~5 分钟 B 站小教程** 优化；每个里程碑完成后在 `main` 提交并打 `git tag`（`v0.1.0`、`v0.2.0`…）。
