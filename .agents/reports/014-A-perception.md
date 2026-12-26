# 014-A 分册 3 · 查错漏（事件监听 vs 轻量轮询、7 类缺陷复现与接力边界）

> **实验基线 `[实测]`**：隔离桌面 `houdini.exe` `22.0.368` + 干净 `origin/main`（`2d4d0de`）只读桥（端口 `18771`）、`core/step_checker.py`、`overlay/hotkeys.py`、`overlay/locator.py`。

---

## 一、事件监听 vs 轻量轮询实测对比 `[实测]`

### 1. HOM 原生事件回调实测（8 类高频教学行为）

在隔离场景 `/obj/sphere_object1` 注册 `node.addEventCallback`（父容器监听 `ChildCreated`/`ChildDeleted`/`ChildSelectionChanged`，子节点监听 `ParmTupleChanged`/`InputRewired`/`FlagChanged`）实测：

| 操作行为 | 实测触发的事件类型 | 触发延迟（ms） | 是否漏报 / 盲区 |
|---|---|---:|---|
| 1. 创建节点（`createNode`） | `ChildCreated` | **`0.412 ms`** | 无漏报（需给新节点动态补挂子节点回调） |
| 2. 删除节点（`destroy`） | `FlagChanged` → `ChildSelectionChanged` → `ChildDeleted` | **`0.109–6.106 ms`** | 无漏报 |
| 3. 选中节点（`setSelected`） | `ChildSelectionChanged` | **`0.111–0.131 ms`** | 仅限已监听容器内；跨网络需用全局 `hou.ui.addSelectionCallback`（已验证 API 存在） |
| 4. 进入/退出容器（`net_pane.setPwd`） | 仅间接触发 `ChildSelectionChanged`（`10.3 / 130.4 ms`） | `10.3–130.4 ms` | **存在盲区**：无专属 `PwdChanged` 节点事件！若进入空容器（如新建空 `geo`）可能不触发选区变更 |
| 5. 连线 / 改线（`setInput`） | `InputRewired` | **`0.195 ms`** | 无漏报 |
| 6. 参数修改（`parm.set`） | `ParmTupleChanged` | **`0.109 ms`** | 拖拽滑块时会高频触发，必须做节流/防抖（如合并为递增 `revision` 序号） |
| 7. 蓝灯切换（`setDisplayFlag`） | `FlagChanged` | **`0.037 ms`** | 无漏报 |
| 8. 面板焦点与快捷键结果 | 无 `NodeEventType` | N/A | **纯节点事件完全盲区**：鼠标所在面板、当前 `SceneViewer.currentState()` 切换、视口视角旋转均不在节点事件内 |

### 2. 外部轻量 HTTP 轮询实测（20 轮连续采样）

| 指标 | `POST /snapshot`（`max_nodes=40`） | `POST /ui_anchors`（`max_panes=16`） | 说明 |
|---|---:|---:|---|
| **P50 延迟** | **`55.23 ms`** | **`53.38 ms`** | 主要耗时在 `hdefereval` 主线程排程与 HTTP 往返 |
| **P95 / Max 延迟** | `79.37 ms` / `79.37 ms` | `54.55 ms` / `~55 ms` | 稳定无毛刺 |
| **Houdini CPU 增量** | 20 轮全量双采样累计仅 **`+0.328 s`** CPU 时间 | 同左 | 折算 `0.8–1.0 s` 周期轮询，CPU 占比 **`< 1.5%`** |
| **Houdini 内存变化** | `2264.0 MB → 2133.7 MB`（无泄漏增长） | 同左 | 零内存膨胀 |
| **瞬态漏报窗口** | 若用户 `<0.8s` 内连续建删/误触快捷键，纯轮询看不到中间态 | 同左 | 需结合热键监听或事件序号弥补 |

### 3. 推荐混合架构结论 `[源码判断][实测]`
- **最佳性价比方案 =「桥内轻量事件计数器 + 外部 `0.8s` 极轻心跳（按变化拉全量）」**：
  - 桥内通过 `hou.ui.addSelectionCallback` + 当前容器 `addEventCallback` 仅在内存中递增单调整型 `scene_rev`（亚毫秒、零 IO、不阻塞 Houdini 主线程）；
  - Wisp 外部每 `0.8s` 请求一个极轻端点（如 `/heartbeat`，仅返回 `scene_rev`、`pwd`、`selected_paths`、`viewer_state`），**只有当 `scene_rev` / `pwd` / `selected_paths` 发生变化时**，才按需拉取 `/snapshot` 执行 `check_step` 或触发参数面板自动重扫！
  - 既彻底消除空转全量序列化开销，又补齐 `pwd` 进出空容器与 `SceneViewer` 状态盲区。

---

## 二、7 类已知缺陷逐一实机复现 `[实测]`

| # | 缺陷名称 | 复现步骤（干净基线 `2d4d0de`） | 实测结果 | 根因定位 `[源码判断]` |
|---|---|---|---|---|
| **1** | **空证据判过** | 用未手修 `#23`（`expected_state` 错把节点实例名 `sphere_object1` 写入 `node_type`）对当前场景调用 `check_step(step23, before=snap, after=snap)` | **`status="matched"`，`headline="这一步已正确完成！"`，`passed_items=[]`，`issues=[]`**（100% 复现放水！） | `step_checker.py` 默认“无 `issues` 即判 `matched`”，且对 `adjustable` 未命中节点静默跳过，未校验 `len(passed_items) > 0` |
| **2** | **只按 `G` 触发 `Space+G`** | 对 `overlay/hotkeys.py` 传入 `"Space+G"` 并仅模拟按下 `G`（`vk=0x47`，未按 `Space`） | `parse_hotkey_combo("Space+G")` 返回 **`([], "g")`**，单按 `G` 即触发 `fired_on_g_alone=True`（100% 复现！） | `parse_hotkey_combo` 把 `space` 归入普通主键 `_KEY_ALIASES` 而非可组合修饰键，遍历到 `g` 时直接覆盖了 `main_key="space"`；同时 `_normalize_pynput_key` 漏了小键盘 `0x60–0x69` |
| **3** | **错面板按热键误触发** | 保持 Houdini 前台，用 `SetCursorPos` 将光标移入右上角 `Parameters` 面板中心，调用 `is_target_window_foreground(profile)` | 返回 **`True`**，且 `hotkeys.py` 中 `panel_hit_test_exists=False`（100% 复现！） | 仅检测前台窗口标题，未结合 `GetCursorPos` + 桥接各面板矩形（`scene_viewer` / `network_editor` / `parm`）做面板归属校验 |
| **4** | **漏接连线** | 断开 `sphere1 → color1` 连线后检查 `#29`；重连后再检查 | 断开时检出 **`warning_or_error` + `disconnected`**（精确报 `color 输入口 0 未连线`）；重连后 **`matched`** | **附加发现**：`xform` 节点报错消息因含特定模式被 `_sanitize_text` 误判为代码替换成 `<omitted_expression_or_code>`，应放宽对 Houdini 标准错误句的误杀 |
| **5** | **错数值** | 将 `transform1.sy` 改为 `0.4`（预期 `0.3`）检查 `#34`；改回 `0.3` 后再查 | 错值时准确报 **`missing_param`**（预期 `[1, 0.3, 1]`，实际 `[1.0, 0.4, 1.0]` 第 2 分量不匹配）；改回后 **`matched`** | 核验准确；分类标签建议细分为 `value_mismatch`（与“缺参”区分）且前端只给一句直白对比 `Scale Y：0.4 → 0.3` |
| **6** | **断桥** | 指向未监听端口 `18799`（超时 `1.5s`）调用 `HoudiniMcpClient.get_step_snapshot()` 并核验 `#34` | 耗时 `2288.5 ms`，返回 `ok=False`、`status="inconclusive"`、`category="bridge_unavailable"`（`error_kind="read_failed"`） | 断桥不放水表现正确；但端口完全未监听（TCP Refused）仍拖满 `1.5s` MCP 超时才失败，可加快速健康探针缩短反馈耗时，且错误归类应区分 `not_connected` vs `read_failed` |
| **7** | **切节点后不刷新** | 选中 `transform1` 时对 `Parameters` 面板 OCR 搜 `#35 Color`；再切选 `color1` 后重搜 | `transform1` 上 `hit=False`（`725.6 ms`）；切 `color1` 后立即 **`hit=True, score=1.0`**（`359.3 ms`，`[1900,455,1957,484]`）；但 `runner.py` 无选中变化自动重扫机制（`False`） | 切步瞬间抢跑 OCR 锁死报不可见后，从未监听 `selected_nodes` 变更自动重扫与清除旧报错 |

---

## 三、三态判定规范与「自动接力 vs 手动确认」边界 `[源码判断][实测]`

按任务单要求并结合 Magpie Flash 反例矩阵归类，严格划分三种核验状态：

| 判定状态 | 成立条件（必须有明确证据） | 前端表现与允许动作 |
|---|---|---|
| **1. 可确认完成（`confirmed_done`）** | `bridge_ok=True` **且** `len(passed_items) > 0` **且** `issues == []`（所有 `required` 节点、连线、蓝灯、参数、容器 `pwd` 全命中）；或单次快捷键在**正确面板内**命中完整组合键（如 `Space+G`） | 允许自动打绿勾、收起旧高亮/键帽，并**自动接力**亮出步内下一个微目标（或进入下一步） |
| **2. 确有偏差（`confirmed_deviation`）** | `bridge_ok=True` 且检出明确 `disconnected` / `wrong_connection` / `value_mismatch` / `display_flag` / `warning_or_error` | **禁止自动放行**；默认极简一句对比（如 `Scale Y：0.4 → 0.3`）并自动高亮需修正的目标，改对后由轮询 1 秒内自动转绿 |
| **3. 无法确认（`inconclusive`）** | ① 步骤无结构化 `expected_state`；② `passed_items=[]` 且 `issues=[]`（**硬禁再判 `matched`！**）；③ 断桥/超时；④ 视口视角旋转、纯审美/概念观察类步骤 | **严禁强行判过或判错**；直接显示「我已练完 · 下一步」手动确认按钮，避免催促按 `Alt+K` |

### 自动接力 vs 必须手动确认清单

- **可安全自动接力（低误判、强确定性）**：
  1. 节点创建 / 删除（`ChildCreated` / `ChildDeleted`）；
  2. 双击进入或按 `U` 退出容器（`NetworkEditor.pwd()` 变更）；
  3. 选中目标节点（自动触发参数面板重扫与高亮目标参数，根治 `#35/#36/#39`）；
  4. 节点端口连线达标（`InputRewired` + 拓扑匹配）；
  5. 蓝灯切换到目标节点（`FlagChanged` + `isDisplayFlagSet`）；
  6. 必要参数数值进入允许容差（`ParmTupleChanged` + 逐分量比对）；
  7. 单次快捷键在**鼠标落入目标面板内**准确按下（如 `#24 Ctrl+Z` 按完立刻闪勾收起大键帽防误连按；`#19` `1–5` 含小键盘逐键打勾）。
- **必须手动确认（不可靠或无客观判据）**：
  1. 视口视角拖拽/居中/审美微调（如鼠标旋转视角、自由拖球体位置后观察）；
  2. 未连只读桥时的所有节点/参数类步骤；
  3. 仅靠单次 OCR 视觉猜测而无只读桥确认的菜单/弹窗操作；
  4. 存在合理自由调节偏差（`reasonable_deviation`）时，由用户决定保留自己手感还是继续微调。
