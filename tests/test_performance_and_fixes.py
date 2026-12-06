"""WP1–WP5 性能优化、Bug 修复、安全加固与拆分兼容性的全量离线回归测试。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import sqlite3
import threading
import time
from types import SimpleNamespace
import uuid

from fastapi.testclient import TestClient
from pydantic import BaseModel
import pytest

from app.core import cache, database
from app.core.auth import create_token
from app.core.http import (
    get_shared_httpx_async_client,
    get_shared_httpx_client,
    reset_shared_httpx_clients,
)
from app.llm import factory as llm_factory
from app.llm import openai as llm_openai
from app.llm.openai import _StructuredOutputWithFallback, reset_structured_method_cache
from app.llm.router import ModelRouter
from app.planning import anchor, candidate_react as cr, finalizer, nodes, risk_gate
from app.planning.schemas import (
    DayRoute,
    IntentExtraction,
    MealSlotPlan,
    RewrittenQuery,
    SpotPlan,
    TravelPlanState,
    TravelRoute,
)
from app.providers import hotels
from app.providers.tickets import live as live_tickets


@pytest.fixture(autouse=True)
def _isolate_process_caches(monkeypatch):
    """隔离进程级本地缓存、结构化方法缓存与共享 httpx 客户端，并屏蔽真实 Redis/外网。"""
    cache.clear_local_cache()
    cache.reset_cache_counters()
    reset_structured_method_cache()
    reset_shared_httpx_clients()
    monkeypatch.setattr(cache, "_get_redis", lambda: None)
    yield
    cache.clear_local_cache()
    cache.reset_cache_counters()
    reset_structured_method_cache()
    reset_shared_httpx_clients()


def _init_temp_db(monkeypatch, tmp_path):
    """将 SQLite 路径重定向到临时目录并初始化表结构，避免污染 data/app.db。"""
    db_path = tmp_path / "test_app.db"
    monkeypatch.setattr(database, "_DB_PATH", db_path)
    database.init_db()
    return db_path


# ─── 1. joint_planner 上下文完整性与锚点对齐 ────────────────────

def test_joint_planner_injects_full_context_aligns_anchor_and_preserves_flags(monkeypatch):
    captured_thinking: list[bool | None] = []
    captured_prompts: list[str] = []

    monkeypatch.setenv("OPENAI_THINKING_PLANNER", "enabled")

    def fake_build_llm(schema, *, model=None, temperature=0, task_type=None, thinking=None, **kwargs):
        captured_thinking.append(thinking)
        return object()

    monkeypatch.setattr(nodes, "build_structured_llm", fake_build_llm)
    monkeypatch.setattr(nodes, "amap_key", lambda: "fake-amap-key")
    monkeypatch.setattr(
        nodes,
        "recommend_chain_hotel",
        lambda city, api_key: {
            "name": "全季酒店(新街口店)",
            "address": "中山东路1号",
            "location": {"lat": 32.041, "lng": 118.785},
            "tel": "025-88888888",
            "rating": 4.8,
            "nightly_price": 320.0,
        },
    )

    def fake_invoke(llm, messages, **kwargs):
        captured_prompts.append(messages[1][1])
        return TravelRoute(
            days=[
                DayRoute(
                    day=1,
                    theme="历史文化线",
                    spots=[
                        SpotPlan(name="中山陵", period="morning", start_time="08:30", end_time="10:30"),
                        SpotPlan(name="南京博物院", period="afternoon", start_time="13:30", end_time="15:30"),
                    ],
                )
            ],
            meal_slots=[
                MealSlotPlan(
                    day=1,
                    meal="lunch",
                    restaurant_name="南京大牌档",
                    start_time="11:30",
                    end_time="12:30",
                )
            ],
            notes="已综合考虑锚点通勤与节奏",
            modification_concern="中山陵距市区较远，跨区通勤耗时增加",
        )

    planner = nodes.make_joint_planner_node(
        None,
        knowledge_lookup=lambda *a, **k: [],
        invoke_fn=fake_invoke,
    )

    state = TravelPlanState(
        query="南京一日游",
        destination="南京",
        days=1,
        travel_start_date=date(2026, 11, 10),
        travel_end_date=date(2026, 11, 10),
        habit_preference="慢节奏",
        rain_indoor_priority=True,
        max_duration_hours=8.0,
        latest_end_time="20:00",
        pois=[
            {
                "name": "中山陵",
                "location": {"lat": 32.058, "lng": 118.854},
                "indoor": False,
                "open_time": "08:30-17:00",
            },
            {
                "name": "南京博物院",
                "location": {"lat": 32.041, "lng": 118.825},
                "indoor": True,
                "open_time": "09:00-17:00",
            },
        ],
        main_meal_candidates=[{"name": "南京大牌档", "location": {"lat": 32.04, "lng": 118.79}}],
        route_distance_legs=[
            {"day": 1, "from": "中山陵", "to": "南京博物院", "mode": "drive", "distance_km": 6.5, "duration_min": 20}
        ],
        route_distance_note="已核验 1/1 段道路距离（drive）",
        planner_reviewer_dialogue=["[第1轮] Reviewer 打回：需要补充室内备选"],
        route_stale_warning="第1轮未变动",
        route=[
            {
                "day": 1,
                "theme": "旧路线",
                "spots": [{"name": "南京博物院", "period": "morning", "start_time": "09:30", "end_time": "11:30"}],
            }
        ],
        route_modify_opinion="请调整顺序",
        repair_feedback=[{"issue": "调整顺序"}],
        time_check_done=True,
    )

    out = planner(state)

    assert captured_thinking == [True]
    prompt = captured_prompts[0]
    for token in (
        "慢节奏",
        "雨天优先室内：是",
        "8.0",
        "20:00",
        "中山陵→南京博物院",
        "已核验 1/1 段道路距离",
        "需要补充室内备选",
        "全季酒店(新街口店)",
        "第1轮未变动",
        "2026-11-10",
    ):
        assert token in prompt

    assert out["hotel_summary"]["name"] == "全季酒店(新街口店)"
    # 首站原定 08:30，应按住宿锚点（08:30 + 通勤）自动顺延
    assert out["route"][0]["spots"][0]["start_time"] > "08:30"
    assert out["modification_concern"] == "中山陵距市区较远，跨区通勤耗时增加"
    assert out["time_check_done"] is True
    assert out["route_stale_warning"] == ""


def test_joint_planner_stale_warning_and_thinking_toggle(monkeypatch):
    captured_thinking: list[bool | None] = []
    monkeypatch.setenv("OPENAI_THINKING_PLANNER", "disabled")
    monkeypatch.setattr(
        nodes,
        "build_structured_llm",
        lambda schema, *, thinking=None, **kwargs: captured_thinking.append(thinking) or object(),
    )
    monkeypatch.setattr(nodes, "resolve_hotel_summary", lambda state: None)

    same_day = DayRoute(
        day=1,
        theme="历史",
        spots=[SpotPlan(name="中山陵", period="morning", start_time="09:00", end_time="11:00")],
    )
    planner = nodes.make_joint_planner_node(
        None,
        knowledge_lookup=lambda *a, **k: [],
        invoke_fn=lambda llm, msgs, **kw: TravelRoute(days=[same_day], notes="未改"),
    )
    state = TravelPlanState(
        query="南京一日游",
        destination="南京",
        days=1,
        pois=[{"name": "中山陵", "location": {"lat": 32.05, "lng": 118.85}}],
        route=[same_day.model_dump()],
        route_modify_opinion="请更换景点",
        review_round=1,
    )
    out = planner(state)
    assert captured_thinking == [False]
    assert "零改动" in out["route_stale_warning"]
    assert any("完全相同" in line for line in out["history"])


# ─── 2. query_rewrite 空画像 0-LLM 短路 ────────────────────────

def test_query_rewrite_zero_llm_short_circuit_and_normal_invocation(monkeypatch, tmp_path):
    _init_temp_db(monkeypatch, tmp_path)
    uid = str(uuid.uuid4())
    with database.get_conn() as conn:
        conn.execute(
            "INSERT INTO users (id, username, password_hash, created_at) VALUES (?,?,?,?)",
            (uid, "u_empty", "hash", "2026-11-08T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO user_profiles (user_id, attraction_prefs, food_prefs, habit_prefs, visited_destinations, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (uid, "[]", "[]", "[]", "[]", "2026-11-08T00:00:00Z"),
        )

    def _forbid(*args, **kwargs):
        raise AssertionError("空画像且无修改/提示时不应初始化或调用 LLM")

    monkeypatch.setattr(nodes, "build_structured_llm", _forbid)
    monkeypatch.setattr(nodes, "invoke_structured", _forbid)

    # 匿名用户短路
    anon_node = nodes.make_query_rewrite_node(None, user_id=None)
    anon_out = anon_node(TravelPlanState(query="南京三日游"))
    assert anon_out["rewritten_query"] == "南京三日游"
    assert any("跳过改写" in item for item in anon_out["history"])

    # 注册用户但画像三字段全空短路
    empty_user_node = nodes.make_query_rewrite_node(None, user_id=uid)
    empty_out = empty_user_node(TravelPlanState(query="南京三日游"))
    assert empty_out["rewritten_query"] == "南京三日游"

    # 有画像或有 modification_notes 时正常调用 LLM
    build_calls = []
    invoke_calls = []
    monkeypatch.setattr(
        nodes,
        "build_structured_llm",
        lambda *a, **k: build_calls.append(k.get("task_type")) or object(),
    )

    def fake_invoke(llm, messages, **kwargs):
        invoke_calls.append(messages[1][1])
        return RewrittenQuery(
            rewritten_query="南京三日游，优先历史古迹并改为室内",
            attraction_preference="历史古迹",
        )

    monkeypatch.setattr(nodes, "invoke_structured", fake_invoke)

    with database.get_conn() as conn:
        conn.execute(
            "UPDATE user_profiles SET attraction_prefs=? WHERE user_id=?",
            ('["历史古迹"]', uid),
        )

    profile_out = empty_user_node(TravelPlanState(query="南京三日游"))
    assert len(build_calls) == 1
    assert len(invoke_calls) == 1
    assert profile_out["rewritten_query"] == "南京三日游，优先历史古迹并改为室内"
    assert profile_out["attraction_preference"] == "历史古迹"

    # 匿名用户但带 modification_notes 也必须触发改写
    mod_out = anon_node(TravelPlanState(query="南京三日游", modification_notes="第二天改成室内"))
    assert len(invoke_calls) == 2
    assert "第二天改成室内" in invoke_calls[1]
    assert mod_out["rewritten_query"] == "南京三日游，优先历史古迹并改为室内"


# ─── 3. intent 只给天数不给日期 ──────────────────────────────

def test_intent_days_without_dates_only_asks_start_date(monkeypatch):
    monkeypatch.setattr(nodes, "build_structured_llm", lambda *a, **k: object())
    monkeypatch.setattr(
        nodes,
        "invoke_structured",
        lambda *a, **k: IntentExtraction(
            destination="南京",
            travel_days=3,
            travel_start_date="",
            travel_end_date="",
        ),
    )

    intent_node = nodes.make_intent_node(None)
    out = intent_node(TravelPlanState(query="南京三天"))

    assert out["destination"] == "南京"
    assert out["days"] == 3
    assert out["missing_fields"] == ["出行开始日期"]
    assert "出行结束日期" not in out["missing_fields"]


# ─── 4. risk_gate 智能分级分流 ──────────────────────────────

def _base_gate_state(open_time: str, *, query: str = "南京一日游", attraction_pref: str | None = None, habit_pref: str | None = None) -> TravelPlanState:
    return TravelPlanState(
        query=query,
        destination="南京",
        days=1,
        travel_start_date=date(2026, 11, 10),  # 周二
        travel_end_date=date(2026, 11, 10),
        attraction_preference=attraction_pref,
        habit_preference=habit_pref,
        pois=[
            {
                "name": "南京博物院",
                "indoor": True,
                "open_time": open_time,
                "location": {"lat": 32.04, "lng": 118.82},
            }
        ],
        route=[
            {
                "day": 1,
                "spots": [{"name": "南京博物院", "period": "morning", "start_time": "09:30", "end_time": "11:30"}],
            }
        ],
    )


def test_risk_gate_preference_and_time_check_triage():
    # 普通正向偏好 + 简单单时段开放时间 → 跳过 Reviewer 与 LLM time_check
    low_risk = _base_gate_state("08:30-17:00", query="南京一日游", attraction_pref="喜欢历史古迹")
    low_out = risk_gate.route_risk_gate_node(low_risk)
    assert "preference_review" not in low_out["route_risk_flags"]
    assert low_out["review_required"] is False
    assert low_out["time_check_required"] is False
    assert low_out["review_skipped"] is True
    assert low_out["time_check_status"] == "ok"

    # 已知周一闭馆且行程为周二 + 单时段 → 仍无需 LLM time_check
    closure_rule = _base_gate_state("周一闭馆，周二至周日 09:00-17:00")
    assert risk_gate._needs_llm_time_check(closure_rule) is False
    assert risk_gate.route_risk_gate_node(closure_rule)["time_check_required"] is False

    # 强排他/敏感人群 → 升级 preference_review 与 Reviewer
    strong_pref = _base_gate_state("08:30-17:00", query="不想去太累的景点，带老人慢节奏")
    strong_out = risk_gate.route_risk_gate_node(strong_pref)
    assert "preference_review" in strong_out["route_risk_flags"]
    assert strong_out["review_required"] is True
    assert strong_out["review_skipped"] is False
    assert strong_out["time_check_required"] is False

    # 复杂开放文案（停止入园 / 淡旺季 / 纯正向星期范围） → 升级 LLM time_check
    for complex_open in (
        "08:30-17:00（16:00停止入园）",
        "淡季 09:00-16:30；旺季 08:30-17:30",
        "周二至周日 09:00-17:00",
    ):
        complex_state = _base_gate_state(complex_open)
        assert risk_gate._needs_llm_time_check(complex_state) is True
        gate_out = risk_gate.route_risk_gate_node(complex_state)
        assert gate_out["time_check_required"] is True
        assert gate_out["review_skipped"] is False


# ─── 5. route_after_review、route_after_time_check 与 graph.py 端到端验证 ─

def test_graph_end_to_end_review_to_time_check_and_terminal_direct_finalize(monkeypatch):
    import app.planning.graph as graph_module

    def _install_common_mocks(*, pois, spot_name, query):
        monkeypatch.setattr(
            graph_module,
            "make_intent_node",
            lambda *a, **k: lambda state: {
                "destination": "南京",
                "travel_start_date": date(2026, 11, 10),
                "travel_end_date": date(2026, 11, 10),
                "days": 1,
                "missing_fields": [],
            },
        )
        monkeypatch.setattr(
            graph_module,
            "make_query_rewrite_node",
            lambda *a, **k: lambda state: {"rewritten_query": query},
        )
        monkeypatch.setattr(
            graph_module,
            "weather_search_node",
            lambda state: {"weather_forecast": [], "weather_note": "mock"},
        )
        monkeypatch.setattr(
            graph_module,
            "attraction_search_node",
            lambda state: {"pois": pois},
        )
        monkeypatch.setattr(
            graph_module,
            "make_candidate_react_node",
            lambda *a: lambda state: {"candidate_search_actions": [{"action": "stop"}]},
        )
        monkeypatch.setattr(
            graph_module,
            "candidate_search_node",
            lambda state: {"candidate_search_round": 1},
        )
        monkeypatch.setattr(
            graph_module,
            "candidate_validator_node",
            lambda state: {"candidate_pool_status": "ready"},
        )
        monkeypatch.setattr(graph_module, "route_after_candidate_validation", lambda state: "planner")
        monkeypatch.setattr(
            graph_module,
            "main_meal_candidate_search_node",
            lambda state: {"main_meal_candidates": [], "main_meal_status": "ok"},
        )
        monkeypatch.setattr(
            graph_module,
            "make_planner_node",
            lambda *a, **k: lambda state: {
                "route": [
                    {
                        "day": 1,
                        "spots": [{"name": spot_name, "period": "morning", "start_time": "09:30", "end_time": "11:30"}],
                    }
                ],
                "review_round": state.review_round + 1,
            },
        )
        monkeypatch.setattr(graph_module, "route_distance_check_node", lambda state: {})
        monkeypatch.setattr(
            graph_module,
            "make_time_check_node",
            lambda *a, **k: lambda state: {
                "time_check_done": True,
                "time_violations": [],
                "time_check_round": state.time_check_round + 1,
            },
        )
        monkeypatch.setattr(
            graph_module,
            "main_meal_output_node",
            lambda state: {"main_meal_status": "ok"},
        )
        monkeypatch.setattr(
            graph_module,
            "make_spot_tips_node",
            lambda *a, **k: lambda state: {"spot_tips": {spot_name: "建议提前预约"}},
        )
        monkeypatch.setattr(
            graph_module,
            "make_finalize_node",
            lambda *a, **k: lambda state: {"final_plan": {"days": [{"day": 1}], "status": "MOCK"}},
        )

    # 场景 A：Reviewer 通过 → time_check → [main_meal_output, spot_tips] → finalize（不走 finalize_direct）
    pois_a = [
        {
            "name": "南京博物院",
            "indoor": True,
            "rating": 4.9,
            "open_time": "08:30-17:00（16:00停止入园）",
            "location": {"lat": 32.04, "lng": 118.82},
        }
    ]
    _install_common_mocks(pois=pois_a, spot_name="南京博物院", query="南京一日游，不想去太累的景点")
    monkeypatch.setattr(
        graph_module,
        "make_reviewer_node",
        lambda *a, **k: lambda state: {
            "approved": True,
            "reviewer_issues": [],
            "reviewer_preference_match_level": "HIGH",
            "reviewer_diversity_and_dining_level": "GOOD",
            "route_modify_opinion": "",
        },
    )
    executed_a = [
        next(iter(ev.keys()))
        for ev in graph_module.build_graph().stream(
            TravelPlanState(query="南京一日游，不想去太累的景点", max_review_rounds=2),
            config={"recursion_limit": 40},
        )
    ]
    assert "reviewer" in executed_a
    assert "time_check" in executed_a
    assert "main_meal_output" in executed_a
    assert "spot_tips" in executed_a
    assert "finalize" in executed_a
    assert "finalize_direct" not in executed_a

    # 场景 B：硬约束不可行（仅室内但候选池全室外）→ Reviewer 后直奔 finalize_direct
    pois_b = [
        {
            "name": "玄武湖公园",
            "indoor": False,
            "rating": 4.8,
            "open_time": "08:30-17:00",
            "location": {"lat": 32.07, "lng": 118.79},
        }
    ]
    _install_common_mocks(pois=pois_b, spot_name="玄武湖公园", query="南京一日游，只想去室内")
    monkeypatch.setattr(
        graph_module,
        "make_reviewer_node",
        lambda *a, **k: lambda state: {
            "approved": False,
            "reviewer_issues": ["无室内候选"],
            "route_modify_opinion": "候选池无室内景点",
        },
    )
    executed_b = [
        next(iter(ev.keys()))
        for ev in graph_module.build_graph().stream(
            TravelPlanState(query="南京一日游，只想去室内", max_review_rounds=2),
            config={"recursion_limit": 40},
        )
    ]
    assert "finalize_direct" in executed_b
    assert "finalize" not in executed_b
    assert "main_meal_output" not in executed_b
    assert "spot_tips" not in executed_b


def test_route_after_time_check_reworks_when_time_violations_present_even_if_snapshot_clean():
    clean_snapshot = {
        "iteration": 1,
        "plan": {"route": [{"day": 1, "spots": [{"name": "故宫"}]}], "meal_slots": []},
        "l0_violations": [],
        "l1_violations": [],
        "preference_match_level": "HIGH",
        "diversity_and_dining_level": "GOOD",
    }
    state = TravelPlanState(
        query="北京一日游",
        destination="北京",
        days=1,
        route=[{"day": 1, "spots": [{"name": "故宫", "start_time": "16:10", "end_time": "17:00"}]}],
        route_history=[clean_snapshot],
        time_check_round=1,
        max_time_check_rounds=3,
        time_violations=[{"day": 1, "spot_name": "故宫", "detail": "16:00已停止入园"}],
    )
    assert risk_gate.route_after_time_check(state) == "planner"


# ─── 6. finalize 短路、驾车预算估算与门票预取命中缓存 ───────────

def test_finalize_failed_short_circuits_external_io(monkeypatch):
    def _boom(*args, **kwargs):
        raise AssertionError("FAILED 路径严禁调用酒店/门票/高德路距")

    monkeypatch.setattr(nodes, "resolve_hotel_summary", _boom)
    monkeypatch.setattr(nodes, "lookup_live_ticket_prices", _boom)
    monkeypatch.setattr(nodes, "plan_transport_leg", _boom)

    state = TravelPlanState(
        query="不可行请求",
        destination="南京",
        days=1,
        approved=False,
        result_status="FAILED",
        failure_reasons=[{"code": "physical_time_deadlock", "message": "时间窗口不足", "stage": "L1_INFEASIBLE"}],
    )
    out = nodes.finalize_node(state)
    assert out["result_status"] == "FAILED"
    assert out["final_plan"]["status"] == "FAILED"
    assert out["final_plan"]["days"] == []
    assert out["final_plan"]["hotel"] is None


def test_finalize_reuses_driving_legs_and_computes_transport_budget(monkeypatch):
    monkeypatch.setattr(nodes, "lookup_live_ticket_prices", lambda reqs: {})
    monkeypatch.setattr(
        nodes,
        "plan_transport_leg",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("已有 route_distance_legs 时不应重复调高德")),
    )
    monkeypatch.setattr(nodes, "amap_key", lambda: "fake-key")

    hotel = {
        "name": "全季酒店",
        "location": {"lat": 32.04, "lng": 118.78},
        "nightly_price": 300.0,
        "nights": 1,
        "estimated_total": 300.0,
    }
    state = TravelPlanState(
        query="南京一日游",
        destination="南京",
        days=1,
        travel_start_date=date(2026, 11, 10),
        travel_end_date=date(2026, 11, 10),
        approved=True,
        hotel_summary=hotel,
        pois=[
            {"name": "景点A", "location": {"lat": 32.041, "lng": 118.782}},
            {"name": "景点B", "location": {"lat": 32.120, "lng": 118.900}},
        ],
        route=[
            {
                "day": 1,
                "theme": "测试",
                "spots": [
                    {"name": "景点A", "period": "morning", "start_time": "09:00", "end_time": "10:30"},
                    {"name": "景点B", "period": "morning", "start_time": "11:00", "end_time": "12:30"},
                ],
            }
        ],
        route_history=[
            {
                "iteration": 1,
                "plan": {
                    "route": [
                        {
                            "day": 1,
                            "theme": "测试",
                            "spots": [
                                {"name": "景点A", "period": "morning", "start_time": "09:00", "end_time": "10:30"},
                                {"name": "景点B", "period": "morning", "start_time": "11:00", "end_time": "12:30"},
                            ],
                        }
                    ],
                    "meal_slots": [],
                },
                "l0_violations": [],
                "l1_violations": [],
                "soft_score": 90,
            }
        ],
        route_distance_legs=[
            {"day": 1, "from": "全季酒店", "to": "景点A", "mode": "walk", "distance_km": 0.4, "duration_min": 6},
            {"day": 1, "from": "景点A", "to": "景点B", "mode": "drive", "distance_km": 10.0, "duration_min": 25},
        ],
    )

    out = nodes.finalize_node(state)
    expected_taxi = round(13 + (10.0 - 3.0) * 2.3)  # 29
    day_budget = out["final_plan"]["days"][0]["budget"]
    assert day_budget["transport_estimated"] == expected_taxi
    assert out["final_plan"]["budget_summary"]["transport_estimated"] == expected_taxi


def test_main_meal_output_prefetches_tickets_into_local_cache(monkeypatch):
    monkeypatch.setenv("LIVE_TICKET_CACHE_TTL_SECONDS", "3600")
    rss_xml = (
        "<rss><channel><item>"
        "<title>测试景区 门票价格</title>"
        "<link>https://www.gov.cn/ticket</link>"
        "<description>测试景区 门票价格 仅需 50 元</description>"
        "</item></channel></rss>"
    )
    calls = []
    monkeypatch.setattr(
        live_tickets,
        "http_get_text",
        lambda url, **kw: calls.append(url) or rss_xml,
    )

    state = TravelPlanState(
        query="测试一日游",
        destination="南京",
        days=1,
        travel_start_date=date(2026, 11, 10),
        route=[{"day": 1, "spots": [{"name": "测试景区", "start_time": "09:00", "end_time": "11:00"}]}],
        main_meal_candidates=[{"name": "本地餐馆"}],
        main_meal_status="ok",
    )
    out = nodes.main_meal_output_node(state)
    assert out["main_meal_status"] == "ok"
    assert len(calls) == 1

    # 后续以 ISO 字符串形式查询同一景区与日期，应直接命中缓存，不再发 HTTP 请求
    cached_prices = live_tickets.lookup_live_ticket_prices([("测试景区", "2026-11-10")])
    assert len(calls) == 1
    assert cached_prices[("测试景区", "2026-11-10")]["price"] == 50.0


# ─── 7. 基础设施与提速仿真 ──────────────────────────────────────

def test_structured_fallback_cross_instance_cache_and_reset(monkeypatch):
    monkeypatch.setenv("OPENAI_STRUCTURED_METHOD", "function_calling")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("AI_BASE_URL", raising=False)

    class _MiniSchema(BaseModel):
        ok: bool

    class _Run:
        def __init__(self, parsed=None):
            self.parsed = parsed
            self.calls = 0

        def invoke(self, messages, **kwargs):
            self.calls += 1
            return {
                "raw": SimpleNamespace(content="", response_metadata={"finish_reason": "stop"}, tool_calls=[]),
                "parsed": self.parsed,
                "parsing_error": None,
            }

    class _FakeLLM:
        model_name = "shared-test-model"

        def __init__(self, fc, jm):
            self._map = {"function_calling": fc, "json_mode": jm}

        def with_structured_output(self, schema, **kwargs):
            return self._map[kwargs["method"]]

    fc1, jm1 = _Run(parsed=None), _Run(parsed=_MiniSchema(ok=True))
    w1 = _StructuredOutputWithFallback(_MiniSchema, _FakeLLM(fc1, jm1))
    assert w1.invoke([("human", "hi")]).ok is True
    assert fc1.calls == 1 and jm1.calls == 1

    # 新实例（同 model & base_url）直接沿用已缓存的首选方法 json_mode
    fc2, jm2 = _Run(parsed=None), _Run(parsed=_MiniSchema(ok=True))
    w2 = _StructuredOutputWithFallback(_MiniSchema, _FakeLLM(fc2, jm2))
    assert w2.invoke([("human", "hi")]).ok is True
    assert fc2.calls == 0 and jm2.calls == 1

    # 清空进程级方法缓存后，新实例应重新从配置的 primary（function_calling）开始尝试
    reset_structured_method_cache()
    fc3, jm3 = _Run(parsed=None), _Run(parsed=_MiniSchema(ok=True))
    w3 = _StructuredOutputWithFallback(_MiniSchema, _FakeLLM(fc3, jm3))
    assert w3.invoke([("human", "hi")]).ok is True
    assert fc3.calls == 1 and jm3.calls == 1


def test_shared_httpx_clients_reuse_and_async_loop_isolation():
    c1 = get_shared_httpx_client(None)
    c2 = get_shared_httpx_client(None)
    c_proxy = get_shared_httpx_client("http://127.0.0.1:8888")
    assert c1 is c2
    assert c_proxy is not c1

    async def _pair():
        a1 = get_shared_httpx_async_client(None)
        a2 = get_shared_httpx_async_client(None)
        assert a1 is a2
        return a1

    async_loop1_client = asyncio.run(_pair())
    async_loop2_client = asyncio.run(_pair())
    assert async_loop1_client is not async_loop2_client


def test_model_router_classify_and_factory_light_node_thinking(monkeypatch):
    router = ModelRouter(primary_model="strong", small_model="fast", enabled=True)
    for light_task in ("candidate_react", "spot_tips", "meal_recommend"):
        assert router.classify(light_task, estimated_input_tokens=5000) == "short"
    assert router.classify("time_check") == "deterministic"
    assert router.classify("joint_planner") == "complex"

    captured: list[tuple[str | None, bool | None]] = []
    monkeypatch.setattr(llm_factory, "resolve_llm_provider", lambda: "openai")
    monkeypatch.delenv("OPENAI_THINKING", raising=False)
    monkeypatch.setattr(
        llm_openai,
        "build_structured_openai",
        lambda schema, *, model=None, temperature=0, thinking=None: captured.append((model, thinking)) or object(),
    )

    class _Dummy(BaseModel):
        x: int

    llm_factory.build_structured_llm(_Dummy, task_type="spot_tips")
    llm_factory.build_structured_llm(_Dummy, task_type="joint_planner", thinking=True)
    assert captured[0][1] is False
    assert captured[1][1] is True


def test_local_cache_deepcopy_isolation_without_polluting_redis_counters():
    cache.set_local_cached("local-k", {"nested": [1, 2]}, ttl_seconds=60)
    first = cache.get_local_cached("local-k")
    assert first == {"nested": [1, 2]}
    first["nested"].append(999)

    second = cache.get_cached_or_local("local-k")
    assert second == {"nested": [1, 2]}
    assert cache.cache_snapshot() == {"hit": 0, "miss": 0, "disabled": 0, "error": 0}


def test_hotels_concurrent_search_and_local_cache_hit(monkeypatch):
    calls: list[str] = []

    def fake_search(city, api_key, *, keywords, types, offset):
        calls.append(keywords)
        price = "380" if keywords == "全季酒店" else "220" if keywords == "汉庭酒店" else ""
        return [
            {
                "name": f"{keywords}(新街口店)",
                "location": "118.78,32.04",
                "address": "中山东路",
                "tel": "025-1111",
                "biz_ext": {"rating": "4.7", "cost": price},
            }
        ]

    monkeypatch.setattr(hotels, "search_city_pois", fake_search)

    best = hotels.recommend_chain_hotel("南京", "fake-key")
    assert best is not None
    assert best["name"] == "汉庭酒店(新街口店)"
    assert best["nightly_price"] == 220.0
    assert len(calls) == len(hotels.HOTEL_SEARCH_KEYWORDS)

    # 二次查询命中本地 TTL 缓存，不新增高德调用
    cached = hotels.recommend_chain_hotel("南京", "fake-key")
    assert cached == best
    assert len(calls) == len(hotels.HOTEL_SEARCH_KEYWORDS)


def test_live_tickets_cache_negative_disable_and_non_blocking_timeout(monkeypatch):
    rss_xml = (
        "<rss><channel><item>"
        "<title>中山陵 门票</title>"
        "<link>https://www.gov.cn/zsl</link>"
        "<description>中山陵 门票 免费</description>"
        "</item></channel></rss>"
    )
    calls: list[str] = []

    def fake_get_text(url, **kwargs):
        import urllib.parse

        decoded = urllib.parse.unquote(url)
        calls.append(url)
        if "无票景点" in decoded:
            raise RuntimeError("timeout")
        if "慢景点" in decoded:
            time.sleep(1.2)
            return "<rss/>"
        if "快景点" in decoded:
            return (
                "<rss><channel><item>"
                "<title>快景点 门票</title>"
                "<link>https://www.gov.cn/fast</link>"
                "<description>快景点 门票 80元</description>"
                "</item></channel></rss>"
            )
        return rss_xml

    monkeypatch.setattr(live_tickets, "http_get_text", fake_get_text)
    monkeypatch.setenv("LIVE_TICKET_CACHE_TTL_SECONDS", "3600")

    # 1) 命中正缓存
    p1 = live_tickets.lookup_live_ticket_price("中山陵", date(2026, 11, 10))
    p2 = live_tickets.lookup_live_ticket_price("中山陵", "2026-11-10")
    assert p1["price"] == 0 and p2["price"] == 0
    assert len(calls) == 1

    # 2) 短负缓存哨兵
    assert live_tickets.lookup_live_ticket_price("无票景点", "2026-11-10") is None
    after_miss = len(calls)
    assert live_tickets.lookup_live_ticket_price("无票景点", "2026-11-10") is None
    assert len(calls) == after_miss

    # 3) 环境变量关闭缓存
    monkeypatch.setenv("LIVE_TICKET_CACHE_TTL_SECONDS", "0")
    live_tickets.lookup_live_ticket_price("中山陵", "2026-11-10")
    assert len(calls) == after_miss + 1

    # 4) total_timeout 非阻塞预算：慢任务不得拖住返回，快任务正常返回
    started = time.perf_counter()
    batch = live_tickets.lookup_live_ticket_prices(
        [("慢景点", None), ("快景点", None)],
        max_workers=2,
        total_timeout=0.15,
    )
    elapsed = time.perf_counter() - started
    assert elapsed < 0.6
    assert batch[("快景点", "")]["price"] == 80.0
    assert batch[("慢景点", "")] is None


def test_candidate_react_lazy_llm_reuse_and_concurrent_budget_exhaustion(monkeypatch):
    init_count = 0
    invoke_count = 0

    def fake_build(*args, **kwargs):
        nonlocal init_count
        init_count += 1
        return object()

    def fake_invoke(*args, **kwargs):
        nonlocal invoke_count
        invoke_count += 1
        return cr.CandidateDecision(actions=[cr.CandidateAction(action="search_indoor", query="博物馆")])

    monkeypatch.setattr(cr, "build_structured_llm", fake_build)
    monkeypatch.setattr(cr, "invoke_structured", fake_invoke)

    decide = cr.make_candidate_react_node()

    # 有未核验点名景点时走 deterministic_exact_queue，不触发 LLM 懒初始化
    exact_state = TravelPlanState(query='想去"南京博物院"', destination="南京", days=1)
    exact_out = decide(exact_state)
    assert exact_out["candidate_search_actions"][0]["action"] == "search_user_requested_poi"
    assert init_count == 0

    # 普通缺口触发一次懒初始化并复用 LLM
    gap_state = TravelPlanState(query="南京一日游", destination="南京", days=1, pois=[])
    decide(gap_state)
    decide(gap_state)
    assert init_count == 1
    assert invoke_count == 2

    # 并发补查与预算精确扣减：剩余预算=1 时，第二个动作直接记录 BUDGET_EXHAUSTED 且不调搜索
    search_calls: list[str] = []
    monkeypatch.setattr(cr, "amap_key", lambda: "fake-key")

    def fake_search_pois(city, key, *, keywords, types, offset, request_budget):
        search_calls.append(keywords)
        request_budget["used"] += 1
        request_budget["remaining"] -= 1
        return [{"name": f"{keywords}1", "location": "118.78,32.04", "type": "博物馆", "biz_ext": {"rating": "4.8"}}]

    monkeypatch.setattr(cr, "search_city_pois", fake_search_pois)

    search_state = TravelPlanState(
        query="南京一日游",
        destination="南京",
        days=1,
        candidate_api_budget=4,
        candidate_api_calls=3,  # 仅剩 1 次 HTTP 预算
        candidate_search_actions=[
            {"action": "search_indoor", "query": "博物馆"},
            {"action": "search_indoor", "query": "美术馆"},
        ],
    )
    search_out = cr.candidate_search_node(search_state)
    assert search_calls == ["博物馆"]
    assert search_out["candidate_api_calls"] == 4
    assert search_out["candidate_search_trace"][1]["error_code"] == "BUDGET_EXHAUSTED"


# ─── 8. 安全（IDOR）、SQLite WAL/busy_timeout 与拆分兼容性 ──────

def test_plan_stream_idor_returns_403_and_missing_returns_404(monkeypatch, tmp_path):
    from app.main import app

    _init_temp_db(monkeypatch, tmp_path)
    owner_id = "user-owner"
    attacker_id = "user-attacker"
    plan_id = "plan-owned-by-owner"

    with database.get_conn() as conn:
        conn.execute(
            "INSERT INTO users (id, username, password_hash, created_at) VALUES (?,?,?,?)",
            (owner_id, "owner", "h1", "2026-11-08T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO users (id, username, password_hash, created_at) VALUES (?,?,?,?)",
            (attacker_id, "attacker", "h2", "2026-11-08T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO itineraries (id, user_id, query, plan_json, created_at) VALUES (?,?,?,?,?)",
            (plan_id, owner_id, "南京一日游", '{"days": []}', "2026-11-08T00:00:00Z"),
        )

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {create_token(attacker_id)}"}

    # 他人行程 → 403（带与不带 modification_notes 均拦截）
    resp_mod = client.post(
        "/api/plan/stream",
        json={"query": "改一下", "plan_id": plan_id, "modification_notes": "加一个馆"},
        headers=headers,
    )
    assert resp_mod.status_code == 403

    resp_plain = client.post(
        "/api/plan/stream",
        json={"query": "继续", "plan_id": plan_id},
        headers=headers,
    )
    assert resp_plain.status_code == 403

    # 不存在行程 → 404
    resp_404 = client.post(
        "/api/plan/stream",
        json={"query": "改一下", "plan_id": "nonexistent-plan", "modification_notes": "加一个馆"},
        headers=headers,
    )
    assert resp_404.status_code == 404


def test_sqlite_get_conn_enables_wal_and_busy_timeout(monkeypatch, tmp_path):
    _init_temp_db(monkeypatch, tmp_path)
    with database.get_conn() as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]
        assert str(journal_mode).lower() == "wal"
        assert int(busy_timeout) == 5000
        assert int(synchronous) == 1  # NORMAL


def test_nodes_reexports_and_monkeypatch_proxies(monkeypatch):
    expected_from_anchor = (
        "ANCHOR_DEPARTURE_TIME",
        "ANCHOR_MAX_SHIFT_MIN",
        "_hhmm_to_minutes",
        "_minutes_to_hhmm",
        "estimate_anchor_commute_minutes",
        "resolve_hotel_summary",
        "anchor_prompt_block",
        "align_day_starts_to_anchor",
    )
    expected_from_risk_gate = (
        "requires_indoor_only",
        "_clock_minutes",
        "_time_window_contains",
        "explicit_modification_time_violation",
        "_main_meal_risk_flags",
        "_route_risk_flags",
        "_needs_llm_time_check",
        "route_risk_gate_node",
        "record_route_snapshot_node",
        "_snapshot_limit_reached",
        "_latest_snapshot_is_clean",
        "_snapshot_no_progress",
        "route_after_review",
        "route_after_planner",
        "route_after_risk_gate",
        "route_after_time_check",
    )
    expected_from_finalizer = (
        "_money_value",
        "_build_travel_leg",
        "_build_day_budget",
        "enrich_plan_ticket_budget",
        "_finalize_impl",
        "make_finalize_node",
        "finalize_node",
    )

    for sym in expected_from_anchor:
        assert getattr(nodes, sym) is getattr(anchor, sym)
    for sym in expected_from_risk_gate:
        assert getattr(nodes, sym) is getattr(risk_gate, sym)
    for sym in expected_from_finalizer:
        assert getattr(nodes, sym) is getattr(finalizer, sym)

    # 验证 monkeypatch.setattr(nodes, ...) 能穿透至 anchor.py 与 finalizer.py
    hotel_calls: list[str] = []
    monkeypatch.setattr(nodes, "amap_key", lambda: "fake-key")

    def fake_recommend(city, key):
        hotel_calls.append(city)
        return {
            "name": "代理测试酒店",
            "location": {"lat": 32.04, "lng": 118.78},
            "address": "测试路",
            "tel": "123",
            "rating": 4.8,
            "nightly_price": 260.0,
        }

    monkeypatch.setattr(nodes, "recommend_chain_hotel", fake_recommend)
    hotel = nodes.resolve_hotel_summary(TravelPlanState(query="x", destination="南京", days=2))
    assert hotel is not None and hotel["name"] == "代理测试酒店"
    assert hotel_calls == ["南京"]

    ticket_calls: list[list] = []
    monkeypatch.setattr(
        nodes,
        "lookup_live_ticket_prices",
        lambda reqs: ticket_calls.append(list(reqs)) or {},
    )
    plan = {
        "destination": "南京",
        "days": [{"day": 1, "date": "2026-11-10", "timeline": [{"type": "attraction", "name": "中山陵"}]}],
    }
    nodes.enrich_plan_ticket_budget(plan)
    assert ticket_calls == [[("中山陵", "2026-11-10")]]
