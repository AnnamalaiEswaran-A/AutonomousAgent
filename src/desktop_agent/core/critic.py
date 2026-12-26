"""Layer 3: Pre-Action Focus Guard, Post-Action Critic, and Completion Verifier."""

from __future__ import annotations

from typing import Any, Optional

from desktop_agent.core.planner import TaskPlan
from desktop_agent.perception.windows import WindowInfo

_UI_INPUT_TOOLS = {"click", "click_ui_element", "type_text", "hotkey", "press_key", "drag"}

_HOST_WINDOWS = (
    "antigravity",
    "autonomous desktop agent",
    "visual studio code",
)


class ActionCritic:
    """Enforces target-window focus hygiene, evaluates visual action deltas, and verifies completion."""

    def check_target_window(
        self,
        tool_name: str,
        args: dict[str, Any],
        active_win: Optional[WindowInfo],
        plan: Optional[TaskPlan],
        task: str,
    ) -> tuple[bool, Optional[str]]:
        """Block blind UI clicks/typing when focus has drifted into a host IDE/dashboard window."""
        if tool_name not in _UI_INPUT_TOOLS or active_win is None:
            return True, None

        win_title = (active_win.title or "").lower()
        task_low = (task or "").lower()

        # Check if focus is currently on a host/control window that the user's task didn't ask to automate
        for host_kw in _HOST_WINDOWS:
            if host_kw in win_title and host_kw not in task_low:
                # Clicking browser tabs or top chrome UI is still risky if active_win IS the dashboard page itself
                if tool_name in {"click_ui_element", "click"} and host_kw == "autonomous desktop agent":
                    # Allow clicking Chrome tab/address bar at top (y < 95 in 1000-norm or UI element TabItem/Edit)
                    y_val = args.get("y")
                    if isinstance(args.get("x"), (list, tuple)) and len(args["x"]) >= 2:
                        y_val = args["x"][1]
                    if tool_name == "click" and y_val is not None and float(y_val) <= 95:
                        return True, None
                    if tool_name == "click_ui_element":
                        return True, None
                hints = ", ".join(plan.target_window_hints) if (plan and plan.target_window_hints) else "target app"
                return (
                    False,
                    f"FOCUS GUARD: Active window {active_win.title!r} is a host/IDE window, not {hints}. "
                    f"Use `focus_window` or `launch_app` to switch back to the target window first.",
                )

        return True, None

    @staticmethod
    def evaluate_step_delta(
        tool_name: str,
        result: dict[str, Any],
        before_hash: str,
        after_hash: str,
        before_win: Optional[WindowInfo],
        after_win: Optional[WindowInfo],
    ) -> str:
        """Summarize observable side effects after an action step."""
        ok = bool(result.get("ok", True))
        b_title = before_win.title if before_win else "None"
        a_title = after_win.title if after_win else "None"
        screen_changed = before_hash != "no-screen" and after_hash != "no-screen" and before_hash != after_hash
        win_changed = b_title != a_title

        if not ok:
            err = result.get("error") or result.get("stderr") or "failed"
            return f"Last action `{tool_name}` FAILED ({str(err)[:120]})."
        if tool_name in _UI_INPUT_TOOLS and not screen_changed and not win_changed:
            return f"Last action `{tool_name}` produced NO visible screen or window change — avoid repeating the exact same target."
        if win_changed:
            return f"Last action `{tool_name}` switched active window to {a_title!r}."
        if screen_changed:
            return f"Last action `{tool_name}` updated the screen."
        return f"Last action `{tool_name}` succeeded."

    @staticmethod
    def verify_completion(
        *,
        status: str,
        summary: str,
        task: str,
        plan: Optional[TaskPlan],
        findings: list[str],
        steps_taken: int,
        last_tool_ok: bool,
    ) -> tuple[bool, Optional[str]]:
        """Gate `finish_task(status='success')` against basic observational evidence."""
        if status != "success":
            return True, None

        low_sum = (summary or "").lower()
        fail_phrases = ("unable to", "could not", "failed to", "cannot complete", "impossible")
        if any(p in low_sum for p in fail_phrases):
            return (
                False,
                "Completion rejected: your summary indicates the task could not be completed. "
                "Either complete it via another strategy or call `finish_task(status='failed', ...)`.",
            )

        low_task = (task or "").lower()
        extraction_words = ("list all", "all accounts", "extract", "collect", "scrape", "save to", "write file")
        if any(w in low_task for w in extraction_words) and steps_taken <= 1 and not findings and not last_tool_ok:
            return (
                False,
                "Completion rejected: no extracted findings or verified output were recorded yet. "
                "Execute the task, call `record_finding(...)` / `write_file(...)`, and verify before calling `finish_task`.",
            )

        return True, None
