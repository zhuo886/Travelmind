"""确定性风险门控、快照判停与审核路由决策。"""

from __future__ import annotations

import re
from typing import Any

from app.core.risk_gate_metrics import record as record_risk_gate
from app.planning.constraints import effective_daily_limit, heat_violations
from app.planning.helpers import (
    _TIME_RANGE_RE,
    _money_value,
    canonical_poi_name,
    closed_weekdays,
    open_time_violations,
    unknown_spots,
    weekday_closure_violations,
)
from app.planning.schemas import TravelPlanState


def requires_indoor_only(state: TravelPlanState) -> bool:
    text = "\n".join(filter(None, [state.query, state.modification_notes]))
    return bool(re.search(r"(?:只|仅)(?:想|要)?(?:参观|安排|去|玩)?[^，。；\n]{0,12}室内", text))


def _clock_minutes(value: Any) -> int:
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value or ""))
    if not match:
        raise ValueError("invalid clock")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise ValueError("invalid clock")
    return hour * 60 + minute


def _time_window_contains(opening: str, start: int, end: int) -> bool:
    match = re.search(r"(\d{1,2}):?(\d{2})\s*[-~至]\s*(\d{1,2}):?(\d{2})", opening)
    if not match:
        return True
    open_min = int(match.group(1)) * 60 + int(match.group(2))
    close_min = int(match.group(3)) * 60 + int(match.group(4))
    if close_min <= open_min:
        close_min += 24 * 60
    return open_min <= start and end <= close_min


def explicit_modification_time_violation(state: TravelPlanState) -> bool:
    """Check supported explicit visit-time edits, not arbitrary natural language."""
    notes = state.modification_notes or (state.query if "必须" in (state.query or "") else "")
    if state.days != 1:
        return False
    if not any(word in notes for word in ("坚持", "必须", "改为")):
        return False
    window = re.search(r"(\d{1,2}:\d{2})\s*(?:至|到|[-~])\s*(\d{1,2}:\d{2})\s*(?:游览|参观|游玩)", notes)
    start_only = re.search(r"(?:游览改为|开始时间改为)\s*(\d{1,2}:\d{2})\s*(?:开始)?", notes)
    if not window and not start_only:
        return False

    def minutes(value):
        hour, minute = map(int, value.split(":"))
        return hour * 60 + minute if 0 <= hour < 24 and 0 <= minute < 60 else None

    required_start = minutes((window or start_only).group(1))
    required_end = minutes(window.group(2)) if window else None
    spots = [spot for day in state.route if isinstance(day, dict)
             for spot in (day.get("spots") or []) if isinstance(spot, dict)]
    if required_start is None or not spots:
        return True
    for index, spot in enumerate(spots):
        start = str(spot.get("start_time") or "")
        end = str(spot.get("end_time") or "")
        if not re.fullmatch(r"\d{1,2}:\d{2}", start) or not re.fullmatch(r"\d{1,2}:\d{2}", end):
            return True
        start_min, end_min = minutes(start), minutes(end)
        if start_min is None or end_min is None:
            return True
        if index == 0 and start_min != required_start:
            return True
        if window and (required_end is None or required_end <= required_start
                       or start_min < required_start or end_min > required_end):
            return True
    return False


def _main_meal_risk_flags(state: TravelPlanState) -> list[str]:
    """Deterministic checks for main-chain meal time-axis nodes."""
    if not state.meal_slots:
        return []
    flags: list[str] = []
    candidates = {str(item.get("name")): item for item in state.main_meal_candidates}
    seen: set[str] = set()
    for slot in state.meal_slots:
        name = str(slot.get("restaurant_name") or slot.get("name") or "").strip()
        if not name or name not in candidates:
            flags.append("meal_unknown_restaurant")
        if name and name in seen:
            flags.append("meal_duplicate_restaurant")
        seen.add(name)
        try:
            start = int(str(slot.get("start_time") or "").split(":")[0]) * 60 + int(str(slot.get("start_time") or "").split(":")[1])
            end = int(str(slot.get("end_time") or "").split(":")[0]) * 60 + int(str(slot.get("end_time") or "").split(":")[1])
        except (ValueError, IndexError):
            flags.append("meal_time_structure")
            continue
        if end <= start or end - start < state.meal_duration_min:
            flags.append("meal_time_structure")
        opening = str(candidates.get(name, {}).get("open_time") or "")
        if opening and not _time_window_contains(opening, start, end):
            flags.append("meal_opening_conflict")
        day_no = int(slot.get("day") or 0)
        for day in state.route:
            if int(day.get("day") or 0) != day_no:
                continue
            for spot in day.get("spots") or []:
                try:
                    ss = _clock_minutes(spot.get("start_time"))
                    ee = _clock_minutes(spot.get("end_time"))
                except ValueError:
                    continue
                if ss < end and start < ee:
                    flags.append("meal_overlap")
        # Apply an explicit per-meal budget only when the user actually gave
        # one; missing provider prices remain a visible degraded state rather
        # than being treated as a hard violation.
        budget_match = re.search(
            r"(?:人均|每餐|餐饮).{0,8}(?:(?:不超过|不高于|以内|预算(?:为)?)[^0-9]{0,3})?(\d+(?:\.\d+)?)\s*(?:元|块)?",
            "\n".join(filter(None, [state.query, state.modification_notes])),
        )
        if budget_match:
            budget_limit = float(budget_match.group(1))
            cost = _money_value(candidates.get(name, {}).get("cost"))
            if cost is not None and cost > budget_limit:
                flags.append("meal_budget_conflict")
        # If the provider returned cuisine/category metadata, use it as a
        # deterministic guard.  Do not reject a candidate merely because the
        # provider omitted tags; the LLM Reviewer handles that soft case.
        preference = (state.food_preference or "").strip()
        metadata = candidates.get(name, {})
        tags = " ".join(str(metadata.get(key) or "") for key in ("keytag", "type", "keywords", "category"))
        if preference and tags:
            requested = [token for token in re.split(r"[、,，/\s]+", preference) if len(token) >= 2]
            if requested and not any(token in tags for token in requested):
                flags.append("meal_preference_conflict")
    return sorted(set(flags))


def _route_risk_flags(state: TravelPlanState) -> list[str]:
    """Run cheap deterministic checks before paying for LLM review nodes."""
    flags: list[str] = []
    route = state.route or []
    # Treat provider/LLM-shaped output as hostile input.  A malformed route
    # must be escalated, never crash the gate or be silently treated as empty.
    malformed_shape = False
    normalized_route: list[dict[str, Any]] = []
    for day in route:
        if not isinstance(day, dict):
            malformed_shape = True
            continue
        raw_spots = day.get("spots") or []
        if not isinstance(raw_spots, list):
            malformed_shape = True
            raw_spots = []
        safe_spots = []
        for spot in raw_spots:
            if not isinstance(spot, dict):
                malformed_shape = True
                continue
            safe_spots.append(spot)
        normalized_route.append({**day, "spots": safe_spots})
    if malformed_shape:
        flags.append("route_structure")
    route = normalized_route
    spots = [spot for day in route for spot in (day.get("spots") or [])]
    names = [str(spot.get("name") or "").strip() for spot in spots]
    duplicates = sorted({name for name in names if name and names.count(name) > 1})
    if duplicates:
        flags.append("duplicate_poi")
    if unknown_spots(route, state.pois):
        flags.append("unknown_poi")

    periods = {"morning": 0, "afternoon": 1, "evening": 2}
    structural_risk = malformed_shape or (
        len(route) != state.days
        or [day.get("day") for day in route] != list(range(1, state.days + 1))
        or any(not day.get("spots") for day in route)
    )
    habit = state.habit_preference or ""
    late_start = "不喜欢早起" in habit or "睡到自然醒" in habit
    slow_pace = "慢节奏" in habit or "每天景点别太多" in habit
    habit_risk = False
    for day in route:
        day_spots = day.get("spots") or []
        if len(day_spots) > effective_daily_limit(state):
            structural_risk = True
        previous_period = -1
        previous_end = -1
        for spot in day_spots:
            period = periods.get(str(spot.get("period") or ""), -1)
            start_match = re.match(r"\s*(\d{1,2}):(\d{2})", str(spot.get("start_time") or ""))
            end_match = re.match(r"\s*(\d{1,2}):(\d{2})", str(spot.get("end_time") or ""))
            if period < previous_period or period < 0 or not start_match or not end_match:
                structural_risk = True
                continue
            start = int(start_match.group(1)) * 60 + int(start_match.group(2))
            end = int(end_match.group(1)) * 60 + int(end_match.group(2))
            if start < previous_end or end <= start:
                structural_risk = True
            previous_period, previous_end = period, max(previous_end, end)
        if late_start and day_spots:
            match = re.match(r"\s*(\d{1,2}):(\d{2})", str(day_spots[0].get("start_time") or ""))
            if not match or int(match.group(1)) * 60 + int(match.group(2)) < 10 * 60:
                habit_risk = True
        if slow_pace and len(day_spots) > 2:
            habit_risk = True
    if structural_risk and "route_structure" not in flags:
        flags.append("route_structure")
    if habit_risk:
        flags.append("habit_constraint")
    if open_time_violations(route, state.pois) or weekday_closure_violations(route, state.pois, state.travel_start_date):
        flags.append("opening_time_conflict")

    poi_by_name = {str(poi.get("name") or ""): poi for poi in state.pois}
    if any(
        name in poi_by_name and not str(poi_by_name[name].get("open_time") or poi_by_name[name].get("business_hours") or "").strip()
        for name in names
    ):
        flags.append("opening_time_unknown")

    bad_dates = {
        str(item.get("date")) for item in (state.weather_forecast or [])
        if item.get("is_bad")
    }
    if bad_dates:
        date_by_day = {
            index + 1: str(item.get("date"))
            for index, item in enumerate(state.weather_forecast or [])
        }
        indoor = {name: poi.get("indoor") for name, poi in poi_by_name.items()}
        outdoor_on_bad = [
            str(spot.get("name"))
            for day in route
            if date_by_day.get(day.get("day")) in bad_dates
            for spot in (day.get("spots") or [])
            if indoor.get(str(spot.get("name"))) is False
        ]
        if outdoor_on_bad:
            flags.append("weather_outdoor_conflict")

    if state.max_walking_km is not None:
        leg_map = {
            (int(leg.get("day") or 0), str(leg.get("from") or ""), str(leg.get("to") or "")): leg
            for leg in (state.route_distance_legs or [])
        }
        walking_risk = False
        for day in route:
            for prev, cur in zip(day.get("spots") or [], (day.get("spots") or [])[1:]):
                key = (int(day.get("day") or 0), str(prev.get("name") or ""), str(cur.get("name") or ""))
                leg = leg_map.get(key)
                if not leg or leg.get("mode") != "walk" or leg.get("distance_km") is None:
                    walking_risk = True
                elif float(leg["distance_km"]) > float(state.max_walking_km):
                    walking_risk = True
        if walking_risk:
            flags.append("walking_constraint")
    elif any(
        leg.get("distance_km") is not None and float(leg["distance_km"]) > 25
        for leg in (state.route_distance_legs or [])
    ):
        flags.append("long_road_leg")
    if state.modification_notes or state.route_modify_opinion:
        flags.append("user_modification")
    if explicit_modification_time_violation(state):
        flags.append("modification_time_unfulfilled")
    if requires_indoor_only(state):
        if any(poi_by_name.get(name, {}).get("indoor") is not True for name in names):
            flags.append("indoor_constraint")
        if not any(poi.get("indoor") is True for poi in state.pois):
            flags.append("candidate_pool_preference_conflict")
    # A non-overlapping itinerary can still leave too little time to travel.
    for day in route:
        for previous, current in zip(day.get("spots") or [], (day.get("spots") or [])[1:]):
            leg = next((item for item in state.route_distance_legs
                        if item.get("day") == day.get("day")
                        and item.get("from") == previous.get("name")
                        and item.get("to") == current.get("name")), None)
            if leg and leg.get("duration_min") is not None:
                try:
                    gap = _clock_minutes(current.get("start_time")) - _clock_minutes(previous.get("end_time"))
                    if gap < float(leg["duration_min"]):
                        flags.append("commute_time_conflict")
                except (ValueError, TypeError):
                    flags.append("route_structure")
    if heat_violations(state, route):
        flags.append("heat_exposure_or_unknown_indoor")
    flags.extend(_main_meal_risk_flags(state))
    return flags


_STRONG_PREFERENCE_RE = re.compile(
    r"不想|不要|不去|避免|排除|只去|仅|不要太赶|慢节奏|不早起|睡到自然醒|老人|老年|幼童|幼儿|带娃|婴儿|无障碍|轮椅"
)
_COMPLEX_OPENING_RULE_RE = re.compile(
    r"停止入园|停止入场|最晚入园|停止售票|停止检票|淡季|旺季|冬令|夏令|节假日|法定假日|预约|分时段|夜场|仅限|除夕|春节|工作日|周末"
)
_LLM_TIME_CHECK_FLAGS = frozenset({
    "opening_time_conflict",
    "meal_opening_conflict",
    "meal_time_structure",
    "meal_overlap",
})


def _needs_llm_time_check(state: TravelPlanState, flags: list[str] | set[str] | None = None) -> bool:
    """仅当存在确定性时间/餐饮冲突或规则无法覆盖的复杂开放文本时才升级 LLM time_check。"""
    active_flags = set(_route_risk_flags(state) if flags is None else flags)
    if _LLM_TIME_CHECK_FLAGS & active_flags:
        return True
    poi_by_name = {str(poi.get("name") or ""): poi for poi in (state.pois or [])}
    for day in state.route or []:
        if not isinstance(day, dict):
            continue
        for spot in day.get("spots") or []:
            if not isinstance(spot, dict):
                continue
            name = str(spot.get("name") or "").strip()
            if not name:
                continue
            canonical = name if name in poi_by_name else canonical_poi_name(name, state.pois or [])
            poi = poi_by_name.get(canonical or name, {})
            opening = "；".join(
                dict.fromkeys(
                    str(poi.get(key) or "").strip()
                    for key in ("open_time", "business_hours")
                    if str(poi.get(key) or "").strip()
                )
            )
            if not opening or opening == "未知":
                continue
            if _COMPLEX_OPENING_RULE_RE.search(opening):
                return True
            ranges = _TIME_RANGE_RE.findall(opening)
            if len(ranges) > 1:
                return True
            if re.search(r"周|星期|礼拜", opening):
                if "周一至周日" not in opening and "每天" not in opening and not closed_weekdays(opening):
                    return True
            if not ranges and "全天" not in opening and "24小时" not in opening:
                return True
    return False


def route_risk_gate_node(state: TravelPlanState, *, semantic_review: bool = True) -> dict[str, Any]:
    """Escalate only drafts with deterministic evidence of risk."""
    flags = _route_risk_flags(state)
    from app.planning.quality import time_slot_violations
    if time_slot_violations(state):
        flags.append("invalid_time_slot")
    review_prefixes = (
        "duplicate_poi", "unknown_poi", "weather_outdoor_conflict", "heat_exposure_or_unknown_indoor",
        "walking_constraint", "long_road_leg", "route_structure",
        "habit_constraint", "user_modification",
        "modification_time_unfulfilled",
        "indoor_constraint",
        "commute_time_conflict",
        "meal_unknown_restaurant", "meal_duplicate_restaurant", "meal_time_structure",
        "meal_opening_conflict", "meal_overlap", "meal_budget_conflict",
        "meal_preference_conflict",
        "candidate_pool_preference_conflict",
        "invalid_time_slot",
    )
    review_required = any(
        flag == prefix or flag.startswith(prefix + ":")
        for flag in flags for prefix in review_prefixes
    )
    pref_text = "\n".join(
        str(part)
        for part in (state.query, state.modification_notes, state.attraction_preference, state.habit_preference)
        if part
    )
    if semantic_review and _STRONG_PREFERENCE_RE.search(pref_text):
        flags.append("preference_review")
        review_required = True
    time_required = _needs_llm_time_check(state, flags)
    skipped = not review_required and not time_required
    update: dict[str, Any] = {
        "route_risk_flags": flags,
        "route_risk_score": len(flags),
        "review_required": review_required,
        "time_check_required": time_required,
        "review_skipped": skipped,
    }
    if not time_required:
        update["time_check_status"] = (
            "partial" if "opening_time_unknown" in flags else "ok"
        )
    if skipped:
        update.update({
            "approved": True,
            "need_modify_route": False,
            "time_check_done": True,
        })
    decision = "reviewer" if review_required else ("time_check" if time_required else "skip")
    record_risk_gate(decision, flags)
    return update


def record_route_snapshot_node(state: TravelPlanState) -> dict[str, Any]:
    """Record the current post-distance/review version before another hop."""
    from app.planning.quality import append_route_snapshot
    review = type("ReviewView", (), {
        "preference_match_level": state.reviewer_preference_match_level,
        "diversity_and_dining_level": state.reviewer_diversity_and_dining_level,
    })()
    return append_route_snapshot(state, review)


def _snapshot_limit_reached(state: TravelPlanState) -> bool:
    """Bound both recorded drafts and the existing terminal-error sentinel.

    Parsing failures set review_round to max_review_rounds + 1 without
    producing a new valid draft. Snapshot length alone must not reopen that
    terminal path and repeatedly invoke Planner on an empty route.
    """
    limit = int(state.max_review_rounds or 0) + 1
    return len(state.route_history or []) >= limit or (
        bool(state.route_history) and state.review_round >= limit
    )


def _latest_snapshot_is_clean(state: TravelPlanState) -> bool:
    # A direct/compatibility state can have ``approved=True`` before a
    # reviewer snapshot exists. It must still follow the normal post-check
    # path; early stop applies only to a recorded current snapshot.
    if not state.route_history:
        return False
    latest = (state.route_history or [])[-1] if state.route_history else {}
    return bool(
        not latest.get("l0_violations")
        and not latest.get("l1_violations")
        and latest.get("preference_match_level", state.reviewer_preference_match_level) in {"HIGH", "MEDIUM"}
        and latest.get("diversity_and_dining_level", state.reviewer_diversity_and_dining_level) in {"GOOD", "FAIR"}
    )


def _snapshot_no_progress(state: TravelPlanState) -> bool:
    """连续两轮路线与缺陷码完全相同：继续返工不会改变结果。"""
    history = sorted(
        (state.route_history or []), key=lambda item: int(item.get("iteration", 0))
    )
    if len(history) < 2:
        return False
    previous, latest = history[-2], history[-1]
    prev_route = (previous.get("plan") or {}).get("route")
    latest_route = (latest.get("plan") or {}).get("route")
    if prev_route != latest_route:
        return False

    def _codes(snapshot):
        return {
            item.get("code")
            for key in ("l0_violations", "l1_violations")
            for item in (snapshot.get(key) or [])
        }

    return _codes(previous) == _codes(latest)


def _has_deliverable_snapshot(state: TravelPlanState) -> bool:
    from app.planning.quality import NON_DELIVERABLE_L1_CODES
    for snapshot in (state.route_history or []):
        if not snapshot.get("l0_violations") and not any(
            item.get("code") in NON_DELIVERABLE_L1_CODES
            for item in (snapshot.get("l1_violations") or [])
        ):
            return True
    return False


def _deliver_or_time_check(state: TravelPlanState) -> str | list[str]:
    if not state.route:
        return "finalize"
    if (
        state.time_check_required
        and not state.time_check_done
        and state.time_check_round < state.max_time_check_rounds
    ):
        return "time_check"
    return ["meal_search", "spot_tips"]


def route_after_review(state: TravelPlanState) -> str | list[str]:
    """Recorded hard-clean, acceptable-enum drafts deliver or enter time_check; severe defects rework."""
    from app.planning.quality import terminal_infeasibility

    if terminal_infeasibility(state):
        return "finalize"
    if _snapshot_no_progress(state):
        return _deliver_or_time_check(state) if _has_deliverable_snapshot(state) else "finalize"
    if _snapshot_limit_reached(state) or _latest_snapshot_is_clean(state):
        return _deliver_or_time_check(state)
    if state.route_history:
        return "planner"
    if state.approved or state.review_round > state.max_review_rounds:
        return _deliver_or_time_check(state)
    return "planner"


def route_after_planner(state: TravelPlanState) -> str:
    """planner 输出的下一跳：

    - 已进入 time_check 阶段（time_check_done=True）：回 time_check 重新核查时间
    - 否则：进 reviewer 走主循环

    设计：time_check_done 是单向门——一旦置 True，planner 永远不再回 reviewer。
    """
    if state.time_check_done:
        return "time_check"
    return "reviewer"


def route_after_risk_gate(state: TravelPlanState) -> str | list[str]:
    """Route low-risk drafts directly; escalate flagged drafts selectively."""
    if state.time_check_done:
        return "time_check" if state.time_check_required else ["meal_search", "spot_tips"]
    if state.review_required:
        return "reviewer"
    if state.time_check_required:
        return "time_check"
    return ["meal_search", "spot_tips"]


def route_after_time_check(state: TravelPlanState) -> str | list[str]:
    """time_check 输出的下一跳：

    - 无违规 → ["meal_search", "spot_tips"]（时间合法）
    - 达 max_time_check_rounds 上限 → ["meal_search", "spot_tips"]
    - 有违规且未达上限 → planner 修正
    """
    from app.planning.quality import terminal_infeasibility

    if terminal_infeasibility(state) or not state.route:
        return "finalize"
    if _snapshot_no_progress(state):
        return ["meal_search", "spot_tips"] if _has_deliverable_snapshot(state) else "finalize"
    if state.time_check_round >= state.max_time_check_rounds or _snapshot_limit_reached(state):
        return ["meal_search", "spot_tips"]
    if state.time_violations:
        return "planner"
    if _latest_snapshot_is_clean(state):
        return ["meal_search", "spot_tips"]
    if state.review_round <= state.max_review_rounds:
        if any(str(flag).startswith("meal_") for flag in (state.route_risk_flags or [])):
            return "planner"
        if state.risk_gate_rechecked and state.review_required and any(
            flag not in {"opening_time_unknown", "opening_time_conflict"}
            for flag in (state.route_risk_flags or [])
        ):
            return "reviewer"
    return ["meal_search", "spot_tips"]
