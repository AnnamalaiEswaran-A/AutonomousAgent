"""Tests for safety policy, stall detection, and memory pruning."""

from desktop_agent.config import AgentConfig, SafetyConfig
from desktop_agent.core.memory import ConversationMemory
from desktop_agent.core.safety import SafetyController, StallDetector
from desktop_agent.llm.base import ChatTurn


def test_autonomous_mode_allows_all_tools():
    ctrl = SafetyController(AgentConfig(mode="autonomous"), SafetyConfig())
    assert ctrl.approve_action("run_powershell", {"command": "Remove-Item foo.txt"}) is True


def test_supervised_mode_prompts_on_destructive_command():
    prompted = []
    ctrl = SafetyController(
        AgentConfig(mode="supervised"),
        SafetyConfig(),
        confirm_prompt=lambda name, args: prompted.append((name, args)) or False,
    )
    assert ctrl.approve_action("run_powershell", {"command": "Get-ChildItem"}) is True
    assert prompted == []
    assert ctrl.approve_action("run_powershell", {"command": "Remove-Item C:\\temp\\x.txt"}) is False
    assert len(prompted) == 1


def test_stall_detector_triggers_on_repeated_action_and_aborts_at_max_try():
    sd = StallDetector(threshold=2, max_try=3)
    assert sd.record("hash1", "click", {"x": 10, "y": 20}) is None
    msg1 = sd.record("hash1", "click", {"x": 10, "y": 20})
    assert msg1 is not None and "Retry 1/3" in msg1 and sd.should_abort is False

    # Progress resets stuck_tries
    assert sd.record("hash2", "type_text", {"text": "ok"}, ok=True) is None
    assert sd.stuck_tries == 0

    # Get stuck up to max_try=3 -> aborts cleanly
    sd.record("hash3", "click", {"x": 5, "y": 5})
    assert sd.record("hash3", "click", {"x": 5, "y": 5}) is not None  # try 1/3
    assert sd.record("hash3", "click", {"x": 5, "y": 5}) is not None  # try 2/3
    msg_abort = sd.record("hash3", "click", {"x": 5, "y": 5})        # try 3/3
    assert msg_abort is not None and "MAX_TRY REACHED" in msg_abort
    assert sd.should_abort is True


def test_stall_detector_catches_repeated_click_even_if_screen_hash_flickers():
    sd = StallDetector(threshold=3, max_try=2)
    assert sd.record("h1", "click", {"x": [757, 785]}) is None
    assert sd.record("h2", "click", {"x": [757, 785]}) is None
    msg1 = sd.record("h3", "click", {"x": [757, 785]})
    assert msg1 is not None and "Retry 1/2" in msg1
    msg2 = sd.record("h4", "click", {"x": [757, 785]})
    assert msg2 is not None and "MAX_TRY REACHED" in msg2 and sd.should_abort is True


def test_corner_failsafe_ignores_unavailable_cursor(monkeypatch):
    monkeypatch.setattr("desktop_agent.core.safety.get_cursor_pos", lambda: None)
    ctrl = SafetyController(AgentConfig(mode="autonomous"), SafetyConfig(corner_failsafe=True))
    assert ctrl.check_failsafe() is False


def test_memory_prunes_old_screenshots():
    mem = ConversationMemory(max_visual_history=2)
    for i in range(1, 5):
        mem.append(ChatTurn(role="user", text=f"step {i}", image_bytes=f"img{i}".encode()))
    ctx = mem.build_context_messages()
    assert ctx[0].image_bytes is None
    assert "omitted" in ctx[0].text
    assert ctx[1].image_bytes is None
    assert ctx[2].image_bytes == b"img3"
    assert ctx[3].image_bytes == b"img4"


def test_stall_detector_catches_multi_step_cycles():
    sd = StallDetector(threshold=3, max_try=2)
    # 3-step cycle A -> B -> C repeated twice even when screen hashes oscillate (h1 -> h2 -> h3 -> h1 -> h2 -> h3)
    actions = [
        ("h1", "click", {"x": 900, "y": 510}),
        ("h2", "click", {"x": 900, "y": 680}),
        ("h3", "click", {"x": 550, "y": 610}),
        ("h1", "click", {"x": 900, "y": 510}),
        ("h2", "click", {"x": 900, "y": 680}),
        ("h3", "click", {"x": 550, "y": 610}),
    ]
    alerts = [sd.record(h, t, a, ok=True) for h, t, a in actions]
    assert any(m and "CYCLE DETECTED" in m for m in alerts)


def test_working_memory_tracks_findings_and_failures():
    from desktop_agent.core.memory import WorkingMemory

    wm = WorkingMemory()
    assert wm.add_finding("@dmk_tn", category="account") == "[account] @dmk_tn"
    assert wm.add_finding("@dmk_tn", category="account") == "[account] @dmk_tn"
    assert len(wm.findings) == 1
    wm.record_failure("click (900, 510) produced no change")
    summary = wm.format_summary()
    assert "[account] @dmk_tn" in summary
    assert "no change" in summary


def test_long_run_memory_trim_and_unlimited_step_budget():
    from desktop_agent.core.planner import build_heuristic_plan

    plan = build_heuristic_plan("Open Chrome and run all night")
    assert plan.max_steps == 0
    assert "step_budget=unlimited" in plan.format_for_context()

    mem = ConversationMemory(max_visual_history=2, max_text_turns=12)
    mem.append(ChatTurn(role="user", text="Initial task"))
    for i in range(25):
        mem.append(ChatTurn(role="assistant", text=f"a{i}"))
        mem.append(ChatTurn(role="user", text=f"u{i}"))
    ctx = mem.build_context_messages()
    assert ctx[0].role == "user" and "Initial task" in ctx[0].text
    assert ctx[1].role == "user"
    assert len(ctx) <= 15
