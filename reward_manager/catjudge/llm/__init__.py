"""
catjudge.llm - LLM gateway utilities.

Two independent backend implementations:

- ``openai_compatible_utils``: request / parse / format helpers for the OpenAI-compatible
  gateway, which fronts several providers
- ``vllm_serve_api_utils``: the equivalent for a self-hosted vLLM serve backend

Their v2 request functions ``send_one_request_to_openai_compatible_v2`` /
``send_one_request_to_vllm_v2`` share the same return signature, so free_explore
dispatches on ``api_provider`` at runtime.
"""

from . import openai_compatible_utils
from . import vllm_serve_api_utils

__all__ = ["openai_compatible_utils", "vllm_serve_api_utils"]
