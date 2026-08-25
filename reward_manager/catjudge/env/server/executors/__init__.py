"""
CatJudge Server - Executors

Subprocess entry points that run PyAutoGUI scripts in a separate process.
"""

from .pyautogui_executor import (
    subprocess_take_screenshot,
    subprocess_execute_script,
    subprocess_locate_on_screen,
    subprocess_locate_all_on_screen,
    # Atomic mouse operations
    subprocess_click,
    subprocess_move_to,
    subprocess_drag_to,
    subprocess_drag_rel,
    subprocess_scroll,
    # Atomic keyboard operations
    subprocess_type_text,
    subprocess_press,
    subprocess_hotkey,
    subprocess_key_down,
    subprocess_key_up,
    # Executor
    pyautogui_executor,
    get_executor,
    init_executor,
    shutdown_executor,
)

__all__ = [
    "subprocess_take_screenshot",
    "subprocess_execute_script",
    "subprocess_locate_on_screen",
    "subprocess_locate_all_on_screen",
    # Atomic mouse operations
    "subprocess_click",
    "subprocess_move_to",
    "subprocess_drag_to",
    "subprocess_drag_rel",
    "subprocess_scroll",
    # Atomic keyboard operations
    "subprocess_type_text",
    "subprocess_press",
    "subprocess_hotkey",
    "subprocess_key_down",
    "subprocess_key_up",
    # Executor
    "pyautogui_executor",
    "get_executor",
    "init_executor",
    "shutdown_executor",
]
