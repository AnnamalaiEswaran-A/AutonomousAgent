"""End-to-end mocked agent loop test (exercises real tool execution and logging)."""

import io

from PIL import Image

from desktop_agent.config import AppConfig
from desktop_agent.core.loop import DesktopAgentRunner
from desktop_agent.core.safety import SafetyController
from desktop_agent.llm.base import BaseLLMClient, ChatTurn, LLMResponse, ToolCall
from desktop_agent.logging_utils import RunRecorder, load_run_events
from desktop_agent.perception import screen
from desktop_agent.perception.screen import ScreenCapture


class ScriptedLLM(BaseLLMClient):
    def __init__(self, target_file: str):
        self.target_file = target_file
        self.calls = 0

    def generate(self, system_prompt: str, messages: list[ChatTurn], tools) -> LLMResponse:
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                text="Writing the requested file directly using write_file.",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="write_file",
                        arguments={"path": self.target_file, "content": "verified-content"},
                    )
                ],
            )
        return LLMResponse(
            text="Task complete.",
            tool_calls=[
                ToolCall(
                    id="c2",
                    name="finish_task",
                    arguments={"status": "success", "summary": "Created file and verified."},
                )
            ],
        )


def test_agent_loop_end_to_end(tmp_path, monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (640, 360), color=(20, 30, 40)).save(buf, format="JPEG")
    fake_bytes = buf.getvalue()

    def _fake_capture(**_kwargs):
        return ScreenCapture(
            image_bytes=fake_bytes,
            raw_hash="fakehash01",
            image_width=640,
            image_height=360,
            native_width=1920,
            native_height=1080,
            origin_x=0,
            origin_y=0,
        )

    monkeypatch.setattr(screen, "capture_screen", _fake_capture)

    cfg = AppConfig()
    cfg.agent.action_delay_seconds = 0.0
    cfg.perception.include_uia_tree = False
    cfg.logging.runs_dir = str(tmp_path / "runs")
    cfg.safety.corner_failsafe = False  # avoid cursor position dependence during headless test

    target_file = tmp_path / "output.txt"
    recorder = RunRecorder.create(cfg.logging.runs_dir, task="Create output.txt")
    safety = SafetyController(cfg.agent, cfg.safety)
    runner = DesktopAgentRunner(
        config=cfg,
        llm=ScriptedLLM(str(target_file)),
        safety=safety,
        recorder=recorder,
    )

    result = runner.run("Create output.txt")
    assert result["status"] == "success"
    assert result["steps"] == 2
    assert target_file.read_text(encoding="utf-8") == "verified-content"

    events = load_run_events(recorder.run_dir)
    types = [e["type"] for e in events]
    assert "run_started" in types
    assert "observation" in types
    assert "tool_result" in types
    assert "run_finished" in types


class StuckLLM(BaseLLMClient):
    def generate(self, system_prompt: str, messages: list[ChatTurn], tools) -> LLMResponse:
        return LLMResponse(
            text="",
            tool_calls=[ToolCall(id="stuck", name="focus_window", arguments={"title_substring": "NonExistentApp"})],
        )


def test_agent_loop_exits_after_max_try_when_stuck(tmp_path, monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (640, 360), color=(20, 30, 40)).save(buf, format="JPEG")
    fake_bytes = buf.getvalue()

    monkeypatch.setattr(
        screen,
        "capture_screen",
        lambda **_kw: ScreenCapture(
            image_bytes=fake_bytes,
            raw_hash="samehash",
            image_width=640,
            image_height=360,
            native_width=1920,
            native_height=1080,
            origin_x=0,
            origin_y=0,
        ),
    )

    cfg = AppConfig()
    cfg.agent.action_delay_seconds = 0.0
    cfg.agent.stall_threshold = 2
    cfg.agent.max_try = 2
    cfg.perception.include_uia_tree = False
    cfg.logging.runs_dir = str(tmp_path / "runs")
    cfg.safety.corner_failsafe = False

    recorder = RunRecorder.create(cfg.logging.runs_dir, task="Stuck test")
    safety = SafetyController(cfg.agent, cfg.safety)
    runner = DesktopAgentRunner(
        config=cfg,
        llm=StuckLLM(),
        safety=safety,
        recorder=recorder,
    )

    result = runner.run("Stuck test")
    assert result["status"] == "stuck"
    assert result["steps"] == 3  # step 1..2 triggers try 1/2, step 3 triggers try 2/2 -> exits
