"""Tests for tool execution registry (file, shell, UI element lookup)."""

from desktop_agent.actions.registry import ToolExecutionContext, execute_tool
from desktop_agent.perception.uia import UIElement


def test_file_tools_roundtrip(tmp_path):
    target = tmp_path / "note.txt"
    ctx = ToolExecutionContext()

    res_write = execute_tool("write_file", {"path": str(target), "content": "hello desktop"}, ctx)
    assert res_write["ok"] is True

    res_read = execute_tool("read_file", {"path": str(target)}, ctx)
    assert res_read["ok"] is True
    assert res_read["content"] == "hello desktop"

    res_list = execute_tool("list_dir", {"path": str(tmp_path)}, ctx)
    assert res_list["ok"] is True
    assert any(e["name"] == "note.txt" for e in res_list["entries"])


def test_powershell_tool():
    ctx = ToolExecutionContext()
    res = execute_tool("run_powershell", {"command": "Write-Output 'ps-ok'"}, ctx)
    assert res["ok"] is True
    assert "ps-ok" in res["stdout"]


def test_click_ui_element_missing_id():
    ctx = ToolExecutionContext(
        latest_elements=[
            UIElement(
                id=1,
                name="Save",
                control_type="Button",
                automation_id="btnSave",
                rect=(0, 0, 50, 20),
                center=(25, 10),
                is_enabled=True,
            )
        ]
    )
    res = execute_tool("click_ui_element", {"element_id": 99}, ctx)
    assert res["ok"] is False


def test_ask_user_tool_returns_user_answer():
    asked = []
    ctx = ToolExecutionContext(ask_user_callback=lambda q: asked.append(q) or "user-value")
    res = execute_tool("ask_user", {"question": "What filename?"}, ctx)
    assert res == {"ok": True, "answer": "user-value"}
    assert asked == ["What filename?"]


def test_extract_xy_and_human_log_formatting():
    from desktop_agent.actions.registry import _extract_xy
    from desktop_agent.logging_utils import format_event_human

    assert _extract_xy({"x": [799, 456]}) == (799.0, 456.0)
    assert _extract_xy({"x": 500, "y": 300}) == (500.0, 300.0)

    from desktop_agent.actions.registry import _to_int

    assert _to_int([29]) == 29
    assert _to_int(29) == 29

    line = format_event_human({"type": "llm_response", "step": 3, "tool_calls": [{"name": "click", "args": {"x": [799, 456]}}]})
    assert line == "Step 3 • Clicked at (799, 456)"
    assert format_event_human({"type": "tool_result", "step": 3, "tool": "click", "result": {"ok": True}}) is None
