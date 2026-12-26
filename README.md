# Wisp

像游戏里飞在前面带路的小光灵：把 B 站创意软件教学视频拆成结构化步骤，并用**低延迟透明悬浮引导层**直接照亮下一步操作。

首发面向 **After Effects 2025（中文版）**，底层采用**通用动作内核 + `profiles/` 软件卡带**设计，后续平滑扩展到 **Blender** 与 **Houdini**。

## 核心思路

- **后台备课（导入视频时）**：调用本地 `magpie` 网关（`http://127.0.0.1:3425/v1`）上的 `wb-panel/cn:deepseek-v4.1-flash`，结合字幕 + 关键帧拆出结构化步骤、通用动作类型、参数与原视频参照截图。
- **前台瞬发（学习时，目标 0~0.15s，不阻塞等待）**：
  1. `hotkey`（快捷键）→ 弹出虚拟发光键帽，按键即过（0ms）
  2. `quick_search`（快捷搜索）→ AE 用 **FX Console** / Blender 用 **F3** / Houdini 用 **Tab**，一键复制名称粘贴回车（0ms）
  3. `ocr_text`（文字菜单/下拉框/参数）→ 本地离线 RapidOCR 只扫局部小图（预热 + `use_cls=False` + 8 线程 ≈ 127ms）
  4. `icon`（固定小图标）→ 本地 OpenCV 模板匹配图库（~20ms）
  5. `hint`（兜底/3D 视口选点）→ 悬浮小气泡自带原视频局部截图，随时可跳过
- **不关下拉菜单**：悬浮窗采用 Windows 鼠标穿透（`WS_EX_TRANSPARENT`）+ 永不抢焦点（`WS_EX_NOACTIVATE`）。默认只亮呼吸框不挡视线，按住快捷键一键压暗变聚光灯。

## 版本迭代与 Git 存档点（单人极简流）

只在 `main` 分支小步提交，每个里程碑打一个 `git tag` 当作游戏存档点：

- `v0.0.1`（Step 0 · 已完成）：骨架搭建 + `magpie` 视觉体检 + 本地 OCR 调优测速 + `profiles/ae.json`
- `v0.1.0` ~ `v0.1.3`（Step 1 · 已完成）：深色护眼 Wisp 桌面工作台（`pywebview`）+ B 站/本地视频抓取与缓存复用 + 本地 RapidOCR 硬字幕/参数面板识字 + 1:1 面板特写 + 并发分段备课 + 自动识别领域与自动生成新卡带 + Kimi 双模型交叉质检与精准补拍
- `v0.2.0`（Step 2 · 已完成）：纯 Win32 `UpdateLayeredWindow` 透明穿透高亮层（`WS_EX_NOACTIVATE | WS_EX_TRANSPARENT` 永不抢焦点不关菜单）+ 呼吸发光框 + 发光键帽（0ms 按键过关）+ 快捷搜索自动复制 + 局部 RapidOCR 亮灯 + 按住 `Alt+S` 聚光灯压暗 + 可拖动深色悬浮引导卡 + 工作台一键「召唤小光灵」
- `v0.3.0`（Step 3）：真实 AE 2025 教程手感调优 + 高频图标库 + 按住一键压暗聚光灯
- `v0.4.0`（以后）：Blender / Houdini 卡带深化、点中框自动推进、一键导出为 MagicDream `.mdpack` 节点

常用回档命令：
```powershell
git tag                  # 查看所有存档点
git checkout v0.1.0      # 回到某个存档点查看
```

## 快速命令

```powershell
# 方式 1：直接双击根目录的 启动Wisp.vbs（无黑框启动深色桌面工作台）

# 方式 2：命令行启动桌面工作台
.\.venv\Scripts\python.exe app.py

# 方式 3：命令行单次导入 B 站或本地视频
.\.venv\Scripts\python.exe scripts\import_bilibili.py <B站链接或BV号> --profile ae

# 运行 Step 0 视觉与 OCR 体检
.\.venv\Scripts\python.exe scripts\test_vision.py
```

## AI Agent 交接与维护

> 维护原则：小项目一份说明即可，复杂再拆分；每次重要变更后及时更新本节，不依赖聊天记录交接。

- **项目用途**：跨软件教学引导与只读场景核验助教——后台将教学视频拆解为结构化步骤，前台结合低延迟透明悬浮引导与只读场景核验辅助跟练。
- **环境与运行**：
  - Python 虚拟环境位于项目根目录 `.venv`（由 `uv` 管理）；
  - 启动桌面工作台：`.\.venv\Scripts\python.exe app.py`（或直接双击 `启动Wisp.vbs`）；
  - 运行离线测试：`python -m unittest discover -s tests`（未激活虚拟环境时使用 `.\.venv\Scripts\python.exe -m unittest discover -s tests`）。
- **升级与恢复**：
  - 版本回退通过 Git 里程碑标签完成（`git tag` 查看存档点、`git checkout <tag>` 回退核对）；
  - 运行依赖独立隔离在项目虚拟环境中，日常引导与练习场均不修改目标软件（AE / Houdini 等）的全局配置、插件目录或系统注册表。
- **关键决策理由**：
  - **外部独立悬浮窗**：采用 Win32 不抢焦点与鼠标穿透属性（`WS_EX_NOACTIVATE | WS_EX_TRANSPARENT`），不改动目标软件插件，亮灯时不打断右键或下拉菜单；
  - **只读 MCP 桥零写入**：Houdini 练习场仅通过子进程临时环境变量挂接只读桥做状态采样，绝不写入场景文件，也不强行接管用户已有工程；
  - **凭据隔离与严格单渠道锁**：模型 API Key 仅存于本机 Windows 系统凭据管理器（按 Base URL 隔离、不写明文文件），默认严格锁定当前渠道、不跨渠道回退；
  - **本地检查优先 + 按需 AI 脱敏解释**：常规步骤引导与前后快照核验优先本地完成，仅在用户主动触发「检查这一步」（`Alt+K`）时按需发送最小脱敏差异给 AI 做原理解释，离线自动降级，严禁每步持续传屏。
- **近期变更记录摘要**：
  - `v0.2.0` 里程碑：完成纯 Win32 透明穿透高亮层、呼吸发光框、键帽过关、局部 RapidOCR 亮灯与工作台一键召唤；
  - `003`：完成 SideFX Houdini 只读助教原型（只读 MCP 桥 + 折叠抽屉接力 + 前后快照核验）；
  - `005`：上线 Wisp 内置「模型连接设置」（Windows 凭据库 + URL 隔离 + 严格单渠道锁）与一键 Houdini 练习场；
  - `011`：完成本机 WB `cn:` 目录核查、视觉审稿平替评测与 Wisp 本地 JSON/Schema 解析防静默退化加固；
  - `012`：上线长教程自适应分段（`core/chunking.py`）、6 维键原子续跑缓存（`core/chunk_cache.py`）、可配置 240s 超时与独立跨家族续审，完成 1 小时合成离线压测、双模型 3 段盲核对照与首支 17:18 Houdini 教程完整备课/复核及隔离引擎实机核验；
  - `013`：上线 Wisp 内置跨软件控件映射体系（`core/gui_mapping/` + 只读桥 `/ui_anchors` + 本地 4 重门禁模板缓存 + 脱敏 3× 接触表按需 WB 视觉消歧 + 手动校准）、根除自拍误框与无目标聚光灯黑幕、彻底修复 012 暴露的 3 类 Houdini 核验误报（`xform/transform`、`s/scale`、菜单 token、完整 RGB Tuple），并按统一低饱和中性深色单强调色体系重做桌面工作台与可调字号/可持久化悬浮跟练面板；完成空缓存冷启动双模型（Kimi/DeepSeek）桌面 Houdini 22 实机验收、未手修 012 教程 17 项正反例实机核验与全库 99/99 单测（零跳过）。
- **已知问题与待办**：
  - **YouTube 自动字幕滚动重复行去重**：当前外挂 `.vtt` 滚动双行会导致 `subtitles.txt` 字符数膨胀约 3 倍，令 17 分钟教程切分为 12 段且触发审稿字幕截断（05:53），后续可在 `core/ingest.py` 字幕解析中增加滚动去重；
  - **扩展其他软件卡带 `ui_targets`**：`core/gui_mapping/` 底层已通用化，目前已完成 Houdini 卡带 10 个核心控件声明，后续可按需向 `profiles/ae.json`、`profiles/blender.json` 补充声明式 `ui_targets`；
  - **用户真实桌面连续手势验收**：自动化实机验收已完成隔离桌面 `houdini.exe` 22 控件识别/移窗追踪及 17 项未手修步骤正反例核验，多屏不同 DPI 混搭与真实连贯键鼠跟练手感待用户实操确认后再评估打 `v0.3.0` 标签。
- **最近交接状态与档案入口**：
  - 当前最新稳定标签仍为 `v0.2.0`，代码主线已完成 `013` 内置控件识别、跟练闭环修复与双界面重做，全库 **99/99 单测通过（0 失败 / 0 跳过）**；
  - 仓库内交接与协作入口：[AGENTS.md](AGENTS.md)（项目约定与红线）、[.agents/PROTOCOL.md](.agents/PROTOCOL.md)（协作流程）、[.agents/REQUEST.md](.agents/REQUEST.md)（任务书）、[.agents/RESPONSE.md](.agents/RESPONSE.md)（实测回信）；
  - 本机私有基础设施的运维与备份档案统一存放在公开仓库之外的本机持久化运维目录中，绝不入库。
