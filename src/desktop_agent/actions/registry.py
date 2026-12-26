"""Tool schema definitions and execution dispatcher for the Autonomous Desktop Agent."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from desktop_agent.actions import app_ctrl, file_ctrl, input_ctrl, shell_ctrl
from desktop_agent.perception import windows
from desktop_agent.perception.screen import ScreenCapture
from desktop_agent.perception.uia import UIElement


@dataclass
class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass
class ToolExecutionContext:
    latest_capture: Optional[ScreenCapture] = None
    latest_elements: list[UIElement] = field(default_factory=list)
    confirm_callback: Optional[Callable[[str, dict[str, Any]], bool]] = None
    ask_user_callback: Optional[Callable[[str], str]] = None
    job_tracker: Any = None
    working_memory: Any = None
    plan_steps: list[dict[str, str]] = field(default_factory=list)
    finished: bool = False
    finish_status: str = ""
    finish_summary: str = ""


TOOL_DEFINITIONS: list[ToolDefinition] = [
    ToolDefinition(
        name="click",
        description=(
            "Click at normalized (x, y) coordinates on the screenshot (0..1000, where 0,0 is top-left "
            "and 1000,1000 is bottom-right). Prefer click_ui_element when a UI element ID matches your target."
        ),
        parameters={
            "type": "object",
            "properties": {
                "x": {"type": "number", "description": "Normalized X coordinate (0..1000)."},
                "y": {"type": "number", "description": "Normalized Y coordinate (0..1000)."},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "clicks": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
            },
            "required": ["x", "y"],
        },
    ),
    ToolDefinition(
        name="click_ui_element",
        description="Click the center of a detected Windows UI Automation element by its Set-of-Mark ID.",
        parameters={
            "type": "object",
            "properties": {
                "element_id": {"type": "integer", "description": "Numeric ID from the UI elements list."},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "clicks": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
            },
            "required": ["element_id"],
        },
    ),
    ToolDefinition(
        name="move_mouse",
        description="Move the mouse cursor to normalized (x, y) coordinates (0..1000).",
        parameters={
            "type": "object",
            "properties": {
                "x": {"type": "number"},
                "y": {"type": "number"},
            },
            "required": ["x", "y"],
        },
    ),
    ToolDefinition(
        name="drag",
        description="Drag with the left mouse button from normalized (x1, y1) to (x2, y2) in 0..1000 coordinates.",
        parameters={
            "type": "object",
            "properties": {
                "x1": {"type": "number"},
                "y1": {"type": "number"},
                "x2": {"type": "number"},
                "y2": {"type": "number"},
            },
            "required": ["x1", "y1", "x2", "y2"],
        },
    ),
    ToolDefinition(
        name="scroll",
        description="Scroll the mouse wheel vertically (dy: positive=up, negative=down) or horizontally (dx).",
        parameters={
            "type": "object",
            "properties": {
                "dy": {"type": "integer", "default": -3},
                "dx": {"type": "integer", "default": 0},
                "x": {"type": "number", "description": "Optional normalized X (0..1000) to hover before scrolling."},
                "y": {"type": "number", "description": "Optional normalized Y (0..1000) to hover before scrolling."},
            },
        },
    ),
    ToolDefinition(
        name="type_text",
        description="Type Unicode text into the currently focused control. Optionally press Enter afterward.",
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "press_enter": {"type": "boolean", "default": False},
            },
            "required": ["text"],
        },
    ),
    ToolDefinition(
        name="hotkey",
        description="Press a keyboard shortcut combination, e.g. ['ctrl', 's'] or ['alt', 'tab'] or ['win', 'r'].",
        parameters={
            "type": "object",
            "properties": {
                "keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ordered key names to press together.",
                }
            },
            "required": ["keys"],
        },
    ),
    ToolDefinition(
        name="press_key",
        description="Press and release a single key such as 'enter', 'tab', 'esc', 'backspace', 'up', 'down', 'f5'.",
        parameters={
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
    ),
    ToolDefinition(
        name="list_windows",
        description="List visible desktop windows with their HWND, title, process name, and bounding rect.",
        parameters={"type": "object", "properties": {}},
    ),
    ToolDefinition(
        name="focus_window",
        description="Bring a window to the foreground by partial title/process name or HWND.",
        parameters={
            "type": "object",
            "properties": {
                "title_substring": {"type": "string"},
                "hwnd": {"type": "integer"},
            },
        },
    ),
    ToolDefinition(
        name="window_state",
        description="Maximize, minimize, or restore a window by HWND (defaults to active window if omitted).",
        parameters={
            "type": "object",
            "properties": {
                "state": {"type": "string", "enum": ["maximize", "minimize", "restore"]},
                "hwnd": {"type": "integer"},
            },
            "required": ["state"],
        },
    ),
    ToolDefinition(
        name="launch_app",
        description="Launch an application, executable, or URL/file via Windows shell (e.g. 'notepad', 'calc', 'msedge').",
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "args": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["command"],
        },
    ),
    ToolDefinition(
        name="get_clipboard",
        description="Read current plain text from the Windows clipboard.",
        parameters={"type": "object", "properties": {}},
    ),
    ToolDefinition(
        name="set_clipboard",
        description="Write plain text to the Windows clipboard.",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    ),
    ToolDefinition(
        name="run_powershell",
        description=(
            "Run a Windows PowerShell command and return exit code, stdout, and stderr. "
            "Prefer this over GUI clicking for file ops, system inspection, scripting, or installing tools."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout": {"type": "integer", "default": 30},
                "cwd": {"type": "string"},
            },
            "required": ["command"],
        },
    ),
    ToolDefinition(
        name="read_file",
        description="Read text content from a file on disk.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "max_chars": {"type": "integer", "default": 16000},
            },
            "required": ["path"],
        },
    ),
    ToolDefinition(
        name="write_file",
        description="Create, overwrite, or append text content to a file on disk.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "append": {"type": "boolean", "default": False},
            },
            "required": ["path", "content"],
        },
    ),
    ToolDefinition(
        name="list_dir",
        description="List files and subdirectories inside a directory.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": "."},
            },
        },
    ),
    ToolDefinition(
        name="wait",
        description="Pause briefly (0.2 to 15 seconds) while waiting for an app, download, or page to load.",
        parameters={
            "type": "object",
            "properties": {
                "seconds": {"type": "number", "minimum": 0.2, "maximum": 15.0, "default": 2.0}
            },
        },
    ),
    ToolDefinition(
        name="update_plan",
        description="Update the visible multi-step task plan with status ('pending', 'in_progress', 'done', 'failed').",
        parameters={
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "status": {"type": "string", "enum": ["pending", "in_progress", "done", "failed"]},
                        },
                        "required": ["title", "status"],
                    },
                }
            },
            "required": ["steps"],
        },
    ),
    ToolDefinition(
        name="ask_user",
        description=(
            "Ask the user a question and wait for their reply whenever any required input, missing detail, "
            "ambiguous choice, credential, OTP/2FA, or CAPTCHA is needed. Never guess or hallucinate missing details."
        ),
        parameters={
            "type": "object",
            "properties": {"question": {"type": "string"}},
            "required": ["question"],
        },
    ),
    ToolDefinition(
        name="check_already_applied",
        description="Check the job tracker database to verify if you already applied to this job or URL.",
        parameters={
            "type": "object",
            "properties": {
                "company": {"type": "string"},
                "job_title": {"type": "string"},
                "job_url": {"type": "string", "default": ""},
            },
            "required": ["company", "job_title"],
        },
    ),
    ToolDefinition(
        name="record_job_application",
        description="Record a submitted or skipped job application in the persistent Job Tracker.",
        parameters={
            "type": "object",
            "properties": {
                "platform": {"type": "string", "enum": ["linkedin", "naukri", "other"]},
                "company": {"type": "string"},
                "job_title": {"type": "string"},
                "job_url": {"type": "string", "default": ""},
                "status": {"type": "string", "enum": ["applied", "skipped"], "default": "applied"},
                "notes": {"type": "string", "default": ""},
            },
            "required": ["platform", "company", "job_title"],
        },
    ),
    ToolDefinition(
        name="record_referral_sent",
        description="Record a referral/connection request sent to a company employee (HR, Founder/CEO, or Same Role).",
        parameters={
            "type": "object",
            "properties": {
                "company": {"type": "string"},
                "person_name": {"type": "string"},
                "role_category": {
                    "type": "string",
                    "enum": ["HR / Recruiter", "Founder / CEO", "Same Role Employee"],
                },
                "job_title": {"type": "string", "default": ""},
                "profile_url": {"type": "string", "default": ""},
                "status": {"type": "string", "enum": ["sent", "failed"], "default": "sent"},
            },
            "required": ["company", "person_name", "role_category"],
        },
    ),
    ToolDefinition(
        name="record_finding",
        description=(
            "Save an important verified fact, account handle, URL, or intermediate result into persistent "
            "working memory so it is never lost across steps."
        ),
        parameters={
            "type": "object",
            "properties": {
                "note": {"type": "string", "description": "Concrete finding or extracted data to retain."},
                "category": {"type": "string", "default": "", "description": "Optional short label (e.g. 'account', 'url', 'fact')."},
            },
            "required": ["note"],
        },
    ),
    ToolDefinition(
        name="finish_task",
        description="Mark the task complete (or failed if impossible) and provide a clear summary of what was verified.",
        parameters={
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["success", "failed"]},
                "summary": {"type": "string"},
            },
            "required": ["status", "summary"],
        },
    ),
]


def _to_int(val: Any) -> int:
    if isinstance(val, (list, tuple)) and len(val) >= 1:
        return int(val[0])
    return int(val)


def _extract_xy(args: dict[str, Any], x_key: str = "x", y_key: str = "y") -> tuple[float, float]:
    raw_x = args.get(x_key)
    if isinstance(raw_x, (list, tuple)) and len(raw_x) >= 2:
        return float(raw_x[0]), float(raw_x[1])
    if y_key not in args or args[y_key] is None:
        raise ValueError(f"Missing coordinate '{y_key}' in args: {args}")
    return float(raw_x), float(args[y_key])


def _resolve_coords(ctx: ToolExecutionContext, x: float, y: float) -> tuple[int, int]:
    if ctx.latest_capture is None:
        return int(round(x)), int(round(y))
    return ctx.latest_capture.to_native_coords(x, y, normalized=True)


def execute_tool(name: str, args: dict[str, Any], ctx: ToolExecutionContext) -> dict[str, Any]:
    """Dispatch a single tool call against the desktop environment."""
    if ctx.confirm_callback is not None:
        allowed = ctx.confirm_callback(name, args)
        if not allowed:
            return {"ok": False, "error": "Action denied by safety policy or user confirmation."}

    if name == "click":
        x, y = _extract_xy(args)
        nx, ny = _resolve_coords(ctx, x, y)
        input_ctrl.click_mouse(
            nx,
            ny,
            button=str(args.get("button", "left")),
            clicks=int(args.get("clicks", 1)),
        )
        return {"ok": True, "native_coords": [nx, ny]}

    if name == "click_ui_element":
        eid = _to_int(args["element_id"])
        match = next((e for e in ctx.latest_elements if e.id == eid), None)
        if match is None:
            return {"ok": False, "error": f"UI element ID {eid} not found in current observation."}
        cx, cy = match.center
        input_ctrl.click_mouse(
            cx,
            cy,
            button=str(args.get("button", "left")),
            clicks=int(args.get("clicks", 1)),
        )
        return {"ok": True, "element": match.to_dict(), "native_coords": [cx, cy]}

    if name == "move_mouse":
        x, y = _extract_xy(args)
        nx, ny = _resolve_coords(ctx, x, y)
        input_ctrl.move_mouse(nx, ny)
        return {"ok": True, "native_coords": [nx, ny]}

    if name == "drag":
        x1, y1 = _extract_xy(args, "x1", "y1")
        x2, y2 = _extract_xy(args, "x2", "y2")
        px1, py1 = _resolve_coords(ctx, x1, y1)
        px2, py2 = _resolve_coords(ctx, x2, y2)
        input_ctrl.drag_mouse(px1, py1, px2, py2)
        return {"ok": True, "from": [px1, py1], "to": [px2, py2]}

    if name == "scroll":
        nx, ny = (None, None)
        if "x" in args and args["x"] is not None:
            if isinstance(args["x"], (list, tuple)) or args.get("y") is not None:
                sx, sy = _extract_xy(args)
                nx, ny = _resolve_coords(ctx, sx, sy)
        input_ctrl.scroll_mouse(dx=int(args.get("dx", 0)), dy=int(args.get("dy", -3)), x=nx, y=ny)
        return {"ok": True}

    if name == "type_text":
        input_ctrl.type_text(str(args["text"]), press_enter=bool(args.get("press_enter", False)))
        return {"ok": True, "length": len(str(args["text"]))}

    if name == "hotkey":
        keys = [str(k) for k in args.get("keys", [])]
        input_ctrl.send_hotkey(keys)
        return {"ok": True, "keys": keys}

    if name == "press_key":
        key = str(args["key"])
        input_ctrl.press_key(key)
        return {"ok": True, "key": key}

    if name == "list_windows":
        wins = [w.to_dict() for w in windows.list_windows(visible_only=True)]
        return {"ok": True, "windows": wins[:40]}

    if name == "focus_window":
        raw_hwnd = args.get("hwnd")
        win = windows.focus_window(
            title_substring=args.get("title_substring"),
            hwnd=_to_int(raw_hwnd) if raw_hwnd is not None else None,
        )
        if win is None:
            return {"ok": False, "error": "Matching window not found."}
        return {"ok": True, "window": win.to_dict()}

    if name == "window_state":
        raw_hwnd = args.get("hwnd")
        hwnd = _to_int(raw_hwnd) if raw_hwnd is not None else None
        if hwnd is None:
            active = windows.get_active_window()
            hwnd = active.hwnd if active else None
        if hwnd is None:
            return {"ok": False, "error": "No target window available."}
        ok = windows.set_window_state(hwnd, str(args["state"]))
        return {"ok": ok, "hwnd": hwnd, "state": args["state"]}

    if name == "launch_app":
        return app_ctrl.launch_application(str(args["command"]), args.get("args"))

    if name == "get_clipboard":
        return app_ctrl.get_clipboard_text()

    if name == "set_clipboard":
        return app_ctrl.set_clipboard_text(str(args["text"]))

    if name == "run_powershell":
        return shell_ctrl.run_powershell(
            command=str(args["command"]),
            timeout=int(args.get("timeout", 30)),
            cwd=args.get("cwd"),
        )

    if name == "read_file":
        return file_ctrl.read_file_content(str(args["path"]), max_chars=int(args.get("max_chars", 16000)))

    if name == "write_file":
        return file_ctrl.write_file_content(
            str(args["path"]),
            str(args["content"]),
            append=bool(args.get("append", False)),
        )

    if name == "list_dir":
        return file_ctrl.list_directory(str(args.get("path", ".")))

    if name == "wait":
        secs = max(0.2, min(15.0, float(args.get("seconds", 2.0))))
        time.sleep(secs)
        return {"ok": True, "waited": secs}

    if name == "update_plan":
        ctx.plan_steps = list(args.get("steps", []))
        return {"ok": True, "steps": ctx.plan_steps}

    if name == "ask_user":
        question = str(args["question"])
        if ctx.ask_user_callback is not None:
            answer = ctx.ask_user_callback(question)
            return {"ok": True, "answer": answer}
        return {"ok": False, "error": "No interactive user channel available."}

    if name == "check_already_applied":
        if ctx.job_tracker is None:
            return {"ok": True, "already_applied": False}
        exists = ctx.job_tracker.has_applied(
            company=str(args.get("company", "")),
            job_title=str(args.get("job_title", "")),
            job_url=str(args.get("job_url", "")),
        )
        return {"ok": True, "already_applied": exists}

    if name == "record_job_application":
        if ctx.job_tracker is None:
            return {"ok": False, "error": "Job tracker is not enabled for this run."}
        app_id = ctx.job_tracker.record_application(
            platform=str(args.get("platform", "linkedin")),
            company=str(args.get("company", "")),
            job_title=str(args.get("job_title", "")),
            job_url=str(args.get("job_url", "")),
            status=str(args.get("status", "applied")),
            notes=str(args.get("notes", "")),
        )
        return {"ok": True, "application_id": app_id, "company": args.get("company"), "job_title": args.get("job_title")}

    if name == "record_referral_sent":
        if ctx.job_tracker is None:
            return {"ok": False, "error": "Job tracker is not enabled for this run."}
        ref_id = ctx.job_tracker.record_referral(
            company=str(args.get("company", "")),
            person_name=str(args.get("person_name", "")),
            role_category=str(args.get("role_category", "Same Role Employee")),
            job_title=str(args.get("job_title", "")),
            profile_url=str(args.get("profile_url", "")),
            status=str(args.get("status", "sent")),
        )
        return {"ok": True, "referral_id": ref_id, "company": args.get("company"), "person_name": args.get("person_name")}

    if name == "record_finding":
        note = str(args.get("note", "")).strip()
        category = str(args.get("category", "")).strip()
        if not note:
            return {"ok": False, "error": "note is required."}
        entry = (
            ctx.working_memory.add_finding(note, category=category)
            if ctx.working_memory is not None
            else (f"[{category}] {note}" if category else note)
        )
        return {"ok": True, "finding": entry}

    if name == "finish_task":
        ctx.finished = True
        ctx.finish_status = str(args.get("status", "success"))
        ctx.finish_summary = str(args.get("summary", ""))
        return {"ok": True, "status": ctx.finish_status, "summary": ctx.finish_summary}

    return {"ok": False, "error": f"Unknown tool: {name}"}
