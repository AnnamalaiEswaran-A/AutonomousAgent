"""High-level helper to construct and run a desktop agent task cleanly."""

from __future__ import annotations

from typing import Any, Callable, Optional

from desktop_agent.config import AppConfig
from desktop_agent.core.loop import DesktopAgentRunner, EventCallback
from desktop_agent.core.safety import SafetyController
from desktop_agent.llm.factory import create_llm_client
from desktop_agent.logging_utils import RunRecorder


def run_task(
    task: str,
    config: AppConfig,
    on_event: Optional[EventCallback] = None,
    confirm_prompt: Optional[Callable[[str, dict[str, Any]], bool]] = None,
    ask_user_callback: Optional[Callable[[str], str]] = None,
    safety: Optional[SafetyController] = None,
) -> dict[str, Any]:
    """Instantiate LLM client, recorder, and safety controller and execute a task."""
    llm = create_llm_client(config)
    recorder = RunRecorder.create(
        runs_root=config.logging.runs_dir,
        task=task,
        save_screenshots=config.logging.save_screenshots,
    )
    safety_ctrl = safety or SafetyController(
        agent_cfg=config.agent,
        safety_cfg=config.safety,
        confirm_prompt=confirm_prompt,
    )
    runner = DesktopAgentRunner(
        config=config,
        llm=llm,
        safety=safety_ctrl,
        recorder=recorder,
        on_event=on_event,
        ask_user_callback=ask_user_callback,
    )
    return runner.run(task)
