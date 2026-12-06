"""住宿锚点（每天行程起点）与首站对齐工具。"""

from __future__ import annotations

import sys
from typing import Any

from app.planning.helpers import amap_key, haversine_km
from app.planning.schemas import TravelPlanState
from app.providers.hotels import recommend_chain_hotel

ANCHOR_DEPARTURE_TIME = "08:30"
ANCHOR_MAX_SHIFT_MIN = 90

_ORIG_AMAP_KEY = amap_key
_ORIG_RECOMMEND_CHAIN_HOTEL = recommend_chain_hotel


def _resolve_nodes_dep(name: str, local_val: Any, orig_val: Any) -> Any:
    """优先解析 app.planning.nodes 上被 monkeypatch 替换的依赖，否则使用本地引用。"""
    nodes_mod = sys.modules.get("app.planning.nodes")
    if nodes_mod is not None and hasattr(nodes_mod, name):
        nodes_val = getattr(nodes_mod, name)
        if nodes_val is not orig_val:
            return nodes_val
    return local_val


def _hhmm_to_minutes(value: Any) -> int | None:
    text = str(value or "").strip()
    if len(text) < 5 or ":" not in text:
        return None
    try:
        hour, minute = text[:5].split(":")
        total = int(hour) * 60 + int(minute)
    except (TypeError, ValueError):
        return None
    return total if 0 <= total < 24 * 60 else None


def _minutes_to_hhmm(total: int) -> str:
    total = max(0, min(total, 23 * 60 + 59))
    return f"{total // 60:02d}:{total % 60:02d}"


def estimate_anchor_commute_minutes(origin: dict | None, target: dict | None) -> int | None:
    """住宿锚点 → 首站的粗估通勤时间（直线距离折算，只用于排时兜底）。"""
    if not origin or not target:
        return None
    try:
        km = haversine_km(origin, target)
    except Exception:  # noqa: BLE001 - 缺坐标时不阻塞规划
        return None
    if km is None:
        return None
    # 直线距离 × 1.25 近似道路距离，避免把通勤估得太乐观
    km = float(km) * 1.25
    if km <= 1.2:
        return max(3, round(km / 4.5 * 60))
    if km <= 12:
        return max(18, round(km / 22 * 60 + 12))
    return max(25, round(km / 28 * 60 + 5))


def resolve_hotel_summary(state: TravelPlanState) -> dict[str, Any] | None:
    """本次行程的住宿锚点；planner 首次获取后缓存在 state 上，finalize 直接复用。"""
    if state.hotel_summary:
        return state.hotel_summary
    destination = state.destination
    if not destination:
        return None
    key_fn = _resolve_nodes_dep("amap_key", amap_key, _ORIG_AMAP_KEY)
    hotel_fn = _resolve_nodes_dep(
        "recommend_chain_hotel", recommend_chain_hotel, _ORIG_RECOMMEND_CHAIN_HOTEL
    )
    try:
        api_key = key_fn()
    except Exception:  # noqa: BLE001
        return None
    hotel = hotel_fn(destination, api_key)
    if not hotel:
        return None
    nights = max(1, (state.days or 1) - 1)
    nightly_price = hotel.get("nightly_price")
    return {
        "name": hotel.get("name"), "location": hotel.get("location"),
        "address": hotel.get("address"), "tel": hotel.get("tel"),
        "rating": hotel.get("rating"), "nightly_price": nightly_price,
        "nights": nights,
        "estimated_total": round(float(nightly_price) * nights, 2) if nightly_price is not None else None,
        "price_source": "本次高德酒店查询" if nightly_price is not None else "本次高德酒店查询未返回价格",
        "note": "按连锁酒店候选中本次可见价格优先推荐；房价会随日期、房型和入住人数变化，请在预订页复核。",
        "anchor_source": "recommended",
    }


def anchor_prompt_block(hotel: dict[str, Any] | None) -> str:
    """给 Planner 的住宿锚点说明：每天从该点出发，首站时间要含通勤。"""
    if not hotel or not hotel.get("name"):
        return ""
    location = hotel.get("location") or {}
    return (
        "\n\n【住宿锚点（每天的行程起点，本次为系统推荐参考酒店）】\n"
        f"{hotel.get('name')}（{hotel.get('address') or '地址未提供'}）\n"
        f"坐标：lng={location.get('lng')} lat={location.get('lat')}\n"
        f"规则：每天第一站的 start_time 必须 ≥ {ANCHOR_DEPARTURE_TIME} + 从该锚点到首站的通勤时间"
        "（≤1.2km 步行、≤12km 公共交通、更远打车）；跨区时先算通勤再定首站时间。\n"
        "不要在 days.spots 里包含酒店本身，时间轴首部的住宿条目由系统自动插入。"
    )


def align_day_starts_to_anchor(
    route: list[dict[str, Any]],
    pois: list[dict[str, Any]],
    hotel_location: dict | None,
    *,
    departure: str = ANCHOR_DEPARTURE_TIME,
    max_shift_min: int = ANCHOR_MAX_SHIFT_MIN,
) -> int:
    """把每天首站（及同日其它景点）整体后移，使“出发 + 通勤”不晚于首站开始。

    只处理排时偏乐观（首站早于可达时间）且偏差在 max_shift_min 以内的天；
    偏差过大说明当天需要重排而不是平移，交给 Reviewer / time_check 处理。
    返回被调整的天数。
    """
    if not hotel_location:
        return 0
    base = _hhmm_to_minutes(departure)
    if base is None:
        return 0
    poi_map = {p.get("name"): p for p in (pois or []) if p.get("name")}
    shifted_days = 0
    for day in route or []:
        spots = day.get("spots") or []
        if not spots:
            continue
        first = min(spots, key=lambda s: _hhmm_to_minutes(s.get("start_time")) or 24 * 60)
        start = _hhmm_to_minutes(first.get("start_time"))
        if start is None:
            continue
        first_location = (poi_map.get(first.get("name")) or {}).get("location")
        commute = estimate_anchor_commute_minutes(hotel_location, first_location) or 0
        deficit = (base + commute) - start
        if deficit <= 0 or deficit > max_shift_min:
            continue
        for spot in spots:
            start_min = _hhmm_to_minutes(spot.get("start_time"))
            end_min = _hhmm_to_minutes(spot.get("end_time"))
            if start_min is not None:
                spot["start_time"] = _minutes_to_hhmm(start_min + deficit)
            if end_min is not None:
                spot["end_time"] = _minutes_to_hhmm(end_min + deficit)
        shifted_days += 1
    return shifted_days
