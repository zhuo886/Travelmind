"""缓存层：Redis 缓存与进程内线程安全 LRU+TTL 本地缓存。"""

from __future__ import annotations

from collections import OrderedDict
import copy
from datetime import date, datetime
import json
import logging
import os
from threading import Lock
import time
from typing import Any

logger = logging.getLogger(__name__)

# 只读计数器：用于判断缓存是否真的在起作用，不参与任何缓存决策。
_counters: dict[str, int] = {"hit": 0, "miss": 0, "disabled": 0, "error": 0}
_counter_lock = Lock()


def _count(result: str) -> None:
    with _counter_lock:
        _counters[result] = _counters.get(result, 0) + 1


def cache_snapshot() -> dict[str, int]:
    with _counter_lock:
        return dict(_counters)


def reset_cache_counters() -> None:
    with _counter_lock:
        for name in _counters:
            _counters[name] = 0


# 全局 Redis 客户端（延迟初始化）
_redis_client = None
_redis_init_attempted = False


def _get_redis():
    """获取 Redis 客户端，使用连接池复用连接。Redis 不可用时返回 None。"""
    global _redis_client, _redis_init_attempted
    if _redis_init_attempted:
        return _redis_client
    _redis_init_attempted = True

    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        logger.info("未配置 REDIS_URL，缓存功能已禁用")
        return None

    try:
        import redis
        _redis_client = redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=1,
            retry_on_timeout=False,
        )
        # 测试连接
        _redis_client.ping()
        logger.info("Redis 缓存已连接：%s", redis_url.split("@")[-1] if "@" in redis_url else redis_url)
    except Exception as exc:
        logger.warning("Redis 连接失败，缓存功能已禁用：%s", exc)
        _redis_client = None

    return _redis_client


def get_cached(key: str) -> Any | None:
    """从缓存获取数据。Redis 不可用或未命中时返回 None。"""
    r = _get_redis()
    if r is None:
        _count("disabled")
        return None
    try:
        raw = r.get(key)
        if raw is not None:
            _count("hit")
            return json.loads(raw)
        _count("miss")
    except Exception as exc:
        _count("error")
        logger.debug("缓存读取失败 [%s]：%s", key, exc)
    return None


def set_cached(key: str, value: Any, ttl_seconds: int) -> None:
    """写入缓存。Redis 不可用时静默跳过。"""
    r = _get_redis()
    if r is None:
        return
    try:
        r.setex(key, ttl_seconds, json.dumps(value, ensure_ascii=False))
    except Exception as exc:
        logger.debug("缓存写入失败 [%s]：%s", key, exc)


def prometheus_lines() -> list[str]:
    """Cache outcome counters, so "缓存有没有用" 可被查询而不只靠推测。"""
    data = cache_snapshot()
    lines = [
        "# HELP travelmind_cache_hits_total Cache lookups by outcome.",
        "# TYPE travelmind_cache_hits_total counter",
    ]
    for outcome in ("hit", "miss", "disabled", "error"):
        lines.append(f'travelmind_cache_hits_total{{result="{outcome}"}} {data.get(outcome, 0)}')
    return lines


def redis_status() -> dict[str, str]:
    """Return a non-throwing readiness status for operators."""
    client = _get_redis()
    if client is None:
        return {"status": "disabled", "detail": "REDIS_URL is not configured or Redis is unavailable"}
    try:
        client.ping()
        return {"status": "ok", "detail": "connected"}
    except Exception as exc:  # noqa: BLE001
        return {"status": "degraded", "detail": str(exc)}


# ─── 进程内 LRU+TTL 本地缓存 ───────────────────────────────────

MAX_LOCAL_CACHE_ENTRIES = 1024
_local_cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()
_local_cache_lock = Lock()


def get_local_cached(key: str) -> Any | None:
    """从进程内 LRU+TTL 本地缓存读取数据，过期或未命中返回 None。"""
    now = time.monotonic()
    with _local_cache_lock:
        entry = _local_cache.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if now >= expires_at:
            _local_cache.pop(key, None)
            return None
        _local_cache.move_to_end(key)
    return copy.deepcopy(value)


def set_local_cached(key: str, value: Any, ttl_seconds: int) -> None:
    """写入进程内 LRU+TTL 本地缓存；ttl_seconds <= 0 时跳过。"""
    if ttl_seconds <= 0:
        return
    expires_at = time.monotonic() + ttl_seconds
    stored = copy.deepcopy(value)
    with _local_cache_lock:
        if key in _local_cache:
            _local_cache[key] = (expires_at, stored)
            _local_cache.move_to_end(key)
        else:
            while len(_local_cache) >= MAX_LOCAL_CACHE_ENTRIES:
                _local_cache.popitem(last=False)
            _local_cache[key] = (expires_at, stored)


def clear_local_cache() -> None:
    """清空进程内本地缓存（用于单元测试隔离）。"""
    with _local_cache_lock:
        _local_cache.clear()


def get_cached_or_local(key: str) -> Any | None:
    """优先查 Redis（若可用），未命中或 Redis 未配置时回退查本地缓存。"""
    if _get_redis() is not None:
        cached = get_cached(key)
        if cached is not None:
            return cached
    return get_local_cached(key)


def set_cached_and_local(key: str, value: Any, ttl_seconds: int) -> None:
    """同时写入本地缓存与 Redis（ttl_seconds <= 0 时跳过）。"""
    if ttl_seconds <= 0:
        return
    set_local_cached(key, value, ttl_seconds)
    set_cached(key, value, ttl_seconds)


# ─── 缓存键命名工具 ──────────────────────────────────────────

def weather_cache_key(city: str) -> str:
    """天气预报缓存键。格式：tripagent:weather:{city}"""
    return f"tripagent:weather:{city}"


def poi_cache_key(city: str, keyword: str) -> str:
    """POI 搜索缓存键。格式：tripagent:poi:{city}:{keyword}"""
    return f"tripagent:poi:{city}:{keyword}"


def ticket_cache_key(name: str, visit_date: Any = None) -> str:
    """门票实时价格缓存键。规范化景点空白与参观日期格式。"""
    normalized_name = "".join(str(name or "").split())
    if isinstance(visit_date, datetime):
        normalized_date = visit_date.date().isoformat()
    elif isinstance(visit_date, date):
        normalized_date = visit_date.isoformat()
    else:
        normalized_date = str(visit_date or "").strip()
    return f"tripagent:ticket:{normalized_name}:{normalized_date}"


def hotel_cache_key(city: str) -> str:
    """城市连锁酒店推荐缓存键。格式：tripagent:hotel:{city}"""
    return f"tripagent:hotel:{str(city or '').strip()}"


# ─── TTL 常量 ──────────────────────────────────────────────────

WEATHER_TTL = 4 * 3600    # 天气缓存 4 小时
POI_TTL = 12 * 3600       # POI 缓存 12 小时
TICKET_TTL = 6 * 3600     # 门票缓存 6 小时
HOTEL_TTL = 12 * 3600     # 酒店缓存 12 小时
