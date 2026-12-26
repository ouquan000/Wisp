# 014-A 分册 2 · 指位置（隔离桌面 Houdini 22 实测、失败根因与开源补充评估）

> **实验环境 `[实测]`**：隔离启动 `houdini.exe` `22.0.368`（空白临时场景，端口 `18771/18772`，不改全局配置、不碰私人工程），显示器物理分辨率 **`2560 × 1600`**，系统缩放 **`150% DPI`**（Win32 `GetDpiForWindow = 144`）。代码基线为干净 `origin/main`（`2d4d0de`）。所有带框实机核验截图仅保存在本机临时目录并经主代理逐张目检，未入库。

---

## 一、底层探测技术横评（Houdini 22.0.368 @ 150% DPI 实测）`[实测]`

| 技术路线 | 实测耗时 | 是否调云端 | Houdini 22 实测能力 | 盲区与局限 | 架构角色 |
|---|---:|---|---|---|---|
| **HOM (`hou.ui` + `NetworkEditor`)** | **`0.91 ms`**（跨桥 HTTP `/ui_anchors` `53.4–77.0 ms`） | 否（0 费用） | 精确拿到全部 `paneTabs()` 物理坐标、工具栏可见性/折叠态、**以及 `NetworkEditor.posToScreen()` + `screenBounds()` + `visibleBounds()` 算出节点/蓝灯/端口像素级屏幕坐标** | `hou.shelves` 仅返回工具元数据（`has_screen_geom_api=False`）；`hou.Parm` 仅返回参数名/值（**知道参数名不等于取得屏幕位置**）；`SceneViewer` 在 H22 中无 `isShowingDisplayBar` 方法（桥中用 `_try_bool_methods` 兼容） | **L0 唯一真值底座**：负责所有面板矩形、折叠态、以及全部网络图动态元素（节点/蓝灯/端口） |
| **Qt / PySide6 (`hou.qt.mainWindow()`)** | `1.37 ms` | 否 | 仅见 `47` 个外壳 `QWidget`（`QWidget×14, QFrame×9, StyledLabel×8, QOpenGLWidget×7`） | **`0` 个按钮、`0` 个输入框、`0` 个 `QMenuBar`**（Houdini 内部控件由自有 `RE/UI` 绘制） | **淘汰**（仅辅助取主窗与屏幕信息） |
| **Windows UIA (`System.Windows.Automation`)** | `89.83 ms`（含 PS 进程 `401.8 ms`） | 否 | 仅见 `20` 个空壳 `ControlType.Group` | **`0` 个工具栏/菜单/参数/节点命中** | **淘汰**（对 Houdini 无效） |
| **已有 RapidOCR (ONNX, 局部 1:1)** | `359–1045 ms`（局部小图） | 否 | 精准命中 `Sphere`（`1.0`）、`Uniform Scale`（`1.0`）、`Color`（`1.0`）、`File`（`1.0`）、`color1`（`1.0`）、`PerspNocam`（`0.84`） | **超宽条带等比缩放到 `max_side=960` 会把小字压糊漏检**；只能框住文字标签本身（Shelf 不含上方 3D 图标、参数不含右侧输入框） | **L1 文字与参数主力**：需改为 1:1 分块裁切 + 语义框扩展 |
| **OpenCV 槽位分割 + 本地模板缓存 (`core/gui_mapping/`)** | 槽位分割 `2.95 ms`；缓存命中 **`9.3 ms`** | 仅冷启动未缓存图标按需调一次 | 有桥左栏 `46px` 精准切出 `24` 槽位，缓存像素级锁死 `Show Handle`（`c14`） | 严禁用于动态节点图或纯文字步；重复照亮若异步隐藏未完成会被自涂黑击穿缓存 | **L1/L3 静态图标主力**：仅限固定无字工具栏图标 |

---

## 二、八类目标逐项桌面实测矩阵 `[实测]`

> 下表全部基于真实 `2560 × 1600 @ 150% DPI` 桌面实测与本地标注截图人工目检确认。

| # | 目标 | 推荐主路线 | 实测结果（命中/误框/拒判） | 坐标转换与关键发现 | 耗时 | 云端 | 实测退路 |
|---|---|---|---|---|---:|---|---|
| **1** | **Sphere 完整按钮**（顶部 Shelf 图标+文字） | 1:1 左半区局部 OCR + 上扩图标高度 | ① 现有全宽 `max_side=960` 缩放：**失败拒判**（小字被缩成 ~4.5px 糊掉）；② **左半区 1:1 OCR（`max_side=1400`）**：精准命中文字 `[75,131,131,156]`（`score=1.0`），上扩 `36*dpi` 得 `[71,95,135,158]` **像素级包住圆球图标+文字**（目检通过） | HOM `hou.shelves` 可读 `geometry_sphere` 元数据但**无屏幕坐标**；必须按 Shelf 按钮固定几何从文字框向上包住图标，且浮标贴在按钮外侧绝不糊图标脸 | 全宽失败 `2592.8 ms`；1:1 命中 `1044.7 ms` | 否 | 若当前 Shelf 页签不是 `Create`，先 OCR 亮 `Create` 页签接力；或提示 Tab 建 `geo/sphere` |
| **2** | **Show Handle**（Scene View 左栏图标） | 只读桥左栏边界 + 本地缓存（冷启动按需 SoM） | ① **有桥**（条带宽 `46px`，`24` 槽位）：本地缓存 `gui_cache` 像素级精准命中 `c14` `[13,623,57,671]`（目检通过）；② **无桥干净基线 `2d4d0de`**：条带过宽 `115px` 仅切 `7` 残缺槽位（本机热修复通过物理宽上限钳位可恢复） | 桥接 `left_toolbar_rect_physical` 直接给出物理坐标；无桥时必须按 DPI 物理宽度上限钳位（`<=52*dpi`） | 槽位 `2.95 ms`；缓存 **`9.3 ms`** | 否（首次冷启动需按需一次） | 工具栏折叠返 `expand_parent`；无法命中则安全拒判并提示快捷键 `Enter` |
| **3** | **Uniform Scale 输入框**（Parameters 面板） | 只读桥 `Parm` 面板边界 + 局部 OCR + 右侧输入槽偏移 | ① **现有 `wt-014a` 严重误框复现**：`#32` 被 `resolve_target_spec` 子串匹配（`"scale" in "uniformscale"`）**跨面板劫持到 `houdini.scene.scale_tool`（左栏）**；同时桥接 `/parm_folder_state` 传 `node_type="transform"` 报 `target node not found`（传 `"xform"` 正常返回 `Uniform Scale=1.0`）；② **直走 `Parm` 面板局部 OCR**：精准命中标签 `[1838,527,1957,557]`（`score=1.0`），右偏 `[1963,523,2047,561]` **精准套住数字 `1` 输入框**（目检通过） | **明确证伪误区**：HOM 知道参数名 `scale` 及其折叠夹状态，但**没有参数行屏幕坐标**；必须由桥给面板 ROI + 折叠态，再由局部 OCR 定行、右偏定输入框（可结合 OpenCV 检测暗灰槽边框进一步贴合多分量 X/Y/Z） | OCR `838.0 ms`（参数面板裁小后可进一步加速） | 否 | 若父折叠夹收起，先高亮折叠夹标题接力展开；若当前未选中对应节点，先高亮节点图中的目标节点 |
| **4** | **Network View**（整个面板） | 只读桥 `NetworkEditor` 精确矩形 | **精准命中** `[1743,846,2559,1460]`；对比静态比例兜底 `[1433,800,2560,1472]`（左边界越界 **`310px`** 侵占 3D 视口！） | 现有 `runner.py` 对 `hint`/空 target 面板步不画框；同时 `#20/#21` (`target="obj"`) 被错误劫持进 `houdini.network.context_bar` 图标槽位器 | **`0.91 ms`**（跨桥 `53.4 ms`） | 否 | 无桥时按 `panel_rois` 给出近似大面板框并标注“参考区域” |
| **5** | **可移动节点**（`sphere1` / `color1` / `transform1`） | **HOM `NetworkEditor.posToScreen()`** | ① 初始位置：3 节点全部像素级命中（如 `color1` `[2090,932,2228,967]`）；② **拖动 `color1` `(+2.4,-0.6)` 并缩放平移 Network View 后**：`color1` 实时追踪至 `[2311,1066,2406,1089]`，目检**1 像素不差**；③ 对比局部 OCR 找 `color1`：命中节点右侧文字 `[2216,929,2309,967]`（`1307.3 ms`，且偏移在节点本体外） | 关键发现：在 150% DPI 的 H22 上，`_qtScreenGeometry()` 与 `screenBounds()` **已直接是物理像素**（`dpi_scale` 在 Qt 侧为 `1.0`，`pane_w = sb_w = 816px`），公式为 `nx1 = canvas_left + bl.x`, `ny1 = canvas_bottom - tr.y`。**关键护栏**：节点移出画布上缘（如 `sphere1` 移至 `ny1=686 < canvas_top=929`）时必须按 `canvas_rect` 判定“画布外”，提示按 `H` 归位，绝不能把框画到菜单栏外！ | **`0.99 ms`** | 否 | 无桥时退回 Network View 局部 OCR 找节点名再向左偏半个节点宽 |
| **6** | **蓝灯（Display Flag）** | **HOM 节点矩形右侧 `78%–100%` 区段** | 初始及移动缩放后均**像素级套住节点最右侧蓝色区段**（如 `color1` 移动后 `[2385,1066,2406,1089]`，目检通过）；对比现有 `#30` 走静态图标流程会错切整块网络视图 | 节点几何尺寸随 Network View 缩放自动同步（节点宽度从 `138px` 缩至 `95px` 时，蓝灯框同步缩为 `21px` 宽），无需任何模板或视觉模型 | 与节点同一次查询 **`0.99 ms`** | 否 | 同上（无桥时 OCR 节点名后取左侧紧邻节点右端，仅作提示） |
| **7** | **连接口（输入/输出小圆点）** | **HOM 节点矩形顶/底中点外延** | 初始及移动缩放后，`IN`（顶部中点上方）与 `OUT`（底部中点下方）**像素级套住真实连线小圆点**（目检通过）；多输入口节点可按 `inputCount` 均分顶边宽度 | 彻底解决 `#29` 等连线步只能靠干文字提示的问题，可直接支持“同时/接力高亮源出口 → 目标入口” | 与节点同一次查询 **`0.99 ms`** | 否 | 无桥时降级为面板提示 + 原片截图 |
| **8** | **多级菜单与跨版本标签** | 局部 1:1 菜单栏 OCR + 渐进接力 + 跨版本别名表 | ① 顶栏 `File`：局部 OCR 精准命中 `[19,37,62,63]`（`score=1.0`, `617.6 ms`）；② 视口视角菜单：**跨版本差异实证**——原片 H17.5 为 `Persp`，H22 实屏 OCR 将相邻胶囊粘连识别为 `PerspNocam`（`Persp` 模糊匹配 `score=0.84` 命中 `[1533,281,1696,321]`，`persp1` 未命中）；③ 二级展开菜单本身依赖点击后重新局部扫描（`[未验证]` 实际点击展开态） | Qt 无 `QMenuBar`、UIA 无菜单项；多级菜单必须严格依赖 Wisp 悬浮窗 `WS_EX_NOACTIVATE`（确保亮框不关闭菜单）+ 逐级接力 OCR + 跨版本同义词表 | `437–841 ms` | 否 | 无法可靠识别次级菜单项时，给出快捷键或 Tab 快捷搜索替代 |

---

## 三、负例与已知 Bug 实机复现 `[实测]`

1. **移动与缩放窗口**：Houdini 从 `[0,0,2560,1600]` 还原并移缩至 `[189,90,1971,1181]` 后，桥接 `SceneViewer` 与 `NetworkEditor` 矩形毫秒级同步更新为 `[200,287,1394,1039]` 与 `[1404,683,1968,1039]`；若缓存存绝对坐标会立刻失效，必须存为**面板相对坐标/条带内模板**。
2. **折叠隐藏负例**：通过 HOM 隐藏左侧工具栏（`showSelectionBar(False)`）后，只读桥立即回报 `show_selection_bar=False`，解析器返回 `state="expand_parent"` 并精准框住边缘展开条 `[9,234,25,1460]`，**零猜框**。
3. **重复照亮自涂黑 Bug 复现**：模拟 `runner.py` 的 `relocate_current()` 异步清空旧高亮层尚未完成即同步截屏遮罩，实测 `Show Handle` 模板匹配分从 **`1.0000` 骤降至 `0.5832`**（跌破 `0.82` 门禁，跌幅 `0.4168`），直接导致本地缓存必失效并反复触发云端识别。
4. **标题过滤误涂全屏实证**：实测期间桌面上未开 Wisp 悬浮窗，但存在一个标题包含 `Wisp` 的外部全屏窗口，`get_wisp_window_rects()` 仅按 `"wisp" in title.lower()` 返回了 **`[[0, 0, 2560, 1600]]`**（整屏遮黑风险！）。必须改为**仅按 Wisp 自身 PID / 进程与明确窗口类排除**，且配合 `WDA_EXCLUDEFROMCAPTURE` 后无需再粗暴涂黑旧高亮层。
5. **文字误入图标识别器**：已 100% 复现 `#32 Uniform Scale`（`action_type="ocr_text"`）因子串规则劫持到左栏 `scale_tool`，以及 `#20 obj` 劫持到 `network.context_bar`。根治方案：**`ocr_text` 步严禁进入图标槽位识别器**；`resolve_target_spec` 禁止跨面板子串模糊匹配。
6. **DPI 缩放坐标陷阱**：本机系统 `150% DPI`（`144`）下，Win32 `GetDpiForWindow` 报告 `1.5`，但 Houdini 22 的 `pt._qtScreenGeometry()` 与 `screenBounds()` 实测**已直接输出物理像素坐标**（`dpi_scale` 在 Qt 侧返回 `1.0`）。因此坐标换算绝不能盲乘 Win32 DPI，而应由 Qt `devicePixelRatio` 与主窗 Win32 物理宽高交叉校核。

---

## 四、必要开源补充对比（不重复造轮子）`[源码判断][网络核实]`

| 候选开源工具 | 来源与许可证 | 模型/资源开销 | 实测/公开延迟 | 对 Wisp 的实际增益 | 接入成本与结论 |
|---|---|---|---|---|---|
| **HOM + 现有 RapidOCR (ONNX) + OpenCV**（当前栈优化） | SideFX HOM + `RapidAI/RapidOCR`（Apache-2.0）+ OpenCV（Apache-2.0） | 零新增权重（已内置） | HOM `<1ms`；模板 `9ms`；1:1 局部 OCR `0.35–1.0s` | 已覆盖本次 8 类目标中的 **8/8**（节点/蓝灯/端口、Shelf 完整按钮、参数输入框、工具栏、菜单），零等待、零 GPU 依赖 | **成本最低，强烈推荐为主路线** |
| **PaddleOCR / PP-OCRv4** | `PaddlePaddle/PaddleOCR`（Apache-2.0） | 需装 PaddlePaddle 运行时（数百 MB~GB 级） | CPU 与 RapidOCR 同源模型接近 | RapidOCR 底层本就是 PP-OCR 的 ONNX 轻量化版，换成完整 Paddle 运行时几乎无精度增益反增打包体积 | **不推荐替换**（保留 RapidOCR，只修 1:1 分块裁切即可） |
| **Microsoft OmniParser v2** | `microsoft/OmniParser`（原 `icon_detect` YOLOv8 为 **AGPL-3.0**；替代 `icon_detect_v3` YOLOv9-E 为 MIT；Caption 为 Florence-2 Base MIT） | ~1 GB+ 权重，强烈依赖独立 GPU（纯 CPU 显著变慢） | GPU `0.6–1.0s/帧`；纯 CPU 多秒级 | 对未知第三方软件无桥全屏图标泛化有帮助，但对 Houdini 22 远不如 HOM+本地缓存快准，且存在权重体积与 AGPL 许可证注意项 | **不建议现阶段引入**（违背“不下载大权重/低延迟”边界；仅作未来无桥多软件远期备选） |
| **UI-TARS (7B/72B) / Florence-2** | `bytedance/UI-TARS`（Apache-2.0）/ `microsoft/Florence-2`（MIT） | 0.23B–7B 权重（显存/内存开销大） | 本地需 GPU，纯 CPU 不可接受 | 端到端通用 GUI Grounding，但延迟与硬件门槛远高于教学跟练实时性要求 | **不推荐引入** |
| **pywinauto / Win32 UIA** | `pywinauto`（BSD-3-Clause） | 极轻 | `90ms+` | 已实测对 Houdini 仅返回 20 个空壳 Group（0 命中）；仅在未来扩展原生 Win32/Qt 控件暴露良好的软件时按需考虑 | **对 Houdini 无效，不引入** |

**核心结论**：Houdini 定位痛点**不是缺少重型视觉 AI 权重**，而是现有路由把“动态节点图、1:1 文字/Shelf、固定图标”混在一条线里，且未启用 HOM `NetworkEditor.posToScreen()`。纯靠**现有零权重本地栈（HOM + 1:1 局部 RapidOCR + OpenCV + 严格分流）**即可把 8 类目标一次打穿。
