"""Freefall's actions as typed Copilot tools (`copilot_tools = true`).

The model calls `click`, `type`, `press`, ... with JSON arguments instead of
writing command lines. Each call becomes exactly the line the model would
have written (`click 412 230`, `type "hello"`), and the provider yields it
like streamed text, so it goes through the same LineParser, safety gate and
mode (dry-run, background, drive) as every other provider's lines:

    tool call {"x": 412, "y": 230} --to_line()--> "click 412 230\\n" --> parser --> SafetyGate
    bad arguments --> ValueError --> a failed tool result the model can read

A tool result only says the line was queued: like `chatgpt:`, the gate's
verdict and the effect show in the next turn's screenshot and context.
"""

from __future__ import annotations

import json
from typing import Any

from ..types import ToolSpec

_INT = {"type": "integer"}
_ELEMENT = {"type": "integer", "description": "id N of an element in the accessibility table (#N)"}


def _obj(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


SPECS: list[ToolSpec] = [
    ToolSpec(
        "click",
        "Click a point (screenshot pixels x, y) or an element of the accessibility table.",
        _obj(
            {
                "x": _INT,
                "y": _INT,
                "element": _ELEMENT,
                "button": {"type": "string", "enum": ["left", "right", "middle"]},
                "count": {"type": "integer", "description": "clicks, 1 to 3"},
            },
            [],
        ),
    ),
    ToolSpec("double", "Double-click a point.", _obj({"x": _INT, "y": _INT}, ["x", "y"])),
    ToolSpec("move", "Move the mouse to a point.", _obj({"x": _INT, "y": _INT}, ["x", "y"])),
    ToolSpec(
        "drag",
        "Drag from one point to another.",
        _obj({"x1": _INT, "y1": _INT, "x2": _INT, "y2": _INT}, ["x1", "y1", "x2", "y2"]),
    ),
    ToolSpec(
        "scroll",
        "Scroll at a point by dx, dy (negative dy scrolls up).",
        _obj({"x": _INT, "y": _INT, "dx": _INT, "dy": _INT}, ["x", "y", "dx", "dy"]),
    ),
    ToolSpec(
        "type",
        "Type text into the focused field, or into an element of the accessibility table.",
        _obj({"text": {"type": "string"}, "element": _ELEMENT}, ["text"]),
    ),
    ToolSpec(
        "press",
        "Press a key or combo (for example cmd+t, return, tab), or press an element of the accessibility table.",
        _obj({"keys": {"type": "string"}, "element": _ELEMENT}, []),
    ),
    ToolSpec("focus", "Focus an element of the accessibility table.", _obj({"element": _ELEMENT}, ["element"])),
    ToolSpec(
        "open", "Open or bring forward an app, or open a folder, by name.", _obj({"name": {"type": "string"}}, ["name"])
    ),
    ToolSpec("wait", "Wait some milliseconds.", _obj({"ms": _INT}, ["ms"])),
    ToolSpec("say", "Say a short reply to the user.", _obj({"text": {"type": "string"}}, ["text"])),
    ToolSpec("done", "Finish the task with a one-line summary.", _obj({"summary": {"type": "string"}}, ["summary"])),
]
NAMES = [s.name for s in SPECS]

PREAMBLE = (
    "Act only by calling the tools: one call per action, in order. Every call goes through Freefall's safety "
    "gate before anything happens, and the next screenshot shows the result. Call done when the task is "
    "finished. Do not write commands as text.\n\n"
)


def _int(args: dict, key: str) -> int:
    v = args.get(key)
    if type(v) is not int:
        raise ValueError(f"{key} must be an integer")
    return v


def _text(args: dict, key: str) -> str:
    v = args.get(key)
    if not isinstance(v, str) or not v.strip() or "\n" in v or "\r" in v:
        raise ValueError(f"{key} must be one line of text")
    return v


def _element(args: dict) -> str | None:
    return f"#{_int(args, 'element')}" if "element" in args else None


def to_line(name: str, args: dict) -> str:
    """The command line for one tool call. Raises ValueError for bad arguments."""
    if not isinstance(args, dict):
        raise ValueError("arguments must be a JSON object")
    if name == "click":
        el = _element(args)
        if el:
            return f"click {el}"
        line = f"click {_int(args, 'x')} {_int(args, 'y')}"
        button = args.get("button", "left")
        if button not in ("left", "right", "middle"):
            raise ValueError("button must be left, right or middle")
        if button != "left":
            line += f" {button}"
        count = args.get("count", 1)
        if type(count) is not int or not 1 <= count <= 3:
            raise ValueError("count must be 1, 2 or 3")
        return line + (f" x{count}" if count > 1 else "")
    if name in ("double", "move"):
        return f"{name} {_int(args, 'x')} {_int(args, 'y')}"
    if name == "drag":
        return "drag " + " ".join(str(_int(args, k)) for k in ("x1", "y1", "x2", "y2"))
    if name == "scroll":
        return "scroll " + " ".join(str(_int(args, k)) for k in ("x", "y", "dx", "dy"))
    if name == "type":
        el = _element(args)
        text = args.get("text")
        if not isinstance(text, str) or "\n" in text or "\r" in text:
            raise ValueError("text must be one line of text")
        return f"type {el} {json.dumps(text)}" if el else f"type {json.dumps(text)}"
    if name == "press":
        el = _element(args)
        if el:
            return f"press {el}"
        keys = _text(args, "keys")
        if any(c.isspace() for c in keys.strip()):
            raise ValueError("keys must be one key or combo, like cmd+t")
        return f"press {keys.strip()}"
    if name == "focus":
        return f"focus #{_int(args, 'element')}"
    if name == "open":
        return f"open {json.dumps(_text(args, 'name'))}"
    if name == "wait":
        ms = _int(args, "ms")
        if not 0 <= ms <= 60_000:
            raise ValueError("ms must be 0 to 60000")
        return f"wait {ms}"
    if name == "say":
        return f"say {json.dumps(_text(args, 'text'))}"
    if name == "done":
        return f"done {json.dumps(_text(args, 'summary'))}"
    raise ValueError(f"unknown tool {name}")
