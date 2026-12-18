# Wisp · 项目约定

## 用户背景与沟通风格

- 用户是编程小白，负责当“导演”（决定体验和方向），代理负责实现与排障。解释方案时尽量用通俗大白话，少堆术语，不要一次输出冗长墙文。
- 用户**对学习过程中的等待延迟非常敏感**：绝不能在 AE/Blender/Houdini 操作的每一步都发全屏截图给云端模型等 2~5 秒。大模型只在**导入视频的后台备课阶段**及极少数疑难兜底时调用。

## 严格边界（勿越界）

- **不要修改 `E:\MagicDream`**（后续 `v0.4.0` 再考虑导出 `.mdpack` 联动，当前只跑通 Wisp 自身流程）。
- **不要修改 AE 插件目录或注册表**（用户已明确表示暂不修理）。
- **不要读取或打印任何 API Key / Token**。`wb2api` 在 `8789/8790` 需要 401 鉴权，直接走 `magpie` 聚合网关 `http://127.0.0.1:3425/v1` 即可。

## 已验证的本机环境

- 操作系统：Windows 11（PowerShell 5.1，注意不要用 `&&` 链式命令）。
- 虚拟环境：`E:\Wisp\.venv`（Python 3.12.14，由 `uv` 管理，已装 `httpx`、`pillow`、`numpy`、`opencv-python`、`rapidocr-onnxruntime`、`yt-dlp`、`mss`、`pynput`、`pyperclip`）。
- 全局工具：`ffmpeg` 已在 PATH 中；`yt-dlp` 在 `.\.venv\Scripts\yt-dlp.exe`。
- 目标软件（首发）：**Adobe After Effects 2025（`25.5`，中文版）**，位于 `E:\ae\Adobe After Effects 2025\Support Files\AfterFX.exe`，**已安装 FX Console**。
  - 注：用户口头上有时称它为 AE 2024，实测本机仅存 AE 2025 本体。
  - 注：用户注册表 `InstallPath` 仍指向旧空壳 `E:\a0\...`，且 `Trapcode` 有多份共存；Wisp 作为外部独立悬浮窗运行，不依赖 AE 插件安装渠道。
- 模型网关：`http://127.0.0.1:3425/v1`（`magpie` 本地 OpenAI 兼容网关，免额外 key，传占位 `magpie-local`）。
  - 主力模型（免费管够、1M 上下文、`text,image`）：`wb-panel/cn:deepseek-v4.1-flash`（实测 1280×720 模拟图 2.96s，参数全对，坐标误差 ~10px）。
  - 同渠道备用视觉模型：`wb-panel/cn:glm-5.3-flash`、`wb-panel/cn:kimi-k3.1-pro`、`wb-panel/cn:glm-5.3`。
- 本地 OCR 调优参数：初始化 `RapidOCR(use_cls=False, intra_op_num_threads=8, det_limit_side_len=640)` 并预热一次，实测 `350×330` 局部小图约 **127ms**、误差 ~1px（默认冷启动会高达 1.6s+，务必保留该调优）。

## 架构铁律

- 动作模型保持**跨软件通用**（`hotkey` / `quick_search` / `ocr_text` / `icon` / `hint`），软件差异写入 `profiles/*.json`，禁止把 AE 专属逻辑写死在通用内核里，以便后续扩展 Blender 和 Houdini。
- 悬浮窗（Step 2）必须设置 `WS_EX_NOACTIVATE`（永不抢焦点）与 `WS_EX_TRANSPARENT`（鼠标穿透），确保亮灯时不关闭 AE 的右键/下拉菜单。
- 教程数据优先针对 **1~5 分钟 B 站小教程** 优化；每个里程碑完成后在 `main` 提交并打 `git tag`（`v0.1.0`、`v0.2.0`…）。
