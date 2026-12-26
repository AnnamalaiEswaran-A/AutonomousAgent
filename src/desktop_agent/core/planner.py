"""Layer 1: Strategic Task Decomposer & Execution Strategy Router."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from desktop_agent.llm.base import BaseLLMClient, ChatTurn


@dataclass
class TaskPlan:
    """Structured strategic plan guiding multi-step autonomous execution."""

    goal: str
    preferred_strategy: str = "hybrid"  # cli_api_first | browser_visual | desktop_gui | hybrid
    subgoals: list[str] = field(default_factory=list)
    target_window_hints: list[str] = field(default_factory=list)
    completion_criteria: str = ""
    max_steps: int = 0
    rationale: str = ""

    def to_plan_steps(self) -> list[dict[str, str]]:
        return [
            {"title": sg, "status": "in_progress" if idx == 0 else "pending"}
            for idx, sg in enumerate(self.subgoals[:6])
        ]

    def format_for_context(self) -> str:
        budget_lbl = str(self.max_steps) if self.max_steps > 0 else "unlimited"
        lines = [
            f"STRATEGIC PLAN (strategy={self.preferred_strategy}, step_budget={budget_lbl}):",
            f"  Goal: {self.goal}",
        ]
        if self.target_window_hints:
            lines.append(f"  Expected target windows: {', '.join(self.target_window_hints)}")
        if self.subgoals:
            lines.append("  Milestones:")
            for idx, sg in enumerate(self.subgoals[:6], 1):
                lines.append(f"    {idx}. {sg}")
        if self.completion_criteria:
            lines.append(f"  Done when: {self.completion_criteria}")
        return "\n".join(lines)


def build_heuristic_plan(task: str, max_steps: int = 0) -> TaskPlan:
    """Deterministic fallback plan extracting target window hints and strategy from the prompt."""
    low = (task or "").lower()
    hints: list[str] = []
    for kw, title_hint in (
        ("chrome", "Chrome"),
        ("edge", "Edge"),
        ("msedge", "Edge"),
        ("firefox", "Firefox"),
        ("naukri", "Chrome"),
        ("linkedin", "Chrome"),
        ("grok", "Chrome"),
        ("x.com", "Chrome"),
        ("twitter", "Chrome"),
        ("google", "Chrome"),
        ("notepad", "Notepad"),
        ("excel", "Excel"),
        ("calc", "Calculator"),
    ):
        if kw in low and title_hint not in hints:
            hints.append(title_hint)

    if any(w in low for w in ("scrape", "script", "api", "fetch", "folder", "file", "list files", "create")):
        strategy = "cli_api_first"
    elif hints and any(h in hints for h in ("Chrome", "Edge", "Firefox")):
        strategy = "browser_visual"
    else:
        strategy = "hybrid"

    return TaskPlan(
        goal=(task or "").strip()[:300],
        preferred_strategy=strategy,
        subgoals=["Inspect environment & navigate cleanly to target", "Execute primary task step-by-step", "Verify outcome and finish"],
        target_window_hints=hints,
        completion_criteria="Observed final target state matches the user's request cleanly.",
        max_steps=max(0, int(max_steps or 0)),
        rationale="Heuristic task routing.",
    )


def generate_task_plan(
    llm: Optional[BaseLLMClient],
    task: str,
    *,
    active_window_title: str = "",
    capture_bytes: Optional[bytes] = None,
    is_windows: bool = True,
    default_max_steps: int = 0,
) -> TaskPlan:
    """Run Layer 1 pre-execution deep planning via LLM, falling back cleanly to heuristic plan."""
    fallback = build_heuristic_plan(task, max_steps=default_max_steps)
    if llm is None:
        return fallback

    env_desc = "Windows desktop" if is_windows else "Linux cloud Xvfb desktop (1366x840) with Chromium"
    prompt = f"""Analyze the user's desktop/browser task deeply BEFORE taking any GUI action.
ENVIRONMENT: {env_desc}
CURRENT ACTIVE WINDOW: {active_window_title or 'None'}
USER TASK: {task}

Think through the most reliable, minimal-step approach:
- If it involves data extraction, files, scripting, or APIs, prefer `cli_api_first` (Python/PowerShell/bash) instead of clicking dozens of UI elements.
- If it involves an interactive website or desktop app, pick concrete milestones and identify `target_window_hints` (e.g. ["Chrome", "Naukri"] or ["Chrome", "X"]) so actions never drift into unrelated IDE or dashboard windows.
- Define strict `completion_criteria` so we know when the task is genuinely verified done.

Return STRICT JSON ONLY:
{{
  "preferred_strategy": "cli_api_first" | "browser_visual" | "desktop_gui" | "hybrid",
  "target_window_hints": ["..."],
  "subgoals": ["step 1", "step 2", "step 3"],
  "completion_criteria": "concise verifiable condition",
  "rationale": "1-sentence explanation of why this approach avoids loops"
}}"""

    try:
        resp = llm.generate(
            "You are a senior autonomous planning architect. Return strictly valid JSON only.",
            [ChatTurn(role="user", text=prompt, image_bytes=capture_bytes)],
            [],
        )
        raw = (resp.text or "").strip()
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if not m:
            return fallback
        parsed: dict[str, Any] = json.loads(m.group(0))
        subgoals = [str(s).strip() for s in (parsed.get("subgoals") or []) if str(s).strip()][:6]
        hints = [str(h).strip() for h in (parsed.get("target_window_hints") or []) if str(h).strip()][:6]
        strategy = str(parsed.get("preferred_strategy") or fallback.preferred_strategy).strip()
        if strategy not in {"cli_api_first", "browser_visual", "desktop_gui", "hybrid"}:
            strategy = fallback.preferred_strategy
        step_budget = max(0, int(default_max_steps or 0))
        return TaskPlan(
            goal=(task or "").strip()[:300],
            preferred_strategy=strategy,
            subgoals=subgoals or fallback.subgoals,
            target_window_hints=hints or fallback.target_window_hints,
            completion_criteria=str(parsed.get("completion_criteria") or fallback.completion_criteria).strip(),
            max_steps=step_budget,
            rationale=str(parsed.get("rationale") or "").strip(),
        )
    except Exception:
        return fallback
