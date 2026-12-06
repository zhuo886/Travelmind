"""基于本次高德 POI 查询的连锁酒店推荐；不保存或伪造房价。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import re
from typing import Any

from app.core.cache import HOTEL_TTL, get_cached_or_local, hotel_cache_key, set_cached_and_local
from app.providers.amap.poi import poi_to_spot, search_city_pois


CHAIN_KEYWORDS = ("全季", "汉庭", "如家", "7天", "锦江之星", "亚朵")
HOTEL_SEARCH_KEYWORDS = ("全季酒店", "汉庭酒店", "如家酒店", "7天酒店", "亚朵酒店")
HOTEL_TYPES = "住宿服务"


def _price(value: Any) -> float | None:
    match = re.search(r"\d+(?:\.\d+)?", str(value or ""))
    return float(match.group()) if match else None


def recommend_chain_hotel(city: str, api_key: str) -> dict[str, Any] | None:
    """查询本次高德结果并按可见价格优先、连锁品牌次之排序。"""
    cache_key = hotel_cache_key(city)
    cached = get_cached_or_local(cache_key)
    if cached is not None:
        return dict(cached)

    def _search_keyword(keyword: str) -> list[dict[str, Any]]:
        try:
            return search_city_pois(city, api_key, keywords=keyword, types=HOTEL_TYPES, offset=8)
        except RuntimeError:
            return []

    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    with ThreadPoolExecutor(max_workers=len(HOTEL_SEARCH_KEYWORDS)) as executor:
        batches = list(executor.map(_search_keyword, HOTEL_SEARCH_KEYWORDS))

    for raw_pois in batches:
        for raw in raw_pois:
            item = poi_to_spot(raw)
            if not item or not item.get("name") or item["name"] in seen:
                continue
            if not any(chain in str(item["name"]) for chain in CHAIN_KEYWORDS):
                continue
            seen.add(item["name"])
            item["nightly_price"] = _price(item.get("cost"))
            candidates.append(item)

    if not candidates:
        return None
    # 有本次高德价格的候选始终排在前面；同价时保持更常见的全季/汉庭优先。
    brand_rank = {"全季": 0, "汉庭": 1, "如家": 2, "7天": 3, "锦江之星": 4, "亚朵": 5}
    def rank(item: dict[str, Any]) -> tuple[float, int, str]:
        price = item.get("nightly_price")
        brand = min((value for key, value in brand_rank.items() if key in str(item.get("name"))), default=99)
        return (float(price) if price is not None else float("inf"), brand, str(item.get("name")))
    best = min(candidates, key=rank)
    set_cached_and_local(cache_key, best, HOTEL_TTL)
    return best
