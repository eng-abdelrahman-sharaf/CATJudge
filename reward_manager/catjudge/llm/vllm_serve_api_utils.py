"""
vLLM Serve API helpers
======================
Client utilities for an LLM inference service deployed with ``vllm serve``, which
exposes an OpenAI-compatible API.

The base URL comes from CATJUDGE_VLLM_BASE_URL and defaults to http://localhost:8000.

Endpoints: ``GET /v1/models``, ``POST /v1/chat/completions`` (what we mostly use),
``POST /v1/completions``, ``GET /health``.

Request notes (POST /v1/chat/completions)
-----------------------------------------
``model`` and ``messages`` are required; ``content`` is either a string or a
multimodal list such as ``[{"type": "text", ...}, {"type": "image_url", ...}]``.
Beyond the standard OpenAI sampling / tool / response_format fields, vLLM adds
``top_k``, ``min_p``, ``repetition_penalty``, ``best_of``, ``stop_token_ids``,
``guided_json``, ``guided_regex`` and ``guided_choice``. Prefer
``max_completion_tokens``; ``max_tokens`` is deprecated upstream but still accepted
(and is what the helpers below send). See upstream vLLM docs for the full list.

Response notes
--------------
Non-streaming replies follow the OpenAI ``chat.completion`` shape. Fields that
matter here:
    - ``choices[i].message.content`` may be null on a pure tool call
    - ``choices[i].message.reasoning_content`` appears only on reasoning models
    - ``finish_reason`` is "stop" | "length" | "tool_calls"
    - ``usage`` carries prompt_tokens / completion_tokens / total_tokens and an
      optional prompt_tokens_details
vLLM also adds non-OpenAI extras (``stop_reason``, ``token_ids``,
``prompt_logprobs``, ``prompt_token_ids``, ``kv_transfer_params``).

With ``stream=true`` the reply is SSE: each line is ``data: `` plus a
``chat.completion.chunk`` JSON object whose ``choices[i].delta`` holds the
increment (``role`` only in the first chunk), terminated by ``data: [DONE]``.

``POST /v1/completions`` mirrors this as ``text_completion``, with generated text in
``choices[i].text`` instead of a message object.
"""

import json
import os
import requests
from time import sleep
from typing import List, Optional, Union, Dict, Any
import base64

import logging

logger = logging.getLogger(__name__)

# Default vLLM service address; override with CATJUDGE_VLLM_BASE_URL.
DEFAULT_VLLM_BASE_URL = os.environ.get("CATJUDGE_VLLM_BASE_URL", "http://localhost:8000")


def get_available_models(base_url: str = DEFAULT_VLLM_BASE_URL, timeout: int = 10) -> List[str]:
    """Query the models available on the vLLM service.

    Args:
        base_url: vLLM service address
        timeout: request timeout in seconds

    Returns:
        List of model names
    """
    url = f"{base_url}/v1/models"
    response = requests.get(url, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    return [m["id"] for m in data.get("data", [])]


def check_health(base_url: str = DEFAULT_VLLM_BASE_URL, timeout: int = 5) -> bool:
    """Check whether the vLLM service is healthy.

    Args:
        base_url: vLLM service address
        timeout: request timeout in seconds

    Returns:
        True if the service is healthy
    """
    try:
        response = requests.get(f"{base_url}/health", timeout=timeout)
        return response.status_code == 200
    except Exception:
        return False


def encode_image(image_path: str) -> str:
    """Encode an image file as a base64 string."""
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")


def format_message(user_prompt: str, image_path: str = None, history: List[Dict] = None) -> List[Dict]:
    """Build a messages list.

    Args:
        user_prompt: user input text
        image_path: optional image path, inlined as base64
        history: optional prior conversation messages

    Returns:
        The assembled messages list
    """
    return_message = [
        {
            "role": "user",
            "content": [{
                "type": "text",
                "text": user_prompt
            }]
        }
    ]
    if image_path is not None:
        try:
            base64_image = encode_image(image_path)
        except Exception:
            print(f"image_path does not exist: {image_path}")
            base64_image = None
        if base64_image:
            return_message[0]["content"].append({
                "type": "image_url",
                "image_url": {
                    "detail": "auto",
                    "url": f"data:image/png;base64,{base64_image}"
                }
            })
    if history is not None:
        return_message = history + return_message
    return return_message


def send_one_request_to_vllm(
    model: str,
    messages: List[Dict],
    base_url: str = DEFAULT_VLLM_BASE_URL,
    temperature: float = 1.0,
    max_tokens: int = 16384,
    top_p: float = None,
    top_k: int = None,
    n: int = 1,
    stop: Union[str, List[str]] = None,
    seed: int = None,
    frequency_penalty: float = 0.0,
    presence_penalty: float = 0.0,
    repetition_penalty: float = None,
    response_format: Dict = None,
    tools: List[Dict] = None,
    tool_choice: str = "auto",
    error_query_save_path: str = None,
    **kwargs,
) -> tuple:
    """Send a single non-streaming Chat Completion request to vLLM, with auto retry.

    Modelled on openai_compatible_utils.send_one_request_to_openai_compatible: retries on
    timeout, on empty replies and on 503/429, and saves failing queries.

    Args:
        model: model name or path
        messages: conversation messages
        base_url: vLLM service address
        temperature: sampling temperature
        max_tokens: maximum tokens to generate
        top_p: nucleus sampling threshold
        top_k: top-k sampling (vLLM extension)
        n: number of replies to generate
        stop: stop words
        seed: random seed
        frequency_penalty: frequency penalty
        presence_penalty: presence penalty
        repetition_penalty: repetition penalty (vLLM extension)
        response_format: output format constraint
        tools: tool/function definitions
        tool_choice: tool invocation policy
        error_query_save_path: path of the jsonl file collecting failed queries
        **kwargs: any other vLLM-supported parameter, passed straight into the body

    Returns:
        (response_content, tool_calls, prompt_tokens, completion_tokens, actual_requests_num)
        - response_content: str, the model's text reply
        - tool_calls: list | None, tool invocations
        - prompt_tokens: int, input tokens
        - completion_tokens: int, output tokens
        - actual_requests_num: int, how many requests were actually sent

    Raises:
        Exception: when retries are exhausted
    """
    initial_sleep_time = 5
    initial_timeout_time = 240

    sleep_time = initial_sleep_time
    timeout_time = initial_timeout_time

    wait_cnt = 0
    none_cnt = 0
    timeout_cnt = 0

    error_503_limit = 2
    error_429_limit = 5
    none_limit = 5
    timeout_limit = 5
    wait_limit = 15

    parse_error = 0

    actual_requests_num = 0

    url = f"{base_url}/v1/chat/completions"
    headers = {
        "Content-Type": "application/json",
    }

    json_data = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "n": n,
        "frequency_penalty": frequency_penalty,
        "presence_penalty": presence_penalty,
        "stream": False,
    }

    # Optional parameters: only include them when not None.
    if top_p is not None:
        json_data["top_p"] = top_p
    if top_k is not None:
        json_data["top_k"] = top_k
    if stop is not None:
        json_data["stop"] = stop
    if seed is not None:
        json_data["seed"] = seed
    if repetition_penalty is not None:
        json_data["repetition_penalty"] = repetition_penalty
    if response_format is not None:
        json_data["response_format"] = response_format
    if tools is not None:
        json_data["tools"] = tools
        json_data["tool_choice"] = tool_choice

    # Pass through any extra vLLM-specific parameters.
    json_data.update(kwargs)

    while True:
        if none_cnt != 0:
            print("Received NONE response...")
        if none_cnt >= none_limit or timeout_cnt >= timeout_limit:
            break

        try:
            actual_requests_num += 1
            raw_response = requests.post(
                url,
                headers=headers,
                json=json_data,
                timeout=timeout_time
            )
        except Exception:
            timeout_cnt += 1
            print(f"Time out...sleep for {sleep_time}s")
            sleep(sleep_time)
            timeout_time += 120
            continue

        if raw_response is None:
            none_cnt += 1
            continue

        if raw_response.status_code == 200:
            wait_cnt = 0
            timeout_cnt = 0

            sleep_time = initial_sleep_time
            timeout_time = initial_timeout_time

            try:
                response = json.loads(raw_response.text)
                choice = response["choices"][0]
                if "content" in choice["message"] and choice["message"]["content"] is not None:
                    response_content = choice["message"]["content"]
                else:
                    response_content = ""

                if tools and choice["message"].get("tool_calls"):
                    tool_calls = choice["message"]["tool_calls"]
                else:
                    tool_calls = None

                usage = response["usage"]
                prompt_tokens = usage["prompt_tokens"]
                if "total_token" in usage:
                    completion_tokens = usage["total_token"] - usage["prompt_tokens"]
                else:
                    completion_tokens = usage["completion_tokens"]

            except Exception as e:
                print(f"Response parsing error: {e}")
                parse_error = 1
                break

            if response_content.strip() != "" or tool_calls is not None:
                none_cnt = 0
                break
            else:
                none_cnt += 1
        else:
            print(f"Error: {raw_response.status_code}")
            try:
                error_detail = raw_response.json()
                print(f"Error detail: {error_detail}")
            except Exception:
                print(f"Response text: {raw_response.text[:500]}")

            print(f"Wait for {sleep_time} s...")
            if (wait_cnt >= error_503_limit and raw_response.status_code == 503) or wait_cnt >= wait_limit:
                if wait_cnt >= wait_limit:
                    print("Max retry limit reached, exit")
                else:
                    print("Poison Pill, exit")
                break
            elif wait_cnt >= error_429_limit and raw_response.status_code == 429:
                sleep_time += 10
                wait_cnt += 1
                sleep(sleep_time)
            else:
                wait_cnt += 1

    if wait_cnt != 0 or none_cnt != 0 or timeout_cnt != 0 or parse_error != 0:
        error_list = []
        if wait_cnt >= error_503_limit and wait_cnt < wait_limit:
            error_list.append("Poison Pill")
        elif wait_cnt >= wait_limit:
            error_list.append("Max Retry")

        if none_cnt >= none_limit:
            error_list.append("None Response")

        if timeout_cnt >= timeout_limit:
            error_list.append("Timeout")

        if parse_error != 0:
            error_list.append("Parsing Error")

        print(error_list)
        if error_query_save_path is not None:
            save_message = ""
            for message in messages:
                if message["role"] == "user":
                    if isinstance(message["content"], list):
                        save_message = message["content"][0]["text"]
                    else:
                        save_message = message["content"]
                    break
            with open(error_query_save_path, "a") as f:
                json_str = json.dumps(
                    {"error": error_list, "query": save_message}, ensure_ascii=False
                ) + "\n"
                f.write(json_str)
        raise Exception(f"vLLM Request Failed: {error_list}")

    return response_content, tool_calls, prompt_tokens, completion_tokens, actual_requests_num


def send_one_request_to_vllm_v2(
    model: str,
    messages: List[Dict],
    base_url: str = DEFAULT_VLLM_BASE_URL,
    temperature: float = 1.0,
    max_tokens: int = 16384,
    top_p: float = None,
    top_k: int = None,
    n: int = 1,
    stop: Union[str, List[str]] = None,
    seed: int = None,
    frequency_penalty: float = 0.0,
    presence_penalty: float = 0.0,
    repetition_penalty: float = None,
    response_format: Dict = None,
    tools: List[Dict] = None,
    tool_choice: str = "auto",
    error_query_save_path: str = None,
    **kwargs,
) -> tuple:
    """v2: return the raw usage dict for the caller to parse, plus reasoning_content.

    Only the return value differs from v1:
        v1: (response_content, tool_calls, prompt_tokens, completion_tokens, actual_requests_num)
        v2: (response_content, tool_calls, usage_dict, actual_requests_num, reasoning_content)

    usage_dict is vLLM's response["usage"] verbatim: prompt_tokens, completion_tokens,
    total_tokens and an optional prompt_tokens_details.

    reasoning_content mainly serves thinking-capable models: reasoning models served by
    vLLM (DeepSeek-R1, QwQ, ...) return it on the message, and the caller may pass it
    through to the next assistant message across multi-turn tool calls. Non-thinking
    models yield "" for forward compatibility.

    Retry and error handling are identical to v1.

    Args:
        model: model name or path
        messages: conversation messages
        base_url: vLLM service address
        temperature: sampling temperature
        max_tokens: maximum tokens to generate
        top_p: nucleus sampling threshold
        top_k: top-k sampling (vLLM extension)
        n: number of replies to generate
        stop: stop words
        seed: random seed
        frequency_penalty: frequency penalty
        presence_penalty: presence penalty
        repetition_penalty: repetition penalty (vLLM extension)
        response_format: output format constraint
        tools: tool/function definitions
        tool_choice: tool invocation policy
        error_query_save_path: path of the jsonl file collecting failed queries
        **kwargs: any other vLLM-supported parameter, passed straight into the body

    Returns:
        (response_content, tool_calls, usage, actual_requests_num, reasoning_content)
        - response_content: str, the model's text reply
        - tool_calls: list | None, tool invocations
        - usage: dict, vLLM's raw usage field
        - actual_requests_num: int, how many requests were actually sent
        - reasoning_content: str, the reasoning trace ("" for non-thinking models)

    Raises:
        Exception: when retries are exhausted
    """
    initial_sleep_time = 5
    initial_timeout_time = 240

    sleep_time = initial_sleep_time
    timeout_time = initial_timeout_time

    wait_cnt = 0
    none_cnt = 0
    timeout_cnt = 0

    error_503_limit = 2
    error_429_limit = 5
    none_limit = 5
    timeout_limit = 5
    wait_limit = 15

    parse_error = 0

    actual_requests_num = 0

    url = f"{base_url}/v1/chat/completions"
    headers = {
        "Content-Type": "application/json",
    }

    json_data = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "n": n,
        "frequency_penalty": frequency_penalty,
        "presence_penalty": presence_penalty,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": True}
    }

    # Optional parameters: only include them when not None.
    if top_p is not None:
        json_data["top_p"] = top_p
    if top_k is not None:
        json_data["top_k"] = top_k
    if stop is not None:
        json_data["stop"] = stop
    if seed is not None:
        json_data["seed"] = seed
    if repetition_penalty is not None:
        json_data["repetition_penalty"] = repetition_penalty
    if response_format is not None:
        json_data["response_format"] = response_format
    if tools is not None:
        json_data["tools"] = tools
        json_data["tool_choice"] = tool_choice

    # Pass through any extra vLLM-specific parameters.
    json_data.update(kwargs)

    response_content = ""
    tool_calls = None
    usage = {}
    reasoning_content = ""

    while True:
        if none_cnt != 0:
            print("Received NONE response...")
        if none_cnt >= none_limit or timeout_cnt >= timeout_limit:
            break

        try:
            actual_requests_num += 1
            raw_response = requests.post(
                url,
                headers=headers,
                json=json_data,
                timeout=timeout_time
            )
        except Exception:
            timeout_cnt += 1
            print(f"Time out...sleep for {sleep_time}s")
            sleep(sleep_time)
            timeout_time += 120
            continue

        if raw_response is None:
            none_cnt += 1
            continue

        if raw_response.status_code == 200:
            wait_cnt = 0
            timeout_cnt = 0

            sleep_time = initial_sleep_time
            timeout_time = initial_timeout_time

            try:
                response = json.loads(raw_response.text)
                message_obj = response["choices"][0]["message"]
                if "content" in message_obj and message_obj["content"] is not None:
                    response_content = message_obj["content"]
                else:
                    response_content = ""

                if tools and message_obj.get("tool_calls"):
                    tool_calls = message_obj["tool_calls"]
                else:
                    tool_calls = None

                # Thinking models (DeepSeek-R1, QwQ, ...) attach reasoning_content; the caller
                # must pass it into the next assistant message to satisfy backend validation.
                # Absent on non-thinking models, so fall back to "".
                reasoning_content = message_obj.get("reasoning_content", "") or ""
                usage = response.get("usage", {}) or {}

            except Exception as e:
                print(f"Response parsing error: {e}")
                parse_error = 1
                break

            if response_content.strip() != "" or tool_calls is not None:
                none_cnt = 0
                break
            else:
                none_cnt += 1
        else:
            print(f"Error: {raw_response.status_code}")
            try:
                error_detail = raw_response.json()
                print(f"Error detail: {error_detail}")
            except Exception:
                print(f"Response text: {raw_response.text[:500]}")

            print(f"Wait for {sleep_time} s...")
            if (wait_cnt >= error_503_limit and raw_response.status_code == 503) or wait_cnt >= wait_limit:
                if wait_cnt >= wait_limit:
                    print("Max retry limit reached, exit")
                else:
                    print("Poison Pill, exit")
                break
            elif wait_cnt >= error_429_limit and raw_response.status_code == 429:
                sleep_time += 10
                wait_cnt += 1
                sleep(sleep_time)
            else:
                wait_cnt += 1

    if wait_cnt != 0 or none_cnt != 0 or timeout_cnt != 0 or parse_error != 0:
        error_list = []
        if wait_cnt >= error_503_limit and wait_cnt < wait_limit:
            error_list.append("Poison Pill")
        elif wait_cnt >= wait_limit:
            error_list.append("Max Retry")

        if none_cnt >= none_limit:
            error_list.append("None Response")

        if timeout_cnt >= timeout_limit:
            error_list.append("Timeout")

        if parse_error != 0:
            error_list.append("Parsing Error")

        print(error_list)
        if error_query_save_path is not None:
            save_message = ""
            for message in messages:
                if message["role"] == "user":
                    if isinstance(message["content"], list):
                        save_message = message["content"][0]["text"]
                    else:
                        save_message = message["content"]
                    break
            with open(error_query_save_path, "a") as f:
                json_str = json.dumps(
                    {"error": error_list, "query": save_message}, ensure_ascii=False
                ) + "\n"
                f.write(json_str)
        raise Exception(f"vLLM Request Failed: {error_list}")

    return response_content, tool_calls, usage, actual_requests_num, reasoning_content


# Every token field involved in cost/statistics accounting. A self-hosted vLLM service
# normally has no prompt-cache billing, but the keys mirror openai_compatible_utils.
COST_TOKEN_KEYS = ("prompt", "completion", "cache_write", "cache_read", "total")


def parse_usage_to_cost_tokens(usage: dict) -> dict:
    """Map vLLM's raw usage fields onto a uniform cost_tokens dict.

    The result always contains every key in COST_TOKEN_KEYS:
        - prompt       : input prompt tokens
        - completion   : generated tokens
        - cache_write  : input written to cache (normally 0 when self-hosting vLLM)
        - cache_read   : input served from cache (normally 0 when self-hosting vLLM)
        - total        : prompt + completion + cache_write + cache_read

    The cache_* keys exist to match openai_compatible_utils.parse_usage_to_cost_tokens,
    so callers can aggregate cost/statistics uniformly across backends.

    Missing fields count as 0 for backward compatibility.
    """
    if not isinstance(usage, dict):
        usage = {}

    prompt = int(usage.get("prompt_tokens", 0) or 0)
    completion = int(usage.get("completion_tokens", 0) or 0)

    # vLLM usually omits cache fields, but tolerate deployments that extend them.
    cache_write = int(
        usage.get("cache_write_tokens",
                  usage.get("cache_creation_input_tokens", 0) or 0)
        or 0
    )
    cache_read = int(
        usage.get("cache_read_tokens",
                  usage.get("cache_read_input_tokens",
                            usage.get("cached_tokens", 0) or 0))
        or 0
    )

    # If completion_tokens is missing, fall back to total - prompt.
    if completion == 0 and "total_tokens" in usage and "completion_tokens" not in usage:
        completion = max(int(usage["total_tokens"]) - prompt, 0)

    total = prompt + completion + cache_write + cache_read

    return {
        "prompt": prompt,
        "completion": completion,
        "cache_write": cache_write,
        "cache_read": cache_read,
        "total": total,
    }


def empty_cost_tokens() -> dict:
    """Return an all-zero cost_tokens dict with the same keys as parse_usage_to_cost_tokens."""
    return {k: 0 for k in COST_TOKEN_KEYS}


def route_format_for_different_models(model, messages, reasoning_content=None):
    """Compatibility no-op mirroring openai_compatible_utils.route_format_for_different_models.

    A self-hosted vLLM exposes one OpenAI-compatible API, so none of the per-provider
    quirks apply (Anthropic cache_control, Gemini tool images, kimi reasoning_content
    backfill). This therefore does **nothing** and returns messages unchanged.

    It exists only so downstream callers can swap openai_compatible_utils for
    vllm_serve_api_utils without branching per backend.

    Args:
        model: model name (ignored)
        messages: OpenAI-compatible messages list
        reasoning_content: reasoning_content from the previous v2 call (ignored)

    Returns:
        The messages exactly as passed in (same object, neither modified nor copied)
    """
    return messages


def send_one_request_to_vllm_with_n(
    model: str,
    messages: List[Dict],
    n: int = 1,
    base_url: str = DEFAULT_VLLM_BASE_URL,
    temperature: float = 1.0,
    max_tokens: int = 16384,
    error_query_save_path: str = None,
    **kwargs,
) -> tuple:
    """Send a Chat Completion request to vLLM, supporting n>1 to get several replies.

    Like send_one_request_to_vllm, but returns all n replies.

    Args:
        model: model name or path
        messages: conversation messages
        n: how many replies to generate
        base_url: vLLM service address
        temperature: sampling temperature
        max_tokens: maximum tokens to generate
        error_query_save_path: path for saving failed queries
        **kwargs: other parameters

    Returns:
        (response_contents, prompt_tokens, completion_tokens, actual_requests_num)
        - response_contents: list[str], the text of every reply (length n)
        - prompt_tokens: int
        - completion_tokens: int
        - actual_requests_num: int
    """
    initial_sleep_time = 5
    initial_timeout_time = 240

    sleep_time = initial_sleep_time
    timeout_time = initial_timeout_time

    wait_cnt = 0
    none_cnt = 0
    timeout_cnt = 0

    error_503_limit = 2
    error_429_limit = 5
    none_limit = 5
    timeout_limit = 5
    wait_limit = 15

    parse_error = 0
    actual_requests_num = 0

    url = f"{base_url}/v1/chat/completions"
    headers = {"Content-Type": "application/json"}

    json_data = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "n": n,
        "stream": False,
    }
    json_data.update(kwargs)

    while True:
        if none_cnt != 0:
            print("Received NONE response...")
        if none_cnt >= none_limit or timeout_cnt >= timeout_limit:
            break

        try:
            actual_requests_num += 1
            raw_response = requests.post(
                url, headers=headers, json=json_data, timeout=timeout_time
            )
        except Exception:
            timeout_cnt += 1
            print(f"Time out...sleep for {sleep_time}s")
            sleep(sleep_time)
            timeout_time += 120
            continue

        if raw_response is None:
            none_cnt += 1
            continue

        if raw_response.status_code == 200:
            wait_cnt = 0
            timeout_cnt = 0
            sleep_time = initial_sleep_time
            timeout_time = initial_timeout_time

            try:
                response = json.loads(raw_response.text)
                choices = response["choices"]
                # Sort by index so replies come back in a deterministic order.
                choices_sorted = sorted(choices, key=lambda c: c["index"])
                response_contents = []
                for choice in choices_sorted:
                    content = choice["message"].get("content") or ""
                    response_contents.append(content)

                usage = response["usage"]
                prompt_tokens = usage["prompt_tokens"]
                completion_tokens = usage["completion_tokens"]

            except Exception as e:
                print(f"Response parsing error: {e}")
                parse_error = 1
                break

            # At least one non-empty reply counts as success.
            if any(c.strip() != "" for c in response_contents):
                none_cnt = 0
                break
            else:
                none_cnt += 1
        else:
            print(f"Error: {raw_response.status_code}")
            print(f"Wait for {sleep_time} s...")
            if (wait_cnt >= error_503_limit and raw_response.status_code == 503) or wait_cnt >= wait_limit:
                if wait_cnt >= wait_limit:
                    print("Max retry limit reached, exit")
                else:
                    print("Poison Pill, exit")
                break
            elif wait_cnt >= error_429_limit and raw_response.status_code == 429:
                sleep_time += 10
                wait_cnt += 1
                sleep(sleep_time)
            else:
                wait_cnt += 1

    if wait_cnt != 0 or none_cnt != 0 or timeout_cnt != 0 or parse_error != 0:
        error_list = []
        if wait_cnt >= error_503_limit and wait_cnt < wait_limit:
            error_list.append("Poison Pill")
        elif wait_cnt >= wait_limit:
            error_list.append("Max Retry")
        if none_cnt >= none_limit:
            error_list.append("None Response")
        if timeout_cnt >= timeout_limit:
            error_list.append("Timeout")
        if parse_error != 0:
            error_list.append("Parsing Error")

        print(error_list)
        if error_query_save_path is not None:
            save_message = ""
            for message in messages:
                if message["role"] == "user":
                    if isinstance(message["content"], list):
                        save_message = message["content"][0]["text"]
                    else:
                        save_message = message["content"]
                    break
            with open(error_query_save_path, "a") as f:
                json_str = json.dumps(
                    {"error": error_list, "query": save_message}, ensure_ascii=False
                ) + "\n"
                f.write(json_str)
        raise Exception(f"vLLM Request Failed: {error_list}")

    return response_contents, prompt_tokens, completion_tokens, actual_requests_num


def send_one_request_to_vllm_stream(
    model: str,
    messages: List[Dict],
    base_url: str = DEFAULT_VLLM_BASE_URL,
    temperature: float = 1.0,
    max_tokens: int = 16384,
    timeout: int = 240,
    **kwargs,
):
    """Send a streaming Chat Completion request to vLLM, yielding chunk by chunk.

    Args:
        model: model name or path
        messages: conversation messages
        base_url: vLLM service address
        temperature: sampling temperature
        max_tokens: maximum tokens to generate
        timeout: request timeout in seconds
        **kwargs: other parameters

    Yields:
        str: the incremental text of each chunk
    """
    url = f"{base_url}/v1/chat/completions"
    headers = {"Content-Type": "application/json"}

    json_data = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": True,
    }
    json_data.update(kwargs)

    with requests.post(url, headers=headers, json=json_data, stream=True, timeout=timeout) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines(decode_unicode=True):
            if not line:
                continue
            # SSE format: "data: {...}" or "data: [DONE]"
            if line.startswith("data: "):
                data_str = line[len("data: "):]
                if data_str.strip() == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                    delta = chunk["choices"][0].get("delta", {})
                    content = delta.get("content", "")
                    if content:
                        yield content
                except (json.JSONDecodeError, KeyError, IndexError):
                    continue


def send_one_request_to_vllm_stream_full(
    model: str,
    messages: List[Dict],
    base_url: str = DEFAULT_VLLM_BASE_URL,
    temperature: float = 1.0,
    max_tokens: int = 16384,
    timeout: int = 240,
    **kwargs,
) -> str:
    """Send a streaming request to vLLM and return the concatenated reply text.

    Args:
        model: model name or path
        messages: conversation messages
        base_url: vLLM service address
        temperature: sampling temperature
        max_tokens: maximum tokens to generate
        timeout: request timeout in seconds
        **kwargs: other parameters

    Returns:
        str: the full reply text, joined from all chunks
    """
    chunks = []
    for chunk_text in send_one_request_to_vllm_stream(
        model=model,
        messages=messages,
        base_url=base_url,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=timeout,
        **kwargs,
    ):
        chunks.append(chunk_text)
    return "".join(chunks)


def remove_images_from_messages(
    messages: List[Dict],
    image_name_or_path: List[str] = None,
    keep_latest_images: int = 0,
) -> List[Dict]:
    """Remove or replace images in messages, to save space when persisting them.

    Two modes:
    1. Removal (image_name_or_path=None): drop image content, optionally keeping the
       latest N. Once a message holds no images, its content degrades to a plain string.
    2. Replacement (image_name_or_path=list of paths): swap inline base64 images for
       file path references, matched positionally, again optionally keeping the latest N.

    Args:
        messages: conversation messages (modified in place)
        image_name_or_path: replacement paths; None selects removal mode. Otherwise its
                            length should be >= total images - keep_latest_images, each
                            element being the replacement image URL/path.
        keep_latest_images: leave the latest N images untouched; default 0 (process all).

    Returns:
        The modified messages list (the same object that was passed in)

    Examples::

        # Removal mode: drop every image
        messages = remove_images_from_messages(messages)

        # Removal mode: keep the latest 2 images
        messages = remove_images_from_messages(messages, keep_latest_images=2)

        # Replacement mode: swap base64 images for file paths
        messages = remove_images_from_messages(
            messages,
            image_name_or_path=["file:///path/to/img1.png", "file:///path/to/img2.png"],
        )
    """
    # First pass: count the images across all messages.
    total_images = 0
    for dialog in messages:
        if dialog["role"] in ("user", "tool", "assistant") and not isinstance(dialog["content"], str):
            if not isinstance(dialog.get("content"), list):
                continue
            for cell in dialog["content"]:
                if isinstance(cell, dict) and cell.get("type") == "image_url":
                    total_images += 1

    # Index of the first image to leave untouched (neither removed nor replaced).
    keep_from = max(0, total_images - keep_latest_images)

    image_iter = 0
    for dialog_idx, dialog in enumerate(messages):
        if dialog["role"] in ("user", "tool", "assistant") and isinstance(dialog.get("content"), list):
            if image_name_or_path is None:
                # ---- Removal mode ----
                content = []
                for cell in dialog["content"]:
                    if isinstance(cell, dict) and cell.get("type") == "image_url":
                        if image_iter >= keep_from:
                            content.append(cell)
                        image_iter += 1
                    else:
                        # Keep non-image content such as text.
                        if isinstance(cell, dict):
                            content.append(cell)
                # No images left in this message: degrade to a plain string to save space.
                has_image = any(isinstance(c, dict) and c.get("type") == "image_url" for c in content)
                if not has_image:
                    text_cells = [c for c in content if isinstance(c, dict) and c.get("type") == "text"]
                    if text_cells:
                        content = text_cells[0].get("text", "")
                    else:
                        content = ""
            else:
                # ---- Replacement mode ----
                content = []
                for cell in dialog["content"]:
                    if isinstance(cell, dict) and cell.get("type") == "image_url":
                        if image_iter < keep_from:
                            # Swap the base64 data URL for a file path.
                            cell["image_url"]["url"] = image_name_or_path[image_iter]
                        # Images at or after keep_from stay as they are.
                        image_iter += 1
                    content.append(cell)
            messages[dialog_idx]["content"] = content

    return messages
