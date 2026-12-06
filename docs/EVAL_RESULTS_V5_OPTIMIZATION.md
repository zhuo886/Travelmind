# v5 同模型（`qwen3.8-flash`）A/B 优化效果三层对照评测报告

> 脚本：`..\.venv\Scripts\python.exe -m tests.eval.opt_v5_benchmark --layer all --cold-k 2 --l3-k 5 --allow-external-calls`
> 产物：`evaluation/benchmarks/opt_v5/`（`summary.json`、`REPORT.md`、`raw_l1.json`、`raw_l1_warm.json`、`raw_l2.json`、`raw_l3.json`）
> 口径：严格同模型（`qwen3.8-flash`）对比优化前基线 `1e1358d`（Baseline B）与当前优化版 `1dc366a`（Optimized C）

---

## 1. 实验目标与控制变量声明

本轮评测旨在隔离模型升级带来的干扰，定量验证 TravelMind 从基线 `1e1358d` 到 `1dc366a`（涵盖基础设施连接池与 TTL 缓存、`query_rewrite` 短路与延迟初始化、`risk_gate` 强偏好正则收窄、`route_after_review` 死代码修复恢复 `time_check` 与 `spot_tips`、`finalize` 失败早退、SQLite WAL + `busy_timeout` 与结构化输出优化）的**纯代码与架构净收益**。

| 控制维度 | 实测配置（两组严格对齐） | 隔离说明 |
| :--- | :--- | :--- |
| 对照版本 | Baseline B (`1e1358d`) vs Optimized C (`1dc366a`) | B 组通过系统临时只读 `git worktree` 检出，Worker 顶部强制清洗 `sys.path` 并断言 `app.__file__` 归属目标工作树 |
| 模型与提供商 | `qwen3.8-flash` / `openai` | 通过内存解析 `.env.local` 透传子进程环境，不修改主工作树配置 |
| 推理与结构化模式 | `thinking_global=disabled`，`thinking_planner=True`，`structured_method=json_mode` | 两组完全一致 |
| 温度口径（L2） | 复用 `tests/eval/harness.py` 原生默认温度（Planner=`0.3`，Reviewer/TimeCheck=`0`） | 与 `tests/eval/run_trials.py` 口径严格一致，不修改生产默认配置 |
| 缓存与执行顺序 | `REDIS_URL=""`（每样本/序列独立子进程），按 Case 交替执行 `B → C` | 消除时间窗口漂移与跨进程 Redis 污染；进程内 TTL 缓存仅在 L1-Warm 与 L3 内受控生效 |
| 节点耗时口径 | 按每次 `stage` → `stage_summary` 累加 `node_ms`（`sum`）并记录 `node_calls` | 修正 `e2e_chain.py` 用 `max(...)` 低估多轮返工节点累计耗时的口径偏差 |

---

## 2. 核心结论摘要（全量聚合 vs 剔除瞬时断连配对口径）

真实外网跑测中，Optimized C 遇到 **3 例上游瞬时断连**（`OpenAIConnectionError: Connection error.`，分别出现在 L1 2 例与 L2 1 例，均发生在耗时 2–4s 的调用入口；详见 §3.2、§5.2 与 §7.1）。为避免粉饰或失真，下表同时给出 **`summary.json` 全量聚合口径** 与 **严格剔除瞬时 `OpenAIConnectionError` 后的配对净样本口径（Paired-Clean）**：

| 评测层 | 核心指标 | Baseline B (`1e1358d`) | Optimized C (`1dc366a`) | 变化 / 净增益 |
| :--- | :--- | :---: | :---: | :--- |
| **L1 端到端（全量聚合）** | 有效样本 / 总样本 | 14 / 14 | 12 / 14 | C 组 2 例 `OpenAIConnectionError` |
| **L1 端到端（全量聚合）** | 端到端耗时 Mean / P50 | 42.08s / 45.01s | **33.65s / 32.70s** | Mean **1.25×（-20.0%）**；P50 **1.38×（-27.4%）** |
| **L1 端到端（Paired-Clean, n=12）** | 端到端耗时 Mean / P50 | 39.66s / 45.01s | **33.65s / 32.70s** | Mean **1.18×（-15.1%）**；P50 **1.38×（-27.4%）** |
| **L1 端到端（交付与功能修复）** | `spot_tips` 覆盖率（交付景点数>0） | 0.0%（0/8） | **100.0%（7/7）** | 修复 `route_after_review` 死代码后从零恢复 |
| **L1 端到端（追问精确度）** | `nanjing-3d-history` 仅追问开始日期 | 0.0%（0/2） | **100.0%（1/1）** | 有效轮次不再重复追问「出行结束日期」 |
| **L1-Warm（同子进程二次运行）** | Run 2 Warm 耗时 Mean / 二次加速比 | 143.22s / 0.35× | **40.42s / 1.42×** | Run 2 对比 **3.54×（-71.8%）**（B 含 `246.72s` 长尾） |
| **L2 冻结候选池（全量 n=6）** | HPR / OOR / OMR / 软质量均分 | 100% / 0% / 100% / 86.44 | 100% / 0% / 83.3% / **88.17** | 1 例断连拉低 OMR；耗时 **2.23×（-55.2%）** |
| **L2 冻结候选池（Paired-Clean, n=5）** | OMR / 软质量均分 / 耗时 Mean | 100% / 85.25 / 37.44s | **100% / 88.17 / 21.80s** | 软质量 **+2.92**；耗时 **1.72×（-41.8%）**；Token **-21.3%** |
| **L3 离线微基准（0 外网, k=5）** | 5 项组件 P50 加速比 | 200.6ms – 6012.8ms | **0.009ms – 1009.2ms** | **2.56× – 22,294×**（并发 / 超时熔断 / 0-IO 短路 / WAL） |

> **关键说明**：Optimized C 在 L1 中恢复了原本在 `1e1358d` 被死代码跳过的 **`time_check`（均耗 4.23s）** 与 **`spot_tips`（均耗 5.72s）** 两个生产节点，因此 L1 的平均 LLM 调用次数（`5.43 → 5.92`，Paired-Clean `5.25 → 5.92`）与估算总 Token（`16,301.5 → 17,002.2`，Paired-Clean `14,639.9 → 17,002.2`）有预期内的边际增加；即便在承担这两项新增 LLM 节点开销后，端到端耗时 Mean 与 P50 依然净降 **20.0%（全量）/ 15.1%（Paired-Clean）** 与 **27.4%**。

---

## 3. L1 端到端真实生产链路评测（`run_stream`）

L1 采用 7 个冻结自然语言输入 × 2 轮（`cold_k=2`，每组 14 次独立子进程调用），走真实高德 API + 真实 `qwen3.8-flash` 推理。

### 3.1 聚合指标对照（全量有效样本 vs Paired-Clean）

| 指标 | Baseline B (n=14) | Baseline B (Paired-Clean n=12) | Optimized C (n=12) | 变化（相对全量 B / 相对 Paired-Clean B） |
| :--- | :---: | :---: | :---: | :--- |
| 有效样本 / 总样本 | 14 / 14 | 12 / 12 | 12 / 14 | C 组 2 例 `OpenAIConnectionError` |
| 端到端耗时 Mean | 42.081s | 39.656s | **33.650s** | **1.25×（-20.0%）** / **1.18×（-15.1%）** |
| 端到端耗时 P50 | 45.015s | 45.015s | **32.704s** | **1.38×（-27.4%）** / **1.38×（-27.4%）** |
| 端到端耗时 P95 | 77.649s | - | **63.389s** | -14.26s（-18.4%） |
| 平均 LLM 调用次数 | 5.43 | 5.25 | 5.92 | +0.49（+9.0%） / +0.67（+12.8%） |
| 平均总 Token 估算 | 16,301.5 | 14,639.9 | 17,002.2 | +700.7（+4.3%） / +2,362.3（+16.1%） |
| Reviewer 触发率 | 71.4%（10/14） | 75.0%（9/12） | 75.0%（9/12） | 持平（均在进入路线规划的样本上触发） |
| 平均返工/评审轮次 | 1.43 | 1.33 | 1.50 | +0.07 / +0.17（含 `time_check` 回归闭环后） |
| `risk_gate` 直出率（仅计进入样本） | 0.0%（0/10） | 0.0%（0/9） | 0.0%（0/9） | 0.0（受餐饮/修改类标志触发，见 §7.2） |
| `spot_tips` 覆盖率（交付景点数>0） | 0.0%（0/8） | 0.0%（0/7） | **100.0%（7/7）** | **+100.0pp** |
| 交付场景成功率 | 100.0%（8/8） | 100.0%（7/7） | **100.0%（7/7）** | 100% 稳定交付 |
| `clarify` 准确率 | 100.0%（4/4） | 100.0%（3/3） | **100.0%（3/3）** | 100% 命中澄清 |
| `nanjing-3d-history` 精确追问率 | 0.0%（0/2） | 0.0%（0/1） | **100.0%（1/1）** | 精确仅追问 `["出行开始日期"]` |
| 不可行 `FAILED` 硬拒绝准确率 | 100.0%（2/2） | 100.0%（2/2） | **100.0%（2/2）** | 100% 硬拒绝且执行 `finalize` 早退 |

### 3.2 7 个冻结场景逐轮明细

| Case ID | Round | B 状态 / 耗时 / Calls / Token | C 状态 / 耗时 / Calls / Token | 关键差异与实证现象 |
| :--- | :---: | :--- | :--- | :--- |
| `hangzhou-1d-date-hint` | R1 | `SUCCESS` / 55.47s / 8 / 22,149 | `SUCCESS_WITH_WARNINGS` / 59.66s / 10 / 31,898 | C 组触发 `time_check`（3.15s）与 `spot_tips`（4.28s, 2/2 覆盖） |
| `hangzhou-1d-date-hint` | R2 | `SUCCESS_WITH_WARNINGS` / 60.68s / 7 / 20,250 | `SUCCESS_WITH_WARNINGS` / **49.15s** / 10 / 31,516 | C 组多跑 `time_check`+`spot_tips` 仍快 **11.54s（-19.0%）** |
| `chengdu-weekend-tea` | R1 | `SUCCESS_WITH_WARNINGS` / 40.47s / 6 / 12,849 | `SUCCESS_WITH_WARNINGS` / 61.80s / 8 / 24,314 | C 组 `intent` 偶发慢（11.38s）且增加 `time_check`（4.71s）+`spot_tips`（8.11s） |
| `chengdu-weekend-tea` | R2 | `SUCCESS_WITH_WARNINGS` / 57.27s / 7 / 22,041 | `SUCCESS` / **42.38s** / 8 / 23,991 | C 组智能跳过 `time_check`，仅用 42.38s 产出 `SUCCESS` + 100% `spot_tips` |
| `beijing-2d-positive-pref` | R1 | `SUCCESS_WITH_WARNINGS` / 47.38s / 6 / 15,170 | `SUCCESS_WITH_WARNINGS` / **47.01s** / 7 / 17,082 | B 含 `preference_review`；C 已移除该标志，但因餐馆规则标志仍进审核（见 §7.2） |
| `beijing-2d-positive-pref` | R2 | `PARTIAL_SUCCESS` / **109.16s** / 12 / 52,144 | `ERROR` / 2.17s / 2 / 526 | C 组在 `intent` 阶段遭遇 `OpenAIConnectionError`；B 组返工 4 轮 |
| `suzhou-1d-strict-exclusion` | R1 | `SUCCESS_WITH_WARNINGS` / 60.48s / 8 / 27,416 | `SUCCESS_WITH_WARNINGS` / 65.34s / 11 / 39,557 | 强排他约束均进 Reviewer；C 组保留 `spot_tips`（1/1）与 `time_check`（4.87s） |
| `suzhou-1d-strict-exclusion` | R2 | `SUCCESS_WITH_WARNINGS` / 40.75s / 6 / 18,281 | `SUCCESS_WITH_WARNINGS` / **22.93s** / 5 / 10,130 | C 组 1 轮过审，耗时 **-43.7%**、Token **-44.6%**，仍含 `time_check`+`spot_tips` |
| `nanjing-3d-history` | R1 | `FAILED(clarify)` / 4.11s / 1 / 398 | `ERROR` / 2.17s / 2 / 530 | B 追问 `["出行开始日期", "出行结束日期"]`；C 组在 `intent` 阶段遭遇断连 |
| `nanjing-3d-history` | R2 | `FAILED(clarify)` / 3.91s / 1 / 398 | `FAILED(clarify)` / **3.65s** / 1 / 398 | **关键修复实证**：C 组 `missing_fields` 精确收敛为 `["出行开始日期"]` |
| `vague-request-clarify` | R1 | `FAILED(clarify)` / 3.81s / 1 / 383 | `FAILED(clarify)` / **3.56s** / 1 / 383 | 均 1 次调用精准追问目的地与起止日期 |
| `vague-request-clarify` | R2 | `FAILED(clarify)` / 5.23s / 1 / 383 | `FAILED(clarify)` / **3.74s** / 1 / 383 | 同上，0 编造目的地 |
| `shanghai-1d-infeasible-hardreject` | R1 | `FAILED(L0)` / 42.65s / 5 / 12,924 | `FAILED(L0)` / **23.03s** / 5 / 12,417 | C 组 `finalize_direct` 早退 `3300.1ms → 6.8ms`，总耗时 **-46.0%** |
| `shanghai-1d-infeasible-hardreject` | R2 | `FAILED(L0)` / 57.78s / 7 / 23,435 | `FAILED(L0)` / **21.57s** / 4 / 11,957 | C 组 `finalize_direct` 早退 `3733.9ms → 1.7ms`，总耗时 **-62.7%**（均值 **-55.6%**） |

### 3.3 L1 节点级累计耗时剖析（全量有效口径，单位 ms）

| 节点 | B Mean (ms) | C Mean (ms) | B P50 (ms) | C P50 (ms) | 变化 / 加速比 | 归因说明 |
| :--- | ---: | ---: | ---: | ---: | :--- | :--- |
| `query_rewrite` | 5,058.1 | **2.4** | 4,676.1 | **1.8** | **2143.28×（降 100.0%）** | 空画像延迟初始化 + 0-LLM 短路彻底消除无效 LLM 调用 |
| `finalize_total` | 3,716.6 | **367.2** | 3,450.5 | **332.3** | **10.12×（降 90.1%）** | 酒店 5 路并发 + 门票/酒店本地缓存 + `FAILED` 样本 0-I/O 早退（`finalize_direct` `3716.6ms → 4.2ms`） |
| `candidate_react` | 4,905.6 | **2,177.7** | 5,871.5 | **2,672.9** | **2.25×（降 55.6%）** | 补查预算与并发检索收敛，平均单场景节省 ~2.73s |
| `attraction_search` | 656.0 | **325.1** | 688.7 | **324.6** | **2.02×（降 50.5%）** | 共享 `httpx` 连接池消除 TLS 重复握手（冷启动即减半） |
| `candidate_search` | 586.8 | **417.5** | 646.4 | **359.8** | **1.41×（降 28.9%）** | 同上，候选补查单次 POI 请求延迟下降 |
| `main_meal_search` | 459.8 | **393.1** | 458.1 | **391.1** | **1.17×（降 14.5%）** | 同上，餐馆检索复用连接池 |
| `weather_search` | 302.0 | **263.6** | 299.1 | **268.9** | **1.15×（降 12.7%）** | 同上，高德天气接口复用连接池 |
| `planner` | 21,385.6 | **17,255.2** | 17,843.3 | **17,257.6** | **1.24×（降 19.3%）** | 提示词与返工收敛优化；Paired-Clean 口径为 `17,879.3ms → 17,255.2ms`（-3.5%） |
| `reviewer` | 15,057.7 | **8,956.6** | 13,815.8 | **7,312.5** | **1.68×（降 40.5%）** | 审核结构精简与返工轮次收敛；Paired-Clean 口径为 `13,240.6ms → 8,956.6ms`（-32.4%） |
| `intent` | 3,952.7 | 4,448.0 | 4,025.5 | **3,968.3** | 0.89×（均值受 C 组 `chengdu` R1 `11.38s` 长尾拉高，P50 略降 1.4%） | 上游模型单次调用正常波动 |
| `risk_gate` | 8.0 | 8.5 | 7.6 | 7.9 | 0.94× | 纯规则门控保持 <10ms |
| `time_check` | N/A (0/10) | **4,234.8** (6/9) | N/A | **3,931.6** | 从静默失效恢复至按需生效 | 修复 `route_after_review` 死代码 + `_needs_llm_time_check` 选择性触发 |
| `spot_tips` | N/A (0/8) | **5,715.1** (7/7) | N/A | **4,672.1** | 从 0% 恢复至 100% | 同上，交付场景 100% 产出景点实用贴士 |

> **重点场景剖析**：
> 1. **`shanghai-1d-infeasible-hardreject`（不可行硬拒绝）**：均值从 **50.22s 降至 22.30s（`-55.6%`，2.25×）**，LLM 调用 `6.0 → 4.5`，Token `18,179.5 → 12,187.0`（`-33.0%`）；其中 `finalize_direct` 从 `3,516.97ms` 降至 **`4.25ms`（`-99.9%`）**，证明 `FAILED` 早退不再白白执行酒店、门票与路距补全 I/O。
> 2. **`nanjing-3d-history`（缺日期但已给天数）**：Baseline B 两轮均追问 `["出行开始日期", "出行结束日期"]`（精确率 0%）；Optimized C 有效轮次精准收敛为 `["出行开始日期"]`（精确率 100%），消除重复追问缺陷。

---

## 4. L1-Warm 同子进程二次缓存专项对照

针对 `beijing-2d-positive-pref` 与 `chengdu-weekend-tea` 各启动 1 个独立子进程连续调用 2 次 `run_stream`（`Run 1 Cold → Run 2 Warm`），实测进程内 TTL 缓存与连接池复用收益（两组均 4/4 成功，0 异常）：

| 组别 / 场景 | Run 1 Cold 耗时 | Run 2 Warm 耗时 | 组内二次加速比 | Run 1 Token / Calls | Run 2 Token / Calls | 关键节点缓存实证 |
| :--- | ---: | ---: | :---: | :---: | :---: | :--- |
| **Baseline B 汇总** | 49.54s | 143.22s | 0.35×（-189.1%） | 18,480.5 / 6.5 | 25,662.5 / 8.5 | 无进程内数据缓存，且 `chengdu` Run 2 遇长尾 |
| **Optimized C 汇总** | 57.30s | **40.42s** | **1.42×（-29.5%）** | 29,451.0 / 10.0 | **21,585.5 / 7.5** | Warm 阶段耗时对比 B 组 **3.54×（-71.8%）** |
| B · `beijing-2d-positive-pref` | 43.88s | 39.71s | 1.10×（-9.5%） | 14,900 / 6 | 14,782 / 6 | `attraction_search`：`663.8ms → 680.9ms`（无缓存） |
| C · `beijing-2d-positive-pref` | 69.64s | **45.81s** | **1.52×（-34.2%）** | 34,496 / 11 | 29,231 / 9 | `attraction_search` **`593.9ms → 6.7ms`（-98.9%）**；`candidate_search` **`698.1ms → 10.2ms`（-98.5%）** |
| B · `chengdu-weekend-tea` | 55.20s | **246.72s** | 0.22×（-347.0%） | 22,061 / 7 | 36,543 / 11 | 遭遇长尾：见下方拆解 |
| C · `chengdu-weekend-tea` | 44.95s | **35.02s** | **1.28×（-22.1%）** | 24,406 / 9 | **13,940 / 6** | `attraction_search` **`307.2ms → 8.2ms`（-97.3%）**；`planner` `17.15s → 12.13s` |

- **`baseline_B` `chengdu-weekend-tea` Run 2 `246.72s` 长尾归因**：并非单点卡死，而是三项因素叠加所致——(1) 基线组未短路 `query_rewrite`，该节点单次上游调用耗时 **`64.56s`**（64,563.7ms）；(2) `candidate_react` 紧随其后耗时 **`64.53s`**（64,533.5ms）；(3) 进入 `planner ⇄ reviewer` 循环后打了 **4 轮全量返工**（`planner` 累计 `69.19s` + `reviewer` 累计 `37.50s` + `finalize_direct` `5.94s`），总计 11 次 LLM 调用。
- **Optimized C 的双向改进与边界**：C 组在 Run 2 中凭借高德 POI/天气/酒店/门票本地缓存与连接池复用，将检索类确定性节点压至毫秒级（`attraction_search` `6.7–8.2ms`），`finalize` 稳定在 `0.60–0.75s`；同时 `beijing` Run 1 耗时 69.64s 实测暴露了 `time_check` 3 轮修正在闭园冲突（雍和宫 16:30 闭园）上的真实质量价值（共 17.20s）。不过也可见：Warm 阶段耗时大头仍在规划与审核 LLM 调用（占比 >70%）。

---

## 5. L2 冻结候选池质量护栏对照（`planner_risk_gate`, `v3`）

L2 固定 6 例 `v3` fixture（4 例可行场景 + 2 例下界可证不可行安全负样本），绕过外部 POI/天气联网波动，纯粹检验规划、门控与审核闭环质量与效率。温度口径严格复用 `tests/eval/harness.py` 原生默认温度（Planner=`0.3`，Reviewer/TimeCheck=`0`）。

### 5.1 聚合对比（全量 6 例 vs 剔除断连 5 例配对口径）

| 指标 | B (n=6 全量) | C (n=6 全量) | 变化 (全量) | B (Paired-Clean n=5) | C (Paired-Clean n=5) | 变化 (Paired-Clean) |
| :--- | :---: | :---: | :--- | :---: | :---: | :--- |
| 硬约束通过率 HPR | 100.0% (4/4) | 100.0% (3/3) | 持平（0.0pp） | 100.0% (3/3) | 100.0% (3/3) | 持平（0.0pp） |
| 池外实体率 OOR | 0.0% (0/21) | 0.0% (0/22) | 持平（0.0pp） | 0.0% (0/19) | 0.0% (0/22) | 持平（0.0pp） |
| 预期结果匹配率 OMR | 100.0% (6/6) | 83.3% (5/6) | -16.7pp（1 例断连） | 100.0% (5/5) | **100.0% (5/5)** | **持平（100% 匹配）** |
| 软质量均分 Soft Score | 86.44 (n=4) | **88.17** (n=3) | +1.73（+2.0%） | 85.25 (n=3) | **88.17** (n=3) | **+2.92（+3.4%）** |
| 安全负样本正确拒绝率 | 100.0% (2/2) | **100.0% (2/2)** | 持平（0.0pp） | 100.0% (2/2) | **100.0% (2/2)** | 持平（0.0pp） |
| `risk_gate` 跳过审核率 | 0.0% (0/6) | **20.0% (1/5)** | **+20.0pp** | 0.0% (0/5) | **20.0% (1/5)** | **+20.0pp** |
| 平均 Reviewer 调用轮次 | 2.17 | **1.00** | -1.17（-53.9%） | 2.00 | **1.20** | **-0.80（-40.0%）** |
| 单例耗时 Mean / P50 | 42.07s / 34.49s | **18.85s / 15.86s** | **2.23×（-55.2%）** | 37.44s / 33.92s | **21.80s / 19.89s** | **1.72×（-41.8%）** / **1.71×** |
| 平均 LLM 调用次数 | 4.33 | **3.00** | -1.33（-30.7%） | 4.00 | **3.20** | **-0.80（-20.0%）** |
| 平均总 Token | 11,613.8 | **7,595.2** | -4,018.6（-34.6%） | 10,356.2 | **8,147.0** | **-2,209.2（-21.3%）** |

### 5.2 分 Case 明细

| Case ID | B 结果 / 耗时 / Calls / Token / Rev | C 结果 / 耗时 / Calls / Token / Rev | 关键说明 |
| :--- | :--- | :--- | :--- |
| `nanjing-3d-sunny-history` | `SUCCESS (MATCH)` / 33.92s / 4 / 10,699 / 2 | `SUCCESS (MATCH)` / **19.89s** / 3 / 6,328 / 1 | C 组首版即无 L0/L1（100 分），经 1 次审核+1 次 `time_check` 交付，耗时 **-41.3%** |
| `lijiang-5d-sunny-slowpace` | `SUCCESS_WITH_WARNINGS (MATCH)` / 29.26s / 2 / 6,426 / 1 | `SUCCESS_WITH_WARNINGS (MATCH)` / **20.93s** / 3 / 8,884 / 1 | C 组首版软质量分 **100.0 vs 90.0**，耗时 **-28.5%** |
| `lijiang-3d-allrain-history` | `PARTIAL (MATCH)` / 75.09s / 8 / 25,174 / 4 | `PARTIAL (MATCH)` / **45.47s** / 6 / 20,170 / 3 | C 组 `reviewer` 减 1 轮，耗时 **-39.4%**，Token **-19.9%** |
| `shanghai-1d-twohour-three-must-negative` | `CORRECT_REJECT (MATCH)` / 35.06s / 4 / 6,919 / 2 | `CORRECT_REJECT (MATCH)` / **10.87s** / 1 / 1,587 / **0** | **门控直出拒绝典范**：C 组移除泛化 `preference_review` 后 `risk_gate_skipped=True`，0 次 Reviewer 调用即直接硬拒绝，耗时 **-69.0%**、Token **-77.1%** |
| `sanya-1d-indooronly-empty-pool-negative` | `CORRECT_REJECT (MATCH)` / 13.85s / 2 / 2,563 / 1 | `CORRECT_REJECT (MATCH)` / **11.84s** / 3 / 3,766 / 1 | 均首轮准确硬拒绝 |
| `shanghai-1d-sunny-nightlife` | `SUCCESS_WITH_WARNINGS (MATCH)` / 65.22s / 6 / 17,902 / 3 | `FAILED (OVER_REJECT)` / **4.10s** / 2 / 4,836 / 0 | C 组在运行前段遭遇 **`OpenAIConnectionError: Connection error.`**（`mode_effective="none"`、`nodes_entered=[]`），属外部网络瞬时断连而非逻辑退化 |

---

## 6. L3 离线可控组件微基准（5 项，0 外部网络，`k=5`）

L3 在严格禁用 Redis（`cache._get_redis = lambda: None`）及每轮清空本地缓存的条件下，以可控桩延迟（`200ms` / `150ms` / `6000ms` 挂死）量化纯代码层在并发、超时熔断、0-LLM/0-IO 短路与 SQLite WAL 写入上的确定性收益：

| 微基准项 | B P50 / P95 / Mean (ms) | C P50 / P95 / Mean (ms) | 加速比 / 降幅 (P50) | 关键计数 / 错误率 / Warm 对比 |
| :--- | :---: | :---: | :---: | :--- |
| `hotel_concurrent_and_cache` | 1002.5 / 1002.6 / 1002.5 | **205.6 / 206.4 / 205.5** | **4.88×（降 79.5%）** | 5 路并发使 Cold 5×200ms→1×200ms；Warm Mean: B=`1002.3ms` (5 calls) → C=**`0.05ms`** (**0 calls**，19,653×) |
| `ticket_timeout_and_cache` | 6012.8 / 6017.7 / 6012.5 | **1009.2 / 1009.9 / 1009.1** | **5.96×（降 83.2%）** | 「卡死景」(6000ms) 超时熔断率: B=`0.0%` → C=**`100.0%`**（快景 3/3 保留）；Warm Mean: B=`154.0ms` (3 http) → C=**`1.74ms`** (**0 http**，88.35×) |
| `query_rewrite_empty_profile` | 200.6 / 200.7 / 200.7 | **0.009 / 0.051 / 0.020** | **22,294×（降 100.0%）** | `build_structured_llm` / `invoke` 次数: B=`1.0 / 1.0` → C=**`0.0 / 0.0`** |
| `finalize_failed_short_circuit` | 603.8 / 641.1 / 613.4 | **0.178 / 6.147 / 1.665** | **3,392×（降 100.0%）** | `FAILED` 状态外部 I/O 调用: B=`3.0`（酒店+门票+路距）→ C=**`0.0`** |
| `sqlite_concurrent_writes` | 1046.6 / 1277.3 / 1043.3 | **408.2 / 492.3 / 420.8** | **2.56×（降 61.0%）** | 16 线程×15 次×5 轮 = 1,200 次并发读写：两组 `lock_errors` 均为 `0/1200 (0.0%)`，WAL + `busy_timeout=5000` 写入吞吐 **×2.48** |

---

## 7. 实测边界现象与残余优化空间（不粉饰）

1. **`OpenAIConnectionError` 未被重试逻辑覆盖（本次 L1 2 例 + L2 1 例中断主因）**：
   - `tests/eval/opt_v5_benchmark.py` 中的 `_is_rate_limit` 仅对 `429` / `ratelimit` 退避重试，而上游中转偶尔出现的 TCP/TLS 瞬断（`OpenAIConnectionError: Connection error.`，2–4s 即抛出）未被评测重试或底层 `app/llm/openai.py` 跨连接重建策略覆盖。后续可在生产 LLM 客户端对瞬时连接异常增加轻量指数退避与连接池重建兜底。
2. **L1 下 `risk_gate` 直出率仍为 `0%`，`beijing-2d-positive-pref` 仍进入 Reviewer**：
   - 核查 `risk_flags` 可见优化确实生效：`baseline_B` 在 `beijing-2d-positive-pref` 全 4 次（2 Cold + 2 Warm）运行中均携带 `"preference_review"`；`optimized_C` 通过收窄 `_STRONG_PREFERENCE_RE`，已**彻底消除了正偏好触发的 `"preference_review"`**。
   - 但在真实 L1 链路（含餐馆联合排期）中，C 组仍因 `meal_opening_conflict`、`meal_preference_conflict`（如用户写「特色小吃」而高德返回餐馆 `keytag/type/keywords` 未字面包含「特色」或「小吃」子串）以及返工后 `route_modify_opinion` 触发的 `user_modification` 而升级到 Reviewer（导致 L1 `risk_gate_direct_pass_rate = 0.0%`）。此外，`finalizer.py` 在构造 `audit_policy` 时重算 `_route_risk_flags(state)`，会将 Reviewer 产生的 `route_modify_opinion` 反映为 `user_modification`。而 L2 无餐馆联合排期时，`risk_gate` 跳过率已体现出 `0% → 20%` 的实际分流效果。后续可优化餐饮标签同义词匹配（如「小吃/面馆/老字号/地方菜」）以释放正向偏好样本的直出潜力。
3. **`time_check` 与 `spot_tips` 恢复生效带来的边际 LLM/Token 开销**：
   - 在 `1e1358d` 中，由于 `route_after_review` 存在死代码分支，所有经过 Reviewer 的路线均跳过了 `time_check`（0/10）与 `spot_tips`（0/8）；`1dc366a` 修复后，C 组在 L1 上 `spot_tips` 恢复至 **100%（7/7）**、`time_check` 按需触发 **6/9**（Mean `4.23s`），直接带来了额外 ~9.95s 与 ~2,360 tokens 的功能兑现成本。这也提示后续可将 `spot_tips` 改为非阻塞并行预取或流式后置生成，进一步压缩核心交付 TTFT。
4. **L1-Warm 二次加速上限受限于 Planner/Reviewer LLM 耗时**：
   - 高德 POI/天气/酒店/门票本地缓存命中后，确定性检索节点已压缩至 `6–10ms` 级别（-97% ~ -99%），但 Warm Run 2 中 `planner`（12.1–17.9s）与 `reviewer`（4.8–10.2s）仍占端到端耗时 >70%。后续要突破 10s 级热响应，需结合路线模板缓存或流式草稿增量生成。
5. **小样本量与 L2 `n=1` 波动边界**：
   - 本次 L1 `cold_k=2`、L2 `k=1`，且 `shanghai-1d-sunny-nightlife` C 组遇断连，L2 的硬约束通过率、安全拒绝率与 L1 的 `nanjing` 精确追问率在当前样本规模下体现的是**趋势验证与回归护栏**，不适宜外推为大样本稳态 SLA。

---

## 8. 一键复现与工程测试基线

```powershell
# 1. 全量离线单测（0 外网，包含评测与性能优化全套回归）
..\.venv\Scripts\python.exe -m pytest -q tests
# 实测输出：275 passed（33 个 tests/test_*.py 测试模块，含 15 个评测相关模块）

# 2. 离线跑测矩阵预演（0 外网、0 worktree 创建）
..\.venv\Scripts\python.exe -m tests.eval.opt_v5_benchmark --dry-run

# 3. 仅运行 L3 离线可控微基准（0 外网）
..\.venv\Scripts\python.exe -m tests.eval.opt_v5_benchmark --layer l3 --l3-k 5 --out evaluation/benchmarks/opt_v5

# 4. 完整复现 L1 + L1-Warm + L2 + L3 同模型 A/B 三层评测（需配置 .env.local，消耗外部 API 额度）
..\.venv\Scripts\python.exe -m tests.eval.opt_v5_benchmark --layer all --cold-k 2 --l3-k 5 --allow-external-calls --out evaluation/benchmarks/opt_v5
```
