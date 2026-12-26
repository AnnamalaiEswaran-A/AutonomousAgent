"""Observe -> Think -> Act -> Verify execution engine for the Autonomous Desktop Agent."""

from __future__ import annotations

import contextlib
import itertools
import os
import sys
import time
from typing import Any, Callable, Optional

from desktop_agent.actions.registry import TOOL_DEFINITIONS, ToolExecutionContext, execute_tool
from desktop_agent.config import AppConfig
from desktop_agent.core.critic import ActionCritic
from desktop_agent.core.memory import ConversationMemory
from desktop_agent.core.planner import TaskPlan, build_heuristic_plan, generate_task_plan
from desktop_agent.core.safety import SafetyController, StallDetector
from desktop_agent.llm.base import BaseLLMClient, ChatTurn, ToolResultMessage
from desktop_agent.logging_utils import RunRecorder
from desktop_agent.perception import screen, uia, windows

SYSTEM_PROMPT = """You are an autonomous Windows desktop agent with full access to the user's computer.
Your goal is to complete the user's task reliably, cleanly, and verifiably.

Execution principles:
1. Choose the fastest, most reliable tool layer for each sub-step:
   - Prefer `run_powershell`, `read_file`, `write_file`, `list_dir`, `launch_app`, and `focus_window` for file operations, system tasks, opening apps, and window switching.
   - Prefer `click_ui_element(element_id)` when the target control appears in the UI Automation element list (Set-of-Mark green boxes).
   - Use `click(x, y)`, `drag`, `scroll`, `type_text`, and `hotkey` when interacting with browsers, custom canvases, or controls without UIA labels.
2. Coordinates passed to `click`, `move_mouse`, `drag`, and `scroll` MUST be normalized 0..1000 coordinates relative to the screenshot (0,0 is top-left, 1000,1000 is bottom-right), passed as separate numeric `x` and `y` fields.
3. On step 1 of complex tasks, call `update_plan` with concise steps, and update it as you make progress.
4. Observe and verify the outcome of each action before moving on or calling `finish_task`. Never claim a file, command, or UI change succeeded unless you observed confirmation.
5. NEVER hallucinate, guess, or invent missing information (such as file paths, credentials, emails, URLs, form values, preferences, or ambiguous instructions).
   - Whenever you need ANY input, clarification, credentials, OTP/2FA, CAPTCHA completion, or confirmation from the user, you MUST call `ask_user(question)` and wait for the user's answer.
   - If you search for a file, folder, application, window, UI element, setting, or item needed for the task and CANNOT find it, do NOT guess or fabricate an alternative — call `ask_user(question)` to ask the user where it is or how they want to proceed.
6. When opening URLs in an existing browser, use `run_powershell` with `Start-Process "https://..."` or press `Ctrl+L` then `type_text(..., press_enter=true)`. Do NOT use `Ctrl+F` repeatedly to navigate.
7. In multi-step dialogs or web forms (e.g., Easy Apply), if the Next / Review / Submit button is not visible at the bottom, scroll down inside the dialog (`scroll(dy=-5, x=500, y=500)`) instead of clicking empty space repeatedly.
8. When the task is complete (or genuinely impossible), call `finish_task` with status and an accurate summary based strictly on observed results.
"""


_LINUX_ADDENDUM = """

Cloud Linux Desktop Environment:
- You are running in a Linux cloud desktop container with an Xvfb virtual screen (1366x840) and Chromium installed.
- To open Chrome or browse a website, call `launch_app(command="chrome", args=["https://www.google.com"])` (or `launch_app(command="chrome")`), NOT `msedge` or Windows PowerShell `Start-Process`.
- After launching Chromium, interact visually using `click(x, y)`, `type_text(..., press_enter=true)`, `hotkey(["ctrl", "l"])`, `press_key`, and `scroll`.
- Note: `run_powershell` executes standard Linux `bash` commands in this environment — do not pass PowerShell cmdlets like `Start-Process` or `Get-Process`."""


_DEEP_REASONING_ADDENDUM = """

Deep Reasoning & Anti-Loop Protocol:
- Before EVERY tool call, briefly reason in your response text: state (1) what is currently on screen, (2) why this action advances the active milestone, and (3) what concrete change you expect to observe afterward.
- Prefer reliable high-leverage methods (`run_powershell`/scripts, `Ctrl+L` URL navigation, `record_finding`) over repeated blind coordinate clicks.
- Whenever you collect accounts, URLs, answers, or intermediate data, save them immediately with `record_finding(note=...)` so findings persist across steps.
- If the previous step had NO visible effect or a Focus Guard / stall warning appears, DO NOT retry the same coordinates — switch strategy immediately."""


def _build_system_prompt(deep_reasoning: bool = True) -> str:
    prompt = SYSTEM_PROMPT
    if sys.platform != "win32":
        prompt = prompt + _LINUX_ADDENDUM
    if deep_reasoning:
        prompt = prompt + _DEEP_REASONING_ADDENDUM
    return prompt


EventCallback = Callable[[dict[str, Any]], None]


class DesktopAgentRunner:
    """Runs a full autonomous desktop task from start to finish."""

    def __init__(
        self,
        config: AppConfig,
        llm: BaseLLMClient,
        safety: SafetyController,
        recorder: RunRecorder,
        on_event: Optional[EventCallback] = None,
        ask_user_callback: Optional[Callable[[str], str]] = None,
        job_tracker: Any = None,
        planner_llm: Optional[BaseLLMClient] = None,
    ):
        self.config = config
        self.llm = llm
        self.planner_llm = planner_llm
        self.safety = safety
        self.recorder = recorder
        self.on_event = on_event
        self.ask_user_callback = ask_user_callback
        self.job_tracker = job_tracker

    def _emit(self, event_type: str, step: int, **payload: Any) -> None:
        self.recorder.log_event(event_type, step, payload)
        if self.on_event:
            self.on_event({"type": event_type, "step": step, **payload})

    def _observe(self) -> tuple[Optional[screen.ScreenCapture], Optional[windows.WindowInfo], list[uia.UIElement], Optional[str]]:
        active_win = windows.get_active_window()
        elements: list[uia.UIElement] = []
        if self.config.perception.include_uia_tree and sys.platform == "win32":
            elements = uia.inspect_active_ui(
                hwnd=active_win.hwnd if active_win else None,
                max_elements=self.config.perception.max_uia_elements,
            )
        capture_err: Optional[str] = None
        capture: Optional[screen.ScreenCapture] = None
        try:
            capture = screen.capture_screen(
                monitor_index=self.config.perception.monitor_index,
                max_width=self.config.perception.max_width,
                jpeg_quality=self.config.perception.jpeg_quality,
                draw_grid=self.config.perception.draw_grid,
                som_elements=elements if self.config.perception.draw_som_boxes else None,
            )
        except Exception as exc:
            capture_err = str(exc)
        return capture, active_win, elements, capture_err

    @staticmethod
    def _format_observation_text(
        task: str,
        step: int,
        capture: Optional[screen.ScreenCapture],
        active_win: Optional[windows.WindowInfo],
        elements: list[uia.UIElement],
        stall_warning: Optional[str] = None,
        capture_err: Optional[str] = None,
        task_plan: Optional[TaskPlan] = None,
        working_summary: str = "",
    ) -> str:
        win_desc = (
            f"{active_win.title!r} (process={active_win.process_name}, hwnd={active_win.hwnd}, rect={list(active_win.rect)})"
            if active_win
            else "None"
        )
        size_desc = (
            f"{capture.image_width}x{capture.image_height} px (native monitor: {capture.native_width}x{capture.native_height})"
            if capture
            else f"Unavailable ({capture_err or 'headless session'}; use PowerShell/file/launch_app tools)"
        )
        lines = [
            f"TASK: {task}" if step == 1 else f"STEP {step} OBSERVATION:",
            f"Screenshot size: {size_desc}",
            f"Active window: {win_desc}",
        ]
        if task_plan is not None and step == 1:
            lines.append(task_plan.format_for_context())
        if working_summary:
            lines.append(working_summary)
        if elements:
            lines.append("Interactive UI elements (use click_ui_element with ID):")
            for el in elements[:45]:
                label = el.name or el.automation_id or "(unlabeled)"
                lines.append(f"  [{el.id}] {el.control_type}: {label!r} enabled={el.is_enabled}")
        else:
            lines.append(
                "Interactive UI elements: none detected (use visual coordinates or "
                + ("PowerShell)." if sys.platform == "win32" else "bash).")
            )
        if stall_warning:
            lines.append(f"\nWARNING: {stall_warning}")
        return "\n".join(lines)

    def run(self, task: str) -> dict[str, Any]:
        windows.enable_dpi_awareness()
        self.safety.start_hotkey_listener()

        memory = ConversationMemory(max_visual_history=self.config.agent.max_visual_history)
        stall_detector = StallDetector(
            threshold=self.config.agent.stall_threshold,
            max_try=self.config.agent.max_try,
        )
        critic = ActionCritic()
        ctx = ToolExecutionContext(
            confirm_callback=self.safety.approve_action,
            ask_user_callback=self.ask_user_callback,
            job_tracker=self.job_tracker,
            working_memory=memory.working,
        )

        self._emit("run_started", 0, task=task, mode=self.config.agent.mode, model=self.config.llm.model)

        status = "failed"
        summary = "Task stopped before completion."
        steps_taken = 0
        empty_tool_tries = 0
        pending_stall_warning: Optional[str] = None
        deep_mode = bool(getattr(self.config.agent, "deep_reasoning", True))
        sys_prompt = _build_system_prompt(deep_reasoning=deep_mode)
        default_max_steps = max(0, int(getattr(self.config.agent, "max_steps", 0) or 0))

        display_cm: Any = contextlib.nullcontext(None)
        if sys.platform != "win32" and not (os.environ.get("DISPLAY") or "").strip():
            from desktop_agent.jobs.playwright_hunter import linux_xvfb_display

            display_cm = linux_xvfb_display(start_openbox=True, expose_vnc=False)

        xvfb_info = display_cm.__enter__()
        task_plan: Optional[TaskPlan] = None
        prev_step_tool: Optional[str] = None
        prev_step_res: dict[str, Any] = {}
        prev_hash: str = "no-screen"
        prev_win: Optional[windows.WindowInfo] = None
        last_tool_ok = False
        finish_rejections = 0
        try:
            if isinstance(xvfb_info, dict):
                windows.set_x_display(xvfb_info.get("env", {}).get("DISPLAY"))

            if self.planner_llm is None:
                task_plan = build_heuristic_plan(task, max_steps=default_max_steps)

            step_budget = task_plan.max_steps if task_plan else default_max_steps
            step = 0
            while step_budget <= 0 or step < step_budget:
                step += 1
                steps_taken = step
                if self.safety.check_failsafe() or not self.safety.wait_if_paused():
                    status = "stopped"
                    summary = self.safety.stop_reason or "Stopped by user."
                    self._emit("stopped", step, reason=summary)
                    break

                capture, active_win, elements, capture_err = self._observe()
                ctx.latest_capture = capture
                ctx.latest_elements = elements

                if step == 1 and task_plan is None:
                    task_plan = generate_task_plan(
                        self.planner_llm,
                        task,
                        active_window_title=active_win.title if active_win else "",
                        capture_bytes=capture.image_bytes if capture is not None else None,
                        is_windows=(sys.platform == "win32"),
                        default_max_steps=default_max_steps,
                    )
                    step_budget = task_plan.max_steps
                    if task_plan.subgoals:
                        ctx.plan_steps = task_plan.to_plan_steps()
                        self._emit("plan_updated", 0, steps=ctx.plan_steps, rationale=task_plan.rationale)

                cur_hash = capture.raw_hash if capture is not None else "no-screen"
                if prev_step_tool is not None and deep_mode:
                    memory.working.last_action_delta = critic.evaluate_step_delta(
                        prev_step_tool, prev_step_res, prev_hash, cur_hash, prev_win, active_win
                    )

                shot_rel = (
                    self.recorder.save_screenshot(step, capture.image_bytes, suffix="obs")
                    if capture is not None
                    else None
                )
                obs_text = self._format_observation_text(
                    task=task,
                    step=step,
                    capture=capture,
                    active_win=active_win,
                    elements=elements,
                    stall_warning=pending_stall_warning,
                    capture_err=capture_err,
                    task_plan=task_plan if deep_mode else None,
                    working_summary=memory.working.format_summary() if deep_mode else "",
                )
                pending_stall_warning = None

                self._emit(
                    "observation",
                    step,
                    active_window=active_win.title if active_win else None,
                    ui_element_count=len(elements),
                    screenshot=shot_rel,
                    capture_error=capture_err,
                )

                memory.append(
                    ChatTurn(
                        role="user",
                        text=obs_text,
                        image_bytes=capture.image_bytes if capture is not None else None,
                    )
                )
                response = self.llm.generate(
                    system_prompt=sys_prompt,
                    messages=memory.build_context_messages(),
                    tools=TOOL_DEFINITIONS,
                )

                self._emit(
                    "llm_response",
                    step,
                    thought=response.text,
                    tool_calls=[{"name": tc.name, "args": tc.arguments} for tc in response.tool_calls],
                )

                memory.append(
                    ChatTurn(
                        role="assistant",
                        text=response.text,
                        tool_calls=response.tool_calls,
                    )
                )

                if not response.tool_calls:
                    empty_tool_tries += 1
                    if empty_tool_tries >= max(1, self.config.agent.max_try):
                        status = "stuck"
                        summary = (
                            f"Agent got stuck (no actionable tool calls for {self.config.agent.max_try} retries)."
                        )
                        self._emit("stopped", step, reason=summary)
                        break
                    memory.append(
                        ChatTurn(
                            role="user",
                            text=(
                                f"Please execute an action tool or call `finish_task` if complete "
                                f"(retry {empty_tool_tries}/{self.config.agent.max_try})."
                            ),
                        )
                    )
                    prev_step_tool = None
                    prev_hash = cur_hash
                    prev_win = active_win
                    continue

                empty_tool_tries = 0
                tool_results: list[ToolResultMessage] = []
                for tc in response.tool_calls:
                    if self.safety.check_failsafe() or not self.safety.wait_if_paused():
                        status = "stopped"
                        summary = self.safety.stop_reason or "Stopped by user."
                        self._emit("stopped", step, reason=summary)
                        self.recorder.finish(status=status, summary=summary, steps_taken=steps_taken)
                        return {"status": status, "summary": summary, "steps": steps_taken, "run_dir": str(self.recorder.run_dir)}

                    result: dict[str, Any]
                    guard_ok = True
                    guard_msg: Optional[str] = None
                    if deep_mode:
                        guard_ok, guard_msg = critic.check_target_window(tc.name, tc.arguments, active_win, task_plan, task)
                        if not guard_ok and task_plan and task_plan.target_window_hints:
                            for hint in task_plan.target_window_hints:
                                refocused = windows.focus_window(title_substring=hint)
                                if refocused is not None:
                                    active_win = refocused
                                    guard_ok, guard_msg = critic.check_target_window(tc.name, tc.arguments, active_win, task_plan, task)
                                    if guard_ok:
                                        break

                    if not guard_ok:
                        result = {"ok": False, "error": guard_msg or "Blocked by Focus Guard."}
                        memory.working.record_failure(result["error"])
                    else:
                        try:
                            result = execute_tool(tc.name, tc.arguments, ctx)
                        except Exception as exc:
                            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

                    if tc.name == "finish_task" and ctx.finished and deep_mode and finish_rejections < 1:
                        fin_ok, fin_msg = critic.verify_completion(
                            status=ctx.finish_status,
                            summary=ctx.finish_summary,
                            task=task,
                            plan=task_plan,
                            findings=memory.working.findings,
                            steps_taken=steps_taken,
                            last_tool_ok=last_tool_ok,
                        )
                        if not fin_ok:
                            finish_rejections += 1
                            ctx.finished = False
                            ctx.finish_status = ""
                            ctx.finish_summary = ""
                            result = {"ok": False, "error": fin_msg or "Completion check failed."}
                            memory.working.record_failure(result["error"])

                    self._emit("tool_result", step, tool=tc.name, args=tc.arguments, result=result)
                    tool_results.append(ToolResultMessage(call_id=tc.id, name=tc.name, output=result))
                    prev_step_tool = tc.name
                    prev_step_res = result
                    if result.get("ok") and tc.name != "finish_task":
                        last_tool_ok = True
                    elif not result.get("ok"):
                        memory.working.record_failure(f"{tc.name}: {result.get('error') or result.get('stderr') or 'failed'}")

                    if tc.name == "update_plan":
                        self._emit("plan_updated", step, steps=ctx.plan_steps)
                    elif tc.name == "record_finding" and result.get("ok"):
                        self._emit("finding_recorded", step, finding=result.get("finding", ""))
                    elif tc.name in {"record_job_application", "record_referral_sent"} and result.get("ok"):
                        self._emit("job_tracked", step, tool=tc.name, detail=result)

                    stall_msg = stall_detector.record(
                        cur_hash,
                        tc.name,
                        tc.arguments,
                        ok=bool(result.get("ok", True)),
                    )
                    if stall_msg and not ctx.finished:
                        memory.working.record_failure(stall_msg)
                        self._emit("meta_reflection", step, reason=stall_msg)
                        pending_stall_warning = (
                            f"{stall_msg}\nMETA-REFLECTION REQUIRED: Stop repeating the previous action sequence. "
                            "Diagnose why it had no effect and pivot to a better tool/path "
                            "(e.g., Ctrl+L URL bar, run_powershell/bash script, record_finding, focus_window, or ask_user)."
                        )

                    if ctx.finished or stall_detector.should_abort:
                        break

                prev_hash = cur_hash
                prev_win = active_win
                memory.append(ChatTurn(role="tool", tool_results=tool_results))

                if ctx.finished:
                    status = ctx.finish_status or "success"
                    summary = ctx.finish_summary or "Task completed."
                    break

                if stall_detector.should_abort:
                    status = "stuck"
                    summary = (
                        f"Agent got stuck and exited after {self.config.agent.max_try} retries "
                        f"({pending_stall_warning or 'no progress'})."
                    )
                    self._emit("stopped", step, reason=summary)
                    break

                time.sleep(self.config.agent.action_delay_seconds)
            else:
                if status == "failed" and not ctx.finished:
                    status = "stopped"
                    summary = f"Reached step budget limit ({step_budget} steps) without completion."
                    self._emit("stopped", steps_taken, reason=summary)
        finally:
            windows.set_x_display(None)
            try:
                display_cm.__exit__(None, None, None)
            except Exception:
                pass
            self.safety.stop_hotkey_listener()
            self.recorder.finish(status=status, summary=summary, steps_taken=steps_taken)
            self._emit("run_finished", steps_taken, status=status, summary=summary, run_dir=str(self.recorder.run_dir))

        return {
            "status": status,
            "summary": summary,
            "steps": steps_taken,
            "run_dir": str(self.recorder.run_dir),
            "plan": ctx.plan_steps,
        }
