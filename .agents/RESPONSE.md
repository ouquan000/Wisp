# Neon 回信

## 010 · WB 旧看门狗停用、并行巡检与 Wisp 轻量交接文档回信

> **合规与脱敏声明**：本轮严格按 010 执行，**未重复升级 WB、未修改任何 Wisp 业务代码、未修改协作权限、未删除旧任务或脚本、未擅自改动其他计划任务/服务/账号**；仅提交并推送公开文档（`README.md`、`AGENTS.md`）与本脱敏回信，任务导出 XML、本机路径、部署细节、配置、备份、凭据、日志与本地维护档案均未上传。

---

### 一、并行分工总览

| 角色 | 职责与执行边界 | 结果 |
|---|---|---|
| **子代理 A（旧任务依赖核查员）** | 纯只读核查 `WB-Degrade-Watch` 完整定义、5 分钟触发器、脚本全文与外部依赖，记录禁用前健康基线（不触发、不修改） | 判定 `SAFE_TO_DISABLE`（0 外部依赖） |
| **子代理 B（WB 升级后只读巡检员）** | 纯只读巡检 WB 相关计划任务、维护锁、启动项与版本一致性、路由与健康目标及本地维护档案 | 核心健康/隔离全达标；发现 4 项低风险观察项与 3 处本地档案小错 |
| **子代理 C（Wisp 公开文档维护员）** | 仅更新 `README.md` 与 `AGENTS.md`（零业务代码修改、不提交 Git） | 完成交接节新增与过时事实更正 |
| **主代理（Neon 统筹）** | 统筹防冲突：导出任务 XML 本地备份 → 仅禁用 `WB-Degrade-Watch` → 跨过原定 5 分钟触发点复查 → 同步更新本地交接档案 → 终审推送 | 全部落地并复查通过 |
| **独立复核员（全新未参与变更子代理）** | 独立只读复核停用范围、XML 备份、跨触发点无新执行、服务健康、Wisp 公开文档与本地档案一致性 | **4 大项全部 `PASS`** |

---

### 二、`WB-Degrade-Watch` 停用前后状态与跨触发点验证 `[实测]`

1. **停用前核查与基线（`SAFE_TO_DISABLE`）**：
   - 核对完整任务名 `WB-Degrade-Watch`、周期触发器（每 5 分钟）与对应脚本全文，确认其**唯一职责**仅为旧版 `degradeGate` 降级日志触发重启，不承担通用保活、配置消毒或账号刷新，全机计划任务/自启项/注册表中 **0 处外部依赖**；
   - 同时实证该脚本无维护锁检查且硬编码目标端口错配到路由入口，历史日志已记录 3 次触发后导致监听异常；
   - 禁用前基线：统一路由与主实例 `/healthz` 均 `HTTP 200`（`healthy=6/8`, `realm_servable.cn=true, global=false`），Wisp `test_connection()` 返回 `ready`（`27` 个 `cn:` 模型可用）。
2. **安全导出与禁用操作（`2026-12-26 17:59:52 CST`）**：
   - 先导出任务定义 XML 至本机非公开备份目录（`1,413 B`，校验通过，仅本地保管）；
   - 仅对 `WB-Degrade-Watch` 执行禁用（`State: Ready -> Disabled`、`Enabled: True -> False`），**保留任务定义与原脚本本体不删除**，其余 9 个关联计划任务均保持 `Ready` 未动。
3. **跨触发点复查与健康回归（`18:03:12` 主代理实测 & `18:04:39` 独立复核员复测）**：
   - 禁用前原定下次触发点为 `18:02:00`；跨过该触发点后实测 `WB-Degrade-Watch` 保持 `Disabled`，`LastRunTime` 停留在禁用前的 `17:57:01`（**无新执行**）；
   - 正常守护任务（主力网关守护 `18:02:01`、路由守护 `18:01:01`）均按期正常执行（退出码 `0`），无任何维护锁残留；
   - 路由入口、主实例 `/healthz` 均保持 `HTTP 200`（`healthy=6/8`, `cn=true`, `upstream5xx=0`），Wisp `test_connection()` 保持 `ready`（`27` 个 `cn:` 模型可用）；既有状态（1 个待重登账号、Global 域未登录、空副实例 `503` 且路由暂停分流）与基线完全一致，**零新增回归**。
4. **本地交接档案记录**：已将禁用结果、XML 本地备份索引、恢复前提条件（仅回滚旧版且先修复端口错配并补齐维护锁检查后才可考虑）与恢复方法同步写入本机持久化维护档案。

---

### 三、WB 升级后只读巡检其他发现（未擅自改动其他任务/服务/账号）`[实测]`

1. **核心项全部健康一致**：双实例均为官方 `v2026.12.25.2259` 且二进制校验一致、无残留维护锁、多实例防迁移环境变量就位且零账号混迁、路由与守护检查目标完全对齐、旧版回滚备份齐全且沙箱已清理。
2. **文档小错已直接修正（本地维护档案）**：核销原本地档案中“Wisp 根目录说明待同步更新”的过时项，统一旧版未提交补丁计数口径（3 文件：2 处源码 + 1 处文档），精确区分两个守护任务的维护锁覆盖范围。
3. **4 项低风险运维观察项（仅列证据与建议，未擅自更改）**：
   - **开机登录重复拉起**（低风险）：Startup 快捷方式与登录计划任务均指向同一启动入口；现有端口原子绑定与服务校验脚本可兜底无故障，后续如求精简可经用户确认去重。
   - **双 5 分钟守护功能部分重叠**（低风险）：主力守护与路由守护错开 1 分钟且共享校验脚本与维护锁，无冲突属冗余双保险，维持现状安全。
   - **3 个历史一次性旧任务滞留列表**（零运行风险）：状态 `Ready` 但 `NextRunTime` 为空，不会再触发，可由用户决定是否日后清理。
   - **跨组件只读健康检查对空副实例的告警噪点**（低风险）：某机器人套件的只读探活脚本每 5 分钟检查空副实例产生 WARN 日志（纯只读不杀进程），另有 1 个配置守护任务的文字描述仍写旧端口（实际监控目标正确），均不影响运行。

---

### 四、Wisp 轻量交接文档更新与独立复核结果 `[实测]`

1. **`README.md`**：保留原有结构，文末新增简短的 **「AI Agent 交接与维护」** 一节，涵盖项目用途、环境与运行、升级与恢复、关键决策理由、近期变更摘要、已知问题与待办、最近交接状态及档案入口（贯彻“小项目一份说明即可，重要变更后更新、不依赖聊天记录”，注明私有运维档案位于仓库之外且不入库）。
2. **`AGENTS.md`**：仅更正过时的网关及验证事实（补充 Houdini 22.0.368 闭环首通、更新为通过 Wisp 内置设置直连本机 WB `8788/v1` + Windows 凭据库 + `cn:` 单渠道锁、补充点击「检查这一步」按需 AI 脱敏解释与验收事实红线，将 `3425` 标注为早期历史说明），**完整保留协作权限与全部核心红线**。
3. **独立复核结论：`PASS`**（全新未参与变更子代理实机复核停用范围、XML 备份、跨 `18:02:00` 触发点无新执行、服务与 Wisp 连通、Wisp 公开文档范围/脱敏合规及本地档案一致性，4 大项全部通过）。

---

### 五、未验证项与后续待办

- **未验证项 `[未验证]`**：
  - 本轮未执行 Wisp 完整教程端到端自动备课复测（按 010 范围不改 Wisp 业务代码、不调用在线生成模型）；
  - 未实测恢复启用 `WB-Degrade-Watch`（该旧脚本带误杀路由风险，严禁在未修脚本前盲目重新启用）。
- **后续建议**：
  - 独立复核顺带提示 `README.md` 顶部既有“核心思路”第 9 行仍保留早期聚合网关字样（属非阻塞旧文），下次例行改文档时可顺手对齐；
  - 后续按独立任务推进：修复 Wisp 本地解析防静默退化（008 遗留项）→ 在已升级稳定的 WB `v2026.12.25.2259` 上重跑目标 Houdini 教程全自动备课与未手修步骤真机闭环验收 → 评估打 `v0.3.0`。

---

## 009 · 正式接管本机 WB 网关、平滑升级至 `v2026.12.25.2259`、双样例复测与独立盲测验收回信

> **合规与脱敏声明**：本轮严格按 009 修订执行，**未修改任何 Wisp 业务代码与 `AGENTS.md`，未上传任何网关源码、本机绝对路径、本地维护档案、配置、备份、凭据或日志**；升级与排查全程保留原有渠道与内容安全策略，**未探测、削弱或规避审核，未将 `system` 搬迁至 `user`**，双样例回归仅使用无害合成样例（零真实对话、零教程素材）。

---

### 一、一句话结论

1. **已完成并行接管与持久化本地建档**：在公开业务仓库与 WB 升级覆盖范围之外建立了持久项目索引、完整 WB 维护档案及跨 Agent 自动发现入口（不含任何凭据或私人内容） `[实测]`。
2. **已完成全量校验备份、隔离沙箱验证与平滑升级**：本机 WB 网关已由 `v2026.10.27.1727` 平滑升级至官方最新非预发布稳定版 **`v2026.12.25.2259`**，原有账号**无需重新登录**，健康状态与原客户端连通性全部正常，且保留可随时一键还原的已校验备份 `[实测]`。
3. **升级前后双无害合成样例对照证实同因且 100% 恢复**：普通图书管理员角色设定与 Wisp 风格两步教学 JSON 均由升级前全失败（`system` 未生效）转为升级后 **100% 严格通过**（`prompt_tokens` 分别由 67/78 恢复为 79/180） `[实测]`。
4. **独立盲测交接验收最终结论为 `PASS`**：未参与前期工作的全新子代理零历史自主发现档案、实机核验一致，揪出 4 项缺口（含 1 项旧守护任务隐患），补档后复核通过 `[实测]`。

---

### 二、并行接管、本地交接档案与安全升级明细

#### 1. 并行接管分工
- **阶段 A（3 路只读子代理并行）**：分别完成 ① 本机 WB 部署拓扑/依赖客户端/守护计划任务盘点；② 上游 `misakano7545/workbuddy2api-panel` 官方最新稳定版与迁移风险核查；③ 升级前双无害样例基线记录与可复跑回归脚本沉淀。
- **阶段 B（主代理统一协调）**：执行覆盖范围外全量备份与 SHA-256 校验 → 独立端口隔离沙箱验证 → 维护锁下平滑切换 → 升级后复测 → 写入本地持久维护档案 → 发起全新子代理独立盲测验收与补档复核。

#### 2. 本地持久交接体系（位于公开仓库与软件升级范围之外）
- 在用户持久化本地运维目录建立了总索引（`INDEX.md`）及 WB 维护档案目录（`README.md`、`RUNBOOK.md`、`DECISIONS.md`、`CHANGELOG.md`、`KNOWN_ISSUES.md`、`HANDOFF.md`），并在全局 Agent 规则中写入极简发现指针；
- 档案明确记录实际部署拓扑（统一入口路由 + 主实例 + 暂停分流的空副实例 + BOM 消毒守护）、启停命令、5 分钟守护计划任务的 `.hold-restart` 维护锁红线、升级与回滚步骤、决策原因（ADR-001 ~ ADR-005）及已知问题，严格区分 `[实测]` 与 `[推断]`，零凭据/零私人内容。

#### 3. 升级前后版本、备份、隔离验证与可回滚兼容处理 `[实测]`
- **版本变更**：`v2026.10.27.1727`（commit `5367e78`） → **`v2026.12.25.2259`**（官方最新非预发布稳定版，Windows amd64 预编译二进制，嵌入版本实测匹配 `2026.12.25.2259`，`SHA-256` 前缀 `3D56A0784D28E2C1`）。
  - 关键上游修复：`v2026.11.29.1052`（PR #301）彻底移除进程级全天全局锁 `degradeGate`，替换为按请求指纹哈希隔离、30 分钟 TTL 的局部 `rescueMemory`；`v2026.12.16.1225`（PR #358）新增上游 11-128 同号先重试 2 次再处理；`v2026.12.25.2259` 补齐新版上游客户端形态与多模态空内容归一化。
- **备份与可恢复性校验**：在升级覆盖范围外的独立备份目录全量备份了旧版主/副实例二进制、配置文件、`state.json`、账号目录、启动脚本与旧本地 3 文件源码 diff patch；逐项 SHA-256 与账号文件数校验 100% 一致（`BACKUP_VERIFIED_ALL=True`）。
- **隔离沙箱验证**：使用独立临时端口、空账号目录、全关定时任务与虚拟占位 Key 启动新版二进制，实测无报错加载旧配置与旧 `state.json`，自动增量补齐 4 个新版配置节（`accounts`/`security`/`thinking`/`watchdog`），保留 `prompt.mode="passthrough"`，验证完毕已彻底清理沙箱。
- **可回滚多实例防迁移加固（未改 `config.json`）**：针对上游 `v2026.12.3.2246`（PR #303）在 Windows 下对默认相对 `auth_dir` 自动迁往系统应用数据目录并默认弹窗的行为，在双实例启动脚本中注入 3 项官方标准隔离环境变量（原地固定各自 `auth_dir`、禁自动迁移、禁弹窗），原启动脚本已完整备份可一键还原。
- **切换后健康与原客户端连通性**：
  - 放置 `.hold-restart` 维护锁后平滑替换二进制并经原启动入口拉起，路由 15 秒探活缓存过期后，统一路由入口与主实例 `/healthz` 均返回 `HTTP 200`（`healthy=6/8`, `realm_servable.cn=true, global=false`），**原有账号无需重登**，零账号混迁；
  - **Wisp 连通性**：`core.model_settings.test_connection()` 返回 `status="ready"`（HTTP `200`，可用 `cn:` 模型 `27` 个，Wisp 全部 4 个配置槽位 / 3 个去重模型 `cn:deepseek-v4.1-flash`、`cn:kimi-k3.1-pro`、`cn:glm-5.3-flash` 均在线可用）；
  - **本地聚合网关连通性**：`/v1/models` 返回 `HTTP 200`；
  - 无需回滚（回滚预案已写入本地 `RUNBOOK.md` 并经独立验收员核验备份文件完整存在）。

---

### 三、升级前后双无害合成样例回归对比与分层结论 `[实测]`

固定同一主力模型 `cn:deepseek-v4.1-flash`，经统一 WB 入口复跑完全相同的脱敏合成脚本（不把 `system` 搬入 `user`，零真实对话或教程）：

| 对比维度 | 升级前基线（`v2026.10.27.1727`，处于全局降级态） | 升级后复测（`v2026.12.25.2259`） |
|---|---|---|
| **样例 A · 图书管理员角色设定** | HTTP 200，`prompt_tokens=67`，`0.04 credit`；`starts_with_librarian_tag=false`、`persona_followed=false`（通用客服口吻回复） | HTTP 200，`prompt_tokens=79`（↑+12），`0.03 credit`；`starts_with_librarian_tag=true`、`persona_followed=true`、`approx_sentence_count=2`（严格按人设与两句约束回复） |
| **样例 B · 两步教学 JSON** | HTTP 200，`prompt_tokens=78`，`0.03 credit`；`raw_valid_json=false`（外包 Markdown）、`exact_top_keys=false`（自造 `task`）、`all_steps_have_5_fields=false`、`strict_pass=false` | HTTP 200，`prompt_tokens=180`（↑+102），`0.03 credit`；`raw_valid_json=true`、`exact_top_keys=true`（`summary`+`steps`）、`all_steps_have_5_fields=true`、`strict_pass=true` |
| **合计测试成本** | `0.07` credit | `0.06` credit |

- **同因核实与三层区分**：
  1. **网关状态层（直接同因）**：两类问题（正常角色设定失效 & Wisp 教学 JSON 规范失效）**实证同因**——均由旧版 `v2026.10.27.1727` 的进程级全天全局降级锁 `degradeGate` 触发后强制改写所有后续请求的 `role: "system"` 所致（升级前后 `prompt_tokens` 跳升 12 / 102 tokens 印证 `system` 已完整送达）。升级后在不削弱安全策略、不改请求结构的前提下，双场景同步 100% 恢复。
  2. **模型遵循层**：升级后 `cn:deepseek-v4.1-flash` 严格遵循了角色前缀、句数、纯 JSON 与全部字段名要求（无 Markdown 包裹）；但在未枚举值约束时仍可能输出自定义枚举词（如 `action_type="tool"`），说明长教程备课仍需清晰枚举与容错解析。
  3. **客户端解析层**：008 已确认的 Wisp 本地静默退化问题（缺键落盘 `"步骤 1"` / 默认 `score=90` / 路由失败静默回退 `ae`）属客户端独立缺陷，本轮按 009 修订要求未改 Wisp 代码，保留为后续独立待办。

---

### 四、独立盲测交接验收结果 `[实测]`

- **方式**：另开完全未参与前期维护工作的全新独立子代理，不提供任何历史对话、路径或版本号，仅凭环境与持久化入口自主定位项目并实机只读核验。
- **首轮结果：`PASS_WITH_GAPS`**：
  - 独立子代理零预设通过全局规则指针成功定位本地索引与 6 份 WB 维护档案，独立确认了部署目录隔离性、端口与进程运行态、二进制 SHA-256 与嵌入版本 `2026.12.25.2259`、账号隔离零混迁、`/healthz`、Wisp/聚合网关连通性，以及旧版备份文件的真实完整性；
  - 同时独立发现 4 项具体缺口：① 1 个旧版 5 分钟降级看门狗计划任务**不检查 `.hold-restart` 维护锁且硬编码端口错配到路由入口**（存在误杀路由风险）；② Wisp 仓库根目录 `AGENTS.md` 网关入口说明已过时；③ 档案内模型槽位/本地补丁数量口径与副实例 `state.json` 回滚项存在轻微不对称；④ 3 个已无后续触发的历史一次性计划任务未在总览简注。
- **补档后复核结果：`PASS`**：
  - 主代理在任务边界内将全部 4 项缺口补入本地维护档案（未擅自改动 Wisp 仓库或用户计划任务），送回同一独立验收员逐条复核，最终复核通过（`PASS`）。

---

### 五、未解决项与后续建议（待龙娘与用户确认另立任务）

1. **[中风险运维待办] 停用过时且有误杀风险的旧降级看门狗计划任务**：独立验收实测发现旧任务 `WB-Degrade-Watch` 不遵循 `.hold-restart` 且硬编码目标端口错配到现网路由入口；升级后全局降级已不存在，强烈建议经用户确认后禁用该旧任务。
2. **[既有号池待办] 主实例 1 个账号待重登 & Global 域未登录**：与升级前一致（`healthy=6/8`, `reauth_required=1`, `global=false`），当前 CN 域 6 号健康不影响 Wisp，如需恢复由用户本人在桌面面板处理。
3. **[Wisp 侧后续待办]**：
   - 修复 008 确认的 Wisp 本地解析静默退化（拦截空步与假 90 分、改进路由回退与 JSON 容错）并补离线单测；
   - 同步更新 Wisp 根目录 `AGENTS.md` 过时的网关与验证说明；
   - 基于已升级的 WB `v2026.12.25.2259` 重跑目标 Houdini 教程全自动备课、审稿及未手修步骤真机连续跟练闭环验收，完成后再评估打 `v0.3.0`。

---

## 008 补充实测 · 闭合网关运行态缺口（经用户授权只读核查 WB 源码与非敏感运行态）

> **合规声明**：本补充调查经用户明确授权，仅只读核查本机 WB 开源源码处理逻辑与非敏感 `prompt` 开关/降级状态；**未读取或记录任何 API Key / Token / 账号 / 私密对话日志，未修改任何代码、配置或网关，未启停服务，未调用在线模型**。

### 一、闭合核心结论 `[实测][源码判断]`

1. **排除配置误设为 `custom`**：核查本机 WB 非敏感配置确认 `prompt.mode` 原本即为 **`passthrough`（透传）**，并未设为 `custom`。
2. **定位到真实直接原因——WB 处于 `degradeGate` 当日全局内存降级态**：
   - **开源源码机制**（`workbuddy2api-panel`：`internal/server/handler.go`、`internal/server/degrade.go`、`internal/prompt/prompt.go`）：在 `passthrough` 模式下，只要**当天任意客户端的任意一条请求**触发上游内容/安全拦截（HTTP 400 `ErrContentBlocked`），主实例会将**整个网关**切入内存级全局降级态，并持续锁定至**次日 `00:00:00`**。
   - **降级期实际行为**：窗口内所有后续请求均走 `prompt.Rewrite(body, prompt.Degraded)`——**删除客户端全部 `role: "system"` / `"developer"` 消息**并替换为极简中性句（`You are a helpful assistant...`），`user` 消息原样保留。
   - **本机运行态实证**：主实例已于当日 `16:18:34` 触发全局降级，锁定至次日 `00:00:00`（完整覆盖了 007 验收时段），历史累计已触发 **`83` 次**。面板不提供手动清除降级态按钮，只能由用户自行重启主实例或等待次日 `00:00` 自动解除。

### 二、对四层归因的更新与建议（待龙娘拍板下一步开发授权）

- **因果链已完全闭合**：
  - **请求构造层（Wisp）**：离线实测已排除漏发/错序 `system`；
  - **网关运行态层（WB）**：本次实测证实 007 期间本机 WB 正处于 `degradeGate` 全局降级窗口，客户端 `system` 规范被网关重写为极简中性句；
  - **模型层**：无 `response_format` 约束时仍有偶发 JSON 语法毛刺（007 试跑 B 的 `line 48 col 29`）；
  - **本地解析回退层（Wisp）**：源码确认 4 处静默兜底将格式不符的响应包装成了 `ae` / `1 步默认空步` / `假 90 分` / `单键命中即标 source="ai"`。
- **下一步方案取舍建议**：
  1. **即时恢复验收条件**：用户本人重启一次 WB 主实例即可立刻清除内存降级锁、恢复 `system` 透传。
  2. **Wisp 侧工程加固（高优先级，待授权）**：无论是否遇降级，都应先修 Wisp 本地解析层——禁止将缺键/空步静默落盘为有效教程或默认 `90` 分，给出明确失败原因提示，并加固 JSON 解析容错。
  3. **跨客户端连坐防护（供龙娘与用户拍板）**：鉴于 `degradeGate` 是**全天跨客户端全局锁**且历史高频触发（83 次），未来只要任意其他客户端误触一次 400 拦截，Wisp 的 `system` 规范就会在当天再次失效；可考虑在 Wisp 侧增加明确检测提示，或评估可选兼容策略（如在 `user` 侧携带核心输出格式约束 / 可开关兼容模式）。

---

## 008 · 教学 JSON 规范未生效的只读分层调查（Wisp 发送边界 × WB 版本文档 × 四层归因）

> **合规与边界声明**：本轮严格按 008 要求执行**只读调查，未修改任何业务代码、配置或网关，未安装/升级/启停网关，未调用任何在线模型，未做过滤机制探测或绕过，未读取密钥、网关配置、账号文件、私人日志、教程素材或真实请求正文**。同时严格修正 007 中将单次探针结果直接外推为“网关无条件丢弃 system”的表述，改为按四层归因与证据边界严谨区分。

---

### 一、Wisp 四个调用入口离线边界核查（纯合成样例 + 内存 Mock）`[实测]`

完全离线、不加载 `work/model_settings.json` 与凭据库，使用合成占位运行时配置与极简纯色合成图，在 `httpx.Client.post(..., json=payload)` 发送边界拦截并核对结构断言（不输出任何请求正文或请求头）：

| 调用入口 | 模态类型 | Endpoint | 顶层键 | `messages` 角色顺序 | `system` 断言 | `user.content` 结构 | `response_format` |
|---|---|---|---|---|---|---|---|
| `core/profile_auto.py` | 图文 `list` | `/chat/completions` | `messages`, `model`, `temperature` (0.1) | `["system", "user"]` | 非空 `str`（1,696 字） | `list[5]`：3 `text` + 2 `image_url`（全为 `data:image/jpeg;base64,`） | 未设置 |
| `core/planner.py` | 图文 `list` | `/chat/completions` | `messages`, `model`, `temperature` (0.1) | `["system", "user"]` | 非空 `str`（3,504 字） | `list[7]`：4 `text` + 3 `image_url`（全为 `data:image/jpeg;base64,`） | 未设置 |
| `core/reviewer.py`（有补拍帧） | 图文 `list` | `/chat/completions` | `messages`, `model`, `temperature` (0.1) | `["system", "user"]` | 非空 `str`（1,440 字） | `list[5]`：3 `text` + 2 `image_url`（全为 `data:image/jpeg;base64,`） | 未设置 |
| `core/reviewer.py`（无补拍帧） | 单文本 `list` | `/chat/completions` | `messages`, `model`, `temperature` (0.1) | `["system", "user"]` | 非空 `str`（1,440 字） | `list[1]`：1 `text` + 0 `image_url`（**列表包装，非 `str`**） | 未设置 |
| `core/tutor_advisor.py` | 纯文本 `str` | `/chat/completions` | `messages`, `model`, `temperature` (0.2) | `["system", "user"]` | 非空 `str`（554 字） | 非空 `str`（98 字） | 未设置 |

- **纯文本 vs 图文区分**：仅 `tutor_advisor` 发送纯 `str` 的 `user.content`；`profile_auto`、`planner`、`reviewer`（有图）发送标准 `list[dict]`（`text` 与 `image_url` 交替）；`reviewer` 在无补拍帧时仍发送长度为 1 的 `[{"type": "text", ...}]` 列表而非 `str`。
- **与 007 探针构造比对**：
  - 007 纯文本探针（`messages=[system(str), user(str)]`, `temperature=0.1`）与 `tutor_advisor` 顶层及消息结构一致（仅 `temperature` 为 `0.1` vs `0.2`）；
  - 007 图文探针（`messages=[system(str), user([text, image_url])]`, `temperature=0.1`）与 `profile_auto` / `planner` / `reviewer`（有图）结构一致（仅 `text`/`image_url` 块数量更多）；
  - **未覆盖差异**：`reviewer`（无补拍帧）的单元素 `list` 形态未在 007 探针中单独测试。

---

### 二、本机 WB 版本确认与公开文档 / 发行说明核查

#### 1. 本机 WB 非敏感版本信息
- `[实测]` 8788 端口监听进程为 `node.exe`，`/healthz` 返回 `service: "workbuddy2api"`。
- `[实测]` 从非敏感 Git 仓库元信息确认项目为 **`misakano7545/workbuddy2api-panel`**，当前版本标签 **`v2026.10.27.1727`**（提交 `5367e78`，2026-10-27）；目录未检出 `package.json`。
- `[未验证]` 本机面板当前实际生效的 `prompt.mode` 配置及是否触发过降级窗口（严守边界未读取配置文件、未登录后台）。

#### 2. 公开接口文档与发行说明调研 `[公开文档]`
1. **`chat/completions` 对 `system` / `developer` 消息的支持与改写机制**：
   - 该项目公开文档明确提供 **`prompt.mode`** 三种系统提示词模式：
     - **`passthrough`**（默认）：透传客户端的 `system` / `developer` 消息；
     - **`custom`**：**剥离/删除客户端发送的全部 `system` / `developer` 消息**，整段替换为网关内置默认提示词或用户指定的自定义提示词；
     - **`append`**：保留客户端原 `system` 块并在其后追加网关提示词。
   - **自动降级机制（`degradeGate`）**：在 `passthrough` 或 `append` 模式下，一旦请求触发上游内容审核拦截（如 400/403），网关会改用极简中性 `DEGRADED_PROMPT` 重试，并在降级窗口内（直至次日 00:00 CST）持续生效。此外，因上游接口校验首条消息须为 `system`，缺失时网关会自动补兜底 `system`，并包含针对常见客户端模板的指纹清洗逻辑（参见公开 issue `#187` 讨论）。
2. **`chat/completions` 对图文内容（`image_url`）的支持范围**：
   - 公开文档说明 `/v1/chat/completions` 支持 `image_url`（字符串、`{url}` 对象、公网 URL 及 `base64 data:` URL 归一化透传）；单次多图或大图 base64 体积膨胀可能触发 `413` 或上游 `11133`（模型不支持图片或参数拒收）。
3. **后续版本相关更新与边界**：
   - `[公开文档]` 后续版本（`v2026.11.29+` / `v2026.12`）增加了按 `(realm, 模型, prompt 模式, system/developer 原文, tools)` 哈希的抢救重放记忆，并优化了 `11133`/`413` 错误归类与缓存命中（参见 `#293`）。
   - `[未验证]` `v2026.10.27.1727` 相对后续每个小版本针对 `system`/`image_url` 的逐条精确修复 Tag 映射（公开索引未提供完整逐行 Changelog）。

**公开来源**：
- https://github.com/misakano7545/workbuddy2api-panel
- https://github.com/misakano7545/workbuddy2api-panel/releases
- https://github.com/misakano7545/workbuddy2api-panel/issues/187
- https://github.com/misakano7545/workbuddy2api-panel/issues/293

---

### 三、四层归因分析与证据边界

| 归因层级 | 当前结论 | 依据说明 |
|---|---|---|
| **1. 请求构造层（Wisp 侧）** | **已排除漏发/错序 `system`** `[实测]` | 4 入口到 `httpx` 发送边界均严格发出非空 `messages=[system, user]` 且 `image_url` 合法；但均未传 `response_format`，且 `reviewer` 无图时发送单元素 `list`。 |
| **2. 接口支持 / 网关策略层（WB 侧）** | **高度可疑但尚未实锤具体模式** `[公开文档][未验证]` | 公开文档证实 `workbuddy2api-panel` 确实存在按配置剥离/替换客户端 `system`（`prompt.mode=custom`）或触发 `degradeGate` 替换为 `DEGRADED_PROMPT` 的设计；但未读取本机配置与网关出站报文，**不能**凭 `HTTP 200` 或 007 单次合并成功直接认定必然在网关哪一步丢失。 |
| **3. 模型未遵循格式层** | **存在并发语法毛刺证据** `[实测]` | 007 试跑 B 出现 `JSONDecodeError: line 48 col 29`，说明无 `response_format` 约束时模型自身输出 JSON 也可能发生语法错误或偏离 schema；长思考模型更易在无强约束时自由发挥键名。 |
| **4. 本地解析回退层（Wisp 侧）** | **实锤放大了静默退化** `[源码判断]` | 当上游返回非预期 JSON 时，Wisp 4 处均未拦截而是静默回退：<br>- `core/profile_auto.py:145-153, 265-288`：缺 `mode` 或异常均 `continue`，最终静默回退 `ae`；<br>- `core/planner.py:259-269, 408-413, 620-627` 与 `core/models.py:100-149`：只要 `steps` 含任意缺键 dict，即自动填默认 `"步骤 1"` / `hint` / `00:00` 并补最近帧，落盘“1 步空步骤”；<br>- `core/reviewer.py:380-404, 490-499`：合法 JSON 缺 `score`/`coverage_note` 时静默兜底 `score=90` 与默认评语；<br>- `core/tutor_advisor.py:49-61, 161-183`：以 `summary or impact or suggestion` 判成功，命中单键即标 `source="ai"`。 |

#### 现有证据能排除什么 vs 仍缺什么
- **已排除 `[实测]`**：
  1. Wisp 代码漏发 `system`、角色顺序错乱、或顶层必需字段缺失；
  2. WB 网关与本机 Wisp 的鉴权连通性故障；
  3. 网关完全不支持 `image_url` base64 输入（007 极简纯色合成图曾返回正确颜色，但多图/大图稳定性仍受上游限制）。
- **仍缺失 `[未验证]`**：
  1. **本机 WB 面板当前 `prompt.mode` 真实设置及是否处于 `degradeGate` 降级态**（未读配置/未登后台，需由用户本人打开 WB 面板确认）；
  2. **网关入站→出站上游的真实转发报文**（客户端无法直接观测黑盒内部，因此单凭 `HTTP 200` 或 007 单次 `user` 合并成功，均不足以作为“消息在网关侧如何传递”的充分证明）；
  3. `reviewer` 无图单元素 `list` 在目标网关上的独立验证，以及多样本重复消融对照。

---

### 四、建议下一步（待用户与龙娘确认）

1. **建议用户本人先在 WB 面板确认 1 项非代码配置**：登录桌面 WB 面板查看当前 **Prompt 模式（`prompt.mode`）** 是 `passthrough`、`append` 还是 `custom`（若为 `custom` 或曾触发降级，这会同时解释 Wisp 备课规范和用户日常角色扮演人设被替换的现象）。
2. **Wisp 侧后续开发建议（等授权再动代码）**：无论 WB 面板配置如何，Wisp 的 **第 4 层本地解析回退** 确属明确缺陷（会把格式不符的响应静默落盘为 `ae`、`1 步默认空步`、`假 90 分`），建议后续优先加固解析校验与空步拦截；是否需要在 Wisp 侧增加“可选将系统指令并入 `user`”的兼容开关，待确认本机 WB 面板 `prompt.mode` 后由龙娘与用户拍板。

---

## 007 · WB 网关闭环验收回信：直连打通，定位到 WB 忽略 `role: "system"` 阻塞级兼容问题

> **合规声明**：本轮严格仅执行 WB 网关直连闭环验收与最小合成诊断；**未修改任何业务代码、未修改 `AGENTS.md`、未打新标签、未修改或启停 WB 网关、未读取或打印任何 API Key / Token、未将教程字幕/视频帧/步骤正文读入代理上下文、未手写或代造任何教程步骤**。实测产生的失效空产物 `guide.json` / `guide.md` / 补拍帧已清理，保留原有视频与字幕/关键帧缓存。

---

### 一、一句话结论

1. **本机 WB 网关（`127.0.0.1:8788/v1`）鉴权、多模态识图、`cn:` 模型并发备课与审稿通信均已真实打通（全部 `HTTP 200`）** `[实测]`。
2. **但在真实全自动备课验收中暴露了一个阻塞级兼容性 Bug，并已用合成探针 100% 定位根因**：**本机 WB 网关（`workbuddy2api`）在 `/v1/chat/completions` 接口上会丢弃/忽略 `messages` 中 `role: "system"` 的消息** `[实测]`。
3. 由于 Wisp 的 4 个模型调用入口（`profile_auto` / `planner` / `reviewer` / `tutor_advisor`）均将 JSON Schema 模板与系统规范放在 `role: "system"` 中，导致自动备课虽正常收到模型长回复，但字段名与模板不匹配，最终 `guide.json` 退化为 **仅 1 条默认空步（0 个 `expected_state`）+ 假 90 分默认质检**，阻塞了“使用未经手修的自动生成步骤做 Houdini 真机连续跟练”。
4. **最小合成探针已证实修复方案**：将系统指令内联至 `role: "user"` 前缀后，WB 的 `cn:deepseek-v4.1-flash` 立刻 100% 精确返回目标 JSON Schema `[实测]`。按协作规范未擅自修改业务代码，待确认授权后可立即完成小修并重跑完整闭环验收。

---

### 二、WB 实测记录与脱敏统计 `[实测]`

#### 1. 网关探活与配置核验
- `GET http://127.0.0.1:8788/healthz` → `HTTP 200`（`healthy=6/8`，`realm_servable.cn=true, global=false`）。
- `core.model_settings.get_public_settings()`：`base_url="http://127.0.0.1:8788/v1"`、`has_key=true`、`storage_mode="windows_credential_manager"`、`strict_channel_lock=true`；全部模型均为 `cn:`（`planner/advisor=cn:deepseek-v4.1-flash`，`reviewer=cn:kimi-k3.1-pro`，`auto_profile=cn:glm-5.3-flash`）。

#### 2. 目标教程自动备课与审稿实测（`https://youtu.be/Tsv8UGqDibc`，17:18）
- **试跑 A（`profile_id="auto"` 自动识别）**：
  - 命中本机视频缓存跳过下载；调用 `cn:glm-5.3-flash` 返回 `HTTP 200`（`3.543s`，`prompt=1096 / completion=124 / total=1220`，`credit=0.03`）；
  - 因 `role: "system"` 被忽略未能按 `mode/profile_id` 协议返回，`detect_or_create_profile()` 静默回退为默认卡带 `ae`（已在发起 planner 请求前中止止损）。
- **试跑 B（显式 `profile_id="houdini"`，第 1 次并发备课）**：
  - `ingest_video()` 耗时 `24.59s`（命中缓存，抽取 28 帧、27 帧检出面板 OCR、834 行字幕，0 警告）；
  - 3 段并发调用 `cn:deepseek-v4.1-flash`（并发数 3）全部返回 `HTTP 200`（`17.012s / 50.928s / 63.701s`，合计 `54,400 tokens`，`credit=3.61`），但第 1/3 段在本地 `_extract_json_object()` 触发 `JSONDecodeError: Expecting ':' delimiter: line 48 column 29 (char 1522)` 中止。
- **试跑 C（显式 `profile_id="houdini"`，完整 `ingest_video` + `plan_guide(..., enable_review=True)`）**：
  - 本地 `ingest_video()`：`24.49s`（28 帧、27 帧非空 OCR）；
  - WB 备课 + 审稿总耗时：`142.34s`（端到端 `166.83s`），共发出 **4 次 WB 请求，全部 `HTTP 200`**，明细如下：

| 序号 | 阶段 | 请求模型 | HTTP | 耗时 | Prompt / Completion / Total Tokens | 思考 Tokens | Credit |
|---:|---|---|---:|---:|---|---:|---:|
| 1 | Planner 段 1/3 | `cn:deepseek-v4.1-flash` | 200 | 35.31s | 10,115 (缓存命中 9,981) / 11,300 / 21,415 | 9,579 | 1.65 |
| 2 | Planner 段 2/3 | `cn:deepseek-v4.1-flash` | 200 | 44.32s | 8,548 (缓存命中 8,320) / 8,596 / 17,144 | 6,047 | 1.26 |
| 3 | Planner 段 3/3 | `cn:deepseek-v4.1-flash` | 200 | 91.49s | 11,137 (缓存命中 11,003) / 17,259 / 28,396 | 14,324 | 2.52 |
| 4 | Reviewer 质检 | `cn:kimi-k3.1-pro` | 200 | 50.14s | 6,481 / 3,227 / 9,708 | 1,295 | 9.37 |
| **合计** | **备课 + 审稿** | **仅 `cn:` 单渠道** | **4/4** | **142.34s** | **36,281 / 40,382 / 76,663** | **31,245** | **14.80** |

  - **自动生成 `guide.json` 脱敏结构统计（暴露严重退化）**：
    - `guide.json` 大小仅 `1,269 B`；`summary_len = 0`、`prerequisites = 0`、`warnings = 0`；
    - `total_steps = 1`（唯一 1 步全为字段默认值：`title == "步骤 1"`、`timestamp_sec = 0.0`、`action_type = "hint"`、`target = ""`、`instruction = ""`、`params = 0`、`ui_path = 0`、`goal = 0`、`principle = 0`）；
    - `verifiable_expected_state_count = 0`，时间覆盖范围仅 `00:00 ~ 00:00`（原视频 `17:18`）；
    - `audit` 全部回退为代码默认值：`score = 90`、`coverage_note == "双模型交叉质检完成。"`、`patched_count = 0`、`added_count = 0`、`removed_count = 0`、`extra_frames_count = 1`。

#### 3. 最小合成探针定位根因与修复验证（零教程素材）
1. **纯文本 `role: "system"` 探针**（`cn:deepseek-v4.1-flash`，`0.03 credit`）：在 `system` 中给出 JSON 模板，`user` 仅写“请按要求输出纯 JSON”。模型返回 `HTTP 200` 并回复 `"status": "需要更多信息", "message": "您要求按指定格式输出纯 JSON，但尚未提供具体的任务内容或字段要求。请补充目标结构（字段名、类型、层级）..."` → **实锤 `wb2api` 忽略了 `role: "system"` 消息**。
2. **多模态 `image_url` 探针**（64×64 纯红合成图，`cn:deepseek-v4.1-flash`，`0.04 credit`）：模型返回 `{"color": "红色", "hex": "#FF3333"}` → **证实 WB 多模态视觉输入有效**，但同样丢失了 `system` 中规定的 `steps` 字段。
3. **`role: "user"` 合并探针**（将系统要求与 JSON 模板合并进 `user`，`cn:deepseek-v4.1-flash`，`0.02 credit`）：返回 `HTTP 200`，**100% 精确输出目标 JSON**（`{"summary":"测试","steps":[{"index":1,"title":"测试步骤","instruction":"按下Tab"}]}`）。
4. **`tutor_advisor.explain_check_result()` 合成对照实测**：
   - `use_ai=True`：真实调用 WB `cn:deepseek-v4.1-flash` 返回 `source="ai", used_model="cn:deepseek-v4.1-flash"`；
   - `use_ai=False`：正常返回 `source="local_fallback"`；
   - 注：因 `tutor_advisor.py` 同样把助教规范放在 `role: "system"`，当前虽偶发命中常见字段名未回退，但系统规则（如“合理偏差绝不判错”）在 WB 下并未真正生效，需一并修复。

---

### 三、当前阻塞项与未验证项

- **阻塞项**：WB 网关忽略 `role: "system"` 导致 Wisp 4 处模型调用丢失 JSON Schema 模板，自动备课无法产出有效多步 `guide.json`（含 `expected_state`）。
- **未验证项 `[未验证]`**：
  - 使用 WB 自动生成、未经手修连续步骤进行的 **Houdini 练习场真机连续跟练 + 真实场景前后快照核验 + 真实 AI 差异解释闭环**（遵守红线，未手写步骤冒充自动备课）。

---

### 四、修复建议（待龙娘与用户确认开发授权后再动手）

1. **P0 · 兼容忽略 `role: "system"` 的网关（最小侵入，4 处统一收口）**：
   - 在 `core/model_settings.py` 新增公共函数 `build_chat_messages(system_prompt, user_content)`，将 `system_prompt` 以清晰的 `【系统规范与输出格式】` 前缀合并进 `role: "user"` 消息（支持纯字符串与多模态 `list[dict]` 内容），在 `core/planner.py`、`core/reviewer.py`、`core/profile_auto.py`、`core/tutor_advisor.py` 统一调用。
   - 效果：既 100% 兼容 `wb2api` 等剥离 `system` 的网关，也完全兼容标准 OpenAI 网关。
2. **P1 · 防“空步 + 假 90 分”静默退化 & JSON 容错加固**：
   - `planner.py` 过滤掉既无 `instruction` 又无有效 `title` 的空壳步骤；若有效步骤为 0 直接报错提示，不再静默落盘 1 步空教程；
   - `reviewer.py` 若响应缺失 `score` 与 `coverage_note`（未按协议返回）标记为质检解析失败，不再静默写入默认 `score=90`；
   - `_extract_json_object()` 增强常见 JSON 语法小毛病容错（如尾逗号、非贪婪 fenced block 提取），并在仅限 `HTTP 200` 遇到 JSON 解析失败时允许最多 1 次单段重解析/重试（对 `401 / 5xx` 仍严格零重试）。
3. **版本标签建议**：继续暂缓打 `v0.3.0`，待上述小修落地、补充单测并重新跑通 WB 自动备课 + Houdini 未手修步骤真机闭环验收后再评估打标与更新 `AGENTS.md`。

---

## 006 · 睡前收尾回信：Wisp 设置页已就绪、离线自检与版本核对

> **合规声明**：本轮仅执行离线回归、启动自检、预填非敏感本地地址及 Git/文档核对；**未开发新业务功能、未发版、未打新标签、未修改 `AGENTS.md`、未查找/读取/复制/代填任何凭据、未登录后台或修改网关、未调用任何生成模型、未保存截图**。Wisp 窗口及其「模型连接设置」弹窗已保持打开状态留在桌面等你明早使用。

---

### 一、明早用户第一步（3 步直接试用）

1. **拿取本机 WB 网关授权 Key**：
   - 打开你桌面的 WB 面板快捷方式（或浏览器访问 `http://127.0.0.1:8788/panel/`），登录后查看/复制本机 WB 网关的授权 Key（如面板支持独立子 Key 可为 Wisp 新建一个；代理未登录或查看任何凭据）。
2. **填进桌面上已为你打开的 Wisp 设置页**：
   - 切到桌面上已打开并停留在 **「模型连接设置」** 弹窗的 Wisp 窗口；
   - 确认服务地址已预填为 `http://127.0.0.1:8788/v1`、勾选了「严格锁定当前渠道」；
   - 在 **API Key（访问凭据）** 掩码框粘贴你的 Key → 点 **「测试连接并拉取模型」** → 变绿后从下拉框选好 WB 渠道的备课/审稿/助教模型 → 点 **「保存设置」**（仅存入本机 Windows 凭据管理器，不写明文文件）。
3. **验证 Houdini 练习场与指定教程**：
   - 侧栏点 **「启动 Houdini 练习场」**（自动零配置连接只读桥），随后即可在工作台导入 `https://youtu.be/Tsv8UGqDibc` 验证 WB 自动备课、未手修步骤跟练与 AI 差异原理解释。

---

### 二、实测结果 `[实测]`

1. **离线回归测试**：
   - 执行 `python -m unittest discover -s tests -q`：**60/60 全部通过（11.68s, OK）**，涵盖 Houdini 只读 MCP 桥、一键练习场、Windows 凭据库隔离、步骤检查器、助教离线降级、定位器防误框与工作台 API 契约。
2. **非敏感地址预填与未授权状态自检**：
   - 启动前确认本机尚无自定义 `work/model_settings.json`（无覆盖风险），已安全预填非敏感地址 `http://127.0.0.1:8788/v1`（`has_key=false`, `storage_mode="windows_credential_manager"`, `strict_channel_lock=true`）。
   - 实测工作台运行中接口 `GET /api/health` 与 `POST /api/model-settings/test`：未授权时工作台完全可用，准确返回 `status="auth_required", http_status=401`（`服务在线，但需要有效授权 API Key（HTTP 401/403）`），同时 `houdini.status="idle", houdini_found=true, can_launch=true`。
3. **Wisp 桌面工作台实机启动与设置页留存**：
   - 成功拉起 Wisp 桌面工作台窗口并切至前台，实测左下角状态条清晰显示 **`需授权 (点此填 Key)`**；
   - 点击打开 **「模型连接设置」** 弹窗，界面实测清晰显示 `http://127.0.0.1:8788/v1`、「尚未保存凭据」与「严格锁定当前渠道」；
   - 点击弹窗内 **「测试连接并拉取模型」** 按钮，弹窗实时呈现 **`需授权（401）服务在线，但需要有效授权 API Key（HTTP 401/403）`**；
   - 测试结束后**保持 Wisp 窗口与设置弹窗开启**，未关闭、未强退任何进程、未接管任何已有工程。

---

### 三、当前阻塞项

- **WB 授权 Key 待用户本人填写**：本机 WB 网关在线但需 401 鉴权，因严格禁止代理查/填凭据，指定教程 `https://youtu.be/Tsv8UGqDibc` 的 **WB 自动备课 + 未手修步骤跟练 + 真实 AI 差异解释**仍待你明早通过已留好的设置页完成授权后补测。

---

### 四、版本情况与 `AGENTS.md` 修订建议（仅建议，未擅自修改或打标）

#### 1. Git 与版本现状 `[实测]`
- **分支与同步**：`main...origin/main`（本次提交回信前工作区干净，仅本地忽略目录 `work/model_settings.json` 写入非敏感预填地址）。
- **远端最新代码提交**：`5509eb7`（005 功能交付），最新任务提交 `e05b010`（006 任务书）。
- **已有 Git Tag**：`v0.0.1`、`v0.1.0`、`v0.1.1`、`v0.1.2`、`v0.1.3`、`v0.2.0`（最新里程碑标签仍停在 `v0.2.0`；按 006 要求本轮**未发版、未打新标签**，建议待明早跑通 WB 真实自动备课与未手修步骤闭环验收后再评估打 `v0.3.0`）。

#### 2. `AGENTS.md` 过时说明核对与建议（待用户确认后再更新）
1. **首个完整验证软件更新**：原文仅写首发面向 AE 2025；建议补充说明目前**首个跑通“只读 MCP + 一键练习场 + 折叠抽屉接力 + 前后快照核验”完整闭环原型的软件是 Houdini（22.0.368）**，AE 与 Blender 后续按同套架构横向扩展。
2. **模型网关入口更新**：原文写“wb2api 需 401 鉴权，直接走 magpie 聚合网关即可”；建议更新为 **WB 独立网关可通过 `http://127.0.0.1:8788/v1` 直连**，由用户在 Wisp 内置「模型连接设置」页自行填写 Key 并存入 Windows 系统凭据库（默认严格锁定当前渠道、不跨渠道回退），不再强依赖聚合服务。
3. **AI 调用时机更新**：原文写“大模型只在导入视频的后台备课阶段及极少数疑难兜底时调用”；建议补充**支持用户在点击「检查这一步」（`Alt+K`）时按需把最小脱敏差异发给 AI 做原理解释**（无模型自动本地兜底），同时仍严禁每步持续传屏。
4. **补充验收铁律**：建议明确写入——**不得把代理自身模型读字幕/看视频或代理手写的步骤当成 Wisp 自动备课验收**；教程验收必须由用户配置的 Wisp 模型链路实际产出并基于未手修步骤验证。

---

## 005 · 交付回信：Wisp 内置模型配置 + 一键 Houdini 练习场 + WB 正规授权核查

> **源码提交号**：`5509eb7486ec6cf3007e0e5766366487f6d8344e`（短哈希 `5509eb7`）  
> **安全与合规声明**：全程零新增第三方依赖；未查找、读取、提取、显示或复制任何现有凭据与含密钥配置/日志；未代用户登录或修改 WB 网关；未修改 Houdini 全局设置、插件目录或系统启动项；未读取任何教程素材入代理上下文。

---

### 一、最短上手操作 & 是否需要本人授权

#### 1. 是否需要你本人授权？
- **WB 模型连接：需要你本人操作一次**（Wisp 不代查、不代建、不自动提取现有密钥；你在工作台填完后仅存入本机 Windows 系统凭据库，绝不写进明文文件或仓库）。
- **一键 Houdini 练习场：无需任何额外授权或配置改动**（开箱直接点按钮即可）。

#### 2. 已核实的 WB 网关入口与最短授权步骤
已从公开 `wb2api`（`workbuddy2api-panel`）说明与本机脱敏入口文档核实，本机 WB 网关当前在线且提供统一本机回环入口：
- **Web 管理后台入口**：`http://127.0.0.1:8788/panel/`（或双击你桌面的 WB 面板快捷方式，实测返回 `HTTP 200`）
- **OpenAI 兼容 Base URL**：`http://127.0.0.1:8788/v1`（实测 `/healthz` 返回 `HTTP 200`，`/v1/models` 无 Key 返回 `HTTP 401`）

**你本人的 3 步最短上手**：
1. **拿取授权 Key**：在浏览器打开 `http://127.0.0.1:8788/panel/` 登录管理后台（或核对你本机 WB 网关设置）；若面板支持多 Key 管理可为 Wisp 新建专用 Key，否则使用该入口对应的授权 Key（公开文档说明默认多为全局 `api_key`，是否支持独立子 Key 需你打开面板页确认，代理未登录查看）。
2. **在 Wisp 工作台完成连接设置**：
   - 双击启动 Wisp 工作台，点击左下角状态条（会显示「需授权（点此填 Key）」）打开 **「模型连接设置」** 弹窗；
   - 填写 Base URL：`http://127.0.0.1:8788/v1`，在掩码输入框填入你的 Key，保持勾选 **「严格锁定当前渠道」**；
   - 点 **「测试连接并拉取模型」**，确认变绿后在下拉框选好 WB 渠道的备课/审稿/助教模型，点 **「保存设置」**（自动存入本机 Windows 凭据管理器；日后更换 Base URL 时不会带出原凭据）。
3. **一键启动 Houdini 练习场**：
   - 点击工作台侧栏的 **「🚀 启动 Houdini 练习场」**，约十几秒后空白 Houdini 会自动连通只读桥并变绿灯（无需打开 Python Shell、无需粘贴代码，也不影响你平时的私人工程）。

---

### 二、实测 / 模拟 / 未测清单

#### 1. 真机实测项 `[实测]`
- **WB 网关入口连通性与鉴权实测**：
  - `GET http://127.0.0.1:8788/panel/` → `HTTP 200`（管理后台在线可达）；
  - `GET http://127.0.0.1:8788/healthz` → `HTTP 200`；
  - `core.model_settings.test_connection("http://127.0.0.1:8788/v1")`（无 Key 探测）→ `status="auth_required", http_status=401, has_key=false`，准确识别为“服务在线，但需要有效授权 API Key”。
- **Windows 系统凭据管理器真机实测**：
  - 通过标准库 `ctypes` 调用 `advapi32.dll`（`CredWriteW` / `CredReadW` / `CredDeleteW` / `CredFree`），真机验证按 `base_url` 哈希隔离写入、读取、删除闭环（测试凭据已清理）；
  - 实测验证 `work/model_settings.json`、`get_public_settings()` 与 `repr(ModelRuntimeConfig)` 均**零明文 Key**；切换 `Base URL` 后新地址 `has_key=False`，绝不带出旧地址凭据。
- **工作台「启动 Houdini 练习场」真机空白 GUI 闭环实测**：
  - 启动前 `get_houdini_playground_status()` → `status="idle", houdini_found=true, executable_name="houdini.exe", can_launch=true`（零硬编码本机盘符路径）；
  - 调用 `launch_houdini_playground()` 启动纯空白 Houdini FX `22.0.368` GUI（仅对子进程临时注入 `HOUDINI_PATH`，保留原环境变量）；
  - 启动中立刻重复调用 → 防连点拦截返回 `launched=false, status="starting"`；
  - **`14.12 秒`**后 `bridges/houdini/autoload/scripts/123.py` 自动拉起只读桥，`status` 变为 `connected`（`bridge_version="22.0.368"`）；已连态再次调用返回 `launched=false, status="connected"`；
  - 经正式 `HoudiniMcpClient` 验证 `health()` 返回 `ok=true, ui_available=true, read_only=true`，`get_step_snapshot()` 成功读取空白场景与 `parm_pane_rect`；
  - 向主窗口发送标准 `WM_CLOSE` 消息 → **`GRACEFUL_WM_CLOSE_EXITED=True`**，进程完全优雅退出（未强杀），状态平滑恢复 `idle`、`existing_processes=0`。
- **无头 `hython` 自动加载实测**：通过 `build_houdini_launch_env()` 自动执行 `123.py`，验证 `/health`、空白场景 `/snapshot` 与 `stop_readonly_bridge()` 优雅收尾。
- **全套单元测试 & 前端语法检查**：
  - `python -m unittest discover -s tests -v`：**60/60 全部通过（11.98s, 0 failures）**，新增 `tests/test_model_settings.py`（5 项）、`tests/test_houdini_playground.py`（10 项）、`tests/test_workbench_api.py`（5 项），并全部回归通过 003 既有 40 项测试；
  - `node --check ui/api.js` 与 `node --check ui/app.js` 语法检查全通过，DOM ID 与 `wispApi` 契约一致。

#### 2. 模拟测试项（不冒充真实云端调用）`[模拟测试]`
- 本地 Mock HTTP 服务实测 `test_connection()` 全部 4 种状态（`offline` / `401 auth_required` / `200 ready` + 拉取模型列表 / `500 error` + 报错体密钥脱敏）；
- 模拟 Windows 凭据库不可用场景，验证自动降级为 `storage_mode="session_only"` 且绝不落盘明文文件；
- 模拟 `planner`、`reviewer`、`tutor_advisor`、`profile_auto` 统一读取 `core/model_settings`，验证 `strict_channel_lock=True` 时绝不跨模型/跨渠道回退，且 `tutor_advisor` 遇 401 无缝降级 `source="local_fallback"`；
- WSGI 模拟测试 `/api/model-settings*`、`/api/houdini/*` 与 `/api/health` 接口契约及明文 Key 防泄漏；
- 模拟 `existing_unbridged`（本机已有未接桥 Houdini 进程时拒绝强行接管并给出清晰保护提示）与 `not_installed`（明确提示失败原因）。

#### 3. 未验证项（待用户本人授权后补测）`[未验证]`
- **WB 后台是否支持新建独立 Wisp 专用 Key**：遵循不登录后台、不查配置红线，需由用户本人打开 `http://127.0.0.1:8788/panel/` 确认。
- **真实 WB 模型驱动的指定教程端到端验收（任务 4）**：复用 004 本地素材 `https://youtu.be/Tsv8UGqDibc` 跑通 WB 自动备课、审稿、未手修步骤跟练与真实 AI 差异解释 — **待你在工作台填入 WB 授权 Key 并确认仅走 WB 后，即可一键补测验收**。

---

### 三、本轮提交号与变更模块清单

- **源码与测试提交号**：`5509eb7486ec6cf3007e0e5766366487f6d8344e`（`5509eb7`）
- **新增文件**：
  - `core/model_settings.py`（Windows 凭据库存储、URL 隔离、脱敏滤镜、四态连接测试与统一运行时配置）
  - `bridges/houdini/autoload/scripts/123.py`、`bridges/houdini/playground.py`（零配置子进程临时挂桥、跨机器探测、5 态防重复与防强行接管状态机）
  - `tests/test_model_settings.py`、`tests/test_houdini_playground.py`、`tests/test_workbench_api.py`（新增 20 项测试，全库合计 60 项）
- **增量更新文件**：
  - `core/planner.py`、`core/reviewer.py`、`core/tutor_advisor.py`、`core/profile_auto.py`（统一接入 `model_settings` 与严格单渠道锁）
  - `bridges/houdini/__init__.py`、`app.py`、`ui/api.js`、`ui/index.html`、`ui/styles.css`、`ui/app.js`

---

## 004 · 003 输入来源核查、WB 专线验收状态与免手动连接调查

> **合规与红线声明**：本次严格仅做调查、非敏感端口探活与零配置技术验证；**未修改任何业务代码、系统启动项、软件配置或插件目录**，未操作私人项目，未读取或打印任何 API Key / Token，未向代理上下文重新读入任何视频/帧/字幕/笔记内容，未调用任何非 WB 模型路由。

---

### 一、简短结论

1. **本机独立 WB 网关在线但需 401 鉴权，聚合渠道当前未启动 → 按红线暂停模型调用并回报卡点** `[实测]`：
   - 本机独立 WB 网关进程（`wb2api`）当前处于**运行中**，在两个本地端口监听，但无密钥/占位密钥请求 `/v1/models` 均返回 **`HTTP 401`**（需有效授权 Key）；`/health` 与 `/` 返回 `404`。
   - 原文档记录的免额外 Key 本地聚合端口当前**未监听**（连接超时）。
   - 当前运行环境变量中**不存在**独立 WB 授权密钥变量（仅见并发参数名，未读取任何变量值）；本机虽有其他外部服务环境变量名，但均属非 WB 渠道，按红线严禁调用。
   - **实际路径与停机决策**：因不具备“免读密钥即可确认仅走 WB 的已授权入口”，严格遵照 004 指示**暂停全部 WB 模型调用**，未执行自动备课与 AI 解释实测，待用户补齐授权入口后即可直接补跑验收。
2. **003 轮输入来源如实交代（无粉饰）** `[实测(日志/产物核查) + 过程记录]`：
   - 003 轮中，视频/字幕/关键帧/本地面板 OCR 均由 `yt-dlp` + `ffmpeg` + Wisp `core.ingest.ingest_video()` 真实生成；但因聚合服务当时拒绝连接，**Wisp 未生成 `guide.json`，对 WB/聚合模型的调用数为 `0`**。
   - **003 轮用于 Houdini 真机验收的 `08:46–14:11` 步骤、`expected_state` 与参数阈值，确由主代理（Neon）自身模型读取解析后的 421 行英文字幕后手工编写到临时验收脚本中**，并非由 Wisp 自身的 WB 备课模型自动生成（3 名开发子代理未接触教程素材）。
3. **免手动启动与自动连接最小方案已验证可行**：
   - **Houdini 只读桥**：已通过无头 `hython` **实测验证**，Wisp 启动 Houdini 时仅在**子进程临时环境变量**中注入 `HOUDINI_PATH=<Wisp内置启动脚本目录>;&`（内含 `scripts/123.py`），即可在**不改 Houdini 安装目录、不改用户全局配置、不污染私人工程、无需手动粘贴 Python** 的前提下自动拉起只读桥 `[实测]`。
   - **独立 WB 网关**：最小方案为 Wisp 内置状态灯探测 + 读取本地忽略配置/环境变量 + 严格锁定单渠道防回退，由用户首次一次性提供授权入口（或保持专用 WB 聚合入口在线）。

---

### 二、任务 1：003 轮输入来源与用量核实（仅据已有记录与精简统计）

| 核查项 | 真实情况（不重读教材，仅查目录统计与 003 记录） | 证据类型 |
| --- | --- | --- |
| **字幕 / 关键帧 / 本地 OCR 来源** | 通过 `yt-dlp` 拉取 `https://youtu.be/Tsv8UGqDibc`（720p 视频 + 英文字幕），再调用 Wisp `core.ingest.ingest_video(..., profile_id="houdini")` 由 `ffmpeg` 与本地 RapidOCR 生成。本地忽略目录统计：`subtitles.txt`（834 行）、`frames/`（28 帧）、`panel_ocr.txt`（334 行）、`guide.json` **不存在**。 | `[实测]` |
| **`08:46–14:11` 步骤、`expected_state` 与阈值是谁生成的** | **由主代理（Neon）自身模型代生成**。因 003 轮本地聚合网关拒绝连接，主代理将解析去重后的 421 行英文字幕读入了主代理上下文，据此在临时验收脚本中手工构造了 4 个 `GuideStep`（含 `expected_state`、`sy < 0.95`、`reference=0.25, tolerance=0.12` 等阈值）驱动 Houdini 验收。 | `[过程记录]` |
| **是否交给 Neon / 子代理本身模型** | **主代理（Neon）**：是（读入了 421 行英文字幕文本；未读视频帧图片）。<br>**3 名开发子代理**：否（仅负责代码编写与单元测试，未接触教程视频、帧或字幕）。 | `[过程记录]` |
| **可核实模型用量** | **Wisp 侧调用 WB / 聚合模型**：`0` 次请求（网关连接拒绝）。<br>**主代理（Neon）侧**：读入 421 行英文字幕文本，但对话宿主无独立分项 token 统计，**精确 token 用量未知**。 | `[实测 / 未知]` |

> **实事求是的结论**：003 轮已真机验证了 Houdini 只读 MCP 桥、本地前后快照检查器、折叠抽屉逐级高亮与离线降级本身能正常工作；但**尚未用 WB 自身自动备课产出且未经手修的 `guide.json` 跑通教程验收**，不能将 003 验收等同于“WB 自动备课闭环已验收”。

---

### 三、任务 2：本机 WB 网关核查与验收卡点回报

#### 1. 本机服务状态实测（严格未读取任何密钥或含凭证配置）`[实测]`
- **独立 WB 网关（进程 `wb2api`）**：
  - 本机已运行双实例监听本地回环/双栈端口（与根目录 `AGENTS.md` 所述一致）。
  - 无凭证与占位授权请求 `/v1/models` 均返回 **`HTTP 401`**（JSON 鉴权拒绝）；`/health` 与 `/` 返回 `HTTP 404`。
- **本地聚合网关（前文称 Magpie / 用户口述 Mark Pad）**：
  - `config.py` 默认指向的本地聚合端口当前**未在监听列表中**，请求返回 `ConnectTimeout`。
- **环境变量名检查（仅列变量名，未读值）**：
  - 未发现独立 WB 授权密钥变量（仅有并发控制名 `WB_MAX_CONCURRENT_CHAT`）；存在若干非 WB 第三方变量名，按 004 禁止跨渠道规定未做任何触碰。

#### 2. 本轮 WB 专线验收结果与阻断卡点
- **实际使用路由**：无（已按 004 规则暂停调用）
- **WB 模型请求数**：`0`
- **可得用量**：`0`（未发出任何模型请求）
- **自动生成可验证步骤数**：`0`（`guides/yt_Tsv8UGqDibc/guide.json` 尚未由 WB 自动生成）
- **明确卡点（需用户二选一授权后继续）**：
  - **路径 A（推荐，直连独立 WB 网关）**：由用户本人把独立 WB 网关的 Base URL 与授权 Key 写入本地 `.gitignore` 已排除的 `.env.local`（或当前用户环境变量），并确认 Wisp 后续仅通过代码读入环境变量直连 WB，不经代理打印密钥。
  - **路径 B（经已确认仅走 WB 的聚合网关）**：由用户本人启动本机聚合网关并确认目标模型路由仅走 WB 渠道、不发生跨渠道回退，再通知复跑 004 验收。

---

### 四、任务 3：Wisp 免手动启动与自动连接调查（独立 WB 网关 + Houdini 只读桥）

#### 1. 能力边界划分：可内置能力 vs 外部依赖 vs 首次授权

| 环节 | 可内置到 Wisp 的能力 | 外部依赖（Wisp 不接管） | 需要用户首次一次性授权 |
| --- | --- | --- | --- |
| **独立 WB 网关检测与连接** | ① 启动时异步探测本地独立 WB 端口与可选聚合端口，区分「未启动 / 在线需鉴权 401 / 就绪 200」并展示状态灯；<br>② 优先读取本地 `.env.local` / 环境变量中的独立 WB 入口与 Key；<br>③ 提供“严格单渠道锁定”开关，禁止自动跨渠道回退或触发外部付费路由。 | 独立 WB 网关（`wb2api`）及可选本地聚合网关的进程维护、渠道绑定与账号状态。 | 首次直连需 `401` 鉴权的独立 WB 网关时，用户一次性录入或配置本地授权 Key（仅存 `.env.local` 或本机凭据库，绝不入库）；若希望外部网关开机自启，由用户本人设置系统任务，Wisp 不改开机启动项。 |
| **Houdini 只读桥自动挂载** | ① 内置极简启动脚本目录（如 `bridges/houdini/autoload/scripts/123.py`），仅调用只读桥 `start_readonly_bridge()`；<br>② Wisp 工作台提供「打开 Houdini 练习场」按钮，拉起 Houdini 时仅在**子进程临时环境变量**注入 `HOUDINI_PATH=<autoload目录>;&`，**零改全局配置、零粘贴 Python**；<br>③ 引导器启动时自动探活 MCP 端口，连上即启用快照核验，未连上静默降级。 | 本机已安装的 Houdini 本体与商业/非商业许可服务（`sesinetd`/`hserver`）。 | **方式 1（推荐，零授权改动）**：每次从 Wisp 点「打开 Houdini 练习场」，完全无需改动任何用户配置或插件目录。<br>**方式 2（可选，支持用户自己双击桌面图标开 Houdini 也自动连）**：需用户首次明确确认后，在用户级 `packages/` 写入单个只读 JSON 声明（仅加载只读桥，仍不改安装目录）。 |

#### 2. Houdini 零配置自动挂载实测证据 `[实测]`
- 使用临时目录构造 `scripts/123.py`，仅在子进程临时环境变量设置 `HOUDINI_PATH=<临时目录>;&`，调用本机 `hython`（`22.0.368`）启动验证：
  - **结果**：`MARKER_EXISTS=True`，`MARKER_VAL=AUTOLOAD_123_TRIGGERED`。
  - **结论**：Houdini 启动时会自动执行临时 `HOUDINI_PATH` 下的 `scripts/123.py`；退出后环境自动还原，**完全不修改 Houdini 安装目录、不修改用户全局配置、不污染私人工程**，日常练习可彻底免去打开 Python Shell 粘贴代码。

#### 3. 推荐最小实施方案（待用户确认后再另发开发任务）
1. **WB 独立直连最小改造**：在 `config.py` 增加只读加载 `.env.local` / 环境变量的薄封装（优先直连用户指定的独立 WB 入口，支持显式禁用跨渠道 fallback），工作台健康检查改为区分「WB 直连就绪 / 401 未授权 / 服务未运行」。
2. **Houdini 一键自动连最小改造**：新增静态 `bridges/houdini/autoload/scripts/123.py`（仅启动只读桥并防止重复绑定端口）与工作台「启动 Houdini 练习场」按钮（通过临时 `HOUDINI_PATH` 注入启动空白 Houdini），日常学习零手动粘贴、零配置残留。

---

### 五、待用户确认事项

1. **补跑 004 自动备课与 AI 解释验收的授权路径**：请选择 **路径 A（你把独立 WB 入口与 Key 配到 `.env.local` 或环境变量，由 Wisp 直连）**，还是 **路径 B（你启动仅走 WB 的本地聚合服务）**？就绪后通知即可立刻补跑指定教程 `https://youtu.be/Tsv8UGqDibc` 的 WB 全自动备课、审稿与未手修步骤真机验收。
2. **免手动连接方案拍板**：是否认同上述最小方案——WB 走 `.env.local` / 环境变量直连 + 严格单渠道防回退，Houdini 优先采用「从 Wisp 启动时临时注入 `HOUDINI_PATH`」实现零全局配置修改？

---

## 003 · 交付回信：Houdini 私人助教原型（只读 MCP + 逐级高亮 + 步骤核验）

> **源码提交号**：`51ed100526542b9e3577a83d9aa6e1ae8cca5a02`（短哈希 `51ed100`）  
> **协作说明**：本次严格按 003 范围仅面向 Houdini 增量开发，未重写现有系统、未安装新依赖、未修改 Houdini 插件目录或系统配置、未触碰私人工程，亦未提交任何视频、字幕、生成笔记、截图或个人配置。

---

### 一、最短试用步骤（4 步上手）

1. **在空白 Houdini 里启动只读本地桥**（免改插件目录、零配置污染）：
   - 打开 Houdini（新建空白场景），在菜单打开 `Windows → Python Shell`，粘贴并回车运行（把 `<Wisp目录>` 替换为本机仓库路径）：
     ```python
     import sys
     repo = r"<Wisp目录>"
     if repo not in sys.path: sys.path.insert(0, repo)
     from bridges.houdini.hou_readonly_bridge import start_readonly_bridge
     start_readonly_bridge()
     ```
   - 仅监听本机回环端口 `127.0.0.1:18765`，严格只读白名单，随时可用 `stop_readonly_bridge()` 关闭。
2. **导入 Houdini 教程生成笔记**（若使用 AI 自动备课与润色，需先启动你本机配置的模型网关）：
   - 双击根目录启动 Wisp 工作台，或命令行运行 `scripts/import_bilibili.py "https://youtu.be/Tsv8UGqDibc" --profile houdini`。
3. **召唤小光灵开始跟练**：
   - 在工作台点「召唤小光灵」，或命令行运行 `python -m overlay.runner <guide_id>`。
   - 进入每一步时，Wisp 会自动通过内置只读 MCP 客户端留存一份**前快照**；若当前目标参数藏在未展开的折叠文件夹中，会**先照亮外层折叠标题**提示你展开，展开后按 `Alt+R` 接力照亮内层子参数（不抢焦点、不收起菜单）。
4. **自己操作后按「✓ 检查这一步」（或 `Alt+K`）**：
   - 按下快捷键不再自动跳过步骤；当你操作完点 **「检查这一步」** 时，Wisp 才取**后快照**并在本地对比预期与实际，按需把最小脱敏差异交给 AI 用大白话解释原理、影响与微调建议（无模型时自动保留本地检查结果）。

---

### 二、实测结果

#### 1. 指定验收教程查验与导入实测 `[实测]`
- **教程确认**：`https://youtu.be/Tsv8UGqDibc` → **《Houdini Isn't Scary - Part 1: Basics》**（Nine Between，总长 `17:18` / `1038s`），确为 Houdini 零基础入门教程，可公开访问、无需付费、含完整英文字幕。
- **复用 Wisp 备课导入管线（`core/ingest.py`）**：
  - 实测传入带跟踪参数的链接 `https://youtu.be/Tsv8UGqDibc?si=...`：自动剥离跟踪参数还原为 `https://youtu.be/Tsv8UGqDibc`，命中 `yt_Tsv8UGqDibc` 缓存机制，精准仅拉取 `en/en-orig` 字幕（规避 YouTube 全语种 429 限流），产出 `834` 行时间戳字幕、`28` 张关键帧与 `27` 帧本地参数面板 OCR，`WARNINGS=[]`。
- **教程内容分段与验收覆盖记录**：
  - `00:00–08:45`：界面五大面板认知与视口相机导航（`G` / `Space` / 数字键 `1–5` 等纯视口教学，无节点状态变更 — 本次未做场景核验）。
  - **`08:46–14:11`（本次真机连续闭环验收覆盖段）**：在 OBJ 层建 `Sphere` 进入 Geometry (SOP) → Tab 建 `Color` 并改色 → 连线 `sphere → color` → 切换蓝灯（Display Flag）→ Tab 建 `Transform` (`xform`) 并减小 `Scale Y` 压扁成飞碟 → 程序化回改上游 `sphere` 的 `Columns` 与 `color` 颜色并保持下游蓝灯不变。
  - `14:12–16:42`：回到 OBJ 层再建 `Box` 对象 + `Transform` 与 `Ghost Other Objects` 双对象对照（原理与首段同构，未重复跑整段点击）。
  - `16:43–17:18`：总结与下集预告。

#### 2. 只读 MCP 接口与 Houdini 22.0.368 空白场景真机实测 `[实测]`
- **标准只读 MCP 链路贯通**：`HoudiniMcpClient` ↔ `bridges/houdini/mcp_server.py`（纯标准库 stdio JSON-RPC 2.0）↔ `bridges/houdini/hou_readonly_bridge.py`（`127.0.0.1` 白名单只读桥）↔ Houdini FX `22.0.368` GUI 主线程（`hdefereval` / `PySide6 QTimer` 调度）。
  - `houdini_health` 返回 `{"ok": true, "software": "houdini", "version": "22.0.368", "ui_available": true, "read_only": true}`。
  - `tools/list` 严格仅暴露 3 个只读工具：`houdini_health`、`houdini_get_step_snapshot`、`houdini_get_parm_folder_state`（全带 `readOnlyHint=true, destructiveHint=false` 注解，拒绝未知工具与任意写入/代码执行，对磁盘绝对路径、超长 VEX 文本和常见密钥前缀自动脱敏）。
- **连续步骤 + 5 类验收场景真机实测（基于上述教程节点，非硬编码 Box 示例）**：
  1. **正确操作 (`matched`)**：Step 1（进入 `sphere` SOP）、Step 2（`sphere → color` 连线 + `color` 蓝灯）、Step 4（程序化回改上游 `sphere.cols=3` + `color` 粉色、下游 `xform` 蓝灯保持）全部实测判定 `matched`。
  2. **断连 (`disconnected`)**：Step 2 仅建 `color` 未连线时，实测判定 `disconnected`，同时指出 `color 输入口 0 未连线` 与 `蓝灯仍在 sphere`。
  3. **遗漏关键参数 (`missing_param`)**：Step 3 连好 `color → xform` 并切蓝灯，但未改 `Scale Y`（仍为默认 `1.0`）时，实测判定 `missing_param`。
  4. **合理数值偏差 (`reasonable_deviation`，绝不判错)**：Step 3 将 `Scale Y` 设为 `0.55`（满足压扁必要条件 `< 0.95`，但偏离参考值 `0.25`）时，实测判定 `reasonable_deviation`（提示“必要条件已通过，属合理自由调节，不算错”并解释视觉影响）。
  5. **错接端口 (`wrong_connection`)**：双输入 `copytopoints` 故意将 `sphere` 错接到输入口 `1` 而留空输入口 `0` 时，实测精确捕获 `wrong_connection`（“当前接到了输入口 1，预期应接到输入口 0”）并同时捕获 Houdini 原生节点报错 `Not enough sources specified.`。
  6. **无模型离线降级**：本机模型网关未启动时，以上全部检查均在短超时后无缝降级为 `source=local_fallback`，完整保留中文本地原理解释与调整建议，零卡顿。

#### 3. 折叠抽屉逐级高亮接力、焦点零干扰与缺陷回归 `[实测]`
- **教程真实节点 `Transform` (`xform1`) 的 `Pivot Transform → Pivot Translate` 折叠抽屉实测**：
  - **折叠态**：MCP 实测 `folders=[{"name": "Pivot Transform", "type": "Collapsible", "expanded": false}]`、`parm_pane_rect=[1754, 197, 2570, 811]`；`locate_progressive_target()` 精准命中外层标题 `Pivot Transform`（`score=1.0`, `relay_stage='expand_parent'`），亮 Wisp 呼吸框后 **`fg_same=True`**（不抢焦点）。
  - **点击穿透展开后**：MCP 实测 `all_folders_expanded` 实时从 `false` 变为 `true`；再次调用 `locate_progressive_target()` 自动接力精准框选内层 **`Pivot Translate`**（`score=1.0`, `relay_stage='target'`），亮呼吸框与全屏聚光灯均 **`fg_same=True`**。
  - **前台守卫真机验证**：`is_target_window_foreground(houdini_profile)` 在 Houdini 处于前台时返回 `True`；退出阶段通过 `stop_readonly_bridge()` + `hou.hipFile.clear(suppress_save_prompt=True)` + `hou.exit(0)` 优雅关闭，未使用强杀。
- **自动化单元与回归测试**：
  - `python -m unittest discover -s tests -v`：**40/40 全部通过（6.79s, 0 failures）**，覆盖：
    - `tests/test_houdini_mcp.py`（11 项：MCP stdio 协议、工具白名单、HTTP 只读拦截、脱敏规则、离线降级、`hython` 空白场景端到端）
    - `tests/test_step_checker.py`（16 项：7 大判定场景、旧版 `guide.json` 向后兼容、最小差异防泄漏、AI 离线降级、YouTube 清洗与防 429）
    - `tests/test_overlay_locator.py`（13 项：001 `'效果 > ...'` 不误框 `'效果控件'`、002 `'Detect Collisions'` 不误框 `'et'`、折叠态逐级接力、非目标窗口快捷键守卫、按下快捷键不自动跳步、HUD 助教反馈区渲染）。

---

### 三、未验证项与当前卡点

1. **本地模型网关当前未启动（阻塞全自动视觉备课与 AI 润色实测）** `[卡点 / 未验证]`：
   - 本次检查时本机模型网关返回连接拒绝（未运行），因此：
     - `core/planner.py` 调用视觉大模型对《Houdini Isn't Scary - Part 1》自动生成含 `goal`/`ui_path`/`expected_state`/`principle` 的完整笔记未在本轮真机跑通（`core/ingest.py` 视频/字幕/抽帧/面板 OCR 已真机跑通）；
     - `core/tutor_advisor.py` 的联网 AI 助教润色分支未实测（离线降级分支已 100% 实测通过）。
   - **需要用户配合**：启动本地模型网关后，即可在工作台一键导入 `https://youtu.be/Tsv8UGqDibc` 并体验完整的“自动备课 → 逐级高亮 → AI 差异原理解释”。
2. **教程其余时间段未做全篇逐秒点击** `[未验证]`：
   - `00:00–08:45` 属纯视口相机与界面导览（无节点图变更，主要依赖 `hint`/`hotkey`）；`14:12–16:42` 为多对象 `Box + Transform` 与 `Ghost Other Objects`（节点与参数模式与已验收段同构）。
3. **HUD「检查这一步」真人鼠标交互与窗口缩放边界** `[未验证]`：
   - 已完成单元测试与无抢焦点高亮层真机验证，尚未由真人在日常跟练中连续操作多步检验 HUD 反馈文案长度与排版手感。

---

### 四、本轮提交与新增/改动模块清单

- **源码与测试提交号**：`51ed100526542b9e3577a83d9aa6e1ae8cca5a02`（`51ed100`）
- **新增模块**：
  - `bridges/houdini/hou_readonly_bridge.py`、`mcp_server.py`、`mcp_client.py`（Houdini 本地只读桥 + 标准 JSON-RPC 2.0 只读 MCP Server/Client）
  - `core/step_checker.py`、`core/tutor_advisor.py`（本地前后快照差异比较 + 按需 AI 助教解释与离线降级）
  - `tests/test_houdini_mcp.py`、`tests/test_step_checker.py`、`tests/test_overlay_locator.py`（40 项单元与回归测试）
- **增量扩展模块**（保持旧笔记与现有功能兼容）：
  - `core/models.py`、`core/guide_store.py`、`core/ingest.py`、`core/planner.py`
  - `overlay/locator.py`、`overlay/hotkeys.py`、`overlay/hud_card.py`、`overlay/runner.py`

---

## 002 · 真机复核调查报告：三软件安装定位、真实界面可读性与只读接口实测

> **协作与合规声明**：本次由主代理并行分派 **3 名只读子代理**分别完成 Blender、Houdini、After Effects 的本机安装定位、静态定义与无头接口探测；随后由主代理**严格串行**逐一在空白非敏感测试场景下完成前台 GUI、Windows UIA、本地 OCR 与悬浮层焦点实测（测完即关闭不保存、无残留进程）。全程未修改任何业务代码、插件目录、软件配置或注册表，未安装依赖，未触碰任何私人工程，未上传桌面截图或私人路径。

---

### 一、简短结论

1. **纠偏与本体确认：三款软件本机均已完整安装** `[实测]`：
   - **Blender**：Steam 渠道安装（经快捷方式与 Steam 应用清单定位），精确版本 **`5.2.2 LTS`**（内置 Python 3.13，支持 `--factory-startup` 纯净空白启动）。
   - **Houdini**：独立目录安装（经桌面快捷方式定位），精确版本 **`Houdini FX 22.0.368`**（内置 Python 3.13.10 + `PySide6 6.8.3`，本地商业许可正常，无授权弹窗）。
   - **After Effects**：独立目录安装，精确版本 **`25.5.0.4`**（中文界面 `zh_CN`，ExtendScript / CEP / UXP 运行时组件齐全）。

2. **推翻 001 的一项关键理论推测：三款软件的主界面控件树对 Windows UIA 均不可穿透，连 Houdini 22 的主参数面板也不是细粒度 Qt 子控件树** `[实测]`：
   - **Blender 5.2.2**：折叠态与弹出菜单展开态，UIA 均仅见 1 个顶层窗口（`UIA_COUNT=1`），零子控件。
   - **Houdini 22.0.368**：主进程全部 Qt 控件仅 93 个壳层对象（无 `QMenuBar`、`HParmDialog` 或独立参数控件），核心界面由自研 SI 引擎绘制；UIA 对主界面与参数面板均零命中（`UIA_HITS=0`），**唯一惊喜是展开顶部菜单时 UIA 暴露了弹出菜单外框矩形**。
   - **AE 2025**：UIA 共 31 个节点全部为 Drover 容器壳（`DroverLord - Frame Window` / `TabPanel Window`），无任何菜单项、折叠组或参数名（`UIA_HITS=0`），但**暴露了各停靠面板框架的屏幕矩形**。

3. **逐级高亮接力与不收起菜单在真实自绘软件上验证成功** `[实测]`：
   - 在 **Blender 5.2.2**（`Add Modifier → Generate → Bevel` 弹出菜单 + `Geometry → Clamp Overlap` 折叠抽屉）与 **Houdini 22.0.368**（`Render → Create Render Node → Other Output Nodes` 顶部多级菜单 + `Collisions and Limits → Detect Collisions` 折叠文件夹）真机实测中，**现有 Wisp 呼吸发光框与全屏聚光灯均不抢占焦点、不收起任何一级自绘菜单**（`fg_same=True, menu_still_open=True`）。
   - 同时实测发现了第二处 OCR 匹配缺陷：现行 `_score_text_match` 对极短候选词反包含（`cand in qc`）打分过高，在 Houdini 折叠态搜索 `Detect Collisions` 时误以 `0.737` 命中了 2 字母碎词 `'et'` `[实测]`。

4. **只读场景数据获取：Blender 与 Houdini 原生接口已真机跑通，AE 受安全首选项默认关闭阻塞；三者均尚未接入 Wisp** `[实测]`：
   - **原生接口 vs Wisp 现状**：Wisp 当前业务代码**尚未接通任何一款软件的只读接口**；本次实测均通过独立只读探针验证原生接口能力。
   - **Blender (`bpy`)** 与 **Houdini (`hou`)** 均已在空白测试场景中零误差只读取得实际参数与节点连线；且在 Houdini GUI 中**实证手动点击折叠文件夹后 `folder_set.eval()` 实时从 `[0]` 变为 `[1]`**。
   - **AE (`ExtendScript`)** 在不改配置的红线下，实测无头探针受限于默认未开启“允许脚本写入文件和访问网络”安全首选项（未能写出结果 JSON）；且前台自动化因焦点保护与强制结束触发安全模式提示，AE 前台菜单接力与效果控件折叠组真机交互暂停并列为未验证项。

---

### 二、三款软件真机实测对照表

| 对比维度 | Blender `5.2.2 LTS` | SideFX Houdini FX `22.0.368` | Adobe After Effects `25.5.0.4` |
| --- | --- | --- | --- |
| **本机安装定位** | 已安装（Steam 清单定位）`[实测]` | 已安装（桌面快捷方式定位）`[实测]` | 已安装（中文界面）`[实测]` |
| **Wisp 当前是否已接通** | 未接通（仅独立探针实测）`[源码判断]` | 未接通（仅独立探针实测）`[源码判断]` | 未接通（仅独立探针实测）`[源码判断]` |
| **空白场景只读参数/连接** | **已实测通过**：`Cube` 变换、`Bevel` 参数（`width=0.15, segments=3, use_clamp_overlap=True`）、默认材质节点连线（`Principled BSDF → Material Output`）`[实测]` | **已实测通过**：`box → polybevel::3.0` 端口连线、`display/render flag`、`offset=0.08, divisions=2` `[实测]` | **卡点受阻**：无头安全探针正常退出但未生成输出，因默认未开启脚本写文件安全首选项（遵循不改配置红线未强行开启）`[实测]` |
| **实测多级路径** | 菜单：`Add Modifier → Generate → Bevel`<br>抽屉：`Bevel → Geometry → Clamp Overlap` | 菜单：`Render → Create Render Node → Other Output Nodes`<br>文件夹：`Offsetting → Collisions and Limits → Detect Collisions` | 菜单：`效果 → 模糊和锐化 → 高斯模糊`<br>折叠组：`效果控件 → 高斯模糊 → 模糊度/重复边缘像素` |
| **静态菜单/面板定义** | `bl_ui/` 可读多级 `Menu` 类与纯 Python `Panel`；但 **Bevel 内部 `Geometry` 抽屉由 C++ 绘制，静态源码不可见** `[实测]` | `MainMenuCommon.xml`、`OPmenu.xml`、`PARMmenu.xml` 完整可读 4 级静态菜单；参数层级由节点 `ParmTemplateGroup` 提供 `[实测]` | 仅本地化字典可见文案键（且暴露“效果”五重同名冲突）；无完整静态菜单树 `[实测]` |
| **Windows UIA（折叠 vs 展开）** | 折叠态与菜单展开态均 **`UIA_COUNT=1`**（仅顶层 `GHOST_WindowClass`），名称/层级/展开态/坐标均不可读 `[实测]` | 折叠/展开文件夹均 `UIA_HITS=0`（主界面不可穿透）；**展开顶部菜单时多出弹出菜单外框矩形**，但读不到内部菜单项名称 `[实测]` | 常态 `UIA_TOTAL=31, UIA_HITS=0`，全为 Drover 容器壳，读不到名称/展开态；**仅暴露各停靠面板框架矩形** `[实测]`；展开菜单后 `[未验证]` |
| **原生接口查 UI 折叠态与坐标** | **名称/层级/折叠态**：`Panel` 无 `is_closed`，`Geometry` 抽屉无展开态属性（仅整张卡片有 `mod.show_expanded`）；<br>**坐标**：无单控件坐标，但 `Area`/`Region` 可精确提供面板矩形 ROI，`SpaceProperties.context` 可读当前标签页 `[实测]` | **所属文件夹与展开态均可直读**：`containingFolders()` 查层级，`Collapsible` 看 `eval()[0]`（**GUI 点击展开实测实时 `0→1`**），`Tabs` 看 `eval()[0]==idx`，`Simple` 恒展开（不可用 `isVisible()`）；<br>**坐标**：无细粒度参数 Qt 控件，但 `PaneTab._qtScreenGeometry()` 精确返回参数面板矩形 ROI `[实测]` | **展开态与坐标均不可读**：ExtendScript DOM 无 `PropertyGroup` 折叠状态与屏幕坐标属性 `[文档与架构判断]` |
| **OCR（未展开 vs 逐级展开）** | 折叠态命中 `Add Modifier` / `Geometry`，`Clamp Overlap=None`；逐级展开后均 `score=1.0` 精准定位（`372–640 ms`）`[实测]` | 折叠态命中 `Collisions and Limits`，`Detect Collisions` 被短词误匹配；展开后精准命中 `Detect Collisions` 及两级菜单（`score=1.0`, `525–716 ms`）`[实测]` | 源码与合成界面已复现 001 误框根因；真实 AE 前台菜单与效果控件折叠组实测受焦点/启动恢复弹窗阻断 `[未验证]` |
| **逐级高亮是否收起菜单** | **否**：一级/二级弹出菜单在呼吸框与全屏聚光灯下均保持开启且不抢焦点 `[实测]` | **否**：一级/二级顶部菜单在呼吸框与全屏聚光灯下均保持开启且不抢焦点 `[实测]` | Win32 原生菜单已证不收起 `[001 实测]`；真实 AE Drover 菜单尚未在真机前台完成闭环验证 `[未验证]` |

---

### 三、分软件详细实测证据

#### 1. Blender `5.2.2 LTS` 实测证据 `[实测]`
- **静态定义边界**：
  - 在 `scripts/startup/bl_ui/properties_data_modifier.py` 核实：`DATA_PT_modifiers` → `OBJECT_MT_modifier_add` → `OBJECT_MT_modifier_add_generate` → `object.modifier_add(type='BEVEL')`，且菜单带 `SEARCH_ON_KEY_PRESS` 标记；结合 `bpy.app.translations` 可精确映射官方中文译名（`添加修改器` / `生成` / `倒角` / `几何数据` / `钳制重叠`）。
  - 但修改器堆栈由 `layout.template_modifiers()` 交给 C++ 绘制，在 `bl_ui/` 与 `bpy.types` 中均不存在 `Bevel` 内部 `Geometry` 折叠抽屉的 Python 面板类，静态定义无法获知 `use_clamp_overlap` 归属于 `Geometry` 抽屉。
- **原生 `bpy` 属性实证（无头 + GUI）**：
  - 空白默认场景直读：`Cube` 变换、默认 `Material` 节点连线 `[('Principled BSDF', 'BSDF', 'Material Output', 'Surface')]` 及 `Principled BSDF` 全部输入默认值；纯内存添加 `BEVEL` 修改器后完整暴露 38 项 RNA 属性（`width=0.15`、`segments=3`、`use_clamp_overlap=True`、`show_expanded=True`）。
  - `bpy.types.Panel` 仅暴露 21 项 RNA 属性，**确认不存在 `is_closed`**，且 `Area`/`Region` 无运行期 `panels` 集合；但 GUI 下实时拿到 `PROPERTIES` 区的 `WINDOW` Region 矩形，经左下原点 Y 轴翻转精确映射到物理屏幕 ROI `(2150, 389, 2557, 1565)`，同时 `SpaceProperties.context == 'MODIFIER'` 可直接验证用户是否已切到修改器标签页。
- **真机 UIA、OCR 与菜单接力实测**：
  - UIA 在折叠态与弹出菜单展开态均仅返回 1 个窗口节点（`GHOST_WindowClass`）。
  - 折叠抽屉：收起时在 `bpy` 提供的属性面板 ROI 内命中 `Geometry`（`score=1.0`, `316.5ms`），`Clamp Overlap` 返回 `None`（`293.1ms`）；套 Wisp 高亮后点击 `Geometry` 展开，立即命中 `Clamp Overlap`（`score=1.0`, `463.1ms`），再亮高亮框 `fg_same=True`。
  - 多级弹出菜单：点击 `Add Modifier`（`586.8ms`）→ 一级命中 `Generate`（`score=1.0`, `371.9ms`）→ 亮 Wisp 呼吸框后 **`fg_same=True, menu_still_open=True`** → 悬停展开二级 → 命中 `Bevel`（`score=1.0`, `639.7ms`）→ 亮呼吸框及开启全屏聚光灯后均 **`fg_same=True, menu_still_open=True`**。

#### 2. Houdini FX `22.0.368` 实测证据 `[实测]`
- **静态定义**：
  - 安装目录确认存在 `MainMenuCommon.xml`（1,177 行）、`OPmenu.xml`（2,187 行）、`PARMmenu.xml`（395 行）等 70+ 个菜单 XML，实查 `MainMenuCommon.xml` 完整定义 4 级路径 `Render (render_menu) → Create Render Node (render_create_submenu) → Other Output Nodes (render_crete_subsubmenu) → Geometry (h.create_geometry)`；建模工具架（`Create`/`Modify`）位于 `toolbar/*.shelf`。
- **原生 `hou` 只读场景与“所属文件夹 vs 当前展开状态”实证（无头 + GUI）**：
  - 空白内存场景建 `box → polybevel::3.0 → scatter::2.0`，零误差读出 `inputConnections()`、Display/Render Flag 及各参数求值（`offset=0.08`, `divisions=2`, `npts=1000`）。
  - **关键区分实证**：
    1. **所属文件夹层级**由 `parm.containingFolders()`、`containingFolderIndices()`、`containingFolderSetParmTuples()` 返回（如 `detectcollisions` 返回 `('Offsetting', 'Collisions and Limits')`）。
    2. **当前展开状态**必须按 `FolderSetParmTemplate.folderType()` 分类解读：
       - `Collapsible`：`containingFolderIndices()` 恒为 `0`，展开态由 **`folder_set.eval()[0]`** 决定（`0`=折叠、`1`=展开）。**GUI 真机实证**：初始 `collisions_eval == [0]`；在参数面板真实点击 `Collisions and Limits` 展开后，再次读取 **`collisions_eval` 实时跳变为 `[1]`**！
       - `Tabs` / `RadioButtons`：判定 **`folder_set.eval()[0] == folder_index`**（`scatter::2.0` 的 `Options` / `Output Attributes` 实测切换 `0 ↔ 1` 准确）。
       - `Simple`：虽返回 `eval=(0,)`，但属于不可折叠的常驻分组框，必须视为恒展开。
    3. **`parm.isVisible()` 不可用于判断折叠态**：实测 `detectcollisions.isVisible()` 在折叠前后恒为 `True`；`ignorebridgededges.isVisible()` 在 GUI 默认条件下恒为 `False`（仅反映 Hide-When 条件隐藏规则）。
- **Qt 控件树与 Windows UIA 实证（纠偏 001 推测）**：
  - 运行态 `PySide6` 版本为 `6.8.3`（无 `PySide2`）；无头 `hython` 中 `hou.qt` 被显式移除，仅 GUI 可用。
  - GUI 主进程 `QApplication.allWidgets()` 总计仅 **93 个控件**（`QWidget:39`, `QLabel:14`, `QScrollBar:8`, `QOpenGLWidget:7` 等），**不存在 `QMenuBar`、`HParmDialog` 或独立参数文本框/复选框 Qt 控件**；但 `hou.PaneTab._qtScreenGeometry()` 直接给出 Parameter Pane 精确矩形 `[1743, 186, 816, 620]`。
  - UIA 折叠与展开文件夹前后均为 `UIA_TOTAL=37, UIA_HITS=0`（37 个节点全来自 QML 启动欢迎窗，主界面无穿透）；**展开 `Render` 菜单时 UIA 增至 39 个节点，多出弹出菜单壳层矩形 `(126, 79, 500, 415)`，但内部菜单项名称仍不可读**。
- **OCR 与逐级高亮不收起菜单实测**：
  - 折叠文件夹：折叠态命中 `Collisions and Limits`（`308.4ms`），搜 `Detect Collisions` 时因现行短词反包含规则误命中 `'et'`（`score=0.737`）；点击展开后精准命中 `Detect Collisions`（`score=1.0`, `716.0ms`），高亮框 `fg_same=True`。
  - 多级菜单：`Render` → 点击展开 → `Create Render Node`（`score=1.0`, `541.8ms`）→ 亮呼吸框与开全屏聚光灯均 **`fg_same=True, menu_still_open=True`** → 悬停展开二级 → `Other Output Nodes`（`score=1.0`, `525.5ms`）→ 亮呼吸框 **`fg_same=True, menu_still_open=True`**。

#### 3. After Effects `25.5.0.4` 实测与源码复核证据
- **中文 UI 五重同名碰撞与 001 误框根因** `[实测(本地化字典) + 源码判断]`：
  - 本机中文语言字典核实，AE 默认工作区同时存在 **5 处含“效果”的 UI 文案**：顶栏菜单 `效果(&T)`、顶栏右侧工作区标签 **`效果`（完全同名）**、左侧面板 `效果控件`、右侧面板 `效果和预设`、时间轴图层属性 `效果`。
  - Wisp 源码三处根因精确定位：
    1. `overlay/locator.py` L160–L173 `_build_query_variants()` 将多级路径拍平，使父级词 `"效果"` 与终极目标平级竞争；
    2. `overlay/locator.py` L176–L207 `_choose_local_roi()` 默认落入左侧参数面板，即便传 `panel_hint="菜单"` 其纵向 ROI（`0..12%`）仍过深，会向下吞入下方标签行且横向覆盖右侧工作区 `"效果"`；
    3. `overlay/locator.py` L138–L157 `_score_text_match()` 给子串包含 `0.86+` 高分（`效果` 匹配 `效果控件` 得 `0.92`），且 `cand in qc` 分支导致极短 2 字符噪声词也可拿 `0.72+` 分；另外 `core/frame_ocr.py` 中的 `enhance_dark_blue` 深色蓝字增强未接入 `overlay/locator.py`。
- **真机 Windows UIA 实证** `[实测]`：
  - 在运行中的空白 AE 2025 主窗（`AE_CApplication_25.5`）上实测 `UIA_TOTAL=31, UIA_HITS=0`，子节点全部为 `DroverLord - Frame Window` / `OS_ViewContainer` / `DroverLord - TabPanel Window` 壳层（仅搜索框露出匿名 `Edit`），**完全读不到顶栏菜单、效果名、折叠状态与参数控件**；但各停靠面板框架矩形可读（如左侧框 `(31, 155, 518, 1122)`、合成框 `(518, 155, 2060, 1122)`、时间轴框 `(31, 1122, 2060, 1569)`）。
- **只读 ExtendScript 探针与权限卡点实证** `[实测]`：
  - 确认本机 AE 2025 无既有用户 `Prefs.txt`，默认关闭 `Pref_SCRIPTING_FILE_NETWORK_SECURITY`。
  - 纯 ES3 守卫脚本（先查安全首选项，未开则不强行写盘直接退出）经 `AfterFX.com -noui -m -r` 实测耗时 `5638 ms`、`exit_code=0`、无弹窗、未产出输出文件；向已运行 GUI AE 投递 `AfterFX.com -r` 实测 `317.5 ms` 即异步返回 `exit_code=0`（不等待脚本结束也不回传 `app.exitCode`）。

---

### 四、未验证项与实测卡点（不猜测）

1. **AE 2025 前台菜单接力、效果控件折叠组与深色蓝字 OCR 对比** `[未验证]`：
   - **卡点**：非交互后台进程启动 AE 时受 Windows 前台焦点锁限制（主窗位于后台被遮挡），随后强行结束测试进程触发了 AE 异常退出后的安全模式恢复提示框，为遵守“不盲点弹窗、不改软件配置”原则，已暂停 AE 前台自动点击测试。需由用户在真实前台打开空白 AE 2025 后再配合执行 1 次约 30 秒的只读菜单接力与效果控件实测。
2. **AE 2025 空白合成只读拉取 `ADBE Gaussian Blur 2` 参数 JSON** `[未验证]`：
   - **卡点**：受限于 AE 默认安全首选项未开启（文件写入与本地 Socket 均受该项管控），在未获用户确认前未修改 AE 首选项，故未能在真机实盘读回 `.jsx` 采集的 JSON。
3. **跨软件“鼠标直接点击 HUD 卡片按钮”是否导致已展开自绘菜单收起** `[未验证]`：
   - 本次已实证高亮层弹出/刷新/聚光灯不收起 Blender 与 Houdini 菜单；但鼠标点向菜单外部的 HUD 按钮通常仍会触发宿主菜单自动收起，后续交互建议继续坚持菜单期用键盘热键（`Alt+R` / `Alt+S`）控制。

---

### 五、后续建议（供龙娘与用户拍板，暂不开发）

1. **三软件统一技术路线已彻底清晰：“面板 ROI 锚定 + 分级接力 OCR + 独立只读状态采集器”**：
   - **界面定位层（跨三软件统一）**：放弃指望 Windows UIA 或 Qt 树直接拿按钮坐标；改为利用三软件各自**已实证可读的粗粒度区域矩形**（Blender `Area`/`Region`、Houdini `_qtScreenGeometry()` + UIA 弹出菜单外框、AE `DroverLord - Frame Window` + 严格顶栏左半 ROI）大幅收窄 OCR 范围，再叠加**有序分级路径接力**（一次只匹配当前级、禁止扁平拆词、提高短词反包含门槛并给精确匹配最高权重），即可通吃三款自绘软件的多级菜单与折叠抽屉。
   - **状态验证与助教反馈层**：
     - **Blender** 与 **Houdini** 的只读数据桥接零授权门槛、技术链路已 100% 实证打通（Houdini 甚至能直读折叠文件夹实时 `0/1` 展开态，能主动感知用户何时展开了父级！），**最适合优先做成 Wisp 第一版“只读采集 + 差异原理解释”参考实现**；
     - **AE 2025** 若要接通只读场景数据，需要用户先拍板是否允许开启 AE 的“允许脚本写入文件和访问网络”首选项，以及接受哪种轻型只读桥接部署方式（零改插件目录的用户级脚本 vs 后续 UXP 扩展）。
2. **建议下一步确认的两个小动作**：
   - **动作 A（补齐 AE 最后两块未验证拼图）**：由用户手动在前台打开一个空白 AE 2025 合成，Neon 只读复核顶部 `效果 → 模糊和锐化 → 高斯模糊` 接力、效果控件折叠/展开及蓝字增强 OCR；若用户同意临时勾选 AE 脚本安全首选项，顺手跑通 `.jsx` 只读参数采样。
   - **动作 B（确定首个开发迭代范围）**：确认下一阶段是先修 `overlay/locator.py` 的「分级接力 + 严格 ROI + 短词防误匹配 + 前台窗口校验」通用定位底座，还是同步启动 Blender/Houdini 其中一款的只读场景桥接原型。

---

## 001 · 调查报告：引导机制、只读场景接口与自绘 GUI 控件树

> **声明**：本次仅执行只读代码审查、非敏感合成样例实测与公开技术架构调研；未改动任何业务代码、未安装依赖、未修改系统或软件配置、未连接私有工程、未调用联网付费接口。每项结论均明确标注 `[实测]` / `[源码判断]` / `[文档与架构判断]` / `[未验证]`。

---

### 一、简短结论

1. **现有 Wisp 引导层属于“开环引导”，尚无结果验证能力** `[源码判断 + 实测]`：
   - 5 种动作中，仅 `hotkey`（按下后 450ms 自动切步）和 `quick_search`（按下唤出键闪绿提示）能感知输入，且**只听全局按键、不核对前台软件、不验证软件内是否生效**；`ocr_text`、`icon`、`hint` 均完全依赖用户手动按 `Alt+→` 推进。
   - `assets/icons/` 当前为空，`icon` 动作必然回退到 `ocr_text`。
   - **焦点与穿透表现达标**：在 Win32 原生弹出菜单（`#32768`）上实测，高亮层显示、刷新、开启聚光灯及跨进程 HUD 卡片弹出/切步，均**不抢占前台焦点、完全鼠标穿透、不关闭弹出菜单** `[实测]`；但尚未在三款软件真实自绘菜单上做真机验证 `[未验证]`。
   - **发现一个定位缺陷**：当 `ocr_text` 目标为多级路径且子项未展开时，当前分词逻辑会把父级短词拆出并误匹配到其他面板的同名/包含词（如 `'效果 > 模糊和锐化 > 方向模糊'` 误框中了 `'效果控件'` 面板标题）`[实测]`。

2. **三款软件都支持 Wisp 独立构建“只读状态采集器”，但难易度差异明显** `[文档与架构判断]`：
   - **Houdini** 与 **Blender** 的原生 Python 生态（`hou` / `bpy`）可近乎零阻塞、全量只读场景结构、选择态、参数与节点连接，且支持事件回调或轻量轮询；
   - **After Effects** 通过 ExtendScript DOM（及演进中的 UXP）同样能只读合成、图层、效果堆栈、参数与关键帧，但进程外通信缺乏像 `bpy`/`hrpyc` 那样的原生轻量只读通道，通常需在 AE 内挂一个极简只读面板/脚本桥（CEP/ScriptUI/UXP）与 Wisp 本地通信，且**无法读取面板折叠状态或界面控件坐标**。

3. **自绘 GUI 控件树的核心结论：三款软件都不能靠 Windows UIA 统一解决折叠面板与多级子项** `[文档与架构判断]`：
   - **场景树 ≠ 静态菜单定义 ≠ 运行时控件树**。三款软件中，只有 **Houdini**（Qt + HOM）在进程内有较高概率读到部分菜单/折叠参数组的展开状态及部分 Qt 控件坐标；**Blender**（自绘 OpenGL/Vulkan）和 **After Effects**（Drover/OWL 自绘）对 Windows UIA 暴露极有限，且原生 API 均不暴露单个折叠面板/按钮的运行时屏幕坐标。
   - 因此，**跨软件通用的可靠路径不是“强读隐藏控件坐标”，而是“只读场景接口验证结果 + 分级接力视觉定位（先指父级、展开后再照亮子项）”**。

---

### 二、三款软件对照表

| 维度 | Adobe After Effects | Blender | SideFX Houdini |
| --- | --- | --- | --- |
| **本机实测条件** | 已安装，当前未运行；未启动连接私有工程 `[实测]` | 未安装 `[实测]` | 未安装可执行本体 `[实测]` |
| **Wisp 独立只读数据通道** | 轻型只读桥接脚本/面板（ExtendScript DOM / 后续 UXP）+ 本地只读 IPC `[文档与架构判断]` | 轻型只读 Addon（`bpy`）暴露本地只读 HTTP/TCP 查询 `[文档与架构判断]` | `hrpyc` / `hwebserver` 或内置 Python 只读服务调用 `hou`（HOM）`[文档与架构判断]` |
| **场景树只读能力** | **强**：`app.project`、合成、图层顺序、父子级、效果堆栈 `ADBE Effect Parade`、参数值/关键帧/表达式、选中图层与属性 `[文档与架构判断]` | **极强**：`bpy.data` 全数据块、集合/物体层级、变换、修改器栈、材质与着色器/几何节点连线、选中与激活项 `[文档与架构判断]` | **极强**：全路径节点网络（SOP/DOP/VOP/LOP）、上下游端口连线、显示/渲染标记、参数模板与求值、几何属性表、报错/警告 `[文档与架构判断]` |
| **变化感知机制** | 原生无通用 DOM 变更回调，需按需查询或低频差分快照 `[文档与架构判断]` | 原生支持 `bpy.app.handlers.depsgraph_update_post` 与 `bpy.msgbus` 属性订阅 `[文档与架构判断]` | 原生支持节点/参数事件回调 `addEventCallback` 及按需快照 `[文档与架构判断]` |
| **静态菜单/界面定义** | 有限：可用 `app.findMenuCommandId` 查命令 ID，缺少公开完整层次菜单树 `[文档与架构判断]` | **中等**：内置 Python `bl_ui` 中的 `bpy.types.Menu` / `Panel`（声明式代码路径，非纯静态树）`[文档与架构判断]` | **强**：明确 XML 静态定义（`MainMenuCommon.xml`、`OPmenu.xml`、`PARMmenu.xml`）及节点 `ParmTemplateGroup` `[文档与架构判断]` |
| **Windows UIA 控件树** | **弱**：Drover/OWL 自绘，主窗壳/顶栏可见，面板内折叠项、时间轴行、效果控件多为单体自绘画布 `[文档与架构判断]` | **极弱**：OpenGL/Vulkan 即时模式自绘，UIA 基本只见顶层窗口，无法穿透到内部菜单/抽屉/按钮 `[文档与架构判断]` | **中偏弱（视面板而定）**：外壳/顶栏/弹窗基于 Qt 有较好暴露，但节点图与部分混合自绘区受限 `[文档与架构判断]` |
| **原生接口查 UI 折叠与坐标** | **无**：ExtendScript/UXP 均不暴露 `PropertyGroup` 展开状态或屏幕坐标 `[文档与架构判断]` | **仅粗粒度区域**：可读 `Area`/`Region` 矩形，但 `Panel` 折叠态与 `uiBut` 坐标不向 `bpy` 公开 `[文档与架构判断]` | **最强**：`hou.Parm.containingFolderSetParmTuples()` 可查参数所在折叠文件夹并读展开态；进程内主线程 `hou.qt`/PySide 可遍历部分 `QWidget` 并用 `mapToGlobal` 换算屏幕坐标（受版本内部类名变化影响）`[文档与架构判断]` |
| **本地 OCR 画面识别** | **展开后可用**（需注意深色蓝字低对比度，已有局部 ROI 优化）`[源码判断 + 实测]` | **展开后可用**（文字清晰度高，但 N 面板/属性抽屉滚动后需重扫）`[推测]` | **展开后可用**（英文参数名规整，但参数面板密集、需严格 ROI 防误匹配）`[推测]` |

---

### 三、推荐先验证的一条路径

**推荐优先验证：After Effects（本机已具备运行环境，且是 Wisp 首发卡带）的「两段式闭环最小验证」**，具体分两步做（均待用户确认后再立项）：

1. **只读数据侧（验证“助教式差异解释”）**：
   - 在完全空白的新建测试工程（不触碰任何私人工程）中，只读采集当前活动合成的 `选中图层 + 效果堆栈（matchName/名称） + 目标效果参数值` 形成轻量 JSON 快照。
   - 对比步骤预期与实际快照，验证“用户改了参数/换了等效效果/加在调整图层”时，Wisp 能否只靠只读结构化数据（而非频繁截全屏）让用户配置的 AI 讲清原理差异，且不把合理偏离判错。
2. **界面引导侧（验证“分级接力 + 真机菜单焦点”）**：
   - 在真实 AE 2025 界面上实测：① `LuminousCanvasLayer` 在 AE 自绘右键菜单与顶栏下拉菜单展开时是否真正零干扰；② `Windows UIA` 在 AE 2025 实机上究竟能看到哪一层；③ 用“分级接力”（先在顶栏 ROI 照亮「效果」→ 用户展开后再在菜单区照亮「模糊和锐化」→ 再照亮「高斯模糊」）替代当前的扁平分词匹配，彻底消除误框「效果控件」的缺陷。

> **备选说明**：若近期计划先验证最完整的“只读数据 + 原生事件推送”闭环，且环境允许安装开源软件，**Blender** 的 `bpy` 接入成本最低、无商业授权门槛、最容易做成可复用的 Wisp 通用只读桥接器范式。

---

### 四、详细调查证据

#### 任务 1：Wisp 现状检查与非敏感样例试跑

##### 1.1 源码链路与动作验证能力梳理 `[源码判断]`
基于 `core/models.py`、`overlay/runner.py`、`overlay/locator.py`、`overlay/hotkeys.py`、`overlay/canvas_layer.py`、`overlay/hud_card.py` 及 `profiles/*.json`：

| 动作类型 | 悬浮层呈现方式 | 触发/推进机制 | 仅检测按键？ | 能验证软件结果？ | 关键限制 |
| --- | --- | --- | --- | --- | --- |
| `hotkey` | 底部发光虚拟键帽 | `pynput` 全局监听虚拟键码；命中后闪绿并在 `450ms` 后**自动下一步** | **是** | **否** | 不判断当前前台窗口是否为目标软件，焦点在别处按了也会误过关 |
| `quick_search` | 底部发光键帽 + 自动复制目标词到剪贴板 | 监听卡带配置的唤出键（AE `Ctrl+Space` / Blender `F3` / Houdini `Tab`）；命中仅闪绿提示，需手动 `Alt+→` | **仅检测唤出键** | **否** | 不确认用户是否粘贴、回车或实际添加了效果/节点 |
| `ocr_text` | 目标区域呼吸发光框 + 悬浮标签 | RapidOCR 先扫卡带/面板局部 ROI，未命中回退整窗（限宽 1280px）；需手动 `Alt+→` | 否（视觉定位） | **否** | 找不到隐藏项时只提示手动展开后按 `Alt+R`；多级路径分词存在误命中 |
| `icon` | 同 `ocr_text` | 先用 OpenCV `matchTemplate` 匹配 `assets/icons/` 模板，未命中则回退 `ocr_text`；需手动 `Alt+→` | 否（视觉定位） | **否** | `assets/icons/` 目前仅含 `.gitkeep`，所有 `icon` 步骤实际均退化为 OCR |
| `hint` | 仅 HUD 悬浮卡展示说明与参考截图 | 无监听、无屏幕框，需手动 `Alt+→` | 否 | **否** | 适合 3D 视口选点等纯视觉参考步骤 |

##### 1.2 非敏感合成样例实测数据 `[实测]`
在内存中构造模拟深色界面窗口（含菜单栏「效果」、左侧「效果控件 / 高斯模糊 / 模糊度 28.5 / 重复边缘像素」及 Win32 原生弹出菜单），未改动仓库代码、未读用户本地教程目录、未调用云端模型：
- **RapidOCR 冷启动初始化**：`1199.9 ms`（主流程在后台线程预热，减轻首步等待）。
- **局部 ROI 文字定位（目标 `'高斯模糊'`，面板提示 `'效果控件'`）**：命中 `method=ocr_local`、`score=1.0`、耗时 `310.9 ms`、中心坐标误差 `(0, 2) px`（说明：此处为实时 `mss` 截屏 + 含较大 ROI 的实测；若缩小 ROI 裁剪区域，速度可进一步接近百毫秒级）。
- **多级隐藏路径实测（目标 `'效果 > 模糊和锐化 > 方向模糊'`，子菜单未展开）**：
  - 实测返回 `LocateHit(matched_text='效果控件', score=0.92, elapsed_ms=487.4, method='ocr_local')`。
  - **原因定位** `[源码判断]`：`_build_query_variants()` 将路径拆出 `'效果'`，`_score_text_match()` 给予子串包含 `0.86+` 高分，导致在局部面板里把 `'效果控件'` 当成最终目标高亮了，既未识别“当前只看到父级”，也未限定顶部菜单 ROI。
- **空图标库实测**：`locate_icon_on_screen('stopwatch')` 直接返回 `None`，符合源码回退逻辑。
- **快捷键监听实测**：`GlobalHotkeyMonitor` 使用 Windows 虚拟键码解析，模拟 `Ctrl+Y` 与 `Ctrl+Space` 均正确触发 `step` 回调（未受控制字符转义影响）。
- **焦点、穿透与弹出菜单干扰实测**：
  - `LuminousCanvasLayer` 开启呼吸框高亮、切换 `spotlight=True` 全屏压暗时，前台窗口 `HWND` 始终保持一致（`same_fg=True`）；`WindowFromPoint` 在高亮中心点直接穿透到底层窗口（`ok_hi=True, ok_spot=True`）。
  - 在原生 Win32 弹出菜单（`#32768`）打开状态下，依次触发高亮层显现、重绘与全屏聚光灯，弹出菜单持续保持可见（`saw_menu=True, menu_alive_after_hi=True, menu_alive_after_spot=True`）。
  - 另起独立子进程运行 `WispHudCard`（模拟真实跨进程悬浮卡），在其首次弹出及切到第 2 步刷新时，前台窗口 `HWND` 不变且原生弹出菜单保持开启（`menu_alive_after_hud_show=True, menu_alive_after_step2=True`）。
  - **实测边界提醒**：以上验证的是**弹出与刷新过程**不抢焦点；如果用户用鼠标去点击 HUD 卡片上的按钮，宿主软件的弹出菜单按常规交互仍可能因“点击菜单外部”而收起（属交互机理判断，尚未在三款目标软件真机实测 `[推测 / 未验证]`）。

---

#### 任务 2：三款软件只读接口调研与“差异解释”示例

##### 2.1 Wisp 自主只读采集架构（不让对话助手直连软件）`[文档与架构判断]`
市面上常见的 `after-effects-mcp`、`blender-mcp`、`houdini-mcp` 本质都是“外部 MCP 壳 + 软件内轻量本地通信桥（Socket/HTTP/脚本面板）”。按照 Wisp 的定位，**完全不需要让外部对话助手连接这些带写入权限的 MCP**，而是由 Wisp 自身在本地通过只读白名单接口拉取轻量 JSON 摘要，再交给用户配置的 AI 做教学对比与原理解释：

- **After Effects**：
  - **接口**：ExtendScript DOM（稳定成熟，覆盖绝大多数版本）与逐步推进的 AE UXP API（新版本演进方向）。
  - **可只读数据**：`app.project` 工程结构、活动合成 `activeItem`（分辨率/帧率/时长/当前时间 `time`）、图层栈（名称/类型/开关/混合模式/父子级 `parent`/入出点）、`selectedLayers`、`selectedProperties`、效果栈 `ADBE Effect Parade`（通用 `matchName` 可跨中英文界面识别，避免语言差异）、各参数当前值 `value` / 关键帧时间与插值 / 表达式 `expression`。
  - **局限**：无原生常驻外部只读端口，通常需要一个轻型只读扩展或定时拉取桥接（且不可擅自改动用户现有插件目录或注册表，部署方式需谨慎）。
- **Blender**：
  - **接口**：原生内嵌 Python `bpy`；通过极简只读插件在本地监听回环端口，由主线程定时器（`bpy.app.timers`）安全读取并返回 JSON。
  - **可只读数据**：`bpy.context.scene`、集合与物体层级、`active_object` / `selected_objects`、当前模式（Object/Edit/Sculpt）、变换属性、修改器列表与各参数、材质与着色器节点树（节点类型/参数/Socket 连线关系）、几何节点树、关键帧 `fcurves`。
  - **变化监听**：`bpy.app.handlers.depsgraph_update_post`（依赖图更新后触发）与 `bpy.msgbus`（订阅具体属性变化），可低开销感知“用户刚做完某一步”。
- **Houdini**：
  - **接口**：HOM（`hou` Python API），官方自带远程 Python 通道 `hrpyc` 与内置轻量 Web 服务 `hwebserver`。
  - **可只读数据**：全路径节点网络（`hou.node()`）、当前选中节点 `hou.selectedNodes()`、当前显示/渲染标记（Display/Render Flag）、节点上下游连线端口、所有参数模板与求值（`parm.eval()` / `rawValue()` / 表达式 / VEX 代码字符串）、几何体属性摘要（点/面数、属性名列表，注意避免对重型节点强制触发耗时 Cook）、节点报错与警告信息。
  - **变化监听**：`hou.Node.addEventCallback` 等事件钩子，可监听参数改动、连线变更、子节点增删。

##### 2.2 具体步骤示例：如何对比预期与实际、解释差异而不判错 `[架构设计示例]`
以 **AE 教程步骤「给霓虹文字层添加高斯模糊，模糊度 ≈ 28.5，勾选重复边缘像素」** 为例：

1. **教程预期（结构化步骤模型）**：
   - 目标对象：文字层（或当前选中层）
   - 预期效果：`matchName = "ADBE Gaussian Blur 2"`（跨语言稳定标识）
   - 预期关键参数：`模糊度 ≈ 28.5`、`模糊维度 = 水平和垂直`、`重复边缘像素 = true`
   - 原理意图：让文字外缘柔和散开形成光晕底噪，同时防止画幅边缘出现暗边。
2. **用户实际操作后，Wisp 只读快照捕获到的真实状态（假设用户未完全照搬）**：
   - 情况 A（参数不同）：用户加了 `高斯模糊`，但把 `模糊度` 设成了 `12.0`，且未勾选 `重复边缘像素`。
   - 情况 B（等效替代/结构不同）：用户没加在文字层上，而是新建了调整图层加了 `快速方框模糊`（`ADBE Box Blur2`，半径 `15`，迭代 `3`）。
3. **Wisp 对比与助教式反馈（绝不直接标红“错误”）**：
   - 先做**结构化 Diff**（纯本地 0ms）：识别出“效果类型/所在图层/数值范围/开关项”的差异清单，不上传私有素材或完整工程，只把脱敏后的最小差异摘要交给用户配置的 AI。
   - **差异原理解释输出示例**：
     - 针对情况 A：“你已经成功给文字层加上了高斯模糊！目前模糊度 `12.0` 比教程的 `28.5` 更克制，字形轮廓会更清晰、发光扩散更收紧；如果你就是想要偏锐利的霓虹感可以保留。另外‘重复边缘像素’现在没勾，如果文字靠画面边缘很近，可能会出现一圈发黑的半透明边，勾上就能避免。”
     - 针对情况 B：“你用了调整图层 + 快速方框模糊，这也是实战里很常用的高效做法——方框模糊在迭代次数设为 3 时渲染更快、效果已经很接近高斯模糊；不过放在调整图层上会连带模糊它下方的所有背景层，如果你只想让文字单独发光，可以把它挪回文字层或做预合成。”

---

#### 任务 3：三款软件界面控件树与多级折叠项调查

##### 3.1 三个核心概念的严格区分
1. **场景树（Scene Graph / Project / Node Tree）**：创作数据本身的结构（如 AE 合成→图层→效果→参数；Blender 场景→物体→修改器/节点；Houdini `/obj`→SOP 节点→参数）。决定“作品里有什么”，**不包含屏幕上按钮在哪**。
2. **静态菜单定义（Static UI / Menu Definition）**：软件安装包或脚本里的菜单/面板蓝图（如 Houdini 的 `MainMenuCommon.xml`、Blender 的 `bl_ui` Python 菜单类）。决定“理论上有哪些路径和快捷键”，**不包含当前窗口是否展开或实时坐标**。
3. **运行时控件树（Runtime UI Control Tree）**：软件运行此刻实际渲染在屏幕上的 UI 元素树（含可见性、展开状态、像素坐标）。决定“此刻高亮框该画在屏幕哪个像素”。

##### 3.2 三款软件真实多级路径对比（未展开 vs 逐级展开）

> 以下三款软件的 UIA 与原生控件树结论主要来自官方文档与架构分析 `[文档与架构判断]`；因 AE 未开启私有实测、Blender 与 Houdini 本机未安装，**真机实测结果均标为 `[未验证]`**。

###### (1) After Effects 真实多级路径
- **路径 A（多级菜单）**：顶部菜单 `效果` → `模糊和锐化` → `高斯模糊`
- **路径 B（折叠面板）**：`效果控件` 面板 → 折叠组 `高斯模糊` → 子项 `模糊度` / `重复边缘像素`

| 检查方式 | 性质 | 名称 / 层级 | 展开状态 | 屏幕坐标 | 未展开时表现 | 逐级展开后表现 |
| --- | --- | --- | --- | --- | --- | --- |
| Windows UIA / MSAA | 直接读取 | 顶层菜单栏通常可读部分名称；面板内自绘折叠项与参数行多为单一画布，层级缺失 `[文档与架构判断/未验证]` | 面板内折叠箭头基本不可读 `[文档与架构判断/未验证]` | 仅主窗壳/顶栏可能粗略可读，子项不可靠 `[文档与架构判断/未验证]` | 读不到子菜单与折叠内参数 | 下拉菜单若走自绘层，子项暴露仍不稳定；面板内参数仍大概率不可见 |
| 原生接口（ExtendScript / UXP） | 直接读取 | **仅场景树可读**（知道图层上已有“高斯模糊”和“模糊度”），非 UI 控件树 `[文档与架构判断]` | **不可读**（无 `PropertyGroup` 展开状态属性）`[文档与架构判断]` | **不可读** `[文档与架构判断]` | 无法得知用户是否展开了该效果组 | 同左（仍无法读 UI 展开态与坐标） |
| 本地 RapidOCR | 画面识别 | 可识别屏幕上**当前可见**文字 `[实测(模拟界面)]` | 间接推断（扫不到子项即推测未展开或滚出视口） | **可直接输出像素框** `[实测(模拟界面)]` | 仅能看到父级（`效果` 或 `高斯模糊` 标题），看不到隐藏子项 | 每展开一级即可扫出并框选当前级子项 |

###### (2) Blender 真实多级路径
- **路径 A（多级菜单）**：`属性面板（修改器）` → `添加修改器` → `生成` → `倒角`
- **路径 B（折叠抽屉）**：`倒角修改器` 折叠卡片 → 子抽屉 `几何数据（Geometry）` → 选项 `钳制重叠（Clamp Overlap）`

| 检查方式 | 性质 | 名称 / 层级 | 展开状态 | 屏幕坐标 | 未展开时表现 | 逐级展开后表现 |
| --- | --- | --- | --- | --- | --- | --- |
| Windows UIA / MSAA | 直接读取 | **基本不可读**（OpenGL/Vulkan 全自绘，UIA 仅见顶层窗口）`[文档与架构判断/未验证]` | 不可读 | 不可读 | 仅可见主窗口 | 仍不可见内部菜单与抽屉控件 |
| 原生接口（`bpy`） | 直接读取 | 场景树完全可读；菜单/面板定义分散在 `bl_ui` Python `draw()` 代码中，无统一运行时树 `[文档与架构判断]` | **不可读**（`bpy.types.Panel` 不公开运行时 `is_closed`，仅注册时有 `DEFAULT_CLOSED`）`[文档与架构判断]` | 仅 `Area`/`Region` 粗区域坐标可读，单个按钮 `uiBut` 坐标**不公开** `[文档与架构判断]` | 仅能定位到“属性面板右侧 Region”大区域 | 仍无法给出单个子菜单项或复选框精确坐标（但可确认物体是否已加上倒角修改器及参数值） |
| 本地 RapidOCR | 画面识别 | 可识别屏幕可见文字（配合 `bpy` 提供的 `Region` 精确坐标可极大缩小 OCR 范围）`[架构判断/未验证]` | 间接推断 | **展开后可输出像素框** | 仅可见父级按钮/抽屉标题 | 逐级展开后逐级识别高亮 |

###### (3) SideFX Houdini 真实多级路径
- **路径 A（多级菜单）**：顶部菜单 `Modify` → `Combine`（静态定义位于 `MainMenuCommon.xml`）
- **路径 B（折叠参数文件夹）**：节点参数面板（如 `Scatter` / `PolyBevel`）→ 折叠 Folder `Output Attributes` → 具体复选框参数

| 检查方式 | 性质 | 名称 / 层级 | 展开状态 | 屏幕坐标 | 未展开时表现 | 逐级展开后表现 |
| --- | --- | --- | --- | --- | --- | --- |
| Windows UIA / MSAA | 直接读取 | 顶层菜单栏与标准 Qt 弹窗可读性明显好于 AE/Blender；复杂参数面板与节点画布仍受限 `[文档与架构判断/未验证]` | 部分标准 Qt 菜单/按钮可读，参数面板内混合自绘折叠项不稳定 `[文档与架构判断/未验证]` | 可读到的 Qt 控件通常带坐标 `[文档与架构判断/未验证]` | 未展开的子菜单与隐藏文件夹子项不生成或不可见 | 展开的顶栏/子菜单有望直接读出；参数面板子项需真机验证 |
| 原生接口（`hou` + `hou.qt`） | 直接读取 | **强**：`ParmTemplateGroup` 与 `containingFolderSetParmTuples()` 完整给出参数所属折叠文件夹层级；静态菜单可解析 XML `[文档与架构判断]` | **强**：折叠文件夹/Tab 自身状态可通过 HOM 文件夹参数读取 `[文档与架构判断]` | **部分可读**：主线程遍历 `hou.qt.ParmDialog` / `QApplication.allWidgets()` 并调用 `mapToGlobal` 可取部分输入控件坐标，但依赖内部 Qt 类名、跨版本易脆 `[文档与架构判断/未验证]` | 通过 HOM 可**直接知道目标参数藏在哪个未展开的 Folder 里**（这是 AE/Blender 做不到的优势） | 展开后可尝试按 Qt 控件或局部 OCR 获取屏幕坐标 |
| 本地 RapidOCR | 画面识别 | 可识别当前可见菜单与参数标签 `[推测/未验证]` | 间接推断 | **展开后可输出像素框** | 仅可见父级菜单或折叠 Folder 标题 | 展开后即可定位具体参数行 |

##### 3.3 隐藏项的跨软件通用解法：分级接力引导（Progressive Relay）
当目标藏在未展开的菜单或折叠面板中时，**完全可以先指向父级、等用户展开后再自动/半自动定位子项**，且不需要依赖脆弱的 UIA：
1. **结构化路径**：把多级目标存为有序数组（例如 `["效果", "模糊和锐化", "高斯模糊"]`），定位器只按当前指针 `level` 搜索对应这一级，**禁止同时把各级词混在一起打分**（解决本次实测发现的 `'效果'` 误命中 `'效果控件'` 问题）。
2. **ROI 约束防串面板**：第 0 级菜单限定在顶栏 ROI（或鼠标附近弹出区），参数折叠组限定在参数面板 ROI（Blender 甚至可由 `bpy` 直接给出精确的 `Region` 矩形）。
3. **展开检测与接力**：
   - 优先使用原生状态触发（如 Houdini 检测到 Folder 展开、或场景树已出现目标效果/节点直接进入下一阶段）；
   - 通用兜底用极轻量的局部图像差分（只比对父级下方/右侧小区域的像素变化，几乎零 CPU），检测到画面展开稳定约 150ms 后自动触发下一级局部 OCR（~150–300ms）照亮子项，同时保留 `Alt+R` 手动即扫。
4. **能用快捷搜索就绕过深菜单**：对 AE（FX Console）、Blender（F3）、Houdini（Tab 菜单），添加效果/节点优先走 `quick_search` 避免翻多层菜单；多级菜单/折叠抽屉接力主要用于“调整具体参数”或“找不到快捷命令”的场景。

---

### 五、待确认事项

1. **首个闭环验证目标软件**：是否同意优先用本机已安装的 **AE 2025（新建空白测试工程）** 做真机验证（实测 AE 自绘菜单的焦点零干扰、UIA 真实可见层级，以及只读场景快照可行性）？
2. **AE 只读桥接的部署边界**：此前项目约定“不修改 AE 插件目录与注册表”。若后续要让 Wisp 只读获取 AE 工程状态，希望优先探索**免安装/不改插件目录的临时运行脚本方式**，还是允许用户手动将单个只读脚本放入用户级 ScriptUI 目录？
3. **Blender / Houdini 真机测试计划**：当前本机未安装 Blender 与 Houdini 本体。后续是否需要安排安装任一款（或由用户在另一台机器上测），还是现阶段先聚焦 AE 跑通“引导 + 只读对比 + 原理解释”的完整范式，再横向复制到 Blender/Houdini？
4. **多级菜单定位修复优先级**：本次实测已确认 `overlay/locator.py` 在多级未展开路径上会误框选其他面板标题，且 `hotkey` 未校验前台窗口是否目标软件；这两项是否纳入下一轮开发任务？
