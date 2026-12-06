"""tests/eval/opt_v5_benchmark.py 离线单元测试（0 外部网络、0 真实 git worktree）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from tests.eval import opt_v5_benchmark as bench


# ─── 1. CLI 与 --dry-run 契约 ────────────────────────────────────


def test_frozen_assets_are_complete_and_unique():
    l1_ids = [c["id"] for c in bench.FROZEN_L1_CASES]
    l1_queries = [c["query"] for c in bench.FROZEN_L1_CASES]
    l2_ids = [c["id"] for c in bench.FROZEN_L2_CASES]

    assert len(l1_ids) == 7
    assert len(set(l1_ids)) == 7
    assert len(set(l1_queries)) == 7
    assert set(bench.FROZEN_L1_WARM_CASE_IDS).issubset(set(l1_ids))
    assert len(bench.FROZEN_L1_WARM_CASE_IDS) == 2

    assert len(l2_ids) == 6
    assert len(set(l2_ids)) == 6
    assert len(bench.L3_BENCHMARK_NAMES) == 5
    assert len(set(bench.L3_BENCHMARK_NAMES)) == 5


def test_dry_run_exits_zero_without_worktree_or_external_calls(monkeypatch, capsys, tmp_path):
    called: list[str] = []

    def _forbid(*args, **kwargs):
        called.append("called")
        raise AssertionError("dry-run 不允许触发外部调用或创建 worktree")

    monkeypatch.setattr(bench, "temporary_baseline_worktree", _forbid)
    monkeypatch.setattr(bench, "_invoke_worker_subprocess", _forbid)
    monkeypatch.setattr(bench, "build_worker_env", _forbid)
    monkeypatch.setattr(bench, "_resolve_git_rev", lambda repo_root, ref="HEAD": "abc1234")

    code = bench.main(["--dry-run", "--out", str(tmp_path)])

    assert code == 0
    assert called == []
    out_data = json.loads(capsys.readouterr().out)
    assert out_data["dry_run"] is True
    assert out_data["external_calls_executed"] == 0
    assert out_data["layers_selected"] == ["l1", "l2", "l3"]
    assert out_data["l1"]["expected_cold_subprocesses"] == 7 * 2 * 2
    assert out_data["l1"]["expected_warm_subprocesses"] == 2 * 2
    assert out_data["l2"]["expected_external_runs"] == 6 * 2
    assert out_data["l3"]["expected_external_runs"] == 0
    assert out_data["l3"]["expected_offline_iterations"] == 5 * 5 * 2
    assert not (tmp_path / "summary.json").exists()


@pytest.mark.parametrize("layer", ["all", "l1", "l2"])
def test_external_layers_require_allow_flag(monkeypatch, capsys, tmp_path, layer):
    def _forbid(*args, **kwargs):
        raise AssertionError("未传 --allow-external-calls 不应创建 worktree 或执行子进程")

    monkeypatch.setattr(bench, "temporary_baseline_worktree", _forbid)
    monkeypatch.setattr(bench, "_invoke_worker_subprocess", _forbid)

    code = bench.main(["--layer", layer, "--out", str(tmp_path)])

    assert code == 2
    err = capsys.readouterr().err
    assert "--allow-external-calls" in err
    assert not (tmp_path / "summary.json").exists()


def test_dry_run_layer_l3_exits_zero(monkeypatch, capsys):
    monkeypatch.setattr(bench, "_resolve_git_rev", lambda repo_root, ref="HEAD": "headsha")

    code = bench.main(["--dry-run", "--layer", "l3", "--l3-k", "3"])

    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["layers_selected"] == ["l3"]
    assert plan["l1"]["enabled"] is False
    assert plan["l2"]["enabled"] is False
    assert plan["l3"]["enabled"] is True
    assert plan["l3"]["l3_k"] == 3
    assert plan["estimated_total_external_runs"] == 0


def test_layer_l3_runs_without_allow_external_calls_using_mocks(monkeypatch, tmp_path):
    baseline_fake_root = tmp_path / "fake_baseline"
    baseline_fake_root.mkdir()
    invoked: list[tuple[str, str]] = []

    class _FakeCtx:
        def __enter__(self) -> Path:
            return baseline_fake_root

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

    monkeypatch.setattr(bench, "temporary_baseline_worktree", lambda root, ref: _FakeCtx())
    monkeypatch.setattr(bench, "build_worker_env", lambda root: {"REDIS_URL": "", "PYTHONUTF8": "1"})
    monkeypatch.setattr(bench, "_resolve_git_rev", lambda repo_root, ref="HEAD": "1e1358d" if ref == "1e1358d" else "1dc366a")
    monkeypatch.setattr(
        bench,
        "_collect_meta",
        lambda main_root, b_sha, o_sha, env: {
            "generated_at": "2026-12-06T00:00:00Z",
            "baseline_ref": b_sha,
            "optimized_ref": o_sha,
            "model": "qwen3.8-flash",
            "provider": "openai",
            "thinking_global": "off",
            "thinking_planner": False,
            "structured_method": "function_calling",
            "redis_isolated": True,
        },
    )

    def _fake_worker(**kwargs: Any) -> dict[str, Any]:
        invoked.append((kwargs["worker_mode"], kwargs["arm"]))
        return {
            "arm": kwargs["arm"],
            "git_ref": kwargs["git_ref"],
            "benchmarks": {
                "hotel_concurrent_and_cache": {
                    "samples": [{"round": 1, "cold_ms": 210.0, "warm_ms": 1.0, "cold_api_calls": 5, "warm_api_calls": 0}]
                },
                "ticket_timeout_and_cache": {
                    "samples": [{"round": 1, "cold_ms": 1000.0, "warm_ms": 1.0, "fast_resolved_count": 3, "slow_timed_out": True, "warm_http_calls": 0}]
                },
                "query_rewrite_empty_profile": {
                    "samples": [{"round": 1, "latency_ms": 0.5, "build_calls": 0, "invoke_calls": 0}]
                },
                "finalize_failed_short_circuit": {
                    "samples": [{"round": 1, "latency_ms": 0.4, "io_calls": 0, "result_status": "FAILED"}]
                },
                "sqlite_concurrent_writes": {
                    "samples": [{"round": 1, "total_ms": 80.0, "ops_total": 240, "ops_success": 240, "lock_errors": 0, "lock_error_rate": 0.0}]
                },
            },
        }

    monkeypatch.setattr(bench, "_invoke_worker_subprocess", _fake_worker)

    out_dir = tmp_path / "out_l3"
    code = bench.main(["--layer", "l3", "--l3-k", "1", "--out", str(out_dir)])

    assert code == 0
    assert invoked == [("l3", "baseline_B"), ("l3", "optimized_C")]
    assert (out_dir / "raw_l3.json").exists()
    assert (out_dir / "summary.json").exists()
    assert (out_dir / "REPORT.md").exists()


@pytest.mark.parametrize("bad_args", [["--cold-k", "0"], ["--l3-k", "0"]])
def test_cli_rejects_non_positive_k(bad_args):
    with pytest.raises(SystemExit) as exc_info:
        bench.main(["--dry-run", *bad_args])
    assert exc_info.value.code == 2


# ─── 2. 脱敏守卫测试 ─────────────────────────────────────────────


def test_sanitize_value_redacts_sensitive_keys_and_preserves_token_metrics():
    payload = {
        "api_key": "plaintext-amap-value",
        "OPENAI_API_KEY": "sk-test1234567890abcd",
        "secret": "my-secret-value",
        "password": "my-password-value",
        "access_token": "tok-value-123456",
        "authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
        "cookie": "session=abc12345",
        "private_key": "-----BEGIN PRIVATE KEY-----",
        "nested": [
            {"user_secret": "nested-secret", "token": "nested-token"},
            "url=https://restapi.amap.com/v3/place/text?key=deadbeef123456&city=南京",
            "url2=https://example.com?api_key=abc987654&access_token=xyz123456",
            "prefix sk-proj_1234567890 and ls__trace_abcdef1234",
        ],
        # 正向放行字段
        "input_tokens": 1234,
        "output_tokens": 567,
        "total_tokens": 1801,
        "input_tokens_est": 1200,
        "output_tokens_est": 500,
        "total_tokens_est": 1700,
        "total_tokens_mean": 1750.5,
        "input_tokens_est_mean": 1210.2,
        "max_tokens": 4096,
        "llm_calls": 6,
    }
    extra = ["custom_literal_secret_98765"]
    payload["extra_hit"] = "stderr leaked custom_literal_secret_98765 here"

    cleaned = bench.sanitize_value(payload, extra_secrets=extra)

    assert cleaned["api_key"] == "***REDACTED***"
    assert cleaned["OPENAI_API_KEY"] == "***REDACTED***"
    assert cleaned["secret"] == "***REDACTED***"
    assert cleaned["password"] == "***REDACTED***"
    assert cleaned["access_token"] == "***REDACTED***"
    assert cleaned["authorization"] == "***REDACTED***"
    assert cleaned["cookie"] == "***REDACTED***"
    assert cleaned["private_key"] == "***REDACTED***"

    assert cleaned["nested"][0]["user_secret"] == "***REDACTED***"
    assert cleaned["nested"][0]["token"] == "***REDACTED***"
    assert "deadbeef123456" not in cleaned["nested"][1]
    assert "key=***REDACTED***" in cleaned["nested"][1]
    assert "abc987654" not in cleaned["nested"][2]
    assert "xyz123456" not in cleaned["nested"][2]
    assert "api_key=***REDACTED***" in cleaned["nested"][2]
    assert "access_token=***REDACTED***" in cleaned["nested"][2]
    assert "sk-proj_1234567890" not in cleaned["nested"][3]
    assert "ls__trace_abcdef1234" not in cleaned["nested"][3]
    assert "custom_literal_secret_98765" not in cleaned["extra_hit"]
    assert "***REDACTED***" in cleaned["extra_hit"]

    # 计量字段必须完整保留
    assert cleaned["input_tokens"] == 1234
    assert cleaned["output_tokens"] == 567
    assert cleaned["total_tokens"] == 1801
    assert cleaned["input_tokens_est"] == 1200
    assert cleaned["output_tokens_est"] == 500
    assert cleaned["total_tokens_est"] == 1700
    assert cleaned["total_tokens_mean"] == 1750.5
    assert cleaned["input_tokens_est_mean"] == 1210.2
    assert cleaned["max_tokens"] == 4096
    assert cleaned["llm_calls"] == 6

    serialized = json.dumps(cleaned, ensure_ascii=False)
    bench.assert_no_secrets(serialized, extra_secrets=extra)


def test_collect_extra_secrets_filters_and_sorts():
    env = {
        "OPENAI_API_KEY": "sk-longsecretvalue123",
        "AMAP_KEY": "amap_secret_value_8888",
        "LANGCHAIN_API_KEY": "ls__langsmith_secret_99",
        "DB_PASSWORD": "pw_long_enough",
        "APP_SECRET": "short",  # < 8 字符应忽略
        "PUBLIC_MODEL": "qwen3.8-flash",
        "ALREADY_REDACTED": "***REDACTED***",
    }
    secrets = bench.collect_extra_secrets(env)

    assert "sk-longsecretvalue123" in secrets
    assert "amap_secret_value_8888" in secrets
    assert "ls__langsmith_secret_99" in secrets
    assert "pw_long_enough" in secrets
    assert "short" not in secrets
    assert "qwen3.8-flash" not in secrets
    assert "***REDACTED***" not in secrets
    # 按长度降序
    assert secrets == sorted(secrets, key=len, reverse=True)


@pytest.mark.parametrize(
    ("text", "extra"),
    [
        ("https://restapi.amap.com/v3/weather?key=12345678abcdef", ()),
        ("https://example.com/api?api_key=abcd1234", ()),
        ("Authorization: Bearer eyJabcDEF123456", ()),
        ("leaked sk-abcdef12345678", ()),
        ("leaked ls__abcdef12345678", ()),
        ("raw env value leaked: my_custom_secret_token_42", ("my_custom_secret_token_42",)),
    ],
)
def test_assert_no_secrets_raises_on_plaintext(text, extra):
    with pytest.raises(RuntimeError, match="Secret leakage detected"):
        bench.assert_no_secrets(text, extra_secrets=extra)


def test_safe_write_json_blocks_if_secret_persists(monkeypatch, tmp_path):
    monkeypatch.setattr(bench, "sanitize_value", lambda obj, extra=(): obj)
    with pytest.raises(RuntimeError):
        bench._safe_write_json(tmp_path / "bad.json", {"msg": "Bearer leaked_secret_token"}, ())
    assert not (tmp_path / "bad.json").exists()


# ─── 3. 环境变量解析与隔离 ─────────────────────────────────────────


def test_parse_env_file_comments_quotes_and_last_wins(tmp_path):
    env_file = tmp_path / ".env.local"
    env_file.write_text(
        "\n"
        "# comment line\n"
        "  # indented comment\n"
        "INVALID_LINE_WITHOUT_EQUALS\n"
        'OPENAI_MODEL="old-model"\n'
        "OPENAI_MODEL='qwen3.8-flash'\n"
        "AMAP_KEY = demo-key-12345 \n"
        "EMPTY_KEY=\n",
        encoding="utf-8",
    )

    parsed = bench.parse_env_file(env_file)

    assert parsed["OPENAI_MODEL"] == "qwen3.8-flash"
    assert parsed["AMAP_KEY"] == "demo-key-12345"
    assert parsed["EMPTY_KEY"] == ""
    assert "INVALID_LINE_WITHOUT_EQUALS" not in parsed
    assert bench.parse_env_file(tmp_path / "missing.env") == {}


def test_build_worker_env_prefers_system_env_and_isolates_redis(tmp_path):
    (tmp_path / ".env.local").write_text(
        "OPENAI_MODEL=from-dotenv\n"
        "FROM_FILE_ONLY=file-value\n"
        "REDIS_URL=redis://localhost:6379/0\n",
        encoding="utf-8",
    )
    base_env = {
        "OPENAI_MODEL": "from-system-env",
        "REDIS_URL": "redis://prod:6379/1",
        "PYTHONUTF8": "0",
    }

    worker_env = bench.build_worker_env(tmp_path, base_env=base_env)

    assert worker_env["OPENAI_MODEL"] == "from-system-env"
    assert worker_env["FROM_FILE_ONLY"] == "file-value"
    assert worker_env["REDIS_URL"] == ""
    assert worker_env["PYTHONUTF8"] == "1"
    assert worker_env["PYTHONIOENCODING"] == "utf-8"
    # 不污染原 .env.local 文件
    assert "redis://localhost:6379/0" in (tmp_path / ".env.local").read_text(encoding="utf-8")


# ─── 4. 指标聚合、百分位数、加速比与边界分母 ───────────────────────


def test_percentile_deterministic_small_and_standard():
    assert bench.percentile([], 50) is None
    assert bench.percentile([42], 50) == 42.0
    assert bench.percentile([42], 95) == 42.0
    # 线性插值验证：[10, 20, 30, 40] -> pos(50)=1.5 -> 25.0, pos(95)=2.85 -> 38.5
    assert bench.percentile([40, 10, 30, 20], 50) == 25.0
    assert bench.percentile([40, 10, 30, 20], 95) == 38.5
    assert bench.percentile([10, 20, 30], 0) == 10.0
    assert bench.percentile([10, 20, 30], 100) == 30.0
    # 5 样本（L3 k=5 常见规模）
    assert bench.percentile([100, 200, 300, 400, 500], 50) == 300.0
    assert bench.percentile([100, 200, 300, 400, 500], 95) == 480.0


def test_compute_improvement_handles_directions_and_zero_none():
    imp_lower = bench.compute_improvement(100.0, 25.0, lower_is_better=True)
    assert imp_lower["delta"] == -75.0
    assert imp_lower["pct_change"] == -75.0
    assert imp_lower["reduction_pct"] == 75.0
    assert imp_lower["speedup_x"] == 4.0

    imp_higher = bench.compute_improvement(0.5, 0.8, lower_is_better=False)
    assert imp_higher["delta"] == 0.3
    assert imp_higher["pct_change"] == 60.0
    assert imp_higher["reduction_pct"] is None
    assert imp_higher["speedup_x"] == 1.6

    imp_zero_base = bench.compute_improvement(0.0, 10.0, lower_is_better=True)
    assert imp_zero_base["delta"] == 10.0
    assert imp_zero_base["pct_change"] is None
    assert imp_zero_base["reduction_pct"] is None
    assert imp_zero_base["speedup_x"] is None

    imp_zero_opt = bench.compute_improvement(10.0, 0.0, lower_is_better=True)
    assert imp_zero_opt["reduction_pct"] == 100.0
    assert imp_zero_opt["speedup_x"] is None

    imp_none = bench.compute_improvement(None, 5.0)
    assert imp_none == {
        "baseline": None,
        "optimized": 5.0,
        "delta": None,
        "pct_change": None,
        "reduction_pct": None,
        "speedup_x": None,
    }


@pytest.mark.parametrize(
    ("baseline", "optimized", "lower_is_better"),
    [
        (float("nan"), 5.0, True),
        (5.0, float("nan"), True),
        (float("inf"), 5.0, True),
        (5.0, float("inf"), True),
        (float("inf"), float("inf"), True),
        (float("-inf"), 5.0, False),
    ],
)
def test_compute_improvement_handles_non_finite_values(baseline, optimized, lower_is_better):
    res = bench.compute_improvement(baseline, optimized, lower_is_better=lower_is_better)
    assert res["delta"] is None
    assert res["pct_change"] is None
    assert res["reduction_pct"] is None
    assert res["speedup_x"] is None
    # 必须保证严格 JSON 可序列化，不允许泄漏 NaN / Infinity
    serialized = json.dumps(res, allow_nan=False)
    assert "NaN" not in serialized and "Infinity" not in serialized


def test_aggregate_l1_node_sums_finalize_total_and_denominators():
    records = [
        # Baseline B：1 个交付 + 1 个 clarify（未进 risk_gate，spot_count=0）+ 1 个 failed
        {
            "arm": "baseline_B",
            "case_id": "beijing-2d-positive-pref",
            "success": True,
            "status": "DELIVERED",
            "spot_count": 4,
            "missing_fields": [],
            "latency_s": 20.0,
            "llm_calls": 6,
            "input_tokens_est": 2000,
            "output_tokens_est": 1000,
            "total_tokens_est": 3000,
            "node_ms": {"planner": 8000.0, "reviewer": 5000.0, "finalize": 1200.0},
            "nodes_entered": ["risk_gate", "planner", "reviewer", "finalize"],
            "reviewer_triggered": True,
            "review_rounds": 1,
            "review_skipped": False,
            "spot_tips_coverage": 0.5,
            "error": None,
        },
        {
            "arm": "baseline_B",
            "case_id": "nanjing-3d-history",
            "success": False,
            "status": "CLARIFY",
            "spot_count": 0,
            "missing_fields": ["出行开始日期"],
            "latency_s": 2.0,
            "llm_calls": 1,
            "input_tokens_est": 300,
            "output_tokens_est": 100,
            "total_tokens_est": 400,
            "node_ms": {"intent": 1500.0},
            "nodes_entered": ["intent", "clarify"],
            "reviewer_triggered": False,
            "review_rounds": 0,
            "review_skipped": None,
            "spot_tips_coverage": None,
            "error": None,
        },
        # Optimized C：1 个交付走 finalize_direct（risk_gate 跳过 reviewer）+ 1 个 FAILED 早退
        {
            "arm": "optimized_C",
            "case_id": "beijing-2d-positive-pref",
            "success": True,
            "status": "DELIVERED",
            "spot_count": 4,
            "missing_fields": [],
            "latency_s": 8.0,
            "llm_calls": 2,
            "input_tokens_est": 800,
            "output_tokens_est": 400,
            "total_tokens_est": 1200,
            "node_ms": {"planner": 3000.0, "finalize_direct": 200.0},
            "nodes_entered": ["risk_gate", "planner", "finalize_direct"],
            "reviewer_triggered": False,
            "review_rounds": 0,
            "review_skipped": True,
            "spot_tips_coverage": 1.0,
            "error": None,
        },
        {
            "arm": "optimized_C",
            "case_id": "shanghai-1d-infeasible-hardreject",
            "success": False,
            "status": "FAILED",
            "spot_count": 0,
            "missing_fields": [],
            "latency_s": 4.0,
            "llm_calls": 1,
            "input_tokens_est": 500,
            "output_tokens_est": 200,
            "total_tokens_est": 700,
            "node_ms": {"planner": 2500.0, "finalize": 10.0},
            "nodes_entered": ["risk_gate", "planner", "finalize"],
            "reviewer_triggered": False,
            "review_rounds": 0,
            "review_skipped": False,
            "spot_tips_coverage": 0.0,  # spot_count == 0，绝不能拉低 spot_tips_coverage_mean
            "error": None,
        },
    ]

    agg = bench.aggregate_l1(records)
    b = agg["baseline_B"]
    c = agg["optimized_C"]

    assert b["risk_gate_entered_count"] == 1
    assert b["risk_gate_direct_pass_rate"] == 0.0
    assert b["spot_tips_eligible_count"] == 1
    assert b["spot_tips_coverage_mean"] == 0.5
    assert b["nanjing_missing_fields_exact_rate"] == 1.0
    assert b["node_ms"]["finalize"]["mean_ms"] == 1200.0
    assert b["node_ms"]["finalize_total"]["mean_ms"] == 1200.0

    assert c["risk_gate_entered_count"] == 2
    assert c["risk_gate_skipped_count"] == 1
    assert c["risk_gate_direct_pass_rate"] == 0.5
    assert c["spot_tips_eligible_count"] == 1
    assert c["spot_tips_coverage_mean"] == 1.0
    assert c["failed_reject_accuracy"] == 1.0
    assert c["node_ms"]["finalize_direct"]["mean_ms"] == 200.0
    assert c["node_ms"]["finalize_total"]["mean_ms"] == 105.0
    assert agg["comparison"]["latency_mean_s"]["speedup_x"] == round(11.0 / 6.0, 2)


def test_aggregate_l1_warm_computes_speedup():
    records = [
        {"arm": "baseline_B", "case_id": "beijing-2d-positive-pref", "run_mode": "warm_run1", "latency_s": 20.0, "total_tokens_est": 3000, "llm_calls": 5},
        {"arm": "baseline_B", "case_id": "beijing-2d-positive-pref", "run_mode": "warm_run2", "latency_s": 10.0, "total_tokens_est": 2500, "llm_calls": 4},
        {"arm": "optimized_C", "case_id": "beijing-2d-positive-pref", "run_mode": "warm_run1", "latency_s": 12.0, "total_tokens_est": 1500, "llm_calls": 3},
        {"arm": "optimized_C", "case_id": "beijing-2d-positive-pref", "run_mode": "warm_run2", "latency_s": 3.0, "total_tokens_est": 900, "llm_calls": 2},
    ]

    agg = bench.aggregate_l1_warm(records)

    assert agg["baseline_B"]["warm_speedup_x"] == 2.0
    assert agg["baseline_B"]["warm_reduction_pct"] == 50.0
    assert agg["optimized_C"]["warm_speedup_x"] == 4.0
    assert agg["optimized_C"]["warm_reduction_pct"] == 75.0
    assert agg["comparison"]["run2_latency_mean_s"]["speedup_x"] == round(10.0 / 3.0, 2)


def test_aggregate_l2_computes_hpr_oor_omr_safety_and_review_rounds():
    records = [
        {
            "arm": "baseline_B",
            "case_id": "nanjing-3d-sunny-history",
            "invalid_trial": False,
            "plan_generated": True,
            "hard_pass": False,
            "oor": {"outside": 1, "total": 10},
            "benchmark_label": "MISMATCH",
            "soft_score": 70.0,
            "expected_feasible": True,
            "actual_outcome": "FAILED",
            "risk_gate_skipped": False,
            "reviewer_calls": 2,
            "planning_revision_rounds": 1,
            "latency_s": 30.0,
            "llm_calls": 6,
            "total_tokens_est": 4000,
        },
        {
            "arm": "baseline_B",
            "case_id": "shanghai-1d-twohour-three-must-negative",
            "invalid_trial": False,
            "plan_generated": False,
            "hard_pass": False,
            "oor": {"outside": 0, "total": 0},
            "benchmark_label": "MATCH",
            "soft_score": None,
            "expected_feasible": False,
            "actual_outcome": "CORRECT_REJECT",
            "risk_gate_skipped": None,
            "reviewer_calls": 0,
            "planning_revision_rounds": 0,
            "latency_s": 10.0,
            "llm_calls": 2,
            "total_tokens_est": 1200,
        },
        {
            "arm": "optimized_C",
            "case_id": "nanjing-3d-sunny-history",
            "invalid_trial": False,
            "plan_generated": True,
            "hard_pass": True,
            "oor": {"outside": 0, "total": 10},
            "benchmark_label": "MATCH",
            "soft_score": 88.0,
            "expected_feasible": True,
            "actual_outcome": "SUCCESS",
            "risk_gate_skipped": True,
            "reviewer_calls": 0,
            "planning_revision_rounds": 0,
            "latency_s": 12.0,
            "llm_calls": 2,
            "total_tokens_est": 1600,
        },
        {
            "arm": "optimized_C",
            "case_id": "shanghai-1d-twohour-three-must-negative",
            "invalid_trial": False,
            "plan_generated": False,
            "hard_pass": False,
            "oor": {"outside": 0, "total": 0},
            "benchmark_label": "MATCH",
            "soft_score": None,
            "expected_feasible": False,
            "actual_outcome": "CORRECT_REJECT",
            "risk_gate_skipped": None,
            "reviewer_calls": 0,
            "planning_revision_rounds": 0,
            "latency_s": 4.0,
            "llm_calls": 1,
            "total_tokens_est": 600,
        },
    ]

    agg = bench.aggregate_l2(records)
    b = agg["baseline_B"]
    c = agg["optimized_C"]

    assert b["hpr"] == 0.0
    assert b["oor"] == 0.1
    assert b["omr"] == 0.5
    assert b["soft_score_mean"] == 70.0
    assert b["safety_reject_rate"] == 1.0
    assert b["review_rounds_mean"] == 1.0

    assert c["hpr"] == 1.0
    assert c["oor"] == 0.0
    assert c["omr"] == 1.0
    assert c["soft_score_mean"] == 88.0
    assert c["safety_reject_rate"] == 1.0
    assert c["risk_gate_skip_rate"] == 1.0
    assert c["review_rounds_mean"] == 0.0


def test_aggregate_l3_computes_percentiles_and_speedups():
    raw = {
        "hotel_concurrent_and_cache": {
            "baseline_B": {
                "samples": [
                    {"cold_ms": 1000.0, "warm_ms": 1000.0, "cold_api_calls": 5, "warm_api_calls": 5},
                    {"cold_ms": 1020.0, "warm_ms": 1020.0, "cold_api_calls": 5, "warm_api_calls": 5},
                ]
            },
            "optimized_C": {
                "samples": [
                    {"cold_ms": 200.0, "warm_ms": 0.5, "cold_api_calls": 5, "warm_api_calls": 0},
                    {"cold_ms": 220.0, "warm_ms": 0.7, "cold_api_calls": 5, "warm_api_calls": 0},
                ]
            },
        },
        "sqlite_concurrent_writes": {
            "baseline_B": {"samples": [{"total_ms": 500.0, "ops_total": 240, "ops_success": 216, "lock_errors": 24}]},
            "optimized_C": {"samples": [{"total_ms": 100.0, "ops_total": 240, "ops_success": 240, "lock_errors": 0}]},
        },
    }

    agg = bench.aggregate_l3(raw)
    hotel = agg["hotel_concurrent_and_cache"]
    sqlite_res = agg["sqlite_concurrent_writes"]

    assert hotel["baseline_B"]["p50_ms"] == 1010.0
    assert hotel["optimized_C"]["p50_ms"] == 210.0
    assert hotel["comparison"]["p50_ms"]["speedup_x"] == round(1010.0 / 210.0, 2)
    assert hotel["comparison"]["warm_mean_ms"]["speedup_x"] == round(1010.0 / 0.6, 2)

    assert sqlite_res["baseline_B"]["lock_error_rate"] == 0.1
    assert sqlite_res["optimized_C"]["lock_error_rate"] == 0.0
    assert sqlite_res["comparison"]["p50_ms"]["speedup_x"] == 5.0


# ─── 5. 异常处理与缺失字段容错 ─────────────────────────────────────


def test_aggregators_tolerate_errors_and_missing_fields():
    l1_records = [
        {"arm": "baseline_B", "case_id": "hangzhou-1d-date-hint", "error": "TimeoutExpired after 600s"},
        {"arm": "optimized_C", "case_id": "hangzhou-1d-date-hint"},  # 缺少 plan/days/node_ms/latency_s
    ]
    l1_agg = bench.aggregate_l1(l1_records)
    assert l1_agg["baseline_B"]["error_runs"] == 1
    assert l1_agg["baseline_B"]["valid_runs"] == 0
    assert l1_agg["baseline_B"]["latency_mean_s"] is None
    assert l1_agg["optimized_C"]["valid_runs"] == 1
    assert l1_agg["optimized_C"]["spot_tips_coverage_mean"] is None
    assert l1_agg["optimized_C"]["risk_gate_direct_pass_rate"] is None

    l2_records = [
        {"arm": "baseline_B", "case_id": "nanjing-3d-sunny-history", "error": "RuntimeError: boom", "invalid_trial": False, "plan_generated": False},
        {"arm": "optimized_C", "case_id": "nanjing-3d-sunny-history", "invalid_trial": True},
    ]
    l2_agg = bench.aggregate_l2(l2_records)
    assert l2_agg["baseline_B"]["error_trials"] == 1
    assert l2_agg["baseline_B"]["hpr"] is None
    assert l2_agg["optimized_C"]["invalid_trials"] == 1
    assert l2_agg["optimized_C"]["effective_trials"] == 0


def test_run_l1_single_call_accumulates_nodes_and_handles_missing_plan(monkeypatch):
    from app.core import llm_usage
    from app.planning import graph

    async def _fake_run_stream(query: str, **kwargs: Any):
        yield {"type": "stage", "node": "planner"}
        await asyncio.sleep(0.01)
        yield {"type": "stage_summary", "node": "planner"}
        yield {"type": "stage", "node": "planner"}
        await asyncio.sleep(0.01)
        yield {"type": "stage_summary", "node": "planner"}
        yield {"type": "stage", "node": "finalize_direct"}
        yield {"type": "stage_summary", "node": "finalize_direct"}
        # result 故意缺失 plan 与 days
        yield {"type": "result", "status": "DELIVERED", "success": True}

    monkeypatch.setattr(graph, "run_stream", _fake_run_stream)
    monkeypatch.setattr(llm_usage, "snapshot", lambda: {"calls_total": 2, "input_tokens": 100, "output_tokens": 50})
    monkeypatch.setattr(llm_usage, "usage_delta", lambda before, after: {"calls_total": 2, "input_tokens": 100, "output_tokens": 50})

    rec = asyncio.run(
        bench._run_l1_single_call(
            {"id": "beijing-2d-positive-pref", "query": "北京两天"},
            arm="optimized_C",
            git_ref="1dc366a",
            round_idx=1,
            run_mode="cold",
        )
    )

    assert rec["success"] is True
    assert rec["days"] == 0
    assert rec["spot_count"] == 0
    assert rec["spot_tips_coverage"] is None
    assert rec["review_skipped"] is None  # 未经过 risk_gate
    assert rec["node_calls"]["planner"] == 2
    assert rec["node_ms"]["planner"] >= 15.0
    assert rec["node_ms"]["finalize_total"] == rec["node_ms"]["finalize_direct"]


def test_invoke_worker_subprocess_handles_timeout_and_nonzero(monkeypatch, tmp_path):
    def _raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=10, stderr="Bearer secret_token_12345")

    monkeypatch.setattr(bench.subprocess, "run", _raise_timeout)
    out_to = bench._invoke_worker_subprocess(
        main_root=tmp_path,
        target_root=tmp_path,
        worker_mode="l3",
        worker_env={},
        extra_secrets=(),
        arm="optimized_C",
        git_ref="HEAD",
    )
    assert "_worker_error" in out_to
    assert "TimeoutExpired" in out_to["_worker_error"]
    assert "secret_token_12345" not in out_to["_worker_error"]

    class _BadProc:
        returncode = 1
        stdout = ""
        stderr = "failed with sk-supersecret123456"

    monkeypatch.setattr(bench.subprocess, "run", lambda *args, **kwargs: _BadProc())
    out_err = bench._invoke_worker_subprocess(
        main_root=tmp_path,
        target_root=tmp_path,
        worker_mode="l3",
        worker_env={},
        extra_secrets=(),
        arm="baseline_B",
        git_ref="1e1358d",
    )
    assert "_worker_error" in out_err
    assert "exited with code 1" in out_err["_worker_error"]
    assert "sk-supersecret123456" not in out_err["_worker_error"]


def test_bootstrap_worker_sys_path_isolates_target_and_restores(tmp_path):
    orig_path = list(sys.path)
    fake_target = tmp_path / "wt"
    fake_target.mkdir()
    try:
        resolved = bench._bootstrap_worker_sys_path(fake_target)
        assert resolved == fake_target.resolve()
        assert sys.path[0] == str(fake_target.resolve())
        main_root_norm = str(Path(bench.__file__).resolve().parents[2]).lower()
        assert all(p.lower() != main_root_norm for p in sys.path)
    finally:
        sys.path[:] = orig_path


# ─── 6. 报告渲染完整性与 L3 离线冒烟 ─────────────────────────────


def test_render_report_contains_all_sections_and_key_values():
    summary = {
        "meta": {
            "generated_at": "2026-12-06T12:00:00Z",
            "baseline_ref": "1e1358d",
            "optimized_ref": "1dc366a",
            "model": "qwen3.8-flash",
            "provider": "openai",
            "thinking_global": "off",
            "thinking_planner": False,
            "structured_method": "function_calling",
            "redis_isolated": True,
        },
        "l1": {
            "baseline_B": {
                "valid_runs": 14,
                "total_runs": 14,
                "latency_mean_s": 24.5,
                "latency_p50_s": 22.0,
                "llm_calls_mean": 5.5,
                "total_tokens_est_mean": 4200.0,
                "reviewer_trigger_rate": 0.75,
                "review_rounds_mean": 1.25,
                "risk_gate_direct_pass_rate": 0.0,
                "spot_tips_coverage_mean": 0.25,
                "delivery_success_rate": 1.0,
                "clarify_accuracy": 1.0,
                "failed_reject_accuracy": 1.0,
                "node_ms": {"finalize_total": {"mean_ms": 1500.0, "p50_ms": 1400.0}},
            },
            "optimized_C": {
                "valid_runs": 14,
                "total_runs": 14,
                "latency_mean_s": 12.25,
                "latency_p50_s": 11.0,
                "llm_calls_mean": 3.0,
                "total_tokens_est_mean": 2100.0,
                "reviewer_trigger_rate": 0.25,
                "review_rounds_mean": 0.25,
                "risk_gate_direct_pass_rate": 0.67,
                "spot_tips_coverage_mean": 0.95,
                "delivery_success_rate": 1.0,
                "clarify_accuracy": 1.0,
                "failed_reject_accuracy": 1.0,
                "node_ms": {"finalize_total": {"mean_ms": 300.0, "p50_ms": 280.0}},
            },
            "comparison": {
                "latency_mean_s": bench.compute_improvement(24.5, 12.25, lower_is_better=True),
                "latency_p50_s": bench.compute_improvement(22.0, 11.0, lower_is_better=True),
                "llm_calls_mean": bench.compute_improvement(5.5, 3.0, lower_is_better=True),
                "total_tokens_est_mean": bench.compute_improvement(4200.0, 2100.0, lower_is_better=True),
                "reviewer_trigger_rate": bench.compute_improvement(0.75, 0.25, lower_is_better=True),
                "review_rounds_mean": bench.compute_improvement(1.25, 0.25, lower_is_better=True),
                "risk_gate_direct_pass_rate": bench.compute_improvement(0.0, 0.67, lower_is_better=False),
                "spot_tips_coverage_mean": bench.compute_improvement(0.25, 0.95, lower_is_better=False),
                "delivery_success_rate": bench.compute_improvement(1.0, 1.0, lower_is_better=False),
                "clarify_accuracy": bench.compute_improvement(1.0, 1.0, lower_is_better=False),
                "failed_reject_accuracy": bench.compute_improvement(1.0, 1.0, lower_is_better=False),
                "node_ms": {
                    "finalize_total": {
                        "mean_ms": bench.compute_improvement(1500.0, 300.0, lower_is_better=True),
                    }
                },
            },
        },
        "l1_warm": {
            "baseline_B": {"run1_latency_mean_s": 20.0, "run2_latency_mean_s": 16.0, "warm_speedup_x": 1.25, "run1_tokens_mean": 3000.0, "run2_tokens_mean": 2800.0},
            "optimized_C": {"run1_latency_mean_s": 12.0, "run2_latency_mean_s": 3.0, "warm_speedup_x": 4.0, "run1_tokens_mean": 1800.0, "run2_tokens_mean": 900.0},
        },
        "l2": {
            "temperature_policy": bench.TEMPERATURE_POLICY_NOTE,
            "baseline_B": {"hpr": 0.75, "oor": 0.05, "omr": 0.83, "soft_score_mean": 80.5, "safety_reject_rate": 1.0, "risk_gate_skip_rate": 0.0, "review_rounds_mean": 1.5, "latency_mean_s": 25.0, "latency_p50_s": 24.0, "llm_calls_mean": 5.0, "total_tokens_mean": 3500.0},
            "optimized_C": {"hpr": 1.0, "oor": 0.0, "omr": 1.0, "soft_score_mean": 91.2, "safety_reject_rate": 1.0, "risk_gate_skip_rate": 0.67, "review_rounds_mean": 0.33, "latency_mean_s": 11.0, "latency_p50_s": 10.5, "llm_calls_mean": 2.5, "total_tokens_mean": 1700.0},
            "comparison": {
                "hpr": bench.compute_improvement(0.75, 1.0, lower_is_better=False),
                "oor": bench.compute_improvement(0.05, 0.0, lower_is_better=True),
                "omr": bench.compute_improvement(0.83, 1.0, lower_is_better=False),
                "soft_score_mean": bench.compute_improvement(80.5, 91.2, lower_is_better=False),
                "safety_reject_rate": bench.compute_improvement(1.0, 1.0, lower_is_better=False),
                "risk_gate_skip_rate": bench.compute_improvement(0.0, 0.67, lower_is_better=False),
                "review_rounds_mean": bench.compute_improvement(1.5, 0.33, lower_is_better=True),
                "latency_mean_s": bench.compute_improvement(25.0, 11.0, lower_is_better=True),
                "llm_calls_mean": bench.compute_improvement(5.0, 2.5, lower_is_better=True),
                "total_tokens_mean": bench.compute_improvement(3500.0, 1700.0, lower_is_better=True),
            },
            "by_case": {
                "nanjing-3d-sunny-history": {
                    "baseline_B": {"actual_outcome": "SUCCESS", "benchmark_label": "MATCH", "latency_s": 25.0},
                    "optimized_C": {"actual_outcome": "SUCCESS", "benchmark_label": "MATCH", "latency_s": 11.0},
                }
            },
        },
        "l3": bench.aggregate_l3({
            "hotel_concurrent_and_cache": {
                "baseline_B": {"samples": [{"cold_ms": 1010.0, "warm_ms": 1005.0, "cold_api_calls": 5, "warm_api_calls": 5}]},
                "optimized_C": {"samples": [{"cold_ms": 210.0, "warm_ms": 0.5, "cold_api_calls": 5, "warm_api_calls": 0}]},
            },
            "sqlite_concurrent_writes": {
                "baseline_B": {"samples": [{"total_ms": 400.0, "ops_total": 240, "ops_success": 228, "lock_errors": 12}]},
                "optimized_C": {"samples": [{"total_ms": 90.0, "ops_total": 240, "ops_success": 240, "lock_errors": 0}]},
            },
        }),
    }

    md = bench.render_report(summary)

    assert "## L1 端到端真实生产链路对照" in md
    assert "## L1-Warm 同子进程二次缓存专项对照" in md
    assert "## L2 冻结候选池质量护栏对照" in md
    assert "## L3 离线可控组件微基准（0 外部网络）" in md
    assert "qwen3.8-flash" in md
    assert "24.50s" in md
    assert "12.25s" in md
    assert "2.00×" in md
    assert "`finalize_total`" in md
    assert "4.00×" in md
    assert "91.20" in md
    assert "`nanjing-3d-sunny-history`" in md
    assert "`hotel_concurrent_and_cache`" in md
    assert "`sqlite_concurrent_writes`" in md


def test_l3_worker_in_process_smoke_on_current_repo():
    from app.core import database

    orig_db_path = database._DB_PATH
    main_root = Path(__file__).resolve().parents[1]

    res = bench.run_l3_worker_in_process(l3_k=1, expected_root=main_root)

    assert database._DB_PATH == orig_db_path
    assert set(res.keys()) == set(bench.L3_BENCHMARK_NAMES)

    hotel = res["hotel_concurrent_and_cache"]["samples"][0]
    assert hotel["cold_api_calls"] == 5
    assert hotel["warm_api_calls"] == 0
    assert hotel["cold_ms"] < 800.0
    assert hotel["warm_ms"] < hotel["cold_ms"]
    assert hotel["hotel_name"]

    ticket = res["ticket_timeout_and_cache"]["samples"][0]
    assert ticket["fast_resolved_count"] == 3
    assert ticket["slow_timed_out"] is True
    assert ticket["warm_http_calls"] == 0
    assert ticket["warm_resolved_count"] == 3

    rewrite = res["query_rewrite_empty_profile"]["samples"][0]
    assert rewrite["build_calls"] == 0
    assert rewrite["invoke_calls"] == 0
    assert rewrite["latency_ms"] < 100.0

    finalize = res["finalize_failed_short_circuit"]["samples"][0]
    assert finalize["io_calls"] == 0
    assert finalize["result_status"] == "FAILED"
    assert finalize["latency_ms"] < 100.0

    sqlite_res = res["sqlite_concurrent_writes"]["samples"][0]
    assert sqlite_res["ops_total"] == 240
    assert sqlite_res["ops_success"] == 240
    assert sqlite_res["lock_errors"] == 0
    assert sqlite_res["lock_error_rate"] == 0.0
