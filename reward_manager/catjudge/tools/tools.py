"""
CatJudge Tool JSON Schemas - OpenAI function-calling format.

This file is NOT imported by any code. It exists solely as a human-readable
reference for the tools exposed by CatJudgeService (see service.py).

All tools listed here correspond 1-to-1 with CatJudgeService methods.
Non-functional parameters (session_id, server_url, timeout) are managed by
the service internally and therefore do NOT appear in the schemas below.
"""

# TODO: the agent often takes no action and just asks for a fresh screenshot;
# consider exposing an explicit no-op tool for that.
PLAYWRIGHT_TOOLS = [
    # ==================================================================
    # Playwright - script execution
    # ==================================================================
    {
        "type": "function",
        "function": {
            "name": "playwright_execute",
            "description": (
                "Execute an async Playwright **Python** script (NOT JavaScript). "
                "Available variables: page (Playwright Page), context (BrowserContext), "
                "cdp_session (CDP session), result_data (dict). "
                "To return data use result_data['key'] = value (dict mutation) or "
                "return a dict directly. Do NOT reassign result_data (result_data = {...}), "
                "it will NOT work. async/await is supported."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "script": {
                        "type": "string",
                        "description": "Async Playwright Python code. Use result_data['key']=value to store results, or return a dict."
                    },
                    "script_timeout": {
                        "type": "integer",
                        "description": "Script execution timeout in seconds, default 60"
                    }
                },
                "required": ["script"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "wait",
            "description": "Do nothing but waiting (sleep) for a fixed duration in milliseconds. Useful for waiting on animations, debounced events, or other non-deterministic delays before taking the next action.",
            "parameters": {
                "type": "object",
                "properties": {
                    "milliseconds": {
                        "type": "integer",
                        "description": "Duration to wait in milliseconds, default 1000"
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "a11y_parsed",
            "description": "Get the parsed accessibility tree as a string with a node info dictionary",
            "parameters": {
                "type": "object",
                "properties": {
                    "current_viewport_only": {
                        "type": "boolean",
                        "description": "Whether to return only nodes within the current viewport, default true"
                    },
                    "clean_tree": {
                        "type": "boolean",
                        "description": "Whether to remove redundant nodes, default true"
                    }
                },
                "required": []
            }
        }
    },
    # ==================================================================
    # Answer
    # ==================================================================
    {
        "type": "function",
        "function": {
            "name": "answer",
            "description": "At the end of your testing, answer with this tool.",
            "parameters": {
                "type": "object",
                "properties": {
                    "judgement": {
                        "type": "string",
                        "description": "Answer with one of the following judgements: PASS: if the expected result was fully achieved. NOT_PASS: if the expected result could not be achieved at all. PARTIAL_PASS: if only some aspects of the expected result were achieved.",
                        "enums": [
                                "PASS",
                                "NOT_PASS",
                                "PARTIAL_PASS",
                        ]
                    },
                },
                "required": ["judgement"]
            }
        }
    },
]

CODE_READ_TOOLS = [
    # ==================================================================
    # Shell command execution (bash)
    # ==================================================================
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": (
                "Execute a shell command and return its output. "
                "Supports timeout control, working directory override, "
                "and background execution. Output is automatically truncated "
                "if it exceeds line or byte limits."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The shell command to execute"
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Timeout in milliseconds. Default 120000 (2 min), max 600000 (10 min)."
                    },
                    "workdir": {
                        "type": "string",
                        "description": "Working directory for the command. Defaults to the project root."
                    },
                    "description": {
                        "type": "string",
                        "description": "Short human-readable description of what this command does (5-10 words)."
                    },
                    "run_in_background": {
                        "type": "boolean",
                        "description": "If true, launch in background and return immediately with a task ID. Default false."
                    }
                },
                "required": ["command"]
            }
        }
    },

    # ==================================================================
    # File pattern matching (glob)
    # ==================================================================
    {
        "type": "function",
        "function": {
            "name": "glob_files",
            "description": "Fast file pattern matching tool. Find files by glob pattern (e.g. '**/*.py', 'src/**/*.ts'). Results are sorted by modification time (most recent first). Use this when you need to locate files by name or extension.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "Glob pattern to match files against, e.g. '**/*.js', 'src/**/*.py'"
                    },
                    "path": {
                        "type": "string",
                        "description": "Directory to search in. Defaults to the project root if not specified."
                    }
                },
                "required": ["pattern"]
            }
        }
    },

    # ==================================================================
    # Regex content search (grep)
    # ==================================================================
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "Powerful regex content search tool built on ripgrep. Search file contents for a pattern. Supports full regex syntax, file type filtering, glob filtering, and multiple output modes. Use this when you need to find specific code, strings, or patterns within files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "Regular expression pattern to search for in file contents, e.g. 'def main', 'class\\s+\\w+', 'TODO'"
                    },
                    "path": {
                        "type": "string",
                        "description": "File or directory to search in. Defaults to the project root if not specified."
                    },
                    "glob": {
                        "type": "string",
                        "description": "Glob pattern to filter files, e.g. '*.js', '*.{ts,tsx}'"
                    },
                    "file_type": {
                        "type": "string",
                        "description": "File type to search (ripgrep --type), e.g. 'js', 'py', 'rust', 'go'. More efficient than glob for standard file types."
                    },
                    "output_mode": {
                        "type": "string",
                        "enum": ["content", "files_with_matches", "count"],
                        "description": "Output mode: 'content' shows matching lines, 'files_with_matches' shows only file paths (default), 'count' shows match counts per file."
                    },
                    "case_insensitive": {
                        "type": "boolean",
                        "description": "Case insensitive search, default false"
                    },
                    "multiline": {
                        "type": "boolean",
                        "description": "Enable multiline mode where patterns can span lines, default false"
                    },
                    "context_before": {
                        "type": "integer",
                        "description": "Number of lines to show before each match (content mode only)"
                    },
                    "context_after": {
                        "type": "integer",
                        "description": "Number of lines to show after each match (content mode only)"
                    },
                    "context": {
                        "type": "integer",
                        "description": "Number of lines to show before and after each match (content mode only)"
                    },
                    "show_line_numbers": {
                        "type": "boolean",
                        "description": "Show line numbers in content mode output, default true"
                    },
                    "head_limit": {
                        "type": "integer",
                        "description": "Limit output to first N entries. Default 250, pass 0 for unlimited."
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Skip first N entries before applying head_limit, default 0"
                    }
                },
                "required": ["pattern"]
            }
        }
    },

    # ==================================================================
    # File reading (read)
    # ==================================================================
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file from the local filesystem. Supports text files with line numbering, directory listing, Jupyter notebooks, images, and PDFs. Results include line numbers in 'cat -n' format. Use offset and limit for large files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Absolute or relative path to the file or directory to read"
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Line number to start reading from (0-indexed), default 0"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of lines to return, default 2000"
                    },
                    "pages": {
                        "type": "string",
                        "description": "Page range for PDF files (e.g. '1-5', '3', '10-20'). Only applicable to PDF files."
                    }
                },
                "required": ["file_path"]
            }
        }
    },
]

CODE_WRITE_TOOLS = [
        # ==================================================================
    # File editing (edit) - surgical find-and-replace with fuzzy matching
    # ==================================================================
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": (
                "Surgical find-and-replace file editing tool with multi-level fuzzy matching. "
                "Performs exact string replacements in files using 9 progressively fuzzier strategies "
                "(exact match → line-trimmed → block-anchor → whitespace-normalized → "
                "indentation-flexible → escape-normalized → trimmed-boundary → context-aware → "
                "multi-occurrence). If old_string is empty, creates a new file with new_string as content. "
                "The old_string must match uniquely unless replace_all is True. "
                "Use this tool to make precise edits to existing files without rewriting the entire file."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Absolute or relative path to the file to edit. If the file does not exist and old_string is empty, the file will be created."
                    },
                    "old_string": {
                        "type": "string",
                        "description": "The text to find and replace. Must match uniquely in the file (unless replace_all is true). If empty, a new file is created with new_string as content."
                    },
                    "new_string": {
                        "type": "string",
                        "description": "The replacement text. Must be different from old_string."
                    },
                    "replace_all": {
                        "type": "boolean",
                        "description": "If true, replace all occurrences of old_string. Default false (requires unique match)."
                    }
                },
                "required": ["file_path", "old_string", "new_string"]
            }
        }
    },

    # ==================================================================
    # File writing (write) - create or overwrite entire file
    # ==================================================================
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "Write content to a file, creating it if it doesn't exist or overwriting if it does. "
                "Parent directories are created automatically. Returns a unified diff showing changes. "
                "Prefer edit_file for modifying existing files (it only sends the diff). "
                "Use this tool to create new files or for complete rewrites."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Absolute or relative path to the file to write."
                    },
                    "content": {
                        "type": "string",
                        "description": "The full content to write to the file."
                    }
                },
                "required": ["file_path", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "submit",
            "description": "This tool returns nothing. At the end of your task, use this tool to end.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": []
            }
        }
    },
]

CANVAS_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_canvas_state",
            "description": (
                "One-shot Canvas state reader. Automatically injects interception "
                "hooks if not already present (idempotent), then collects:\n"
                "  - canvasTexts: intercepted fillText/strokeText calls (text, x, y)\n"
                "  - drawImageCalls: intercepted drawImage calls (src, coords)\n"
                "  - globalState: serialisable objects on window (game variables)\n"
                "  - canvasInfo: metadata for every <canvas> element (size, context type)\n"
                "  - pixelSamples (optional): down-sampled RGBA pixel data\n\n"
                "Use this tool when the page uses <canvas> for rendering and you need "
                "to understand what is displayed or what the game state is. "
                "If the page is reloaded, hooks are automatically re-injected on next call."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "capture_pixels": {
                        "type": "boolean",
                        "description": (
                            "Whether to sample pixel colour data from the first canvas. "
                            "Useful for visual verification (e.g. checking if a specific "
                            "area has a certain colour). Default: false."
                        )
                    },
                    "pixel_region": {
                        "type": "object",
                        "description": (
                            "Region to sample pixels from, as {x, y, w, h} in canvas "
                            "coordinates. Only used when capture_pixels is true. "
                            "Defaults to the top-left 100x100 area."
                        ),
                        "properties": {
                            "x": {"type": "integer", "description": "Left edge X coordinate"},
                            "y": {"type": "integer", "description": "Top edge Y coordinate"},
                            "w": {"type": "integer", "description": "Width in pixels"},
                            "h": {"type": "integer", "description": "Height in pixels"}
                        }
                    }
                },
                "required": []
            }
        }
    },
]

DEPENDENCY_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_free_ports",
            "description": (
                "Get one or more free TCP ports on the local machine. "
                "Useful for spawning dev servers, databases, or any service "
                "that needs an available port. Returns a list of port numbers."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "n": {
                        "type": "integer",
                        "description": "Number of free ports to acquire. Default 1."
                    }
                },
                "required": []
            }
        }
    },
]

# TODO: hack for screenshots the model requests from inside a playwright script.