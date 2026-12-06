"""统一 LLM 工厂：支持 OpenAI、Grok、DeepSeek 和豆包。"""

from __future__ import annotations

import os
from typing import Any, TypeVar, Literal

from pydantic import BaseModel

from app.core.env import load_local_env


SchemaT = TypeVar("SchemaT", bound=BaseModel)
LLMProvider = Literal["openai", "grok", "deepseek", "doubao"]

DEFAULT_PROVIDER = "deepseek"

_LIGHT_OPENAI_TASK_TYPES = frozenset({
    "intent",
    "intent_extract",
    "query_rewrite",
    "candidate_react",
    "spot_tips",
    "meal_recommend",
    "profile_extract",
    "memory_extract",
})


def resolve_llm_provider() -> LLMProvider:
    """从环境变量解析 LLM 提供商，默认为 DeepSeek。"""
    load_local_env()
    provider = (os.getenv("LLM_PROVIDER") or os.getenv("AI_PROVIDER") or DEFAULT_PROVIDER).strip().lower()
    if provider == "openai-proxy":
        provider = "openai"
    if provider not in ("openai", "grok", "deepseek", "doubao"):
        raise ValueError(f"未知的 LLM 提供商：{provider}，支持：openai, grok, deepseek, doubao")
    return provider  # type: ignore


def build_chat_llm(*, model: str | None = None, temperature: float = 0) -> Any:
    """创建 Chat 客户端（自动选择提供商）。"""
    provider = resolve_llm_provider()
    if provider == "openai":
        from app.llm.openai import build_chat_openai
        return build_chat_openai(model=model, temperature=temperature)
    elif provider == "grok":
        from app.llm.grok import build_chat_grok
        return build_chat_grok(model=model, temperature=temperature)
    elif provider == "deepseek":
        from app.llm.deepseek import build_chat_deepseek
        return build_chat_deepseek(model=model, temperature=temperature)
    elif provider == "doubao":
        from app.llm.doubao import build_chat_doubao
        return build_chat_doubao(model=model, temperature=temperature)


def build_structured_llm(
    schema: type[SchemaT],
    *,
    model: str | None = None,
    temperature: float = 0,
    task_type: str | None = None,
    estimated_input_tokens: int = 0,
    thinking: bool | None = None,
) -> Any:
    """创建结构化输出客户端，并按任务类型执行可选模型路由。

    ``thinking`` 仅对 OpenAI 兼容中转生效：显式 True/False 优先于环境变量，
    用于“只有 planner 开思考链、其它节点关闭”的折中配置。
    """
    provider = resolve_llm_provider()
    if task_type:
        from app.llm.router import route_model

        model = route_model(
            task_type,
            estimated_input_tokens=estimated_input_tokens,
            primary_model=model,
        ).model
    if provider == "openai":
        if (
            thinking is None
            and not (os.getenv("OPENAI_THINKING") or "").strip()
            and (task_type or "").strip().lower() in _LIGHT_OPENAI_TASK_TYPES
        ):
            thinking = False
        from app.llm.openai import build_structured_openai
        return build_structured_openai(
            schema, model=model, temperature=temperature, thinking=thinking
        )
    elif provider == "grok":
        from app.llm.grok import build_structured_grok
        return build_structured_grok(schema, model=model, temperature=temperature)
    elif provider == "deepseek":
        from app.llm.deepseek import build_structured_deepseek
        return build_structured_deepseek(schema, model=model, temperature=temperature)
    elif provider == "doubao":
        from app.llm.doubao import build_structured_doubao
        return build_structured_doubao(schema, model=model, temperature=temperature)
