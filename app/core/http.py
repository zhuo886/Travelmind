"""HTTP 公共工具：共享连接池、代理选择、带重试的 GET、URL 脱敏。"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import urllib.parse
import weakref
from typing import Any

import httpx


USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) TripAgentBackend/0.1"
)
HTTP_PROXY_ENV_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
_SECRET_QUERY_KEYS = ("key", "api_key", "access_token", "token")

_CLIENT_LIMITS = httpx.Limits(max_connections=32, max_keepalive_connections=16)
_SYNC_CLIENT_LOCK = threading.Lock()
_SYNC_CLIENTS: dict[str, httpx.Client] = {}
_ASYNC_CLIENT_LOCK = threading.Lock()
_ASYNC_CLIENTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, httpx.AsyncClient]] = (
    weakref.WeakKeyDictionary()
)


def choose_http_proxy() -> str | None:
    """返回 httpx 可直接使用的 HTTP(S) 代理 URL，没有则返回 None。"""
    for key in HTTP_PROXY_ENV_KEYS:
        proxy = os.getenv(key, "").strip()
        if proxy.startswith(("http://", "https://")):
            return proxy
    return None


def get_shared_httpx_client(proxy: str | None = None) -> httpx.Client:
    """获取进程内按代理复用的线程安全 httpx.Client。"""
    key = proxy or ""
    with _SYNC_CLIENT_LOCK:
        client = _SYNC_CLIENTS.get(key)
        if client is None or getattr(client, "is_closed", False):
            client = httpx.Client(
                proxy=proxy,
                trust_env=False,
                limits=_CLIENT_LIMITS,
            )
            _SYNC_CLIENTS[key] = client
        return client


def get_shared_httpx_async_client(proxy: str | None = None) -> httpx.AsyncClient:
    """获取按 (running_loop, proxy) 隔离复用的 httpx.AsyncClient。

    若当前无运行中事件循环（或已关闭），返回非缓存的临时客户端以避免跨 loop 报错。
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return httpx.AsyncClient(proxy=proxy, trust_env=False, limits=_CLIENT_LIMITS)

    if loop.is_closed():
        return httpx.AsyncClient(proxy=proxy, trust_env=False, limits=_CLIENT_LIMITS)

    key = proxy or ""
    with _ASYNC_CLIENT_LOCK:
        loop_clients = _ASYNC_CLIENTS.get(loop)
        if loop_clients is None:
            loop_clients = {}
            _ASYNC_CLIENTS[loop] = loop_clients
        client = loop_clients.get(key)
        if client is None or getattr(client, "is_closed", False):
            client = httpx.AsyncClient(
                proxy=proxy,
                trust_env=False,
                limits=_CLIENT_LIMITS,
            )
            loop_clients[key] = client
        return client


def reset_shared_httpx_clients() -> None:
    """关闭并清理共享 httpx 客户端缓存（供测试隔离或生命周期清理使用）。"""
    with _SYNC_CLIENT_LOCK:
        clients = list(_SYNC_CLIENTS.values())
        _SYNC_CLIENTS.clear()
    for client in clients:
        try:
            client.close()
        except Exception:
            pass

    with _ASYNC_CLIENT_LOCK:
        _ASYNC_CLIENTS.clear()


def redact_url(url: str) -> str:
    """隐藏 URL 中的 key/token 等敏感查询参数，用于安全地打印日志。"""
    parsed = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    for secret_key in _SECRET_QUERY_KEYS:
        if secret_key in query:
            query[secret_key] = ["<redacted>"]
    redacted_query = urllib.parse.urlencode(query, doseq=True)
    return urllib.parse.urlunparse(parsed._replace(query=redacted_query))


def http_get_json(url: str, timeout: int | float = 15, *, attempts: int = 3) -> dict[str, Any]:
    """发起 GET 请求并解析 JSON，失败时退避重试。"""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
    }
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            client = get_shared_httpx_client(choose_http_proxy())
            response = client.get(url, headers=headers, timeout=timeout, follow_redirects=True)
            response.raise_for_status()
            charset = response.encoding or "utf-8"
            return json.loads(response.content.decode(charset, errors="replace"))
        except Exception as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"请求失败：{redact_url(url)}；原因：{last_error}")


def http_get_text(url: str, timeout: int | float = 8, retries: int = 2) -> str:
    """实时获取网页文本；不缓存，供票价官网查询使用。"""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.7",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
    }
    last_error: Exception | None = None
    total_attempts = max(1, retries)
    for attempt in range(total_attempts):
        try:
            client = get_shared_httpx_client(choose_http_proxy())
            response = client.get(url, headers=headers, timeout=timeout, follow_redirects=True)
            response.raise_for_status()
            charset = response.encoding or "utf-8"
            return response.content[:2_000_000].decode(charset, errors="replace")
        except Exception as exc:
            last_error = exc
            if attempt + 1 < total_attempts:
                time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"网页请求失败：{redact_url(url)}；原因：{last_error}")
