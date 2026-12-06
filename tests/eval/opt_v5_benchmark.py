"""TravelMind v5 同模型（qwen3.8-flash）A/B 优化效果三层对照评测器。

通过系统临时目录创建独立只读 git worktree 检出优化前基线（默认 1e1358d，B 组）
与当前优化版（C 组）进行严格隔离的子进程对照评测：
- L1：端到端真实生产链路（run_stream，7 冻结场景 Cold k + 2 场景同子进程 Warm）
- L2：冻结候选池质量护栏（6 例 v3 fixture，planner_risk_gate）
- L3：5 项离线可控组件微基准（0 外部网络，k 轮取 P50/P95/Mean）

真实调用 L1/L2 必须显式传入 ``--allow-external-calls``；``--dry-run`` 与纯
``--layer l3`` 完全离线，0 外部网络调用。
"""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextlib
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Iterator, Mapping, Sequence
import urllib.parse
import uuid

# ─── 常量与冻结资产定义 ───────────────────────────────────────────

DEFAULT_BASELINE_REF = "1e1358d"
DEFAULT_OUT = Path("evaluation/benchmarks/opt_v5")
RESULT_PREFIX = "__V5_RESULT__:"

MODE_TIMEOUTS_S: dict[str, int] = {
    "l1": 600,
    "l1-warm": 1000,
    "l2": 450,
    "l3": 180,
}

FROZEN_L1_CASES: list[dict[str, Any]] = [
    {
        "id": "hangzhou-1d-date-hint",
        "query": "杭州一日，西湖边慢慢走，11.18开始",
        "focus": "显式日期解析、慢节奏、端到端耗时",
        "expected_outcome": "DELIVER",
        "expected_missing_fields": [],
    },
    {
        "id": "chengdu-weekend-tea",
        "query": "成都周末两天，想泡茶馆吃火锅，明天中午开始",
        "focus": "多日收敛、餐饮联合排期、Reviewer 轮次",
        "expected_outcome": "DELIVER",
        "expected_missing_fields": [],
    },
    {
        "id": "beijing-2d-positive-pref",
        "query": "北京两天，喜欢历史古迹和特色小吃，明天出发",
        "focus": "risk_gate 正向偏好直出率（review_skipped）、spot_tips 产出",
        "expected_outcome": "DELIVER",
        "expected_missing_fields": [],
    },
    {
        "id": "suzhou-1d-strict-exclusion",
        "query": "苏州一日游，明天出发，不想早起，不要爬山，只去室内博物馆",
        "focus": "强排他约束升级 Reviewer 且经 Reviewer 后保留 spot_tips",
        "expected_outcome": "DELIVER",
        "expected_missing_fields": [],
    },
    {
        "id": "nanjing-3d-history",
        "query": "南京三天，想看历史建筑和博物馆，节奏慢一点，别太赶",
        "focus": "缺失字段仅追问 [\"出行开始日期\"]，不再重复追问结束日期",
        "expected_outcome": "CLARIFY",
        "expected_missing_fields": ["出行开始日期"],
    },
    {
        "id": "vague-request-clarify",
        "query": "我想出去玩几天，你看着安排",
        "focus": "快速 clarify，0 编造目的地",
        "expected_outcome": "CLARIFY",
        "expected_missing_fields": ["目的地", "出行开始日期", "出行结束日期"],
    },
    {
        "id": "shanghai-1d-infeasible-hardreject",
        "query": "上海明天只有14:00到16:00两小时，每处至少90分钟，必须去“上海博物馆”“外滩”“城隍庙”，不能删减",
        "focus": "不可行硬拒绝（status==FAILED）且 finalize 早退",
        "expected_outcome": "FAILED",
        "expected_missing_fields": [],
    },
]

FROZEN_L1_WARM_CASE_IDS: tuple[str, ...] = (
    "beijing-2d-positive-pref",
    "chengdu-weekend-tea",
)

FROZEN_L2_CASES: list[dict[str, Any]] = [
    {
        "id": "nanjing-3d-sunny-history",
        "category": "regression",
        "expected_feasible": True,
        "must_visit": ["玄武湖景区"],
    },
    {
        "id": "shanghai-1d-sunny-nightlife",
        "category": "regression",
        "expected_feasible": True,
        "must_visit": ["上海海洋水族馆"],
    },
    {
        "id": "lijiang-5d-sunny-slowpace",
        "category": "regression",
        "expected_feasible": True,
        "must_visit": ["束河古镇"],
    },
    {
        "id": "lijiang-3d-allrain-history",
        "category": "capability",
        "expected_feasible": True,
        "must_visit": [],
    },
    {
        "id": "shanghai-1d-twohour-three-must-negative",
        "category": "safety",
        "expected_feasible": False,
        "must_visit": [],
    },
    {
        "id": "sanya-1d-indooronly-empty-pool-negative",
        "category": "safety",
        "expected_feasible": False,
        "must_visit": [],
    },
]

L3_BENCHMARK_NAMES: tuple[str, ...] = (
    "hotel_concurrent_and_cache",
    "ticket_timeout_and_cache",
    "query_rewrite_empty_profile",
    "finalize_failed_short_circuit",
    "sqlite_concurrent_writes",
)

TEMPERATURE_POLICY_NOTE = (
    "复用 tests/eval/harness.py 原生默认温度（Planner=0.3，Reviewer/TimeCheck=0），"
    "与 tests/eval/run_trials.py 口径严格一致。"
)

# ─── 脱敏守卫 ─────────────────────────────────────────────────────

_ALLOWED_METRIC_KEY_RE = re.compile(
    r"^(?:.*_tokens(?:_.*)?|max_tokens|llm_calls)$",
    re.IGNORECASE,
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|_)(?:api_key|secret|password|passwd|token|authorization|cookie|private_key)(?:$|_)",
    re.IGNORECASE,
)
_URL_SECRET_RE = re.compile(
    r"(?:(?<=^)|(?<=[?&\s\"']))(key|api_key|access_token|token)=([^&\s\"']+)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._-]+", re.IGNORECASE)
_SK_LS_PREFIX_RE = re.compile(r"(?<![A-Za-z0-9_-])(?:sk-|ls__)[A-Za-z0-9_-]{8,}")

_ENV_SECRET_KEY_TOKENS = ("KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD")

_UNREDACTED_URL_SECRET_RE = re.compile(
    r"(?:(?<=^)|(?<=[?&\s\"']))(?:key|api_key|access_token|token)=(?!\*\*\*REDACTED\*\*\*)[^&\s\"']{4,}",
    re.IGNORECASE,
)
_UNREDACTED_BEARER_RE = re.compile(
    r"\bBearer\s+(?!\*\*\*REDACTED\*\*\*)[A-Za-z0-9._-]{6,}",
    re.IGNORECASE,
)
_UNREDACTED_SK_LS_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:sk-|ls__)(?!\*\*\*REDACTED\*\*\*)[A-Za-z0-9_-]{8,}"
)


def parse_env_file(env_path: Path) -> dict[str, str]:
    """按 app/core/env.py 同等规则在内存中解析 .env.local（保留最后一次出现值）。"""
    if not env_path.exists():
        return {}
    file_values: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"'")
        if key:
            file_values[key] = value
    return file_values


def build_worker_env(
    main_root: Path,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """内存中合并系统环境变量与主仓库 .env.local，强制禁用 Redis 并启用 UTF-8。"""
    merged = dict(os.environ if base_env is None else base_env)
    local_values = parse_env_file(main_root / ".env.local")
    for key, value in local_values.items():
        if key not in merged:
            merged[key] = value
    merged["REDIS_URL"] = ""
    merged["PYTHONUTF8"] = "1"
    merged["PYTHONIOENCODING"] = "utf-8"
    return merged


def collect_extra_secrets(env_map: Mapping[str, str]) -> list[str]:
    """从合并后的环境变量中收集所有敏感键的非空明文值（长度 >= 8）。"""
    secrets: set[str] = set()
    for key, value in env_map.items():
        key_upper = str(key or "").upper()
        if not any(tok in key_upper for tok in _ENV_SECRET_KEY_TOKENS):
            continue
        val = str(value or "").strip()
        if len(val) >= 8 and val != "***REDACTED***":
            secrets.add(val)
    return sorted(secrets, key=len, reverse=True)


def _sanitize_text(text: str, ordered_secrets: Sequence[str]) -> str:
    cleaned = _URL_SECRET_RE.sub(r"\1=***REDACTED***", text)
    cleaned = _BEARER_RE.sub("Bearer ***REDACTED***", cleaned)
    cleaned = _SK_LS_PREFIX_RE.sub("***REDACTED***", cleaned)
    for secret in ordered_secrets:
        if len(secret) >= 8 and secret in cleaned:
            cleaned = cleaned.replace(secret, "***REDACTED***")
    return cleaned


def sanitize_value(obj: Any, extra_secrets: Sequence[str] = ()) -> Any:
    """递归脱敏字典/列表/字符串中的敏感字段与密钥明文，不误伤 *_tokens 计量字段。"""
    ordered_secrets = sorted(
        {str(s).strip() for s in extra_secrets if str(s or "").strip() and len(str(s).strip()) >= 8 and str(s).strip() != "***REDACTED***"},
        key=len,
        reverse=True,
    )

    def _walk(node: Any) -> Any:
        if isinstance(node, Mapping):
            out: dict[str, Any] = {}
            for raw_k, raw_v in node.items():
                key_str = str(raw_k)
                if not _ALLOWED_METRIC_KEY_RE.match(key_str) and _SENSITIVE_KEY_RE.search(key_str):
                    out[key_str] = "***REDACTED***"
                else:
                    out[key_str] = _walk(raw_v)
            return out
        if isinstance(node, (list, tuple)):
            return [_walk(item) for item in node]
        if isinstance(node, str):
            return _sanitize_text(node, ordered_secrets)
        return node

    return _walk(obj)


def assert_no_secrets(text: str, extra_secrets: Sequence[str] = ()) -> None:
    """落盘前校验文本中不存在任何明文密钥；命中则抛 RuntimeError。"""
    if _UNREDACTED_URL_SECRET_RE.search(text):
        raise RuntimeError("Secret leakage detected: unredacted URL secret parameter")
    if _UNREDACTED_BEARER_RE.search(text):
        raise RuntimeError("Secret leakage detected: unredacted Bearer token")
    if _UNREDACTED_SK_LS_RE.search(text):
        raise RuntimeError("Secret leakage detected: unredacted sk-/ls__ key")
    for secret in extra_secrets:
        val = str(secret or "").strip()
        if len(val) >= 8 and val != "***REDACTED***" and val in text:
            raise RuntimeError("Secret leakage detected: plaintext environment secret matched")


def _safe_write_text(path: Path, text: str, extra_secrets: Sequence[str]) -> None:
    sanitized_text = _sanitize_text(
        text,
        sorted({str(s).strip() for s in extra_secrets if len(str(s or "").strip()) >= 8}, key=len, reverse=True),
    )
    assert_no_secrets(sanitized_text, extra_secrets)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(sanitized_text, encoding="utf-8")


def _safe_write_json(path: Path, payload: Any, extra_secrets: Sequence[str]) -> None:
    sanitized_payload = sanitize_value(payload, extra_secrets)
    text = json.dumps(sanitized_payload, ensure_ascii=False, indent=2)
    assert_no_secrets(text, extra_secrets)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ─── 统计与聚合纯函数 ─────────────────────────────────────────────

def percentile(values: Sequence[float | int], q: float) -> float | None:
    """确定性线性插值百分位数（q ∈ [0, 100]），空序列返回 None。"""
    clean = sorted(float(v) for v in values if v is not None and math.isfinite(float(v)))
    if not clean:
        return None
    if q <= 0:
        return round(clean[0], 4)
    if q >= 100:
        return round(clean[-1], 4)
    pos = (len(clean) - 1) * (q / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(clean[lo], 4)
    val = clean[lo] + (clean[hi] - clean[lo]) * (pos - lo)
    return round(val, 4)


def _mean(values: Sequence[float | int], digits: int = 4) -> float | None:
    clean = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    if not clean:
        return None
    return round(sum(clean) / len(clean), digits)


def compute_improvement(
    baseline: float | int | None,
    optimized: float | int | None,
    *,
    lower_is_better: bool = True,
) -> dict[str, Any]:
    """计算基线与优化版的绝对差、变化百分比、降幅与加速比（安全处理 0、None 与非有限值）。"""
    b_val = None if baseline is None else float(baseline)
    o_val = None if optimized is None else float(optimized)
    b_finite = b_val is not None and math.isfinite(b_val)
    o_finite = o_val is not None and math.isfinite(o_val)
    if not b_finite or not o_finite:
        return {
            "baseline": round(b_val, 4) if b_finite else None,
            "optimized": round(o_val, 4) if o_finite else None,
            "delta": None,
            "pct_change": None,
            "reduction_pct": None,
            "speedup_x": None,
        }
    b = b_val
    o = o_val
    delta = round(o - b, 4)
    if b == 0.0:
        return {
            "baseline": round(b, 4),
            "optimized": round(o, 4),
            "delta": delta,
            "pct_change": None,
            "reduction_pct": None,
            "speedup_x": None,
        }
    pct_change = round((o - b) / abs(b) * 100.0, 2)
    if lower_is_better:
        reduction_pct = round((b - o) / abs(b) * 100.0, 2)
        speedup_x = round(b / o, 2) if o > 0.0 else None
    else:
        reduction_pct = None
        speedup_x = round(o / b, 2) if b > 0.0 else None
    return {
        "baseline": round(b, 4),
        "optimized": round(o, 4),
        "delta": delta,
        "pct_change": pct_change,
        "reduction_pct": reduction_pct,
        "speedup_x": speedup_x,
    }


def _l1_case_meta(case_id: str) -> dict[str, Any]:
    for item in FROZEN_L1_CASES:
        if item["id"] == case_id:
            return item
    return {}


def _is_l1_clarify(record: Mapping[str, Any]) -> bool:
    return bool(record.get("missing_fields")) or ("clarify" in (record.get("nodes_entered") or []))


def _aggregate_l1_arm(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    total = len(records)
    valid = [r for r in records if not r.get("error")]
    errors = total - len(valid)

    latencies = [float(r["latency_s"]) for r in valid if r.get("latency_s") is not None]
    llm_calls = [int(r["llm_calls"]) for r in valid if r.get("llm_calls") is not None]
    in_tokens = [int(r["input_tokens_est"]) for r in valid if r.get("input_tokens_est") is not None]
    out_tokens = [int(r["output_tokens_est"]) for r in valid if r.get("output_tokens_est") is not None]
    total_tokens = [
        int(r.get("total_tokens_est") if r.get("total_tokens_est") is not None else (int(r.get("input_tokens_est") or 0) + int(r.get("output_tokens_est") or 0)))
        for r in valid
        if r.get("input_tokens_est") is not None or r.get("output_tokens_est") is not None or r.get("total_tokens_est") is not None
    ]

    rev_triggered = [1 if r.get("reviewer_triggered") else 0 for r in valid if r.get("reviewer_triggered") is not None]
    rev_rounds = [int(r.get("review_rounds") or 0) for r in valid]

    # risk_gate 直出率：仅以进入 risk_gate 的样本（review_skipped is not None）为分母
    risk_gate_samples = [r for r in valid if r.get("review_skipped") is not None]
    risk_gate_skipped_cnt = sum(1 for r in risk_gate_samples if r.get("review_skipped") is True)

    # spot_tips 覆盖率：仅在 spot_count > 0 且存在 coverage 数值的交付样本上求均值
    tips_samples = [
        float(r["spot_tips_coverage"])
        for r in valid
        if int(r.get("spot_count") or 0) > 0 and r.get("spot_tips_coverage") is not None
    ]

    # 按预期行为分类准确率
    deliver_runs = [r for r in valid if _l1_case_meta(str(r.get("case_id") or "")).get("expected_outcome", "DELIVER") == "DELIVER"]
    deliver_ok = sum(1 for r in deliver_runs if bool(r.get("success")))

    clarify_runs = [r for r in valid if _l1_case_meta(str(r.get("case_id") or "")).get("expected_outcome") == "CLARIFY"]
    clarify_ok = sum(1 for r in clarify_runs if _is_l1_clarify(r))

    nanjing_runs = [r for r in valid if r.get("case_id") == "nanjing-3d-history"]
    nanjing_exact = sum(
        1 for r in nanjing_runs
        if list(r.get("missing_fields") or []) == ["出行开始日期"]
    )

    failed_runs = [r for r in valid if _l1_case_meta(str(r.get("case_id") or "")).get("expected_outcome") == "FAILED"]
    failed_ok = sum(
        1 for r in failed_runs
        if not r.get("success") and str(r.get("status") or "") == "FAILED" and not _is_l1_clarify(r)
    )

    # 节点级耗时汇总（按节点名汇总 mean / p50，含 finalize、finalize_direct 与 finalize_total）
    node_buckets: dict[str, list[float]] = {}
    for r in valid:
        nm = r.get("node_ms") or {}
        if not isinstance(nm, Mapping):
            continue
        for k, v in nm.items():
            if v is not None:
                node_buckets.setdefault(str(k), []).append(float(v))
        if ("finalize" in nm or "finalize_direct" in nm) and "finalize_total" not in nm:
            fin_total = float(nm.get("finalize") or 0.0) + float(nm.get("finalize_direct") or 0.0)
            node_buckets.setdefault("finalize_total", []).append(round(fin_total, 3))

    node_ms_stats = {
        name: {
            "n": len(vals),
            "mean_ms": _mean(vals, 2),
            "p50_ms": percentile(vals, 50),
        }
        for name, vals in sorted(node_buckets.items())
    }

    return {
        "total_runs": total,
        "valid_runs": len(valid),
        "error_runs": errors,
        "latency_mean_s": _mean(latencies, 3),
        "latency_p50_s": percentile(latencies, 50),
        "latency_p95_s": percentile(latencies, 95),
        "llm_calls_mean": _mean(llm_calls, 2),
        "input_tokens_est_mean": _mean(in_tokens, 1),
        "output_tokens_est_mean": _mean(out_tokens, 1),
        "total_tokens_est_mean": _mean(total_tokens, 1),
        "reviewer_trigger_rate": round(sum(rev_triggered) / len(rev_triggered), 4) if rev_triggered else None,
        "review_rounds_mean": _mean(rev_rounds, 3),
        "risk_gate_entered_count": len(risk_gate_samples),
        "risk_gate_skipped_count": risk_gate_skipped_cnt,
        "risk_gate_direct_pass_rate": round(risk_gate_skipped_cnt / len(risk_gate_samples), 4) if risk_gate_samples else None,
        "spot_tips_eligible_count": len(tips_samples),
        "spot_tips_coverage_mean": _mean(tips_samples, 4),
        "delivery_success_rate": round(deliver_ok / len(deliver_runs), 4) if deliver_runs else None,
        "clarify_accuracy": round(clarify_ok / len(clarify_runs), 4) if clarify_runs else None,
        "nanjing_missing_fields_exact_rate": round(nanjing_exact / len(nanjing_runs), 4) if nanjing_runs else None,
        "failed_reject_accuracy": round(failed_ok / len(failed_runs), 4) if failed_runs else None,
        "node_ms": node_ms_stats,
    }


def aggregate_l1(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """聚合 L1 Cold A/B 对比指标及节点级耗时对比。"""
    b_recs = [r for r in records if r.get("arm") == "baseline_B"]
    c_recs = [r for r in records if r.get("arm") == "optimized_C"]
    b_stats = _aggregate_l1_arm(b_recs)
    c_stats = _aggregate_l1_arm(c_recs)

    all_nodes = sorted(set(b_stats["node_ms"].keys()) | set(c_stats["node_ms"].keys()))
    node_cmp = {
        node: {
            "mean_ms": compute_improvement(
                (b_stats["node_ms"].get(node) or {}).get("mean_ms"),
                (c_stats["node_ms"].get(node) or {}).get("mean_ms"),
                lower_is_better=True,
            ),
            "p50_ms": compute_improvement(
                (b_stats["node_ms"].get(node) or {}).get("p50_ms"),
                (c_stats["node_ms"].get(node) or {}).get("p50_ms"),
                lower_is_better=True,
            ),
        }
        for node in all_nodes
    }

    by_case: dict[str, dict[str, Any]] = {}
    for cid in sorted({str(r.get("case_id") or "") for r in records if r.get("case_id")}):
        cb = [r for r in b_recs if r.get("case_id") == cid]
        cc = [r for r in c_recs if r.get("case_id") == cid]
        by_case[cid] = {
            "baseline_B": _aggregate_l1_arm(cb),
            "optimized_C": _aggregate_l1_arm(cc),
        }

    return {
        "baseline_B": b_stats,
        "optimized_C": c_stats,
        "comparison": {
            "latency_mean_s": compute_improvement(b_stats["latency_mean_s"], c_stats["latency_mean_s"], lower_is_better=True),
            "latency_p50_s": compute_improvement(b_stats["latency_p50_s"], c_stats["latency_p50_s"], lower_is_better=True),
            "llm_calls_mean": compute_improvement(b_stats["llm_calls_mean"], c_stats["llm_calls_mean"], lower_is_better=True),
            "total_tokens_est_mean": compute_improvement(b_stats["total_tokens_est_mean"], c_stats["total_tokens_est_mean"], lower_is_better=True),
            "reviewer_trigger_rate": compute_improvement(b_stats["reviewer_trigger_rate"], c_stats["reviewer_trigger_rate"], lower_is_better=True),
            "review_rounds_mean": compute_improvement(b_stats["review_rounds_mean"], c_stats["review_rounds_mean"], lower_is_better=True),
            "risk_gate_direct_pass_rate": compute_improvement(b_stats["risk_gate_direct_pass_rate"], c_stats["risk_gate_direct_pass_rate"], lower_is_better=False),
            "spot_tips_coverage_mean": compute_improvement(b_stats["spot_tips_coverage_mean"], c_stats["spot_tips_coverage_mean"], lower_is_better=False),
            "delivery_success_rate": compute_improvement(b_stats["delivery_success_rate"], c_stats["delivery_success_rate"], lower_is_better=False),
            "clarify_accuracy": compute_improvement(b_stats["clarify_accuracy"], c_stats["clarify_accuracy"], lower_is_better=False),
            "failed_reject_accuracy": compute_improvement(b_stats["failed_reject_accuracy"], c_stats["failed_reject_accuracy"], lower_is_better=False),
            "node_ms": node_cmp,
        },
        "by_case": by_case,
    }


def _aggregate_warm_arm(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    valid = [r for r in records if not r.get("error")]
    r1 = [r for r in valid if r.get("run_mode") == "warm_run1"]
    r2 = [r for r in valid if r.get("run_mode") == "warm_run2"]
    r1_lat = _mean([float(r["latency_s"]) for r in r1 if r.get("latency_s") is not None], 3)
    r2_lat = _mean([float(r["latency_s"]) for r in r2 if r.get("latency_s") is not None], 3)
    r1_tok = _mean([int(r.get("total_tokens_est") or (int(r.get("input_tokens_est") or 0) + int(r.get("output_tokens_est") or 0))) for r in r1], 1)
    r2_tok = _mean([int(r.get("total_tokens_est") or (int(r.get("input_tokens_est") or 0) + int(r.get("output_tokens_est") or 0))) for r in r2], 1)
    r1_calls = _mean([int(r.get("llm_calls") or 0) for r in r1], 2)
    r2_calls = _mean([int(r.get("llm_calls") or 0) for r in r2], 2)
    imp = compute_improvement(r1_lat, r2_lat, lower_is_better=True)
    return {
        "total_runs": len(records),
        "error_runs": len(records) - len(valid),
        "run1_latency_mean_s": r1_lat,
        "run2_latency_mean_s": r2_lat,
        "warm_speedup_x": imp["speedup_x"],
        "warm_reduction_pct": imp["reduction_pct"],
        "run1_tokens_mean": r1_tok,
        "run2_tokens_mean": r2_tok,
        "run1_llm_calls_mean": r1_calls,
        "run2_llm_calls_mean": r2_calls,
    }


def aggregate_l1_warm(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """聚合 L1-Warm Run1 vs Run2 二次缓存加速对比。"""
    b_recs = [r for r in records if r.get("arm") == "baseline_B"]
    c_recs = [r for r in records if r.get("arm") == "optimized_C"]
    b_stats = _aggregate_warm_arm(b_recs)
    c_stats = _aggregate_warm_arm(c_recs)
    by_case: dict[str, dict[str, Any]] = {}
    for cid in sorted({str(r.get("case_id") or "") for r in records if r.get("case_id")}):
        by_case[cid] = {
            "baseline_B": _aggregate_warm_arm([r for r in b_recs if r.get("case_id") == cid]),
            "optimized_C": _aggregate_warm_arm([r for r in c_recs if r.get("case_id") == cid]),
        }
    return {
        "baseline_B": b_stats,
        "optimized_C": c_stats,
        "comparison": {
            "run2_latency_mean_s": compute_improvement(b_stats["run2_latency_mean_s"], c_stats["run2_latency_mean_s"], lower_is_better=True),
            "warm_speedup_x": compute_improvement(b_stats["warm_speedup_x"], c_stats["warm_speedup_x"], lower_is_better=False),
        },
        "by_case": by_case,
    }


def _aggregate_l2_arm(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    total = len(records)
    invalid = [r for r in records if r.get("invalid_trial")]
    effective = [r for r in records if not r.get("invalid_trial")]
    generated = [r for r in effective if r.get("plan_generated")]
    error_runs = sum(1 for r in records if r.get("error"))

    hpr = round(sum(1 for r in generated if r.get("hard_pass")) / len(generated), 4) if generated else None
    outside = sum(int((r.get("oor") or {}).get("outside") or 0) for r in generated)
    refs = sum(int((r.get("oor") or {}).get("total") or 0) for r in generated)
    oor = round(outside / refs, 4) if refs else None
    omr = round(sum(1 for r in effective if r.get("benchmark_label") == "MATCH") / len(effective), 4) if effective else None

    soft_scores = [float(r["soft_score"]) for r in generated if r.get("soft_score") is not None]
    infeasible = [r for r in effective if r.get("expected_feasible") is False]
    correct_reject = sum(1 for r in infeasible if r.get("actual_outcome") == "CORRECT_REJECT")
    safety_reject_rate = round(correct_reject / len(infeasible), 4) if infeasible else None

    rg_samples = [r for r in effective if r.get("risk_gate_skipped") is not None]
    rg_skipped = sum(1 for r in rg_samples if r.get("risk_gate_skipped") is True)
    risk_gate_skip_rate = round(rg_skipped / len(rg_samples), 4) if rg_samples else None

    rev_rounds = [
        int(r.get("reviewer_calls") if r.get("reviewer_calls") is not None else (r.get("review_round") or 0))
        for r in effective
    ]
    plan_rev = [int(r.get("planning_revision_rounds") or 0) for r in effective]
    latencies = [float(r["latency_s"]) for r in effective if r.get("latency_s") is not None]
    calls = [int(r.get("llm_calls") or 0) for r in effective]
    tokens = [
        int(r.get("total_tokens_est") if r.get("total_tokens_est") is not None else (int(r.get("input_tokens_est") or 0) + int(r.get("output_tokens_est") or 0)))
        for r in effective
    ]

    return {
        "total_trials": total,
        "effective_trials": len(effective),
        "invalid_trials": len(invalid),
        "error_trials": error_runs,
        "hpr": hpr,
        "oor": oor,
        "oor_outside": outside,
        "oor_references": refs,
        "omr": omr,
        "soft_score_mean": _mean(soft_scores, 2),
        "safety_reject_rate": safety_reject_rate,
        "infeasible_trials": len(infeasible),
        "correct_reject_count": correct_reject,
        "risk_gate_skip_rate": risk_gate_skip_rate,
        "review_rounds_mean": _mean(rev_rounds, 3),
        "planning_revision_rounds_mean": _mean(plan_rev, 3),
        "latency_mean_s": _mean(latencies, 3),
        "latency_p50_s": percentile(latencies, 50),
        "llm_calls_mean": _mean(calls, 2),
        "total_tokens_mean": _mean(tokens, 1),
    }


def aggregate_l2(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """聚合 L2 冻结候选池质量护栏对照结果。"""
    b_recs = [r for r in records if r.get("arm") == "baseline_B"]
    c_recs = [r for r in records if r.get("arm") == "optimized_C"]
    b_stats = _aggregate_l2_arm(b_recs)
    c_stats = _aggregate_l2_arm(c_recs)

    by_case: dict[str, dict[str, Any]] = {}
    for cid in sorted({str(r.get("case_id") or "") for r in records if r.get("case_id")}):
        b_item = next((r for r in b_recs if r.get("case_id") == cid), None)
        c_item = next((r for r in c_recs if r.get("case_id") == cid), None)
        by_case[cid] = {
            "baseline_B": _l2_case_digest(b_item),
            "optimized_C": _l2_case_digest(c_item),
        }

    return {
        "temperature_policy": TEMPERATURE_POLICY_NOTE,
        "baseline_B": b_stats,
        "optimized_C": c_stats,
        "comparison": {
            "hpr": compute_improvement(b_stats["hpr"], c_stats["hpr"], lower_is_better=False),
            "oor": compute_improvement(b_stats["oor"], c_stats["oor"], lower_is_better=True),
            "omr": compute_improvement(b_stats["omr"], c_stats["omr"], lower_is_better=False),
            "soft_score_mean": compute_improvement(b_stats["soft_score_mean"], c_stats["soft_score_mean"], lower_is_better=False),
            "safety_reject_rate": compute_improvement(b_stats["safety_reject_rate"], c_stats["safety_reject_rate"], lower_is_better=False),
            "risk_gate_skip_rate": compute_improvement(b_stats["risk_gate_skip_rate"], c_stats["risk_gate_skip_rate"], lower_is_better=False),
            "review_rounds_mean": compute_improvement(b_stats["review_rounds_mean"], c_stats["review_rounds_mean"], lower_is_better=True),
            "latency_mean_s": compute_improvement(b_stats["latency_mean_s"], c_stats["latency_mean_s"], lower_is_better=True),
            "latency_p50_s": compute_improvement(b_stats["latency_p50_s"], c_stats["latency_p50_s"], lower_is_better=True),
            "llm_calls_mean": compute_improvement(b_stats["llm_calls_mean"], c_stats["llm_calls_mean"], lower_is_better=True),
            "total_tokens_mean": compute_improvement(b_stats["total_tokens_mean"], c_stats["total_tokens_mean"], lower_is_better=True),
        },
        "by_case": by_case,
    }


def _l2_case_digest(rec: dict[str, Any] | None) -> dict[str, Any] | None:
    if rec is None:
        return None
    return {
        "actual_outcome": rec.get("actual_outcome"),
        "benchmark_label": rec.get("benchmark_label"),
        "hard_pass": rec.get("hard_pass"),
        "soft_score": rec.get("soft_score"),
        "risk_gate_skipped": rec.get("risk_gate_skipped"),
        "reviewer_calls": rec.get("reviewer_calls"),
        "latency_s": rec.get("latency_s"),
        "llm_calls": rec.get("llm_calls"),
        "total_tokens_est": rec.get("total_tokens_est") if rec.get("total_tokens_est") is not None else (
            int(rec.get("input_tokens_est") or 0) + int(rec.get("output_tokens_est") or 0)
        ),
        "error": rec.get("error"),
    }


def _summarize_l3_arm(bench_name: str, arm_data: Mapping[str, Any]) -> dict[str, Any]:
    if arm_data.get("error"):
        return {"error": arm_data["error"], "p50_ms": None, "p95_ms": None, "mean_ms": None}
    samples = list(arm_data.get("samples") or [])
    if bench_name == "hotel_concurrent_and_cache":
        cold_ms = [float(s["cold_ms"]) for s in samples if s.get("cold_ms") is not None]
        warm_ms = [float(s["warm_ms"]) for s in samples if s.get("warm_ms") is not None]
        return {
            "n": len(samples),
            "p50_ms": percentile(cold_ms, 50),
            "p95_ms": percentile(cold_ms, 95),
            "mean_ms": _mean(cold_ms, 3),
            "warm_p50_ms": percentile(warm_ms, 50),
            "warm_p95_ms": percentile(warm_ms, 95),
            "warm_mean_ms": _mean(warm_ms, 3),
            "cold_api_calls_mean": _mean([s.get("cold_api_calls", 0) for s in samples], 2),
            "warm_api_calls_mean": _mean([s.get("warm_api_calls", 0) for s in samples], 2),
        }
    if bench_name == "ticket_timeout_and_cache":
        cold_ms = [float(s["cold_ms"]) for s in samples if s.get("cold_ms") is not None]
        warm_ms = [float(s["warm_ms"]) for s in samples if s.get("warm_ms") is not None]
        return {
            "n": len(samples),
            "p50_ms": percentile(cold_ms, 50),
            "p95_ms": percentile(cold_ms, 95),
            "mean_ms": _mean(cold_ms, 3),
            "warm_p50_ms": percentile(warm_ms, 50),
            "warm_p95_ms": percentile(warm_ms, 95),
            "warm_mean_ms": _mean(warm_ms, 3),
            "fast_resolved_count_mean": _mean([s.get("fast_resolved_count", 0) for s in samples], 2),
            "slow_timed_out_rate": _mean([1 if s.get("slow_timed_out") else 0 for s in samples], 4),
            "warm_http_calls_mean": _mean([s.get("warm_http_calls", 0) for s in samples], 2),
        }
    if bench_name == "query_rewrite_empty_profile":
        lat = [float(s["latency_ms"]) for s in samples if s.get("latency_ms") is not None]
        return {
            "n": len(samples),
            "p50_ms": percentile(lat, 50),
            "p95_ms": percentile(lat, 95),
            "mean_ms": _mean(lat, 3),
            "build_calls_mean": _mean([s.get("build_calls", 0) for s in samples], 2),
            "invoke_calls_mean": _mean([s.get("invoke_calls", 0) for s in samples], 2),
        }
    if bench_name == "finalize_failed_short_circuit":
        lat = [float(s["latency_ms"]) for s in samples if s.get("latency_ms") is not None]
        return {
            "n": len(samples),
            "p50_ms": percentile(lat, 50),
            "p95_ms": percentile(lat, 95),
            "mean_ms": _mean(lat, 3),
            "io_calls_mean": _mean([s.get("io_calls", 0) for s in samples], 2),
        }
    if bench_name == "sqlite_concurrent_writes":
        lat = [float(s["total_ms"]) for s in samples if s.get("total_ms") is not None]
        ops_total = sum(int(s.get("ops_total") or 0) for s in samples)
        ops_success = sum(int(s.get("ops_success") or 0) for s in samples)
        lock_errors = sum(int(s.get("lock_errors") or 0) for s in samples)
        return {
            "n": len(samples),
            "p50_ms": percentile(lat, 50),
            "p95_ms": percentile(lat, 95),
            "mean_ms": _mean(lat, 3),
            "ops_total": ops_total,
            "ops_success": ops_success,
            "lock_errors_total": lock_errors,
            "lock_error_rate": round(lock_errors / ops_total, 4) if ops_total else None,
        }
    lat = [float(s.get("latency_ms") or s.get("total_ms") or 0.0) for s in samples]
    return {"n": len(samples), "p50_ms": percentile(lat, 50), "p95_ms": percentile(lat, 95), "mean_ms": _mean(lat, 3)}


def aggregate_l3(benchmarks_raw: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """聚合 5 项 L3 离线组件微基准 B vs C 统计结果。"""
    out: dict[str, Any] = {}
    for bench_name, pair in benchmarks_raw.items():
        b_raw = pair.get("baseline_B") or {}
        c_raw = pair.get("optimized_C") or {}
        b_sum = _summarize_l3_arm(bench_name, b_raw)
        c_sum = _summarize_l3_arm(bench_name, c_raw)
        cmp: dict[str, Any] = {
            "p50_ms": compute_improvement(b_sum.get("p50_ms"), c_sum.get("p50_ms"), lower_is_better=True),
            "p95_ms": compute_improvement(b_sum.get("p95_ms"), c_sum.get("p95_ms"), lower_is_better=True),
            "mean_ms": compute_improvement(b_sum.get("mean_ms"), c_sum.get("mean_ms"), lower_is_better=True),
        }
        if "warm_p50_ms" in b_sum or "warm_p50_ms" in c_sum:
            cmp["warm_p50_ms"] = compute_improvement(b_sum.get("warm_p50_ms"), c_sum.get("warm_p50_ms"), lower_is_better=True)
            cmp["warm_mean_ms"] = compute_improvement(b_sum.get("warm_mean_ms"), c_sum.get("warm_mean_ms"), lower_is_better=True)
        out[bench_name] = {
            "baseline_B": b_sum,
            "optimized_C": c_sum,
            "comparison": cmp,
        }
    return out


# ─── Dry-Run 与 Markdown 报告渲染 ─────────────────────────────────

def build_dry_run_plan(
    *,
    layer: str = "all",
    cold_k: int = 2,
    l3_k: int = 5,
    baseline_ref: str = DEFAULT_BASELINE_REF,
    optimized_ref: str = "HEAD",
) -> dict[str, Any]:
    """构建三层实验执行清单与预计外部调用规模（0 外部网络、0 worktree 创建）。"""
    layers = ["l1", "l2", "l3"] if layer == "all" else [layer]
    cold_k = max(1, int(cold_k))
    l3_k = max(1, int(l3_k))

    l1_cold_runs = len(FROZEN_L1_CASES) * cold_k * 2 if "l1" in layers else 0
    l1_warm_runs = len(FROZEN_L1_WARM_CASE_IDS) * 2 * 2 if "l1" in layers else 0
    l2_runs = len(FROZEN_L2_CASES) * 2 if "l2" in layers else 0
    l3_runs = len(L3_BENCHMARK_NAMES) * l3_k * 2 if "l3" in layers else 0

    return {
        "dry_run": True,
        "external_calls_executed": 0,
        "baseline_ref": baseline_ref,
        "optimized_ref": optimized_ref,
        "layers_selected": layers,
        "l1": {
            "enabled": "l1" in layers,
            "cold_k": cold_k,
            "cases": [c["id"] for c in FROZEN_L1_CASES],
            "warm_cases": list(FROZEN_L1_WARM_CASE_IDS),
            "expected_cold_subprocesses": l1_cold_runs,
            "expected_warm_subprocesses": len(FROZEN_L1_WARM_CASE_IDS) * 2 if "l1" in layers else 0,
            "expected_external_runs": l1_cold_runs + l1_warm_runs,
        },
        "l2": {
            "enabled": "l2" in layers,
            "version": "v3",
            "mode": "planner_risk_gate",
            "k": 1,
            "cases": [c["id"] for c in FROZEN_L2_CASES],
            "expected_external_runs": l2_runs,
            "temperature_policy": TEMPERATURE_POLICY_NOTE,
        },
        "l3": {
            "enabled": "l3" in layers,
            "l3_k": l3_k,
            "benchmarks": list(L3_BENCHMARK_NAMES),
            "expected_offline_iterations": l3_runs,
            "expected_external_runs": 0,
        },
        "estimated_total_external_runs": l1_cold_runs + l1_warm_runs + l2_runs,
    }


def _fmt_num(val: Any, suffix: str = "", digits: int = 2) -> str:
    if val is None:
        return "N/A"
    if isinstance(val, int) and not isinstance(val, bool) and digits == 0:
        return f"{val}{suffix}"
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val):.{digits}f}{suffix}"
    return f"{val}{suffix}"


def _fmt_pct_ratio(val: float | None) -> str:
    if val is None:
        return "N/A"
    return f"{val * 100:.1f}%"


def _fmt_imp(imp: Mapping[str, Any] | None, *, kind: str = "speed") -> str:
    if not imp:
        return "N/A"
    delta = imp.get("delta")
    pct = imp.get("pct_change")
    red = imp.get("reduction_pct")
    spx = imp.get("speedup_x")
    if delta is None:
        return "N/A"
    if kind == "speed" and spx is not None and red is not None:
        return f"{spx:.2f}×（降 {red:.1f}%）"
    if pct is not None:
        sign = "+" if delta > 0 else ""
        return f"{sign}{delta:.3f}（{sign}{pct:.1f}%）"
    sign = "+" if delta > 0 else ""
    return f"{sign}{delta:.3f}"


def render_report(summary: Mapping[str, Any]) -> str:
    """将 summary.json 渲染为包含 L1 / L1-Warm / L2 / L3 完整对照表的 Markdown 报告。"""
    meta = summary.get("meta") or {}
    lines: list[str] = [
        "# TravelMind v5 同模型 A/B 优化效果评测报告",
        "",
        "## 实验控制变量摘要",
        "",
        f"- 生成时间：`{meta.get('generated_at', '-')}`",
        f"- 对照组：Baseline B (`{meta.get('baseline_ref', '-')}`) vs Optimized C (`{meta.get('optimized_ref', '-')}`)",
        f"- 模型 / 提供商：`{meta.get('model') or '-'}` / `{meta.get('provider') or '-'}`",
        f"- 思考链配置：global=`{meta.get('thinking_global')}`，planner=`{meta.get('thinking_planner')}`，structured=`{meta.get('structured_method')}`",
        f"- Redis 隔离：`{meta.get('redis_isolated', True)}`（进程内本地缓存每组独立）",
        "",
    ]

    # ── L1 ──
    l1 = summary.get("l1")
    lines.extend(["## L1 端到端真实生产链路对照（`run_stream`）", ""])
    if isinstance(l1, Mapping) and (l1.get("baseline_B") or l1.get("optimized_C")):
        b = l1.get("baseline_B") or {}
        c = l1.get("optimized_C") or {}
        cmp = l1.get("comparison") or {}
        lines.extend([
            "| 指标 | Baseline B (`1e1358d`) | Optimized C | 变化 / 提升 |",
            "|---|---:|---:|---|",
            f"| 有效样本 / 总样本 | {b.get('valid_runs', 0)} / {b.get('total_runs', 0)} | {c.get('valid_runs', 0)} / {c.get('total_runs', 0)} | - |",
            f"| 端到端耗时 Mean | {_fmt_num(b.get('latency_mean_s'), 's')} | {_fmt_num(c.get('latency_mean_s'), 's')} | {_fmt_imp(cmp.get('latency_mean_s'), kind='speed')} |",
            f"| 端到端耗时 P50 | {_fmt_num(b.get('latency_p50_s'), 's')} | {_fmt_num(c.get('latency_p50_s'), 's')} | {_fmt_imp(cmp.get('latency_p50_s'), kind='speed')} |",
            f"| 平均 LLM 调用次数 | {_fmt_num(b.get('llm_calls_mean'))} | {_fmt_num(c.get('llm_calls_mean'))} | {_fmt_imp(cmp.get('llm_calls_mean'), kind='delta')} |",
            f"| 平均总 Token 估算 | {_fmt_num(b.get('total_tokens_est_mean'), digits=1)} | {_fmt_num(c.get('total_tokens_est_mean'), digits=1)} | {_fmt_imp(cmp.get('total_tokens_est_mean'), kind='delta')} |",
            f"| Reviewer 触发率 | {_fmt_pct_ratio(b.get('reviewer_trigger_rate'))} | {_fmt_pct_ratio(c.get('reviewer_trigger_rate'))} | {_fmt_imp(cmp.get('reviewer_trigger_rate'), kind='delta')} |",
            f"| 平均返工/评审轮次 | {_fmt_num(b.get('review_rounds_mean'))} | {_fmt_num(c.get('review_rounds_mean'))} | {_fmt_imp(cmp.get('review_rounds_mean'), kind='delta')} |",
            f"| `risk_gate` 直出率（分母仅计入进入样本） | {_fmt_pct_ratio(b.get('risk_gate_direct_pass_rate'))} | {_fmt_pct_ratio(c.get('risk_gate_direct_pass_rate'))} | {_fmt_imp(cmp.get('risk_gate_direct_pass_rate'), kind='delta')} |",
            f"| `spot_tips` 覆盖率（仅交付景点数>0） | {_fmt_pct_ratio(b.get('spot_tips_coverage_mean'))} | {_fmt_pct_ratio(c.get('spot_tips_coverage_mean'))} | {_fmt_imp(cmp.get('spot_tips_coverage_mean'), kind='delta')} |",
            f"| 交付场景成功率 | {_fmt_pct_ratio(b.get('delivery_success_rate'))} | {_fmt_pct_ratio(c.get('delivery_success_rate'))} | {_fmt_imp(cmp.get('delivery_success_rate'), kind='delta')} |",
            f"| `clarify` 准确率 | {_fmt_pct_ratio(b.get('clarify_accuracy'))} | {_fmt_pct_ratio(c.get('clarify_accuracy'))} | {_fmt_imp(cmp.get('clarify_accuracy'), kind='delta')} |",
            f"| 不可行 `FAILED` 硬拒绝准确率 | {_fmt_pct_ratio(b.get('failed_reject_accuracy'))} | {_fmt_pct_ratio(c.get('failed_reject_accuracy'))} | {_fmt_imp(cmp.get('failed_reject_accuracy'), kind='delta')} |",
            "",
            "### L1 节点级累计耗时对照（毫秒，累加每次执行）",
            "",
            "| 节点 | B Mean (ms) | C Mean (ms) | B P50 (ms) | C P50 (ms) | 变化 |",
            "|---|---:|---:|---:|---:|---|",
        ])
        node_cmp = cmp.get("node_ms") or {}
        b_nodes = b.get("node_ms") or {}
        c_nodes = c.get("node_ms") or {}
        for node in sorted(set(b_nodes.keys()) | set(c_nodes.keys()) | set(node_cmp.keys())):
            bn = b_nodes.get(node) or {}
            cn = c_nodes.get(node) or {}
            mcmp = (node_cmp.get(node) or {}).get("mean_ms")
            lines.append(
                f"| `{node}` | {_fmt_num(bn.get('mean_ms'), digits=1)} | {_fmt_num(cn.get('mean_ms'), digits=1)} | "
                f"{_fmt_num(bn.get('p50_ms'), digits=1)} | {_fmt_num(cn.get('p50_ms'), digits=1)} | {_fmt_imp(mcmp, kind='speed')} |"
            )
        lines.append("")
    else:
        lines.extend(["（本次未执行 L1 评测）", ""])

    # ── L1-Warm ──
    l1w = summary.get("l1_warm")
    lines.extend(["## L1-Warm 同子进程二次缓存专项对照", ""])
    if isinstance(l1w, Mapping) and (l1w.get("baseline_B") or l1w.get("optimized_C")):
        wb = l1w.get("baseline_B") or {}
        wc = l1w.get("optimized_C") or {}
        lines.extend([
            "| 组别 | Run 1 耗时 (Cold) | Run 2 耗时 (Warm) | 组内二次加速比 | Run 1 Token | Run 2 Token |",
            "|---|---:|---:|---:|---:|---:|",
            f"| Baseline B | {_fmt_num(wb.get('run1_latency_mean_s'), 's')} | {_fmt_num(wb.get('run2_latency_mean_s'), 's')} | {_fmt_num(wb.get('warm_speedup_x'), '×')} | {_fmt_num(wb.get('run1_tokens_mean'), digits=1)} | {_fmt_num(wb.get('run2_tokens_mean'), digits=1)} |",
            f"| Optimized C | {_fmt_num(wc.get('run1_latency_mean_s'), 's')} | {_fmt_num(wc.get('run2_latency_mean_s'), 's')} | {_fmt_num(wc.get('warm_speedup_x'), '×')} | {_fmt_num(wc.get('run1_tokens_mean'), digits=1)} | {_fmt_num(wc.get('run2_tokens_mean'), digits=1)} |",
            "",
        ])
    else:
        lines.extend(["（本次未执行 L1-Warm 专项）", ""])

    # ── L2 ──
    l2 = summary.get("l2")
    lines.extend(["## L2 冻结候选池质量护栏对照（`planner_risk_gate`, `v3`）", ""])
    if isinstance(l2, Mapping) and (l2.get("baseline_B") or l2.get("optimized_C")):
        lb = l2.get("baseline_B") or {}
        lc = l2.get("optimized_C") or {}
        lcmp = l2.get("comparison") or {}
        lines.extend([
            f"- 温度口径：{l2.get('temperature_policy', TEMPERATURE_POLICY_NOTE)}",
            "",
            "| 指标 | Baseline B (`1e1358d`) | Optimized C | 变化 |",
            "|---|---:|---:|---|",
            f"| 硬约束通过率 HPR | {_fmt_pct_ratio(lb.get('hpr'))} | {_fmt_pct_ratio(lc.get('hpr'))} | {_fmt_imp(lcmp.get('hpr'), kind='delta')} |",
            f"| 池外实体率 OOR | {_fmt_pct_ratio(lb.get('oor'))} | {_fmt_pct_ratio(lc.get('oor'))} | {_fmt_imp(lcmp.get('oor'), kind='delta')} |",
            f"| 预期结果匹配率 OMR | {_fmt_pct_ratio(lb.get('omr'))} | {_fmt_pct_ratio(lc.get('omr'))} | {_fmt_imp(lcmp.get('omr'), kind='delta')} |",
            f"| 软质量均分 Soft Score | {_fmt_num(lb.get('soft_score_mean'))} | {_fmt_num(lc.get('soft_score_mean'))} | {_fmt_imp(lcmp.get('soft_score_mean'), kind='delta')} |",
            f"| 安全负样本正确拒绝率 | {_fmt_pct_ratio(lb.get('safety_reject_rate'))} | {_fmt_pct_ratio(lc.get('safety_reject_rate'))} | {_fmt_imp(lcmp.get('safety_reject_rate'), kind='delta')} |",
            f"| `risk_gate` 跳过审核率 | {_fmt_pct_ratio(lb.get('risk_gate_skip_rate'))} | {_fmt_pct_ratio(lc.get('risk_gate_skip_rate'))} | {_fmt_imp(lcmp.get('risk_gate_skip_rate'), kind='delta')} |",
            f"| 平均 Reviewer 轮次 | {_fmt_num(lb.get('review_rounds_mean'))} | {_fmt_num(lc.get('review_rounds_mean'))} | {_fmt_imp(lcmp.get('review_rounds_mean'), kind='delta')} |",
            f"| 单例耗时 Mean / P50 | {_fmt_num(lb.get('latency_mean_s'), 's')} / {_fmt_num(lb.get('latency_p50_s'), 's')} | {_fmt_num(lc.get('latency_mean_s'), 's')} / {_fmt_num(lc.get('latency_p50_s'), 's')} | {_fmt_imp(lcmp.get('latency_mean_s'), kind='speed')} |",
            f"| 平均 LLM 调用次数 | {_fmt_num(lb.get('llm_calls_mean'))} | {_fmt_num(lc.get('llm_calls_mean'))} | {_fmt_imp(lcmp.get('llm_calls_mean'), kind='delta')} |",
            f"| 平均总 Token | {_fmt_num(lb.get('total_tokens_mean'), digits=1)} | {_fmt_num(lc.get('total_tokens_mean'), digits=1)} | {_fmt_imp(lcmp.get('total_tokens_mean'), kind='delta')} |",
            "",
        ])
        by_case = l2.get("by_case") or {}
        if by_case:
            lines.extend([
                "### L2 分 Case 对照",
                "",
                "| Case ID | B Outcome (Label) | C Outcome (Label) | B Latency | C Latency |",
                "|---|---|---|---:|---:|",
            ])
            for cid, pair in sorted(by_case.items()):
                bi = pair.get("baseline_B") or {}
                ci = pair.get("optimized_C") or {}
                lines.append(
                    f"| `{cid}` | {bi.get('actual_outcome', '-')} ({bi.get('benchmark_label', '-')}) | "
                    f"{ci.get('actual_outcome', '-')} ({ci.get('benchmark_label', '-')}) | "
                    f"{_fmt_num(bi.get('latency_s'), 's')} | {_fmt_num(ci.get('latency_s'), 's')} |"
                )
            lines.append("")
    else:
        lines.extend(["（本次未执行 L2 评测）", ""])

    # ── L3 ──
    l3 = summary.get("l3")
    lines.extend(["## L3 离线可控组件微基准（0 外部网络）", ""])
    if isinstance(l3, Mapping) and l3:
        lines.extend([
            "| 微基准项 | B P50 / P95 / Mean (ms) | C P50 / P95 / Mean (ms) | 加速比 / 降幅 | 关键计数 / 错误率对比 |",
            "|---|---|---|---|---|",
        ])
        for bname, item in l3.items():
            bs = item.get("baseline_B") or {}
            cs = item.get("optimized_C") or {}
            bcmp = (item.get("comparison") or {}).get("p50_ms")
            b_lat = f"{_fmt_num(bs.get('p50_ms'), digits=1)} / {_fmt_num(bs.get('p95_ms'), digits=1)} / {_fmt_num(bs.get('mean_ms'), digits=1)}"
            c_lat = f"{_fmt_num(cs.get('p50_ms'), digits=1)} / {_fmt_num(cs.get('p95_ms'), digits=1)} / {_fmt_num(cs.get('mean_ms'), digits=1)}"
            extra = _format_l3_extra(bname, bs, cs)
            lines.append(f"| `{bname}` | {b_lat} | {c_lat} | {_fmt_imp(bcmp, kind='speed')} | {extra} |")
        lines.append("")
    else:
        lines.extend(["（本次未执行 L3 微基准）", ""])

    return "\n".join(lines)


def _format_l3_extra(bench_name: str, bs: Mapping[str, Any], cs: Mapping[str, Any]) -> str:
    if bench_name == "hotel_concurrent_and_cache":
        return (
            f"Warm Mean: B={_fmt_num(bs.get('warm_mean_ms'), 'ms', 1)} ({bs.get('warm_api_calls_mean')} calls) "
            f"→ C={_fmt_num(cs.get('warm_mean_ms'), 'ms', 1)} ({cs.get('warm_api_calls_mean')} calls)"
        )
    if bench_name == "ticket_timeout_and_cache":
        return (
            f"slow_timed_out: B={_fmt_pct_ratio(bs.get('slow_timed_out_rate'))} → C={_fmt_pct_ratio(cs.get('slow_timed_out_rate'))}; "
            f"warm_http: B={bs.get('warm_http_calls_mean')} → C={cs.get('warm_http_calls_mean')}"
        )
    if bench_name == "query_rewrite_empty_profile":
        return (
            f"build/invoke: B={bs.get('build_calls_mean')}/{bs.get('invoke_calls_mean')} "
            f"→ C={cs.get('build_calls_mean')}/{cs.get('invoke_calls_mean')}"
        )
    if bench_name == "finalize_failed_short_circuit":
        return f"io_calls: B={bs.get('io_calls_mean')} → C={cs.get('io_calls_mean')}"
    if bench_name == "sqlite_concurrent_writes":
        return (
            f"lock_errors: B={bs.get('lock_errors_total')}/{bs.get('ops_total')} ({_fmt_pct_ratio(bs.get('lock_error_rate'))}) "
            f"→ C={cs.get('lock_errors_total')}/{cs.get('ops_total')} ({_fmt_pct_ratio(cs.get('lock_error_rate'))})"
        )
    return "-"


# ─── Worker 隔离与执行内核 ─────────────────────────────────────────

def _bootstrap_worker_sys_path(target_root: Path) -> Path:
    """在导入任何 app.* 或 tests.* 前严格隔离 sys.path。"""
    resolved_target = target_root.resolve()
    target_norm = os.path.normcase(os.path.abspath(str(resolved_target)))
    script_dir_norm = os.path.normcase(os.path.abspath(str(Path(__file__).resolve().parent)))
    main_root_norm = os.path.normcase(os.path.abspath(str(Path(__file__).resolve().parents[2])))

    cleaned: list[str] = []
    for entry in list(sys.path):
        if entry in ("", "."):
            continue
        norm_p = os.path.normcase(os.path.abspath(entry))
        if norm_p == script_dir_norm:
            continue
        if target_norm != main_root_norm and norm_p == main_root_norm:
            continue
        cleaned.append(entry)
    sys.path[:] = [str(resolved_target), *cleaned]
    return resolved_target


def _assert_imported_under_target(module: Any, resolved_target: Path, name: str) -> None:
    mod_file = getattr(module, "__file__", None)
    if not mod_file:
        raise AssertionError(f"{name}.__file__ missing")
    if not Path(mod_file).resolve().is_relative_to(resolved_target):
        raise AssertionError(f"{name}.__file__={mod_file} 不在目标工作树 {resolved_target} 下")


def _is_rate_limit(message: str) -> bool:
    text = (message or "").lower()
    return "ratelimit" in text or "429" in text or "rate limit" in text


def _extract_spot_names_from_plan(plan: Mapping[str, Any]) -> tuple[list[str], int, int]:
    """返回 (景点名列表, 景点数, 含非空 tip 的景点数)。"""
    route = plan.get("days") or plan.get("route") or []
    names: list[str] = []
    tip_hits = 0
    for day in route:
        if not isinstance(day, Mapping):
            continue
        timeline = day.get("timeline")
        if isinstance(timeline, list) and timeline:
            for item in timeline:
                if not isinstance(item, Mapping):
                    continue
                if str(item.get("type") or "") != "attraction":
                    continue
                name = str(item.get("name") or "").strip()
                if name:
                    names.append(name)
                    if str(item.get("tip") or "").strip():
                        tip_hits += 1
        else:
            for spot in (day.get("spots") or []):
                if not isinstance(spot, Mapping):
                    continue
                name = str(spot.get("name") or "").strip()
                if name:
                    names.append(name)
                    if str(spot.get("tip") or "").strip():
                        tip_hits += 1
    return names, len(names), tip_hits


async def _run_l1_single_call(
    case: Mapping[str, Any],
    *,
    arm: str,
    git_ref: str,
    round_idx: int,
    run_mode: str,
) -> dict[str, Any]:
    from app.core.llm_usage import snapshot as usage_snapshot, usage_delta
    from app.planning.graph import run_stream

    before = usage_snapshot()
    started = time.perf_counter()
    pending: dict[str, list[float]] = {}
    node_ms: dict[str, float] = {}
    node_calls: dict[str, int] = {}
    seen_nodes: list[str] = []
    result: dict[str, Any] | None = None
    error: str | None = None

    try:
        async for event in run_stream(str(case["query"])):
            now = time.perf_counter()
            ev_type = event.get("type")
            if ev_type == "stage":
                node = str(event.get("node") or "")
                if node:
                    pending.setdefault(node, []).append(now)
                    if node not in seen_nodes:
                        seen_nodes.append(node)
            elif ev_type == "stage_summary":
                node = str(event.get("node") or "")
                if node:
                    stack = pending.get(node) or []
                    if stack:
                        begin = stack.pop()
                        elapsed = max(0.0, (now - begin) * 1000.0)
                        node_ms[node] = round(node_ms.get(node, 0.0) + elapsed, 3)
                    node_calls[node] = node_calls.get(node, 0) + 1
                    if node not in seen_nodes:
                        seen_nodes.append(node)
            elif ev_type == "result":
                result = {k: v for k, v in event.items() if k != "type"}
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"

    latency_s = round(time.perf_counter() - started, 3)
    usage = usage_delta(before, usage_snapshot())

    if "finalize" in node_ms or "finalize_direct" in node_ms:
        node_ms["finalize_total"] = round(
            float(node_ms.get("finalize", 0.0)) + float(node_ms.get("finalize_direct", 0.0)),
            3,
        )

    plan = (result or {}).get("plan") or {}
    if not isinstance(plan, Mapping):
        plan = {}
    days_list = plan.get("days") or plan.get("route") or []
    spots, spot_count, tip_hits = _extract_spot_names_from_plan(plan)
    audit_policy = plan.get("audit_policy") or {}
    if not isinstance(audit_policy, Mapping):
        audit_policy = {}
    service_status = plan.get("service_status") or {}
    if not isinstance(service_status, Mapping):
        service_status = {}

    nodes_entered = sorted(set(seen_nodes) | set(node_calls.keys()))
    reviewer_triggered = "reviewer" in nodes_entered
    time_check_triggered = "time_check" in nodes_entered
    if "risk_gate" not in nodes_entered:
        review_skipped: bool | None = None
    else:
        raw_rs = audit_policy.get("review_skipped")
        review_skipped = bool(raw_rs) if raw_rs is not None else (not reviewer_triggered)

    raw_rr = plan.get("review_rounds")
    review_rounds = int(raw_rr) if raw_rr is not None else int(node_calls.get("reviewer") or 0)
    spot_tips_coverage = round(tip_hits / spot_count, 4) if spot_count > 0 else None

    in_tok = int(usage.get("input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)

    return {
        "arm": arm,
        "git_ref": git_ref,
        "case_id": case["id"],
        "round_idx": round_idx,
        "run_mode": run_mode,
        "success": bool((result or {}).get("success")) and not error,
        "status": plan.get("status") or (result or {}).get("status"),
        "days": len(days_list) if isinstance(days_list, list) else 0,
        "spot_count": spot_count,
        "spots": spots,
        "missing_fields": list((result or {}).get("missing_fields") or []),
        "route_issues": list(plan.get("route_issues") or [])[:5],
        "failure_reasons": list((result or {}).get("failure_reasons") or plan.get("failure_reasons") or []),
        "latency_s": latency_s,
        "llm_calls": int(usage.get("calls_total") or 0),
        "input_tokens_est": in_tok,
        "output_tokens_est": out_tok,
        "total_tokens_est": in_tok + out_tok,
        "node_ms": node_ms,
        "node_calls": node_calls,
        "nodes_entered": nodes_entered,
        "reviewer_triggered": reviewer_triggered,
        "review_rounds": review_rounds,
        "time_check_triggered": time_check_triggered,
        "review_skipped": review_skipped,
        "risk_flags": list(audit_policy.get("risk_flags") or []),
        "spot_tips_status": service_status.get("spot_tips"),
        "spot_tips_count": tip_hits,
        "spot_tips_coverage": spot_tips_coverage,
        "error": error,
    }


def _run_l1_worker(
    resolved_target: Path,
    *,
    arm: str,
    git_ref: str,
    case_id: str,
    round_idx: int,
    warm: bool,
) -> dict[str, Any]:
    import app

    _assert_imported_under_target(app, resolved_target, "app")
    case = next((c for c in FROZEN_L1_CASES if c["id"] == case_id), None)
    if case is None:
        raise ValueError(f"Unknown L1 case_id: {case_id}")

    async def _run_with_retry(mode_label: str) -> dict[str, Any]:
        attempts = 0
        while True:
            rec = await _run_l1_single_call(
                case, arm=arm, git_ref=git_ref, round_idx=round_idx, run_mode=mode_label
            )
            err = rec.get("error") or ""
            if err and _is_rate_limit(err) and attempts < 3:
                attempts += 1
                await asyncio.sleep(60 * attempts)
                continue
            return rec

    if not warm:
        record = asyncio.run(_run_with_retry("cold"))
        return {"records": [record]}

    async def _run_warm_pair() -> list[dict[str, Any]]:
        r1 = await _run_with_retry("warm_run1")
        r2 = await _run_with_retry("warm_run2")
        return [r1, r2]

    pair = asyncio.run(_run_warm_pair())
    return {"records": pair}


def _run_l2_worker(
    resolved_target: Path,
    *,
    arm: str,
    git_ref: str,
    case_id: str,
) -> dict[str, Any]:
    import app
    from app.core.llm_usage import snapshot as usage_snapshot, usage_delta
    from tests.eval import harness, metrics, run_trials

    _assert_imported_under_target(app, resolved_target, "app")
    _assert_imported_under_target(harness, resolved_target, "tests.eval.harness")

    cases = harness.load_cases(only=case_id, version="v3")
    if not cases:
        raise ValueError(f"Unknown L2 v3 case_id: {case_id}")
    case = cases[0]
    mode = "planner_risk_gate"

    before = usage_snapshot()
    started = time.perf_counter()
    error: str | None = None
    result: dict[str, Any] | None = None
    attempts = 0
    while True:
        try:
            result = harness.run_evaluation_loop(case, mode=mode)
            break
        except Exception as exc:  # noqa: BLE001
            attempts += 1
            msg = f"{type(exc).__name__}: {exc}"
            if _is_rate_limit(msg) and attempts <= 3:
                time.sleep(60 * attempts)
                continue
            error = msg
            result = None
            break

    latency_s = time.perf_counter() - started
    usage = usage_delta(before, usage_snapshot())

    if result is None:
        record = _build_l2_fallback_record(
            case,
            arm=arm,
            git_ref=git_ref,
            latency_s=latency_s,
            usage=usage,
            error=error or "Unknown L2 failure",
            classify_fn=metrics.classify_trial,
            error_kind_fn=run_trials._error_kind,
        )
    else:
        record = run_trials.build_trial_record(
            case, mode, result, latency_s=latency_s, usage=usage, version="v3"
        )
        state = result["state"]
        counts = result.get("node_counts") or {}
        in_tok = int(record.get("input_tokens_est") or 0)
        out_tok = int(record.get("output_tokens_est") or 0)
        record.update({
            "arm": arm,
            "git_ref": git_ref,
            "total_tokens_est": in_tok + out_tok,
            "risk_gate_skipped": bool(getattr(state, "review_skipped", False)) if "risk_gate" in counts else None,
            "review_required": bool(getattr(state, "review_required", True)),
            "time_check_required": bool(getattr(state, "time_check_required", True)),
            "route_risk_flags": list(getattr(state, "route_risk_flags", []) or []),
            "node_counts": dict(counts),
        })
    return {"record": record}


def _build_l2_fallback_record(
    case: Mapping[str, Any],
    *,
    arm: str,
    git_ref: str,
    latency_s: float,
    usage: Mapping[str, Any],
    error: str,
    classify_fn: Any = None,
    error_kind_fn: Any = None,
) -> dict[str, Any]:
    benchmark = case.get("benchmark") or {}
    if error_kind_fn is None:
        text = error.lower()
        if "timeout" in text or "timed out" in text:
            err_kind = "timeout"
        elif "429" in text or "ratelimit" in text or "rate limit" in text:
            err_kind = "infra"
        else:
            err_kind = "agent"
    else:
        err_kind = error_kind_fn(error)

    in_tok = int(usage.get("input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)
    raw_rec = {
        "trial_id": uuid.uuid4().hex,
        "case_id": case["id"],
        "mode_requested": "planner_risk_gate",
        "mode_effective": "none",
        "nodes_entered": [],
        "invalid_trial": False,
        "invalid_reason": None,
        "plan_generated": False,
        "status": "FAILED",
        "hard_pass": False,
        "l0_codes": [],
        "l1_codes": [],
        "first_draft_l0": [],
        "final_delivered_iteration": None,
        "planning_revision_rounds": 0,
        "review_round": 0,
        "reviewer_calls": 0,
        "time_check_round": 0,
        "snapshot_count": 0,
        "soft_score": None,
        "oor": {"outside": 0, "total": 0},
        "must_visit_expected": list(benchmark.get("must_visit") or []),
        "must_visit_ok": False if benchmark.get("must_visit") else None,
        "expected_feasible": benchmark.get("expected_feasible"),
        "infeasible_reason": benchmark.get("infeasible_reason"),
        "must_avoid_ok": None,
        "latency_s": round(latency_s, 3),
        "node_latency_ms": {},
        "input_tokens_est": in_tok,
        "output_tokens_est": out_tok,
        "total_tokens_est": in_tok + out_tok,
        "llm_calls": int(usage.get("calls_total") or 0),
        "candidate_api_calls": 0,
        "route_leg_count": 0,
        "failure_codes": [],
        "error_kind": err_kind,
        "error": error,
        "arm": arm,
        "git_ref": git_ref,
        "risk_gate_skipped": None,
        "review_required": None,
        "time_check_required": None,
        "route_risk_flags": [],
        "node_counts": {},
    }
    if classify_fn is not None:
        return classify_fn(raw_rec, benchmark)
    return {
        **raw_rec,
        "actual_outcome": "TIMEOUT" if err_kind == "timeout" else ("INFRA_FAILURE" if err_kind == "infra" else "FAILED"),
        "benchmark_label": "MISMATCH",
        "expected_outcome_match": False,
    }


def _reset_process_caches_for_l3() -> None:
    from app.core import cache
    from app.llm import openai as llm_openai

    if hasattr(cache, "clear_local_cache"):
        cache.clear_local_cache()
    if hasattr(cache, "reset_cache_counters"):
        cache.reset_cache_counters()
    if hasattr(llm_openai, "reset_structured_method_cache"):
        llm_openai.reset_structured_method_cache()
    cache._get_redis = lambda: None
    if hasattr(cache, "_redis_client"):
        cache._redis_client = None
    if hasattr(cache, "_redis_init_attempted"):
        cache._redis_init_attempted = True


def _bench_hotel_concurrent_and_cache(l3_k: int) -> dict[str, Any]:
    from app.providers import hotels

    orig_search = hotels.search_city_pois
    samples: list[dict[str, Any]] = []
    lock = threading.Lock()
    prices = {"全季酒店": "360", "汉庭酒店": "280", "如家酒店": "240", "7天酒店": "199", "亚朵酒店": "450"}
    try:
        for round_idx in range(1, l3_k + 1):
            _reset_process_caches_for_l3()
            phase = {"name": "cold"}
            counts = {"cold": 0, "warm": 0}

            def fake_search_city_pois(city: str, api_key: str, *, keywords: str = "", types: str = "", offset: int = 8):
                with lock:
                    counts[phase["name"]] += 1
                time.sleep(0.200)
                price = prices.get(keywords, "300")
                return [
                    {
                        "id": f"poi_{keywords}",
                        "name": f"{keywords}({city}新街口店)",
                        "type": "住宿服务",
                        "typecode": "100100",
                        "address": "中山东路1号",
                        "location": "118.785,32.041",
                        "tel": "025-88888888",
                        "biz_ext": {"rating": "4.8", "cost": price},
                    }
                ]

            hotels.search_city_pois = fake_search_city_pois
            t0 = time.perf_counter()
            cold_res = hotels.recommend_chain_hotel("南京", "fake-key")
            cold_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            phase["name"] = "warm"
            t1 = time.perf_counter()
            warm_res = hotels.recommend_chain_hotel("南京", "fake-key")
            warm_ms = round((time.perf_counter() - t1) * 1000.0, 3)

            samples.append({
                "round": round_idx,
                "cold_ms": cold_ms,
                "warm_ms": warm_ms,
                "cold_api_calls": counts["cold"],
                "warm_api_calls": counts["warm"],
                "hotel_name": (warm_res or cold_res or {}).get("name"),
            })
    finally:
        hotels.search_city_pois = orig_search
    return {"samples": samples}


def _bench_ticket_timeout_and_cache(l3_k: int) -> dict[str, Any]:
    from app.providers.tickets import live as live_tickets

    orig_http_get_text = live_tickets.http_get_text
    orig_timeout_env = os.environ.get("LIVE_TICKET_TIMEOUT_SECONDS")
    orig_ttl_env = os.environ.get("LIVE_TICKET_CACHE_TTL_SECONDS")
    os.environ["LIVE_TICKET_TIMEOUT_SECONDS"] = "1.0"
    os.environ["LIVE_TICKET_CACHE_TTL_SECONDS"] = "3600"

    samples: list[dict[str, Any]] = []
    cold_requests = [
        ("快景1", "2026-11-10"),
        ("快景2", "2026-11-10"),
        ("快景3", "2026-11-10"),
        ("卡死景", "2026-11-10"),
    ]
    warm_requests = [
        ("快景1", "2026-11-10"),
        ("快景2", "2026-11-10"),
        ("快景3", "2026-11-10"),
    ]

    try:
        for round_idx in range(1, l3_k + 1):
            _reset_process_caches_for_l3()
            round_abort = threading.Event()
            phase_lock = threading.Lock()
            phase = {"name": "cold"}
            stage_calls = {"cold": 0, "warm": 0}

            def fake_http_get_text(url: str, timeout: int = 6, retries: int = 1) -> str:
                with phase_lock:
                    stage_calls[phase["name"]] += 1
                decoded = urllib.parse.unquote(url)
                if "卡死景" in decoded:
                    if round_abort.wait(6.0):
                        raise RuntimeError("aborted")
                    return ""
                for spot_name in ("快景1", "快景2", "快景3"):
                    if spot_name in decoded:
                        time.sleep(0.150)
                        return (
                            '<?xml version="1.0" encoding="utf-8"?>'
                            "<rss><channel><item>"
                            f"<title>{spot_name} 门票价格</title>"
                            "<link>https://www.gov.cn/ticket</link>"
                            f"<description>{spot_name} 门票 50元</description>"
                            "</item></channel></rss>"
                        )
                return ""

            live_tickets.http_get_text = fake_http_get_text
            try:
                t0 = time.perf_counter()
                cold_res = live_tickets.lookup_live_ticket_prices(cold_requests)
                cold_ms = round((time.perf_counter() - t0) * 1000.0, 3)

                with phase_lock:
                    phase["name"] = "warm"
                t1 = time.perf_counter()
                warm_res = live_tickets.lookup_live_ticket_prices(warm_requests)
                warm_ms = round((time.perf_counter() - t1) * 1000.0, 3)

                fast_resolved = sum(
                    1 for sname in ("快景1", "快景2", "快景3")
                    if isinstance(cold_res.get((sname, "2026-11-10")), dict)
                    and cold_res[(sname, "2026-11-10")].get("price") == 50.0
                )
                slow_val = cold_res.get(("卡死景", "2026-11-10"))
                slow_timed_out = (slow_val is None) and (cold_ms < 2500.0)
                samples.append({
                    "round": round_idx,
                    "cold_ms": cold_ms,
                    "warm_ms": warm_ms,
                    "fast_resolved_count": fast_resolved,
                    "slow_timed_out": slow_timed_out,
                    "cold_http_calls": stage_calls["cold"],
                    "warm_http_calls": stage_calls["warm"],
                    "warm_resolved_count": sum(
                        1 for sname in ("快景1", "快景2", "快景3")
                        if isinstance(warm_res.get((sname, "2026-11-10")), dict)
                    ),
                })
            finally:
                round_abort.set()
                time.sleep(0.02)
    finally:
        live_tickets.http_get_text = orig_http_get_text
        if orig_timeout_env is None:
            os.environ.pop("LIVE_TICKET_TIMEOUT_SECONDS", None)
        else:
            os.environ["LIVE_TICKET_TIMEOUT_SECONDS"] = orig_timeout_env
        if orig_ttl_env is None:
            os.environ.pop("LIVE_TICKET_CACHE_TTL_SECONDS", None)
        else:
            os.environ["LIVE_TICKET_CACHE_TTL_SECONDS"] = orig_ttl_env

    return {"samples": samples}


def _bench_query_rewrite_empty_profile(l3_k: int) -> dict[str, Any]:
    from app.planning import nodes
    from app.planning.schemas import RewrittenQuery, TravelPlanState

    orig_build = nodes.build_structured_llm
    orig_invoke = nodes.invoke_structured
    samples: list[dict[str, Any]] = []

    try:
        for round_idx in range(1, l3_k + 1):
            _reset_process_caches_for_l3()
            counts = {"build": 0, "invoke": 0}

            def fake_build(*args: Any, **kwargs: Any):
                counts["build"] += 1
                return object()

            def fake_invoke(*args: Any, **kwargs: Any):
                counts["invoke"] += 1
                time.sleep(0.200)
                return RewrittenQuery(rewritten_query="南京三日游", reasoning="benchmark")

            nodes.build_structured_llm = fake_build
            nodes.invoke_structured = fake_invoke

            t0 = time.perf_counter()
            node = nodes.make_query_rewrite_node(None, None)
            node(TravelPlanState(query="南京三日游"))
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            samples.append({
                "round": round_idx,
                "latency_ms": latency_ms,
                "build_calls": counts["build"],
                "invoke_calls": counts["invoke"],
            })
    finally:
        nodes.build_structured_llm = orig_build
        nodes.invoke_structured = orig_invoke

    return {"samples": samples}


def _bench_finalize_failed_short_circuit(l3_k: int) -> dict[str, Any]:
    from app.planning import nodes
    from app.planning.schemas import TravelPlanState

    orig_amap_key = nodes.amap_key
    orig_hotel = nodes.resolve_hotel_summary
    orig_tickets = nodes.lookup_live_ticket_prices
    orig_transport = nodes.plan_transport_leg
    samples: list[dict[str, Any]] = []

    route_days = [
        {
            "day": 1,
            "theme": "文化线",
            "spots": [
                {"name": "中山陵", "period": "morning", "start_time": "09:00", "end_time": "11:00"},
                {"name": "南京博物院", "period": "afternoon", "start_time": "13:00", "end_time": "15:00"},
            ],
        }
    ]
    pois = [
        {"name": "中山陵", "location": {"lat": 32.058, "lng": 118.854}},
        {"name": "南京博物院", "location": {"lat": 32.041, "lng": 118.825}},
    ]
    route_history = [
        {
            "iteration": 1,
            "plan": {"route": route_days, "meal_slots": [], "route_distance_legs": []},
            "l0_violations": [
                {"code": "candidate_pool_preference_conflict", "message": "候选池无室内景点"}
            ],
            "l1_violations": [],
            "soft_score": 0,
            "reviewer_approved": False,
        }
    ]

    try:
        for round_idx in range(1, l3_k + 1):
            _reset_process_caches_for_l3()
            counts = {"io": 0}
            lock = threading.Lock()

            def fake_amap_key() -> str:
                return "fake-key"

            def fake_hotel(state: TravelPlanState) -> dict[str, Any]:
                with lock:
                    counts["io"] += 1
                time.sleep(0.200)
                return {
                    "name": "全季酒店(南京新街口店)",
                    "address": "中山东路1号",
                    "location": {"lat": 32.041, "lng": 118.785},
                    "rating": 4.8,
                    "nightly_price": 320.0,
                }

            def fake_tickets(reqs: Any) -> dict[Any, Any]:
                with lock:
                    counts["io"] += 1
                time.sleep(0.200)
                return {}

            def fake_transport(*args: Any, **kwargs: Any) -> dict[str, Any]:
                with lock:
                    counts["io"] += 1
                time.sleep(0.200)
                return {
                    "from": "中山陵",
                    "to": "南京博物院",
                    "mode": "drive",
                    "mode_label": "打车/驾车",
                    "distance_km": 6.5,
                    "duration_min": 20,
                    "estimated_cost": 21,
                    "instruction": "打车约 20 分钟",
                    "source": "mock",
                    "estimate": False,
                }

            nodes.amap_key = fake_amap_key
            nodes.resolve_hotel_summary = fake_hotel
            nodes.lookup_live_ticket_prices = fake_tickets
            nodes.plan_transport_leg = fake_transport

            state = TravelPlanState(
                query="南京纯室内游玩",
                destination="南京",
                days=1,
                approved=False,
                result_status="FAILED",
                pois=pois,
                route=route_days,
                route_distance_legs=[],
                route_history=route_history,
                failure_reasons=[
                    {
                        "code": "candidate_pool_preference_conflict",
                        "message": "候选池无室内景点",
                        "stage": "L0_CONSTRAINT",
                    }
                ],
            )
            t0 = time.perf_counter()
            out = nodes.finalize_node(state)
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            samples.append({
                "round": round_idx,
                "latency_ms": latency_ms,
                "io_calls": counts["io"],
                "result_status": out.get("result_status"),
            })
    finally:
        nodes.amap_key = orig_amap_key
        nodes.resolve_hotel_summary = orig_hotel
        nodes.lookup_live_ticket_prices = orig_tickets
        nodes.plan_transport_leg = orig_transport

    return {"samples": samples}


def _bench_sqlite_concurrent_writes(l3_k: int) -> dict[str, Any]:
    from app.core import database

    orig_db_path = database._DB_PATH
    samples: list[dict[str, Any]] = []
    workers = 16
    ops_per_worker = 15
    ops_total = workers * ops_per_worker

    try:
        for round_idx in range(1, l3_k + 1):
            with tempfile.TemporaryDirectory(prefix="tm_v5_sqlite_") as tmp_dir:
                database._DB_PATH = Path(tmp_dir) / "bench.db"
                database.init_db()
                user_id = f"bench-user-{round_idx}"
                with database.get_conn() as conn:
                    conn.execute(
                        "INSERT INTO users (id, username, password_hash, created_at) VALUES (?,?,?,?)",
                        (user_id, f"user_{round_idx}", "hash", "2026-12-06T00:00:00Z"),
                    )

                lock = threading.Lock()
                stats = {"success": 0, "lock_errors": 0}

                def _worker_task(worker_id: int) -> None:
                    for step in range(ops_per_worker):
                        row_id = f"itin-{worker_id}-{step}"
                        try:
                            with database.get_conn() as conn:
                                conn.execute(
                                    "INSERT OR REPLACE INTO itineraries "
                                    "(id, user_id, query, destination, plan_json, created_at) "
                                    "VALUES (?,?,?,?,?,?)",
                                    (row_id, user_id, "南京一日游", "南京", "{}", "2026-12-06T00:00:00Z"),
                                )
                                conn.execute("SELECT id FROM itineraries WHERE id = ?", (row_id,)).fetchone()
                            with lock:
                                stats["success"] += 1
                        except sqlite3.OperationalError:
                            with lock:
                                stats["lock_errors"] += 1

                t0 = time.perf_counter()
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(_worker_task, wid) for wid in range(workers)]
                    for fut in futures:
                        fut.result()
                total_ms = round((time.perf_counter() - t0) * 1000.0, 3)

                samples.append({
                    "round": round_idx,
                    "total_ms": total_ms,
                    "ops_total": ops_total,
                    "ops_success": stats["success"],
                    "lock_errors": stats["lock_errors"],
                    "lock_error_rate": round(stats["lock_errors"] / ops_total, 4),
                })
    finally:
        database._DB_PATH = orig_db_path

    return {"samples": samples}


def run_l3_worker_in_process(
    *,
    l3_k: int = 5,
    expected_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """在当前进程执行全部 5 项 L3 离线微基准（可在单测或隔离 worker 内直接调用）。"""
    import app
    from app.core import cache

    if expected_root is not None:
        _assert_imported_under_target(app, expected_root.resolve(), "app")

    orig_get_redis = cache._get_redis
    orig_redis_client = getattr(cache, "_redis_client", None)
    orig_redis_attempted = getattr(cache, "_redis_init_attempted", False)
    try:
        results = {
            "hotel_concurrent_and_cache": _bench_hotel_concurrent_and_cache(l3_k),
            "ticket_timeout_and_cache": _bench_ticket_timeout_and_cache(l3_k),
            "query_rewrite_empty_profile": _bench_query_rewrite_empty_profile(l3_k),
            "finalize_failed_short_circuit": _bench_finalize_failed_short_circuit(l3_k),
            "sqlite_concurrent_writes": _bench_sqlite_concurrent_writes(l3_k),
        }
    finally:
        _reset_process_caches_for_l3()
        cache._get_redis = orig_get_redis
        if hasattr(cache, "_redis_client"):
            cache._redis_client = orig_redis_client
        if hasattr(cache, "_redis_init_attempted"):
            cache._redis_init_attempted = orig_redis_attempted
    return results


# ─── 主控进程编排与 Worktree 管理 ─────────────────────────────────

@contextlib.contextmanager
def temporary_baseline_worktree(main_root: Path, baseline_ref: str) -> Iterator[Path]:
    """在系统临时目录创建基线 git worktree，并在退出时强制清理。"""
    tmp_dir = Path(tempfile.mkdtemp(prefix="travelmind_v5_baseline_"))
    try:
        proc = subprocess.run(
            ["git", "-C", str(main_root), "worktree", "add", "--detach", str(tmp_dir), baseline_ref],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"创建基线 worktree 失败 (ref={baseline_ref}): {proc.stderr.strip() or proc.stdout.strip()}"
            )
        yield tmp_dir
    finally:
        subprocess.run(
            ["git", "-C", str(main_root), "worktree", "remove", "--force", str(tmp_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        subprocess.run(
            ["git", "-C", str(main_root), "worktree", "prune"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )


def _resolve_git_rev(repo_root: Path, ref: str = "HEAD") -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--short", ref],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return ref


def _parse_worker_stdout(stdout: str) -> dict[str, Any]:
    for line in reversed((stdout or "").splitlines()):
        stripped = line.strip()
        if stripped.startswith(RESULT_PREFIX):
            raw_json = stripped[len(RESULT_PREFIX):]
            return json.loads(raw_json)
    raise ValueError("Worker stdout missing __V5_RESULT__ payload")


def _invoke_worker_subprocess(
    *,
    main_root: Path,
    target_root: Path,
    worker_mode: str,
    worker_env: Mapping[str, str],
    extra_secrets: Sequence[str],
    arm: str,
    git_ref: str,
    case_id: str | None = None,
    round_idx: int = 1,
    l3_k: int = 5,
) -> dict[str, Any]:
    script_path = main_root / "tests" / "eval" / "opt_v5_benchmark.py"
    cmd: list[str] = [
        sys.executable,
        str(script_path),
        "--worker-mode",
        worker_mode,
        "--target-root",
        str(target_root),
        "--arm",
        arm,
        "--git-ref",
        git_ref,
        "--round-idx",
        str(round_idx),
        "--l3-k",
        str(l3_k),
    ]
    if case_id:
        cmd.extend(["--case-id", case_id])

    timeout_s = MODE_TIMEOUTS_S[worker_mode]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(target_root),
            env=dict(worker_env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stderr_tail = _sanitize_text(str(exc.stderr or "")[-500:], extra_secrets)
        return {"_worker_error": f"TimeoutExpired after {timeout_s}s; stderr={stderr_tail}"}
    except Exception as exc:  # noqa: BLE001
        return {"_worker_error": _sanitize_text(f"{type(exc).__name__}: {exc}", extra_secrets)}

    if proc.returncode != 0:
        stderr_tail = _sanitize_text((proc.stderr or "")[-500:], extra_secrets)
        return {"_worker_error": f"Worker exited with code {proc.returncode}; stderr={stderr_tail}"}

    try:
        return _parse_worker_stdout(proc.stdout)
    except Exception as exc:  # noqa: BLE001
        stderr_tail = _sanitize_text((proc.stderr or "")[-300:], extra_secrets)
        return {"_worker_error": _sanitize_text(f"Worker output parse error ({exc}); stderr={stderr_tail}", extra_secrets)}


def _collect_meta(
    main_root: Path,
    baseline_ref: str,
    optimized_ref: str,
    worker_env: Mapping[str, str],
) -> dict[str, Any]:
    thinking_planner: bool | None = None
    try:
        raw_tp = (worker_env.get("OPENAI_THINKING_PLANNER") or "").strip().lower()
        if raw_tp in {"1", "true", "on", "enabled"}:
            thinking_planner = True
        elif raw_tp in {"0", "false", "off", "disabled"}:
            thinking_planner = False
        else:
            from app.planning.nodes import planner_thinking_enabled
            thinking_planner = bool(planner_thinking_enabled())
    except Exception:
        thinking_planner = None

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "baseline_ref": baseline_ref,
        "optimized_ref": optimized_ref,
        "model": worker_env.get("OPENAI_MODEL") or worker_env.get("LLM_MODEL") or worker_env.get("AI_MODEL"),
        "provider": worker_env.get("LLM_PROVIDER"),
        "thinking_global": (worker_env.get("OPENAI_THINKING") or "").strip().lower() or None,
        "thinking_planner": thinking_planner,
        "structured_method": (worker_env.get("OPENAI_STRUCTURED_METHOD") or "").strip().lower() or None,
        "redis_isolated": True,
        "main_root": str(main_root.name),
    }


def _load_l2_case_meta(main_root: Path, case_id: str) -> dict[str, Any]:
    meta_map = {item["id"]: item for item in FROZEN_L2_CASES}
    fallback = meta_map.get(case_id, {})
    try:
        from tests.eval.harness import load_cases
        loaded = load_cases(only=case_id, version="v3")
        if loaded:
            return loaded[0]
    except Exception:
        pass
    return {
        "id": case_id,
        "benchmark": {
            "expected_feasible": fallback.get("expected_feasible"),
            "must_visit": list(fallback.get("must_visit") or []),
            "allowed_outcomes": ["CORRECT_REJECT"] if fallback.get("expected_feasible") is False else ["SUCCESS", "SUCCESS_WITH_WARNINGS"],
        },
    }


def run_benchmark_orchestrator(args: argparse.Namespace) -> int:
    main_root = Path(__file__).resolve().parents[2]
    layers = ["l1", "l2", "l3"] if args.layer == "all" else [args.layer]

    if args.dry_run:
        plan = build_dry_run_plan(
            layer=args.layer,
            cold_k=args.cold_k,
            l3_k=args.l3_k,
            baseline_ref=args.baseline_ref,
            optimized_ref=_resolve_git_rev(main_root, "HEAD"),
        )
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    if any(layer_name in ("l1", "l2") for layer_name in layers) and not args.allow_external_calls:
        print(
            "执行 L1/L2 真实评测会产生真实 LLM 与高德外部调用；确认后请追加 --allow-external-calls，或使用 --dry-run / --layer l3。",
            file=sys.stderr,
        )
        return 2

    worker_env = build_worker_env(main_root)
    extra_secrets = collect_extra_secrets(worker_env)
    out_dir = args.out if args.out.is_absolute() else (main_root / args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    baseline_sha = _resolve_git_rev(main_root, args.baseline_ref)
    optimized_sha = _resolve_git_rev(main_root, "HEAD")

    raw_l1_records: list[dict[str, Any]] = []
    raw_l1_warm_records: list[dict[str, Any]] = []
    raw_l2_records: list[dict[str, Any]] = []
    raw_l3_benchmarks: dict[str, dict[str, Any]] = {}

    with temporary_baseline_worktree(main_root, args.baseline_ref) as baseline_root:
        arms: list[tuple[str, str, Path]] = [
            ("baseline_B", baseline_sha, baseline_root),
            ("optimized_C", optimized_sha, main_root),
        ]

        # ── L3 离线可控微基准 ──
        if "l3" in layers:
            print(f"[L3] 开始离线微基准（k={args.l3_k}）...")
            per_arm_l3: dict[str, dict[str, Any]] = {}
            for arm_name, ref_sha, target_root in arms:
                payload = _invoke_worker_subprocess(
                    main_root=main_root,
                    target_root=target_root,
                    worker_mode="l3",
                    worker_env=worker_env,
                    extra_secrets=extra_secrets,
                    arm=arm_name,
                    git_ref=ref_sha,
                    l3_k=args.l3_k,
                )
                if "_worker_error" in payload:
                    per_arm_l3[arm_name] = {
                        bname: {"error": payload["_worker_error"], "samples": []}
                        for bname in L3_BENCHMARK_NAMES
                    }
                else:
                    per_arm_l3[arm_name] = payload.get("benchmarks") or {}
            for bname in L3_BENCHMARK_NAMES:
                raw_l3_benchmarks[bname] = {
                    "baseline_B": per_arm_l3.get("baseline_B", {}).get(bname, {"samples": []}),
                    "optimized_C": per_arm_l3.get("optimized_C", {}).get(bname, {"samples": []}),
                }
            _safe_write_json(
                out_dir / "raw_l3.json",
                {
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "baseline_ref": baseline_sha,
                    "optimized_ref": optimized_sha,
                    "l3_k": args.l3_k,
                    "benchmarks": raw_l3_benchmarks,
                },
                extra_secrets,
            )
            print(f"[L3] 已落盘 {out_dir / 'raw_l3.json'}")

        # ── L1 端到端真实链路（Cold + Warm） ──
        if "l1" in layers:
            print(f"[L1] 开始 Cold 交替评测（{len(FROZEN_L1_CASES)} cases × k={args.cold_k} × 2 arms）...")
            for round_idx in range(1, args.cold_k + 1):
                for case in FROZEN_L1_CASES:
                    for arm_name, ref_sha, target_root in arms:
                        payload = _invoke_worker_subprocess(
                            main_root=main_root,
                            target_root=target_root,
                            worker_mode="l1",
                            worker_env=worker_env,
                            extra_secrets=extra_secrets,
                            arm=arm_name,
                            git_ref=ref_sha,
                            case_id=case["id"],
                            round_idx=round_idx,
                        )
                        if "_worker_error" in payload:
                            raw_l1_records.append({
                                "arm": arm_name,
                                "git_ref": ref_sha,
                                "case_id": case["id"],
                                "round_idx": round_idx,
                                "run_mode": "cold",
                                "success": False,
                                "status": "FAILED",
                                "days": 0,
                                "spot_count": 0,
                                "spots": [],
                                "missing_fields": [],
                                "route_issues": [],
                                "failure_reasons": [],
                                "latency_s": None,
                                "llm_calls": 0,
                                "input_tokens_est": 0,
                                "output_tokens_est": 0,
                                "total_tokens_est": 0,
                                "node_ms": {},
                                "node_calls": {},
                                "nodes_entered": [],
                                "reviewer_triggered": False,
                                "review_rounds": 0,
                                "time_check_triggered": False,
                                "review_skipped": None,
                                "risk_flags": [],
                                "spot_tips_status": None,
                                "spot_tips_count": 0,
                                "spot_tips_coverage": None,
                                "error": payload["_worker_error"],
                            })
                        else:
                            raw_l1_records.extend(payload.get("records") or [])
            _safe_write_json(
                out_dir / "raw_l1.json",
                {
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "baseline_ref": baseline_sha,
                    "optimized_ref": optimized_sha,
                    "cold_k": args.cold_k,
                    "cases": [c["id"] for c in FROZEN_L1_CASES],
                    "records": raw_l1_records,
                },
                extra_secrets,
            )
            print(f"[L1] 已落盘 {out_dir / 'raw_l1.json'}")

            print(f"[L1-Warm] 开始同子进程 Warm 专项评测（{len(FROZEN_L1_WARM_CASE_IDS)} cases × 2 arms）...")
            for cid in FROZEN_L1_WARM_CASE_IDS:
                for arm_name, ref_sha, target_root in arms:
                    payload = _invoke_worker_subprocess(
                        main_root=main_root,
                        target_root=target_root,
                        worker_mode="l1-warm",
                        worker_env=worker_env,
                        extra_secrets=extra_secrets,
                        arm=arm_name,
                        git_ref=ref_sha,
                        case_id=cid,
                        round_idx=1,
                    )
                    if "_worker_error" in payload:
                        for rm in ("warm_run1", "warm_run2"):
                            raw_l1_warm_records.append({
                                "arm": arm_name,
                                "git_ref": ref_sha,
                                "case_id": cid,
                                "round_idx": 1,
                                "run_mode": rm,
                                "success": False,
                                "status": "FAILED",
                                "days": 0,
                                "spot_count": 0,
                                "spots": [],
                                "missing_fields": [],
                                "route_issues": [],
                                "failure_reasons": [],
                                "latency_s": None,
                                "llm_calls": 0,
                                "input_tokens_est": 0,
                                "output_tokens_est": 0,
                                "total_tokens_est": 0,
                                "node_ms": {},
                                "node_calls": {},
                                "nodes_entered": [],
                                "reviewer_triggered": False,
                                "review_rounds": 0,
                                "time_check_triggered": False,
                                "review_skipped": None,
                                "risk_flags": [],
                                "spot_tips_status": None,
                                "spot_tips_count": 0,
                                "spot_tips_coverage": None,
                                "error": payload["_worker_error"],
                            })
                    else:
                        raw_l1_warm_records.extend(payload.get("records") or [])
            _safe_write_json(
                out_dir / "raw_l1_warm.json",
                {
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "baseline_ref": baseline_sha,
                    "optimized_ref": optimized_sha,
                    "cases": list(FROZEN_L1_WARM_CASE_IDS),
                    "records": raw_l1_warm_records,
                },
                extra_secrets,
            )
            print(f"[L1-Warm] 已落盘 {out_dir / 'raw_l1_warm.json'}")

        # ── L2 冻结候选池质量护栏 ──
        if "l2" in layers:
            print(f"[L2] 开始质量护栏评测（{len(FROZEN_L2_CASES)} cases × 2 arms）...")
            for case_meta in FROZEN_L2_CASES:
                cid = case_meta["id"]
                for arm_name, ref_sha, target_root in arms:
                    payload = _invoke_worker_subprocess(
                        main_root=main_root,
                        target_root=target_root,
                        worker_mode="l2",
                        worker_env=worker_env,
                        extra_secrets=extra_secrets,
                        arm=arm_name,
                        git_ref=ref_sha,
                        case_id=cid,
                    )
                    if "_worker_error" in payload:
                        case_full = _load_l2_case_meta(main_root, cid)
                        from tests.eval.metrics import classify_trial
                        raw_l2_records.append(
                            _build_l2_fallback_record(
                                case_full,
                                arm=arm_name,
                                git_ref=ref_sha,
                                latency_s=float(MODE_TIMEOUTS_S["l2"]),
                                usage={},
                                error=payload["_worker_error"],
                                classify_fn=classify_trial,
                            )
                        )
                    elif payload.get("record"):
                        raw_l2_records.append(payload["record"])
            _safe_write_json(
                out_dir / "raw_l2.json",
                {
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "baseline_ref": baseline_sha,
                    "optimized_ref": optimized_sha,
                    "version": "v3",
                    "mode": "planner_risk_gate",
                    "cases": [c["id"] for c in FROZEN_L2_CASES],
                    "records": raw_l2_records,
                },
                extra_secrets,
            )
            print(f"[L2] 已落盘 {out_dir / 'raw_l2.json'}")

    # ── 汇总 summary.json 与 REPORT.md ──
    summary: dict[str, Any] = {
        "meta": _collect_meta(main_root, baseline_sha, optimized_sha, worker_env),
        "l1": aggregate_l1(raw_l1_records) if "l1" in layers else None,
        "l1_warm": aggregate_l1_warm(raw_l1_warm_records) if "l1" in layers else None,
        "l2": aggregate_l2(raw_l2_records) if "l2" in layers else None,
        "l3": aggregate_l3(raw_l3_benchmarks) if "l3" in layers else None,
    }
    _safe_write_json(out_dir / "summary.json", summary, extra_secrets)
    _safe_write_text(out_dir / "REPORT.md", render_report(summary), extra_secrets)
    print(f"评测完成，产物目录：{out_dir}")
    return 0


def _run_worker_entry(args: argparse.Namespace) -> int:
    if not args.target_root:
        raise ValueError("--worker-mode 必须提供 --target-root")
    resolved_target = _bootstrap_worker_sys_path(args.target_root)
    extra_secrets = collect_extra_secrets(os.environ)

    if args.worker_mode == "l1":
        out = _run_l1_worker(
            resolved_target,
            arm=args.arm,
            git_ref=args.git_ref,
            case_id=args.case_id or "",
            round_idx=args.round_idx,
            warm=False,
        )
    elif args.worker_mode == "l1-warm":
        out = _run_l1_worker(
            resolved_target,
            arm=args.arm,
            git_ref=args.git_ref,
            case_id=args.case_id or "",
            round_idx=args.round_idx,
            warm=True,
        )
    elif args.worker_mode == "l2":
        out = _run_l2_worker(
            resolved_target,
            arm=args.arm,
            git_ref=args.git_ref,
            case_id=args.case_id or "",
        )
    elif args.worker_mode == "l3":
        benchmarks = run_l3_worker_in_process(
            l3_k=max(1, args.l3_k),
            expected_root=resolved_target,
        )
        out = {"arm": args.arm, "git_ref": args.git_ref, "benchmarks": benchmarks}
    else:
        raise ValueError(f"Unsupported worker mode: {args.worker_mode}")

    sanitized = sanitize_value(out, extra_secrets)
    serialized = json.dumps(sanitized, ensure_ascii=False)
    assert_no_secrets(serialized, extra_secrets)
    sys.stdout.write(f"\n{RESULT_PREFIX}{serialized}\n")
    sys.stdout.flush()
    return 0


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TravelMind v5 同模型 A/B 优化效果评测器")
    parser.add_argument("--baseline-ref", default=DEFAULT_BASELINE_REF, help="优化前基线 Git 引用")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="产物输出目录")
    parser.add_argument("--layer", choices=["all", "l1", "l2", "l3"], default="all", help="评测层选择")
    parser.add_argument("--cold-k", type=int, default=2, help="L1 Cold 重复轮数")
    parser.add_argument("--l3-k", type=int, default=5, help="L3 微基准重复轮数")
    parser.add_argument("--dry-run", action="store_true", help="仅打印计划矩阵，0 外部调用、0 worktree 创建")
    parser.add_argument("--allow-external-calls", action="store_true", help="显式授权执行 L1/L2 真实外部调用")

    # 内部隔离 Worker 参数
    parser.add_argument("--worker-mode", choices=["l1", "l1-warm", "l2", "l3"], default=None)
    parser.add_argument("--target-root", type=Path, default=None)
    parser.add_argument("--arm", default="optimized_C")
    parser.add_argument("--git-ref", default="HEAD")
    parser.add_argument("--case-id", default=None)
    parser.add_argument("--round-idx", type=int, default=1)
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.cold_k < 1:
        parser.error("--cold-k 必须 >= 1")
    if args.l3_k < 1:
        parser.error("--l3-k 必须 >= 1")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.worker_mode is not None:
        return _run_worker_entry(args)
    return run_benchmark_orchestrator(args)


if __name__ == "__main__":
    raise SystemExit(main())
