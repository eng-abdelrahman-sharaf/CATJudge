"""
Very thin dispatch layer: routes requests, message formatting, and usage parsing
by ``api_provider``.

The gateway backend and the self-hosted vLLM serve backend expose identical v2
signatures, so the if/else lives here instead of at every call site.
"""

from typing import Tuple

from ..llm.openai_compatible_utils import (
    send_one_request_to_openai_compatible_v2,
    parse_usage_to_cost_tokens,
    route_format_for_different_models,
)
from ..llm import vllm_serve_api_utils as _vllm_utils

SUPPORTED_API_PROVIDERS: Tuple[str, ...] = ("openai_compatible", "vllm")


def send_one_request_v2(
    api_provider,
    model,
    messages,
    *,
    tools=None,
    tool_choice="auto",
    vllm_base_url=None,
    **kwargs,
):
    """Route to the openai_compatible or vllm v2 request function.

    Both return the same shape:
        (response_content, tool_calls, usage, actual_requests_num, reasoning_content)
    """
    if api_provider == "openai_compatible":
        return send_one_request_to_openai_compatible_v2(
            model, messages, tools=tools, tool_choice=tool_choice, **kwargs
        )
    if api_provider == "vllm":
        vllm_kwargs = dict(kwargs)
        if vllm_base_url is not None:
            vllm_kwargs["base_url"] = vllm_base_url
        return _vllm_utils.send_one_request_to_vllm_v2(
            model, messages, tools=tools, tool_choice=tool_choice, **vllm_kwargs
        )
    raise ValueError(
        f"Unknown api_provider: {api_provider!r}, expected one of {SUPPORTED_API_PROVIDERS}"
    )


def route_format_v2(api_provider, model, messages, reasoning_content=None):
    """Route message post-processing by api_provider. The vllm side is a no-op stub."""
    if api_provider == "vllm":
        return _vllm_utils.route_format_for_different_models(
            model=model, messages=messages, reasoning_content=reasoning_content
        )
    return route_format_for_different_models(
        model=model, messages=messages, reasoning_content=reasoning_content
    )


def parse_usage_v2(api_provider, usage):
    """Parse usage by api_provider. Both backends return the same key set."""
    if api_provider == "vllm":
        return _vllm_utils.parse_usage_to_cost_tokens(usage)
    return parse_usage_to_cost_tokens(usage)
