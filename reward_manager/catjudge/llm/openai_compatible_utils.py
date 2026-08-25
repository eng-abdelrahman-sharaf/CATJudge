import json
import pandas
from tqdm import tqdm
import os
import requests
from jinja2 import Template
import concurrent.futures
import re
from time import sleep
import base64
import tempfile
from typing import List

import logging

default_system_prompt = ""
default_prompt_template = "User Query:\n{{query}}\n\nPlease think step by step to analyze the intent, and put your final answer (eg, 1, 2, 3) within \\boxed{}."

# Scratch dir holding per-batch checkpoints so a batched run can resume.
TEMP_BATCH_DIR = os.environ.get(
    "CATJUDGE_TEMP_BATCH_DIR", os.path.join(tempfile.gettempdir(), "catjudge_batch")
)


def send_one_request_to_openai_compatible(model, messages, tools=None, tool_choice="auto", error_query_save_path=None, max_tokens=16384):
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

    temperature = 1

    actual_requests_num = 0
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {os.environ['OPENAI_COMPATIBLE_API_KEY']}"
    }
    if tools is None:
        json_data = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
    else:
        json_data = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "tool_choice": tool_choice,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

    while True:
        if none_cnt != 0:
            print("Recieved NONE response...")
        if none_cnt >= none_limit or timeout_cnt >= timeout_limit:
            break

        try:
            actual_requests_num += 1
            raw_response = requests.post(
                os.environ["OPENAI_COMPATIBLE_URL"],
                headers=headers,
                json=json_data,
                timeout=timeout_time
            )

        except:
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

            # These two never seem to need tuning; just reset them.
            sleep_time = initial_sleep_time
            timeout_time = initial_timeout_time

            try:
                response = json.loads(raw_response.text)
                if "content" in response['choices'][0]['message']:
                    response_content = response['choices'][0]['message']['content']
                else:
                    # The gateway appears to fan requests out to multiple providers, whose
                    # response shapes differ; e.g. gemini omits "content" entirely when it
                    # returns no text.
                    response_content = ""
                if tools and "tool_calls" in response['choices'][0]['message']:
                    tool_calls = response['choices'][0]['message']['tool_calls']
                else:
                    tool_calls = None
                prompt_tokens = response["usage"]["prompt_tokens"]
                if "total_tokens" in response["usage"]:
                    completion_tokens = response["usage"]["total_tokens"] - response["usage"]["prompt_tokens"]
                else:
                    completion_tokens = response["usage"]["completion_tokens"]

            except Exception as e:
                print(e)
                parse_error = 1
                break  # need direct modification on code

            if response_content.strip() != "" or tool_calls is not None:  # non-empty response or pure tool call
                none_cnt = 0
                break
            else:
                none_cnt += 1
        else:
            print(f"Error: {raw_response.status_code}")
            print(raw_response.headers)

            print(f'Wait for {sleep_time} s...')
            if (wait_cnt >= error_503_limit and raw_response.status_code == 503) or wait_cnt >= wait_limit:
                if wait_cnt >= wait_limit:
                    print(f'Max retry limit reached, exit')
                else:
                    print(f'Poison Pill, exit')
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
                        save_message = message["content"][0]['text']
                    else:
                        save_message = message["content"]
                    break
            with open(error_query_save_path, "a") as f:
                json_str = json.dumps(
                    {"error": error_list, "query": save_message}, ensure_ascii=False) + "\n"
                f.write(json_str)
        raise Exception("Poison Pill Exception")

    return response_content, tool_calls, prompt_tokens, completion_tokens, actual_requests_num


def send_one_request_to_openai_compatible_v2(model, messages, tools=None, tool_choice="auto", error_query_save_path=None, max_tokens=16384):
    """v2: return the raw usage dict and let the caller parse it.

    Only the return value differs from v1:
        v1: (response_content, tool_calls, prompt_tokens, completion_tokens, actual_requests_num)
        v2: (response_content, tool_calls, usage_dict, actual_requests_num, reasoning_content)

    usage_dict is the gateway's response["usage"] verbatim, and may contain:
        - prompt_tokens      : fresh input (neither cache hit nor cache write), billed full price
        - completion_tokens  : actual output
        - total_tokens       : prompt_tokens + completion_tokens only -- it excludes
                               cache_read / cache_write, so it is not the real traffic total
        - cache_write_tokens : input written to cache this request, billed at 1.25x input
        - cache_read_tokens  : input served from cache this request, billed at 0.1x input
        - plus provider-specific fields (cache_creation, prompt_tokens_details, ...)

    reasoning_content mainly serves thinking-enabled models such as kimi-k2.6:
        - It is mandatory across multi-turn tool calls: the gateway returns 400 if a
          follow-up request has an assistant tool_call message without it.
        - Pass it through to the same-named argument of route_format_for_different_models,
          which decides per model whether to write it back into messages (only the kimi
          family; other thinking models' tokenizers may strip historical reasoning
          themselves, so writing it back would break their contract).
        - Non-thinking models yield "" for forward compatibility.

    Retry and error handling are identical to v1.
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

    temperature = 1

    actual_requests_num = 0
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {os.environ['OPENAI_COMPATIBLE_API_KEY']}"
    }

    if tools is None:
        json_data = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
    else:
        json_data = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "tool_choice": tool_choice,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

    response_content = ""
    tool_calls = None
    usage = {}
    reasoning_content = ""

    while True:
        if none_cnt != 0:
            print("Recieved NONE response...")
        if none_cnt >= none_limit or timeout_cnt >= timeout_limit:
            break

        try:
            actual_requests_num += 1
            raw_response = requests.post(
                os.environ["OPENAI_COMPATIBLE_URL"],
                headers=headers,
                json=json_data,
                timeout=timeout_time
            )

        except:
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
                message_obj = response['choices'][0]['message']
                if "content" in message_obj and message_obj["content"] is not None:
                    response_content = message_obj['content']
                else:
                    response_content = ""
                if tools and "tool_calls" in message_obj:
                    tool_calls = message_obj['tool_calls']
                else:
                    tool_calls = None
                # Thinking models (kimi-k2.6 etc.) attach reasoning_content; the caller must
                # pass it into the next assistant message or the gateway rejects the request.
                # Absent on non-thinking models, so fall back to "".
                reasoning_content = message_obj.get("reasoning_content", "") or ""
                usage = response.get("usage", {}) or {}

            except Exception as e:
                print(e)
                parse_error = 1
                break

            if response_content.strip() != "" or tool_calls is not None:
                none_cnt = 0
                break
            else:
                none_cnt += 1
        else:
            print(f"Error: {raw_response.status_code}")
            print(raw_response.headers)

            print(f'Wait for {sleep_time} s...')
            if (wait_cnt >= error_503_limit and raw_response.status_code == 503) or wait_cnt >= wait_limit:
                if wait_cnt >= wait_limit:
                    print(f'Max retry limit reached, exit')
                else:
                    print(f'Poison Pill, exit')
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
                        save_message = message["content"][0]['text']
                    else:
                        save_message = message["content"]
                    break
            with open(error_query_save_path, "a") as f:
                json_str = json.dumps(
                    {"error": error_list, "query": save_message}, ensure_ascii=False) + "\n"
                f.write(json_str)
        raise Exception("Poison Pill Exception")

    return response_content, tool_calls, usage, actual_requests_num, reasoning_content


# Every token field involved in cost accounting, including prompt cache.
# The order is fixed so aggregation can iterate it.
COST_TOKEN_KEYS = ("prompt", "completion", "cache_write", "cache_read", "total")


def parse_usage_to_cost_tokens(usage: dict) -> dict:
    """Map the gateway's raw usage fields onto a uniform cost_tokens dict.

    The result always contains every key in COST_TOKEN_KEYS:
        - prompt       : fresh input (billed full price)
        - completion   : output
        - cache_write  : input written to cache (billed at 1.25x input)
        - cache_read   : input served from cache (billed at 0.1x input)
        - total        : real token traffic = prompt + completion + cache_write + cache_read,
                         which differs from the gateway's own total_tokens (no cache part)

    Missing fields count as 0 for backward compatibility.
    """
    if not isinstance(usage, dict):
        usage = {}

    prompt = int(usage.get("prompt_tokens", 0) or 0)
    completion = int(usage.get("completion_tokens", 0) or 0)

    # Providers name the cache fields differently; accept the known aliases.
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

    # A few providers omit completion_tokens; fall back to total - prompt.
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


def encode_image(image_path):
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode('utf-8')

def route_format_for_different_models(model, messages, reasoning_content=None):
    """Dispatch model-specific messages post-processing by model name.

    Args:
        model: model name, matched by keyword
        messages: OpenAI-compatible messages list
        reasoning_content: reasoning_content from the previous v2 call. Used only by
            models that genuinely need it backfilled into history (currently the kimi
            family) and ignored elsewhere, because some thinking models' tokenizers
            strip historical reasoning themselves.

    Returns:
        The processed messages (either the same object or a freshly built list)
    """
    if "claude" in model:
        return apply_cache_control_for_anthropic_model(messages=messages)
    if "gemini" in model:
        return hack_tool_image_to_user_image(messages=messages)
    if "kimi" in model:
        return inject_reasoning_content_for_kimi(
            messages=messages, reasoning_content=reasoning_content
        )

    return messages


def inject_reasoning_content_for_kimi(messages, reasoning_content=None):
    """Backfill reasoning_content into the most recent assistant message carrying
    tool_calls, for the kimi model family.

    Why:
        Across multi-turn tool calls, thinking-enabled models like kimi-k2.6 require
        reasoning_content on *every* historical assistant message with tool_calls, or
        the gateway returns 400:
            "thinking is enabled but reasoning_content is missing in
             assistant tool call message at index N"

    How:
        1. Scan backwards for the latest role=assistant message with tool_calls -- the
           one produced by the previous v2 call -- and write reasoning_content there,
           overwriting any existing value so the newest response wins.
        2. Give older assistant tool_call messages still missing the field an empty
           string placeholder to satisfy backend schema validation; leave existing
           values untouched.
        3. Other roles (system / user / tool) are never modified.

    Returns the messages modified in place (same object, convenient for chaining).
    """
    if not isinstance(messages, list):
        return messages

    rc = reasoning_content if isinstance(reasoning_content, str) else ""

    # ---- Step 1: write the newest reasoning_content onto the last assistant tool_call ----
    last_assistant_tc_idx = -1
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            last_assistant_tc_idx = i
            break

    if last_assistant_tc_idx >= 0 and rc:
        messages[last_assistant_tc_idx]["reasoning_content"] = rc

    # ---- Step 2: placeholder empty string for earlier messages missing the field ----
    for i, msg in enumerate(messages):
        if i == last_assistant_tc_idx:
            continue
        if not isinstance(msg, dict):
            continue
        if msg.get("role") != "assistant":
            continue
        if not msg.get("tool_calls"):
            continue
        if "reasoning_content" not in msg:
            msg["reasoning_content"] = ""

    return messages


def format_message(user_prompt, image_path=None, history=None):
    return_message = [
        {
            "role": "user",
            "content": [{
                "type": "text",
                "text": user_prompt
            },
            ]
        }
    ]
    if image_path is not None:
        try:
            base64_image = encode_image(image_path)
        except:
            print(f"image_path does not exist: f{image_path}")
        return_message[0]["content"].append({
                "type": "image_url",
                "image_url": {
                    "detail": "auto",
                    # The declared image format must match the file's actual extension.
                    "url": f"data:image/png;base64,{base64_image}"
                }
            })
    if history is not None:
        return_message = history + return_message
    return return_message

def apply_cache_control_for_anthropic_model(messages):
    """Add cache_control markers to messages for Anthropic models.

    Anthropic prompt caching rules:
    - At most 4 cache breakpoints
    - cache_control goes on a content block of a system / user / tool message
    - A cache covers everything from the start up to the breakpoint, so breakpoints
      belong at the end of large static spans

    Strategy:
    1. Clear all existing cache_control markers first, keeping this idempotent
    2. Mark the last content block of every system message
    3. Walking backwards, mark the last content block of the most recent user/tool
       messages, never exceeding 4 breakpoints total
    """
    MAX_BREAKPOINTS = 4
    used_breakpoints = 0

    cache_control_marker = {"type": "ephemeral"}

    # ---- Pass 0: clear all existing cache_control markers ----
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and "cache_control" in block:
                    del block["cache_control"]

    def ensure_content_is_list(message):
        """Ensure content is a list so cache_control can be attached to a block."""
        content = message.get("content", "")
        if isinstance(content, str):
            message["content"] = [{"type": "text", "text": content}]
        return message

    def is_empty_text_block(block):
        """True if the block is a text block carrying no actual text.

        Bedrock rejects cache_control on these; see add_cache_control_to_last_block.
        Whitespace-only counts as empty: it is not a usable cache prefix and it is
        unclear whether upstream trims before validating, so we stay conservative.
        """
        if not isinstance(block, dict):
            return False
        if block.get("type") != "text":
            return False
        return not str(block.get("text") or "").strip()

    def add_cache_control_to_last_block(message):
        """Attach cache_control to the message's last *cacheable* content block.

        WHY NOT SIMPLY content[-1]
        --------------------------
        A tool that produced no stdout yields a tool message whose content is the
        empty string. ensure_content_is_list turns that into the single block
        ``{"type": "text", "text": ""}``, and marking it produces a payload that
        AWS Bedrock rejects outright:

            ValidationException: messages.N.content.0.tool_result.content.0.text:
            cache_control cannot be set for empty text blocks

        That 400 is fatal in practice, not degraded: the caller retries 16 times
        with no useful backoff and then gives up, so doc generation emits no
        meta_data.json at all and the task ends with no verdict.

        Fix: walk backwards to the last block that is actually cacheable. If the
        message has nothing but empty text blocks, decline -- returning False
        means the caller does NOT spend one of the 4 breakpoints here, so the
        budget stays available for a message that can really use it.
        """
        content = message.get("content", [])
        if not isinstance(content, list):
            return False
        for block in reversed(content):
            if is_empty_text_block(block):
                continue
            if not isinstance(block, dict):
                # Non-dict block (unexpected shape); cannot attach a marker.
                continue
            block["cache_control"] = cache_control_marker
            return True
        return False

    # ---- Pass 1: mark every system message ----
    for msg in messages:
        if used_breakpoints >= MAX_BREAKPOINTS:
            break
        if msg["role"] == "system":
            ensure_content_is_list(msg)
            if add_cache_control_to_last_block(msg):
                used_breakpoints += 1

    # ---- Pass 2: walking backwards, mark the most recent user/tool messages ----
    for msg in reversed(messages):
        if used_breakpoints >= MAX_BREAKPOINTS:
            break
        if msg["role"] in ("user", "tool"):
            ensure_content_is_list(msg)
            if add_cache_control_to_last_block(msg):
                used_breakpoints += 1

    return messages

def hack_tool_image_to_user_image(messages):
    """Promote images inside tool messages into a user message, merging consecutive
    tool messages along the way.

    1. Collapse each run of consecutive tool messages into one user message, encoding
       every tool message as {"tool_name": ..., "tool_response": ...}; tool_name is
       resolved from tool_call_id against the preceding assistant's tool_calls.
    2. Move any image_url items from the tool content into the new user content.
    """
    new_messages = []
    # tool_call_id -> function name from the most recent assistant message
    tool_call_id_to_name = {}

    i = 0
    while i < len(messages):
        msg = messages[i]

        if msg["role"] == "assistant":
            if "tool_calls" in msg and msg["tool_calls"]:
                tool_call_id_to_name = {}
                for tc in msg["tool_calls"]:
                    tc_id = tc.get("id", "")
                    tc_name = tc.get("function", {}).get("name", "")
                    tool_call_id_to_name[tc_id] = tc_name
            new_messages.append(msg)
            i += 1

        elif msg["role"] == "tool":
            # Collect the run of consecutive tool messages into a single user message.
            merged_text_parts = []
            collected_images = []

            while i < len(messages) and messages[i]["role"] == "tool":
                tool_msg = messages[i]

                # Resolve tool_name, falling back to the raw id when unknown.
                tool_call_id = tool_msg.get("tool_call_id", "")
                tool_name = tool_call_id_to_name.get(tool_call_id, tool_call_id)

                # Build tool_response and siphon off any images.
                content = tool_msg.get("content", "")
                if isinstance(content, list):
                    text_parts = []
                    for item in content:
                        if isinstance(item, dict):
                            if item.get("type") == "text":
                                text_parts.append(item.get("text", ""))
                            elif item.get("type") == "image_url":
                                collected_images.append(item)
                    tool_response = "\n".join(text_parts) if text_parts else ""
                else:
                    tool_response = content

                merged_text_parts.append(json.dumps(
                    {"tool_name": tool_name, "tool_response": tool_response},
                    ensure_ascii=False
                ))

                i += 1

            merged_text = "\n".join(merged_text_parts)
            user_content = [{"type": "text", "text": merged_text}]
            user_content.extend(collected_images)

            new_messages.append({
                "role": "user",
                "content": user_content
            })

        else:
            # Any other role (user, system, ...) passes through unchanged.
            new_messages.append(msg)
            i += 1

    return new_messages

def remove_images_from_messages(messages, image_name_or_path=None, keep_latest_images=0):
    # First pass: count the images across all messages.
    total_images = 0
    for dialog in messages:
        if (dialog["role"] == "user" or dialog["role"] == "tool") and not isinstance(dialog["content"], str):
            for cell in dialog["content"]:
                if not isinstance(cell, str) and cell.get("type") == "image_url":
                    total_images += 1

    # Index of the first image to leave untouched (neither removed nor replaced).
    keep_from = max(0, total_images - keep_latest_images)

    image_iter = 0
    for dialog_idx, dialog in enumerate(messages):
        if (dialog["role"] == "user" or dialog["role"] == "tool") and not isinstance(dialog["content"], str):
            if image_name_or_path is None:
                # Removal mode: drop images but keep the last keep_latest_images of them.
                content = []
                for cell in dialog["content"]:
                    if not isinstance(cell, str) and cell.get("type") == "image_url":
                        if image_iter >= keep_from:
                            content.append(cell)
                        image_iter += 1
                    else:
                        if not isinstance(cell, str):
                            content.append(cell)
                # No images left: collapse to plain text, preserving legacy behaviour.
                if not any(not isinstance(c, str) and c.get("type") == "image_url" for c in content):
                    text_cells = [c for c in content if not isinstance(c, str) and c.get("type") != "image_url"]
                    if text_cells:
                        content = text_cells[0].get("text", "")
                    else:
                        content = ""
            else:
                # Replacement mode: swap in paths, leaving the last keep_latest_images alone.
                content = []
                for cell in dialog["content"]:
                    if not isinstance(cell, str) and cell.get("type") == "image_url":
                        if image_iter < keep_from:
                            cell["image_url"]["url"] = image_name_or_path[image_iter]
                        image_iter += 1
                    content.append(cell)
            messages[dialog_idx]["content"] = content
    return messages
