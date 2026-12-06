# TravelMind v5 同模型 A/B 优化效果评测报告

## 实验控制变量摘要

- 生成时间：`2026-12-06T08:34:36.267339+00:00`
- 对照组：Baseline B (`1e1358d`) vs Optimized C (`1dc366a`)
- 模型 / 提供商：`qwen3.8-flash` / `openai`
- 思考链配置：global=`disabled`，planner=`True`，structured=`json_mode`
- Redis 隔离：`True`（进程内本地缓存每组独立）

## L1 端到端真实生产链路对照（`run_stream`）

| 指标 | Baseline B (`1e1358d`) | Optimized C | 变化 / 提升 |
|---|---:|---:|---|
| 有效样本 / 总样本 | 14 / 14 | 12 / 14 | - |
| 端到端耗时 Mean | 42.08s | 33.65s | 1.25×（降 20.0%） |
| 端到端耗时 P50 | 45.01s | 32.70s | 1.38×（降 27.4%） |
| 平均 LLM 调用次数 | 5.43 | 5.92 | +0.490（+9.0%） |
| 平均总 Token 估算 | 16301.5 | 17002.2 | +700.700（+4.3%） |
| Reviewer 触发率 | 71.4% | 75.0% | +0.036（+5.0%） |
| 平均返工/评审轮次 | 1.43 | 1.50 | +0.071（+5.0%） |
| `risk_gate` 直出率（分母仅计入进入样本） | 0.0% | 0.0% | 0.000 |
| `spot_tips` 覆盖率（仅交付景点数>0） | 0.0% | 100.0% | +1.000 |
| 交付场景成功率 | 100.0% | 100.0% | 0.000（0.0%） |
| `clarify` 准确率 | 100.0% | 100.0% | 0.000（0.0%） |
| 不可行 `FAILED` 硬拒绝准确率 | 100.0% | 100.0% | 0.000（0.0%） |

### L1 节点级累计耗时对照（毫秒，累加每次执行）

| 节点 | B Mean (ms) | C Mean (ms) | B P50 (ms) | C P50 (ms) | 变化 |
|---|---:|---:|---:|---:|---|
| `attraction_search` | 656.0 | 325.1 | 688.7 | 324.6 | 2.02×（降 50.5%） |
| `candidate_react` | 4905.6 | 2177.7 | 5871.5 | 2672.9 | 2.25×（降 55.6%） |
| `candidate_ready` | 0.9 | 0.9 | 0.8 | 0.8 | 1.07×（降 6.5%） |
| `candidate_search` | 586.8 | 417.5 | 646.4 | 359.8 | 1.41×（降 28.9%） |
| `candidate_validator` | 8.2 | 8.4 | 9.2 | 6.3 | 0.97×（降 -2.6%） |
| `clarify` | 0.8 | 0.5 | 0.8 | 0.5 | 1.70×（降 41.0%） |
| `finalize` | N/A | 470.9 | N/A | 385.6 | N/A |
| `finalize_direct` | 3716.6 | 4.2 | 3450.5 | 4.3 | 874.49×（降 99.9%） |
| `finalize_total` | 3716.6 | 367.2 | 3450.5 | 332.3 | 10.12×（降 90.1%） |
| `intent` | 3952.7 | 4448.0 | 4025.5 | 3968.3 | 0.89×（降 -12.5%） |
| `main_meal_search` | 459.8 | 393.1 | 458.1 | 391.1 | 1.17×（降 14.5%） |
| `planner` | 21385.6 | 17255.2 | 17843.3 | 17257.6 | 1.24×（降 19.3%） |
| `query_rewrite` | 5058.1 | 2.4 | 4676.1 | 1.8 | 2143.28×（降 100.0%） |
| `reviewer` | 15057.7 | 8956.6 | 13815.8 | 7312.5 | 1.68×（降 40.5%） |
| `risk_gate` | 8.0 | 8.5 | 7.6 | 7.9 | 0.94×（降 -6.4%） |
| `route_distance_check` | 562.2 | 577.4 | 492.8 | 582.6 | 0.97×（降 -2.7%） |
| `snapshot_gate` | 10.7 | 13.9 | 9.9 | 12.7 | 0.77×（降 -30.1%） |
| `snapshot_reviewer` | 11.0 | 14.5 | 9.7 | 11.4 | 0.76×（降 -31.9%） |
| `snapshot_time_check` | N/A | 5.6 | N/A | 4.3 | N/A |
| `spot_tips` | N/A | 5715.1 | N/A | 4672.1 | N/A |
| `time_check` | N/A | 4234.8 | N/A | 3931.6 | N/A |
| `weather_search` | 302.0 | 263.6 | 299.1 | 268.9 | 1.15×（降 12.7%） |

## L1-Warm 同子进程二次缓存专项对照

| 组别 | Run 1 耗时 (Cold) | Run 2 耗时 (Warm) | 组内二次加速比 | Run 1 Token | Run 2 Token |
|---|---:|---:|---:|---:|---:|
| Baseline B | 49.54s | 143.22s | 0.35× | 18480.5 | 25662.5 |
| Optimized C | 57.30s | 40.42s | 1.42× | 29451.0 | 21585.5 |

## L2 冻结候选池质量护栏对照（`planner_risk_gate`, `v3`）

- 温度口径：复用 tests/eval/harness.py 原生默认温度（Planner=0.3，Reviewer/TimeCheck=0），与 tests/eval/run_trials.py 口径严格一致。

| 指标 | Baseline B (`1e1358d`) | Optimized C | 变化 |
|---|---:|---:|---|
| 硬约束通过率 HPR | 100.0% | 100.0% | 0.000（0.0%） |
| 池外实体率 OOR | 0.0% | 0.0% | 0.000 |
| 预期结果匹配率 OMR | 100.0% | 83.3% | -0.167（-16.7%） |
| 软质量均分 Soft Score | 86.44 | 88.17 | +1.730（+2.0%） |
| 安全负样本正确拒绝率 | 100.0% | 100.0% | 0.000（0.0%） |
| `risk_gate` 跳过审核率 | 0.0% | 20.0% | +0.200 |
| 平均 Reviewer 轮次 | 2.17 | 1.00 | -1.167（-53.9%） |
| 单例耗时 Mean / P50 | 42.07s / 34.49s | 18.85s / 15.86s | 2.23×（降 55.2%） |
| 平均 LLM 调用次数 | 4.33 | 3.00 | -1.330（-30.7%） |
| 平均总 Token | 11613.8 | 7595.2 | -4018.600（-34.6%） |

### L2 分 Case 对照

| Case ID | B Outcome (Label) | C Outcome (Label) | B Latency | C Latency |
|---|---|---|---:|---:|
| `lijiang-3d-allrain-history` | PARTIAL (MATCH) | PARTIAL (MATCH) | 75.09s | 45.47s |
| `lijiang-5d-sunny-slowpace` | SUCCESS_WITH_WARNINGS (MATCH) | SUCCESS_WITH_WARNINGS (MATCH) | 29.26s | 20.93s |
| `nanjing-3d-sunny-history` | SUCCESS (MATCH) | SUCCESS (MATCH) | 33.92s | 19.89s |
| `sanya-1d-indooronly-empty-pool-negative` | CORRECT_REJECT (MATCH) | CORRECT_REJECT (MATCH) | 13.85s | 11.84s |
| `shanghai-1d-sunny-nightlife` | SUCCESS_WITH_WARNINGS (MATCH) | FAILED (OVER_REJECT) | 65.22s | 4.10s |
| `shanghai-1d-twohour-three-must-negative` | CORRECT_REJECT (MATCH) | CORRECT_REJECT (MATCH) | 35.05s | 10.87s |

## L3 离线可控组件微基准（0 外部网络）

| 微基准项 | B P50 / P95 / Mean (ms) | C P50 / P95 / Mean (ms) | 加速比 / 降幅 | 关键计数 / 错误率对比 |
|---|---|---|---|---|
| `hotel_concurrent_and_cache` | 1002.5 / 1002.6 / 1002.5 | 205.6 / 206.4 / 205.5 | 4.88×（降 79.5%） | Warm Mean: B=1002.3ms (5.0 calls) → C=0.1ms (0.0 calls) |
| `ticket_timeout_and_cache` | 6012.8 / 6017.7 / 6012.5 | 1009.2 / 1009.9 / 1009.1 | 5.96×（降 83.2%） | slow_timed_out: B=0.0% → C=100.0%; warm_http: B=3.0 → C=0.0 |
| `query_rewrite_empty_profile` | 200.6 / 200.7 / 200.7 | 0.0 / 0.1 / 0.0 | 22294.11×（降 100.0%） | build/invoke: B=1.0/1.0 → C=0.0/0.0 |
| `finalize_failed_short_circuit` | 603.8 / 641.1 / 613.4 | 0.2 / 6.1 / 1.7 | 3392.37×（降 100.0%） | io_calls: B=3.0 → C=0.0 |
| `sqlite_concurrent_writes` | 1046.6 / 1277.3 / 1043.3 | 408.2 / 492.3 / 420.8 | 2.56×（降 61.0%） | lock_errors: B=0/1200 (0.0%) → C=0/1200 (0.0%) |
