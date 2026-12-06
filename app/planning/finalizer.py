"""收尾组装 final_plan、交通/门票/餐饮预算丰富与节点工厂。"""

from __future__ import annotations

import logging
import math
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from typing import Any

from app.planning.anchor import resolve_hotel_summary
from app.planning.helpers import (
    _money_value,
    amap_key,
    haversine_km,
    last_spot_of_period,
)
from app.planning.risk_gate import _route_risk_flags
from app.planning.schemas import TravelPlanState
from app.providers.amap.direction import plan_transport_leg
from app.providers.pricing import enrich_restaurant_prices, resolve_attraction_price
from app.providers.tickets.live import lookup_live_ticket_prices

logger = logging.getLogger(__name__)

_ORIG_RESOLVE_HOTEL_SUMMARY = resolve_hotel_summary
_ORIG_LOOKUP_LIVE_TICKET_PRICES = lookup_live_ticket_prices
_ORIG_PLAN_TRANSPORT_LEG = plan_transport_leg
_ORIG_AMAP_KEY = amap_key


def _resolve_nodes_dep(name: str, local_val: Any, orig_val: Any) -> Any:
    """优先解析 app.planning.nodes 上被 monkeypatch 替换的依赖，否则使用本地引用。"""
    nodes_mod = sys.modules.get("app.planning.nodes")
    if nodes_mod is not None and hasattr(nodes_mod, name):
        nodes_val = getattr(nodes_mod, name)
        if nodes_val is not orig_val:
            return nodes_val
    return local_val


def make_finalize_node(memory_writer=None):
    def finalize_node(state: TravelPlanState) -> dict[str, Any]:
        result = _finalize_impl(state)
        if memory_writer and result.get("final_plan"):
            try:
                memory_writer(result["final_plan"], state)
            except Exception:
                pass  # 记忆写入失败不影响主流程
        return result
    return finalize_node


def finalize_node(state: TravelPlanState) -> dict[str, Any]:
    return _finalize_impl(state)


def _build_travel_leg(distance_km: float, from_name: str, to_name: str) -> dict[str, Any]:
    """Create a conservative per-person mobility estimate from verified coordinates."""
    distance_km = round(max(0.0, distance_km), 2)
    if distance_km <= 1.2:
        minutes = max(3, round(distance_km / 4.5 * 60))
        return {
            "from": from_name, "to": to_name, "mode": "walk", "mode_label": "步行",
            "distance_km": distance_km, "duration_min": minutes, "estimated_cost": 0,
            "instruction": f"步行约 {minutes} 分钟；点击导航查看入口与实时步行路线。",
            "source": "estimate", "estimate": True,
        }
    if distance_km <= 12:
        minutes = max(18, round(distance_km / 22 * 60 + 12))
        fare = min(8, max(2, 2 + math.ceil(distance_km / 6)))
        return {
            "from": from_name, "to": to_name, "mode": "transit", "mode_label": "地铁/公交",
            "distance_km": distance_km, "duration_min": minutes, "estimated_cost": fare,
            "instruction": "优先地铁或公交；具体线路和上下车站请点击导航，以高德实时结果为准。",
            "source": "estimate", "estimate": True,
        }
    minutes = max(25, round(distance_km / 28 * 60 + 5))
    taxi_cost = round(13 + max(0, distance_km - 3) * 2.3)
    return {
        "from": from_name, "to": to_name, "mode": "taxi_or_car", "mode_label": "打车/租车",
        "distance_km": distance_km, "duration_min": minutes, "estimated_cost": taxi_cost,
        "instruction": "跨区距离较远，建议打车；若当天有多个远距离点，可比较租车日租价与停车条件。",
        "source": "estimate", "estimate": True,
    }


def _build_day_budget(timeline: list[dict[str, Any]]) -> dict[str, Any]:
    ticket = 0.0
    meals = 0.0
    meal_estimates = 0.0
    transport = 0.0
    unknown: list[str] = []
    for item in timeline:
        if item.get("type") == "hotel":
            continue
        price = _money_value(item.get("cost"))
        if item.get("type") == "attraction":
            if price is None:
                unknown.append(f"{item.get('name') or '景点'}门票")
            else:
                ticket += price
        elif item.get("name"):
            if price is None:
                unknown.append(f"{item.get('name')}餐费")
            elif (item.get("cost_info") or {}).get("estimate"):
                meal_estimates += price
            else:
                meals += price
        leg = item.get("travel_from_prev")
        if isinstance(leg, dict):
            transport += float(leg.get("estimated_cost") or 0)
    subtotal = ticket + meals + transport
    estimated_subtotal = subtotal + meal_estimates
    return {
        "currency": "CNY", "unit": "per_person", "ticket_known": round(ticket, 2),
        "meal_known": round(meals, 2), "meal_estimated": round(meal_estimates, 2),
        "transport_estimated": round(transport, 2),
        "known_subtotal": round(subtotal, 2), "estimated_subtotal": round(estimated_subtotal, 2),
        "unknown_items": unknown,
        "note": "按人估算；餐厅缺价时采用附近中位数或品类基线，实际支付可能浮动。",
    }


def enrich_plan_ticket_budget(plan: dict[str, Any]) -> dict[str, Any]:
    """重新联网查询旧行程门票并重算预算，不复用历史票价。"""
    lookup_tickets_fn = _resolve_nodes_dep(
        "lookup_live_ticket_prices",
        lookup_live_ticket_prices,
        _ORIG_LOOKUP_LIVE_TICKET_PRICES,
    )
    ticket_requests = [
        (str(item.get("name") or ""), day.get("date"))
        for day in plan.get("days", [])
        for item in (day.get("timeline") or [])
        if item.get("type") == "attraction" and item.get("name")
    ]
    live_tickets = lookup_tickets_fn(ticket_requests)
    for day in plan.get("days", []):
        visit_date = day.get("date")
        timeline = day.get("timeline") or []
        city = str(plan.get("destination") or "")
        for index, item in enumerate(timeline):
            if item.get("type") == "attraction":
                timeline[index] = resolve_attraction_price(
                    item, visit_date, city,
                    live_tickets.get((str(item.get("name") or ""), str(visit_date or ""))),
                    live_lookup_done=True,
                )
        meal_indexes = [
            index for index, item in enumerate(timeline)
            if item.get("type") in {"lunch", "dinner"} and item.get("name")
        ]
        enriched_meals = enrich_restaurant_prices([timeline[index] for index in meal_indexes], city)
        for index, meal in zip(meal_indexes, enriched_meals):
            timeline[index] = meal
        day["budget"] = _build_day_budget(timeline)

    budgets = [day.get("budget") for day in plan.get("days", []) if isinstance(day.get("budget"), dict)]
    plan["budget_summary"] = {
        "currency": "CNY", "unit": "per_person",
        "ticket_known": round(sum(b.get("ticket_known", 0) for b in budgets), 2),
        "meal_known": round(sum(b.get("meal_known", 0) for b in budgets), 2),
        "meal_estimated": round(sum(b.get("meal_estimated", 0) for b in budgets), 2),
        "transport_estimated": round(sum(b.get("transport_estimated", 0) for b in budgets), 2),
        "known_subtotal": round(sum(b.get("known_subtotal", 0) for b in budgets), 2),
        "estimated_subtotal": round(sum(b.get("estimated_subtotal", b.get("known_subtotal", 0)) for b in budgets), 2),
        "unknown_items": [item for b in budgets for item in b.get("unknown_items", [])],
        "note": "按人估算；门票来自本次实时网页查询，餐饮缺价项会明确标记为估算。",
    }
    return plan


def _finalize_impl(state: TravelPlanState) -> dict[str, Any]:
    """组装 final_plan，并优先使用高德道路距离生成交通建议。"""
    from app.planning.candidate_react import effective_api_budget
    from app.planning.quality import choose_snapshot, hard_constraint_report

    amap_key_fn = _resolve_nodes_dep("amap_key", amap_key, _ORIG_AMAP_KEY)
    resolve_hotel_fn = _resolve_nodes_dep(
        "resolve_hotel_summary", resolve_hotel_summary, _ORIG_RESOLVE_HOTEL_SUMMARY
    )
    lookup_tickets_fn = _resolve_nodes_dep(
        "lookup_live_ticket_prices",
        lookup_live_ticket_prices,
        _ORIG_LOOKUP_LIVE_TICKET_PRICES,
    )
    plan_transport_fn = _resolve_nodes_dep(
        "plan_transport_leg", plan_transport_leg, _ORIG_PLAN_TRANSPORT_LEG
    )

    legacy_terminal_rejection = not state.route_history and not state.approved
    had_route_content = any((day.get("spots") or []) for day in (state.route or []))
    selected, status, warnings, failure_reasons = choose_snapshot(state)
    if legacy_terminal_rejection:
        status = "FAILED"
        warnings = []
        failure_reasons = list(state.failure_reasons or [])
    elif not state.route_history and selected and selected.get("l1_violations"):
        # A direct/legacy finalize call has no evidence that the bounded
        # three-repair funnel was exhausted; do not downgrade an unverified
        # one-shot route into a partial success.
        status = "FAILED"
        warnings = []
        failure_reasons = [{**item, "stage": "L1_EXHAUSTED"} for item in selected["l1_violations"]]
    if selected:
        selected_route = (selected.get("plan") or {}).get("route")
        selected_meals = (selected.get("plan") or {}).get("meal_slots")
        selected_legs = (selected.get("plan") or {}).get("route_distance_legs")
        if isinstance(selected_route, list):
            state = state.model_copy(update={"route": selected_route})
        if isinstance(selected_meals, list):
            state = state.model_copy(update={"meal_slots": selected_meals})
        if isinstance(selected_legs, list):
            state = state.model_copy(update={"route_distance_legs": selected_legs})
    final_flags = _route_risk_flags(state)
    final_report = hard_constraint_report(state)
    hard_failures = list(final_report.get("l0", []))
    # Recheck against original requirements; a later audit cannot erase them.
    # Snapshot selection has already separated L0 from L1. A legacy state with
    # no snapshots still receives the conservative empty-plan behavior.
    service_status = {
        "semantic_memory": state.semantic_memory_status,
        "time_check": state.time_check_status,
        "meal_search": state.meal_search_status,
        "meal_recommend": state.meal_recommend_status,
        "spot_tips": state.spot_tips_status,
    }
    if state.main_meal_status != "not_requested":
        service_status["main_meal_search"] = state.main_meal_status
    degraded_services = [
        name for name, svc_status in service_status.items()
        if svc_status in {"partial", "degraded"}
    ]
    degradation_messages = {
        "semantic_memory": "个性化语义记忆暂不可用，本次规划未使用长期语义偏好。",
        "time_check": "开放时间自动核查暂不可用，请在出发前通过景区官方渠道复核。",
        "meal_search": "部分沿线餐厅信息未获取成功，请在出发前查看地图实时结果。",
        "meal_recommend": "部分餐厅采用候选评分降级选择，请结合实时营业情况复核。",
        "main_meal_search": "主链路餐馆候选查询部分失败，餐馆时间块可能为空或为降级结果。",
        "spot_tips": "景点贴士生成暂不可用，请以景区官方游览须知为准。",
    }
    if status == "FAILED" or hard_failures:
        reason = "；".join(item.get("message", item.get("code", "")) for item in hard_failures) or "审核未通过"
        if not hard_failures:
            reason = "；".join(
                item.get("message", item.get("code", "")) for item in failure_reasons
            ) or "当前约束无法同时满足，已按不可行请求拒绝"
        failure_reasons = list(state.failure_reasons or []) or failure_reasons or [{**item, "stage": "L0_CONSTRAINT"} for item in hard_failures]
        if not failure_reasons and state.reviewer_issues:
            failure_reasons.extend({"code": "reviewer_finding", "message": issue, "stage": "L0_CONSTRAINT"}
                                    for issue in state.reviewer_issues if issue)
        state = state.model_copy(update={
            "approved": False, "route_risk_flags": final_flags,
            "result_status": "FAILED", "warnings": [], "failure_reasons": failure_reasons,
            "reviewer_issues": list(state.reviewer_issues or []) + [
                "当前无法生成满足全部要求的路线：" + reason + "。请调整约束或补充候选后重新规划。"
            ],
        })
        history = state.history + ["finalize：已组装最终计划"]
        placed_names = {s["name"] for day_r in state.route for s in day_r.get("spots", [])}
        candidate_spots = [
            {k: v for k, v in s.items()
             if k in ("name", "rating", "photo", "location", "open_time", "address")}
            for s in state.pois
            if s.get("name") and s["name"] not in placed_names
        ][:20]
        final_plan = {
            "candidate_pool": {
                "status": state.candidate_pool_status,
                "missing_coverage": state.candidate_missing_coverage,
                "coverage": state.candidate_coverage,
                "search_rounds": state.candidate_search_round,
                "api_calls": state.candidate_api_calls,
                "effective_api_budget": effective_api_budget(state),
            },
            "query": state.query,
            "destination": state.destination,
            "start_date": state.travel_start_date.isoformat() if state.travel_start_date else None,
            "end_date": state.travel_end_date.isoformat() if state.travel_end_date else None,
            "days_count": state.days,
            "preferences": {
                "attraction": state.attraction_preference,
                "food": state.food_preference,
                "habit": state.habit_preference,
            },
            "approved": False,
            "status": "FAILED",
            "warnings": [],
            "failure_reasons": list(state.failure_reasons or []),
            "score_info": dict(state.score_info or {}),
            "review_rounds": state.review_round,
            "audit_policy": {
                "review_skipped": state.review_skipped,
                "review_required": state.review_required,
                "time_check_required": state.time_check_required,
                "risk_score": state.route_risk_score,
                "risk_flags": state.route_risk_flags,
            },
            "weather_forecast": state.weather_forecast,
            "weather_note": state.weather_note,
            "meal_planning": {
                "status": state.main_meal_status,
                "duration_min": state.meal_duration_min,
                "slots": list(state.meal_slots),
            },
            "route_issues": (
                list(state.warnings or [])
                + ["当前无法生成满足全部要求的路线，请调整约束或补充候选后重试。"]
                + ([item.get("message", "") for item in state.failure_reasons
                    if item.get("code") != "no_route_snapshot"]
                   if had_route_content else [])
                + [degradation_messages[name] for name in degraded_services]
            ),
            "service_status": service_status,
            "degraded_services": degraded_services,
            "days": [],
            "meal_slots": list(state.meal_slots or []),
            "hotel": None,
            "budget_summary": {
                "currency": "CNY",
                "unit": "per_person",
                "ticket_known": 0.0,
                "meal_known": 0.0,
                "meal_estimated": 0.0,
                "transport_estimated": 0.0,
                "known_subtotal": 0.0,
                "estimated_subtotal": 0.0,
                "unknown_items": [],
                "lodging_nightly": None,
                "lodging_nights": 0,
                "lodging_estimated_total": None,
                "note": "按人估算；门票来自本次实时网页查询，未知价格未计入合计。",
            },
            "candidate_spots": candidate_spots,
            "knowledge_sources": list(state.rag_sources or []),
            "selection_reasons": [r for r in state.selection_reasons if r.get("name") in placed_names],
            "poi_attributes": {
                p["name"]: p["planning_attributes"]
                for p in state.pois
                if p.get("name") in placed_names and p.get("planning_attributes")
            },
            "history": history,
        }
        return {
            "final_plan": final_plan,
            "history": history,
            "result_status": "FAILED",
            "warnings": [],
            "failure_reasons": list(state.failure_reasons or []),
            "score_info": dict(state.score_info or {}),
        }
    else:
        state = state.model_copy(update={
            # ``PARTIAL_SUCCESS`` deliberately returns the best L0-safe route
            # with warnings, but it is not an approval of every constraint.
            "approved": (
                status in {"SUCCESS", "SUCCESS_WITH_WARNINGS"}
                # PARTIAL_SUCCESS is an intentional L0-safe fallback.  The
                # remaining L1 findings are exposed as warnings; a soft
                # Reviewer rejection must not turn an otherwise usable route
                # into an empty/failed response.
                or status == "PARTIAL_SUCCESS"
            ),
            "result_status": status,
            "warnings": list(dict.fromkeys(warnings)),
            "failure_reasons": [],
            "score_info": {
                "final_score": selected.get("soft_score") if selected else None,
                "selected_iteration": selected.get("iteration") if selected else None,
                "breakdown": selected.get("score_breakdown", {}) if selected else {},
            },
        })
    spot_info    = {s["name"]: s for s in state.pois}
    meals_by_day = {m["day"]: m for m in state.meals}
    api_key: str | None = None
    if state.destination:
        try:
            api_key = amap_key_fn()
        except Exception:
            api_key = None
    # 住宿锚点：planner 已获取的缓存直接复用，避免重复请求高德
    hotel_summary: dict[str, Any] | None = resolve_hotel_fn(state)

    ticket_requests: list[tuple[str, date | str | None]] = []
    for route_day in state.route:
        visit_date = None
        if state.travel_start_date and route_day.get("day"):
            visit_date = state.travel_start_date + timedelta(days=route_day["day"] - 1)
        ticket_requests.extend(
            (str(spot.get("name") or ""), visit_date)
            for spot in route_day.get("spots", []) if spot.get("name")
        )
    live_tickets = lookup_tickets_fn(ticket_requests)

    days_out: list[dict[str, Any]] = []
    for day in state.route:
        day_no   = day.get("day")
        the_date = None
        if state.travel_start_date:
            the_date = (state.travel_start_date + timedelta(days=day_no - 1)).isoformat()

        meal     = meals_by_day.get(day_no, {})
        timeline: list[dict[str, Any]] = []

        if hotel_summary and hotel_summary.get("location"):
            timeline.append({
                "type": "hotel", "name": hotel_summary["name"],
                "location": hotel_summary["location"], "address": hotel_summary.get("address"),
                "tel": hotel_summary.get("tel"), "rating": hotel_summary.get("rating"),
                "cost": hotel_summary.get("nightly_price"), "hotel_info": hotel_summary,
            })

        # 用名称相等（非 `is`）避免 LangGraph 序列化/反序列化后身份比较失效
        morning_anchor_name   = (last_spot_of_period(day, "morning") or {}).get("name")
        afternoon_anchor_name = (last_spot_of_period(day, "afternoon") or {}).get("name")
        lunch_inserted  = False
        dinner_inserted = False

        for spot in day.get("spots", []):
            info = spot_info.get(spot["name"], {})
            attraction_item = {
                "type": "attraction",
                "name": spot["name"],
                "start_time": spot.get("start_time"),
                "end_time": spot.get("end_time"),
                "period": spot.get("period"),
                "rating": info.get("rating"),
                "open_time": info.get("open_time"),
                "photo": info.get("photo"),
                "location": info.get("location"),
                "tip": state.spot_tips.get(spot["name"]),
                "guide": state.spot_guides.get(spot["name"]),
                "address": info.get("address"),
                "tel": info.get("tel"),
                "cost": info.get("cost"),
            }
            timeline.append(resolve_attraction_price(
                attraction_item, the_date, state.destination or "",
                live_tickets.get((str(spot.get("name") or ""), str(the_date or ""))),
                live_lookup_done=True,
            ))
            if spot.get("name") == morning_anchor_name and not lunch_inserted:
                lunch_inserted = True
                if meal.get("lunch"):
                    timeline.append({"type": "lunch", **meal["lunch"]})
                else:
                    timeline.append({"type": "lunch", "name": None, "no_restaurant": True})
            if spot.get("name") == afternoon_anchor_name and not dinner_inserted:
                dinner_inserted = True
                if meal.get("dinner"):
                    timeline.append({"type": "dinner", **meal["dinner"]})
                else:
                    timeline.append({"type": "dinner", "name": None, "no_restaurant": True})

        if state.meal_slots:
            # 主链路使用联合规划时间轴；旧 meals 仅作为旧 checkpoint 兼容输出。
            meal_info = {
                str(item.get("name")): item for item in state.main_meal_candidates
            }
            timeline = [item for item in timeline if item.get("type") == "hotel"]
            for spot in day.get("spots", []):
                info = spot_info.get(spot["name"], {})
                timeline.append(resolve_attraction_price({
                    "type": "attraction", "name": spot["name"],
                    "start_time": spot.get("start_time"), "end_time": spot.get("end_time"),
                    "period": spot.get("period"), "rating": info.get("rating"),
                    "open_time": info.get("open_time"), "photo": info.get("photo"),
                    "location": info.get("location"), "tip": state.spot_tips.get(spot["name"]),
                    "guide": state.spot_guides.get(spot["name"]), "address": info.get("address"),
                    "tel": info.get("tel"), "cost": info.get("cost"),
                }, the_date, state.destination or "",
                    live_tickets.get((str(spot.get("name") or ""), str(the_date or ""))),
                    live_lookup_done=True))
            for slot in state.meal_slots:
                if int(slot.get("day") or 0) != int(day_no or 0):
                    continue
                info = meal_info.get(str(slot.get("restaurant_name") or ""), {})
                timeline.append({
                    "type": str(slot.get("meal") or "lunch"),
                    "name": slot.get("restaurant_name"),
                    "start_time": slot.get("start_time"),
                    "end_time": slot.get("end_time"),
                    "duration_min": slot.get("duration_min", state.meal_duration_min),
                    "reason": slot.get("reason", ""),
                    **info,
                })
            hotel_items = [item for item in timeline if item.get("type") == "hotel"]
            timed_items = [item for item in timeline if item.get("type") != "hotel"]
            timed_items.sort(key=lambda item: str(item.get("start_time") or "99:99"))
            timeline = hotel_items + timed_items

        # 相邻地点距离与交通建议：优先使用路线服务返回的道路距离。
        # 多段路线并发查询，单段失败只标记 unavailable，不把直线距离冒充道路距离。
        state_leg_map = {
            (int(leg.get("day") or 0), str(leg.get("from") or ""), str(leg.get("to") or "")): leg
            for leg in state.route_distance_legs
        }
        leg_jobs: list[tuple[int, dict[str, Any], dict[str, Any], str, str]] = []
        for i in range(1, len(timeline)):
            prev_item, item = timeline[i - 1], timeline[i]
            prev_loc, cur_loc = prev_item.get("location"), item.get("location")
            from_name = str(prev_item.get("name") or "上一站")
            to_name = str(item.get("name") or "下一站")
            if prev_loc and cur_loc:
                leg_jobs.append((i, prev_item, item, from_name, to_name))

        def resolve_leg(job: tuple[int, dict[str, Any], dict[str, Any], str, str]):
            index, prev_item, item, from_name, to_name = job
            existing = state_leg_map.get((int(day_no or 0), from_name, to_name))
            if existing and existing.get("distance_km") is not None:
                leg_mode = existing.get("mode") or "walk"
                distance_km = float(existing.get("distance_km"))
                is_walk = leg_mode == "walk"
                estimated_cost = 0 if is_walk else round(13 + max(0.0, distance_km - 3.0) * 2.3)
                return index, {
                    "from": from_name, "to": to_name,
                    "mode": leg_mode,
                    "mode_label": "步行" if is_walk else "打车/驾车",
                    "distance_km": existing.get("distance_km"),
                    "duration_min": existing.get("duration_min"),
                    "estimated_cost": estimated_cost,
                    "instruction": (
                        f"道路距离 {existing.get('distance_km')} km，约 {existing.get('duration_min')} 分钟。"
                        if is_walk
                        else f"道路距离 {existing.get('distance_km')} km，约 {existing.get('duration_min')} 分钟；打车估算约 ¥{estimated_cost}。"
                    ),
                    "source": existing.get("source", "amap"), "estimate": not is_walk,
                }
            if api_key:
                try:
                    # 仅用几何距离选择默认交通方式；最终展示的 distance_km 必须来自路线 API。
                    selector_distance = haversine_km(prev_item["location"], item["location"])
                    planned = plan_transport_fn(
                        prev_item["location"], item["location"], state.destination or "", api_key,
                        selector_distance,
                    )
                    if planned:
                        return index, {**planned, "from": from_name, "to": to_name}
                except Exception as exc:  # noqa: BLE001 - route is a degradable enrichment
                    logger.warning("[finalize] route lookup failed %s→%s: %s", from_name, to_name, exc)
            return index, {
                "from": from_name, "to": to_name, "mode": "unavailable", "mode_label": "路线待核验",
                "distance_km": None, "duration_min": None, "estimated_cost": 0,
                "instruction": "道路路线暂不可用，请打开地图导航核验实际步行或驾车距离。",
                "source": "unavailable", "estimate": True,
            }

        max_workers = min(8, max(1, len(leg_jobs)))
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="final-route") as pool:
            resolved = []
            for future in as_completed([pool.submit(resolve_leg, job) for job in leg_jobs]):
                try:
                    resolved.append(future.result())
                except Exception as exc:  # noqa: BLE001 - one leg must not fail the final plan
                    logger.warning("[finalize] one route leg worker failed: %s", exc)
        for index, leg in resolved:
            timeline[index]["travel_from_prev"] = leg
            if leg.get("distance_km") is not None:
                timeline[index]["dist_from_prev_km"] = leg["distance_km"]
            else:
                timeline[index].pop("dist_from_prev_km", None)

        budget = _build_day_budget(timeline)
        long_legs = [
            item["travel_from_prev"] for item in timeline
            if isinstance(item.get("travel_from_prev"), dict)
            and item["travel_from_prev"].get("mode") == "taxi_or_car"
        ]
        mobility_advice = (
            "当天存在多段跨区路线，建议比较打车总价、租车日租价和停车条件。"
            if len(long_legs) >= 2 else None
        )
        days_out.append({
            "day": day_no, "date": the_date, "theme": day.get("theme"),
            "timeline": timeline, "budget": budget, "mobility_advice": mobility_advice,
        })

    if state.result_status != "FAILED":
        state = state.model_copy(update={
            "warnings": list(dict.fromkeys([*(state.warnings or []),
                *(degradation_messages[name] for name in degraded_services)]))
        })

    # Only L0 failure is empty. L1-exhausted snapshots are exposed as a
    # PARTIAL_SUCCESS with concrete warnings.
    if state.result_status == "FAILED":
        days_out = []

    final_plan = {
        "candidate_pool": {
            "status": state.candidate_pool_status,
            "missing_coverage": state.candidate_missing_coverage,
            "coverage": state.candidate_coverage,
            "search_rounds": state.candidate_search_round,
            "api_calls": state.candidate_api_calls,
            "effective_api_budget": effective_api_budget(state),
        },
        "query": state.query,
        "destination": state.destination,
        "start_date": state.travel_start_date.isoformat() if state.travel_start_date else None,
        "end_date": state.travel_end_date.isoformat() if state.travel_end_date else None,
        "days_count": state.days,
        "preferences": {
            "attraction": state.attraction_preference,
            "food": state.food_preference,
            "habit": state.habit_preference,
        },
        # PARTIAL_SUCCESS is a usable L0-safe fallback. The legacy model score
        # never decides whether a route is usable; status is derived from the
        # deterministic snapshot funnel above.
        "approved": state.result_status != "FAILED",
        "status": state.result_status,
        "warnings": list(state.warnings or []),
        "failure_reasons": list(state.failure_reasons or []) if state.result_status == "FAILED" else [],
        "score_info": dict(state.score_info or {}),
        "review_rounds": state.review_round,
        "audit_policy": {
            "review_skipped": state.review_skipped,
            "review_required": state.review_required,
            "time_check_required": state.time_check_required,
            "risk_score": state.route_risk_score,
            "risk_flags": state.route_risk_flags,
        },
        "weather_forecast": state.weather_forecast,
        "weather_note": state.weather_note,
        "meal_planning": {
            "status": state.main_meal_status,
            "duration_min": state.meal_duration_min,
            "slots": list(state.meal_slots),
        },
        # 透传给前端的"出行注意事项"：来自 reviewer 最后一轮的 issues，
        # 已是给用户看的友好出行提醒。time_check 的 violations 不属于注意事项——
        # 它要么被 planner 修完（time_violations 清空），要么属于极端兜底情况（达轮数上限未清完），
        # 不是给用户的常规提醒。
        "route_issues": (list(state.warnings or [])
            + ([("当前无法生成满足全部要求的路线，请调整约束或补充候选后重试。")] if state.result_status == "FAILED" else [])
            + ([item.get("message", "") for item in state.failure_reasons
                if item.get("code") != "no_route_snapshot"]
               if state.result_status == "FAILED" and had_route_content else [])
            + ([] if state.result_status == "FAILED" else list(state.reviewer_issues or [])) + [
            degradation_messages[name] for name in degraded_services
        ]),
        "service_status": service_status,
        "degraded_services": degraded_services,
        "days": days_out,
        "meal_slots": list(state.meal_slots or []),
        "hotel": hotel_summary,
    }
    final_plan["budget_summary"] = {
        "currency": "CNY",
        "unit": "per_person",
        "ticket_known": round(sum(d["budget"]["ticket_known"] for d in days_out), 2),
        "meal_known": round(sum(d["budget"]["meal_known"] for d in days_out), 2),
        "meal_estimated": round(sum(d["budget"].get("meal_estimated", 0) for d in days_out), 2),
        "transport_estimated": round(sum(d["budget"]["transport_estimated"] for d in days_out), 2),
        "known_subtotal": round(sum(d["budget"]["known_subtotal"] for d in days_out), 2),
        "estimated_subtotal": round(sum(d["budget"].get("estimated_subtotal", d["budget"]["known_subtotal"]) for d in days_out), 2),
        "unknown_items": [item for d in days_out for item in d["budget"]["unknown_items"]],
        "lodging_nightly": hotel_summary.get("nightly_price") if hotel_summary else None,
        "lodging_nights": hotel_summary.get("nights") if hotel_summary else 0,
        "lodging_estimated_total": hotel_summary.get("estimated_total") if hotel_summary else None,
        "note": "按人估算；门票来自本次实时网页查询，未知价格未计入合计。",
    }
    placed_names = {s["name"] for day_r in state.route for s in day_r.get("spots", [])}
    candidate_spots = [
        {k: v for k, v in s.items()
         if k in ("name", "rating", "photo", "location", "open_time", "address")}
        for s in state.pois
        if s.get("name") and s["name"] not in placed_names
    ][:20]
    final_plan["candidate_spots"] = candidate_spots
    final_plan["knowledge_sources"] = list(state.rag_sources or [])
    selected_names = {s.get("name") for d in state.route for s in d.get("spots", [])}
    final_plan["selection_reasons"] = [r for r in state.selection_reasons if r.get("name") in selected_names]
    final_plan["poi_attributes"] = {p["name"]: p["planning_attributes"] for p in state.pois
                                    if p.get("name") in selected_names and p.get("planning_attributes")}

    history = state.history + ["finalize：已组装最终计划"]
    # 规划过程日志随 plan 一起落库，历史详情页回看时可还原完整规划过程
    final_plan["history"] = history
    return {
        "final_plan": final_plan,
        "history": history,
        "result_status": state.result_status,
        "warnings": list(state.warnings or []),
        "failure_reasons": list(state.failure_reasons or []),
        "score_info": dict(state.score_info or {}),
    }
