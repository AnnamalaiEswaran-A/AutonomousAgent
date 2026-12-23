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


def test_linux_browser_launch_shell_fallback_and_display_env(monkeypatch, tmp_path):
    """On Linux containers, browser aliases resolve Playwright Chromium and shell commands fall back to bash/sh cleanly."""
    from types import SimpleNamespace
    from desktop_agent.actions import app_ctrl, input_ctrl, shell_ctrl
    from desktop_agent.perception import windows

    windows.set_x_display(":99")
    try:
        assert windows.get_x_display() == ":99"
        assert windows.get_subprocess_env()["DISPLAY"] == ":99"

        monkeypatch.setattr(app_ctrl.sys, "platform", "linux")
        monkeypatch.setattr(app_ctrl, "_find_linux_browser", lambda: "/usr/bin/chromium")
        monkeypatch.setattr(app_ctrl.tempfile, "gettempdir", lambda: str(tmp_path))
        spawned = {}

        def _fake_popen(cmd, **kw):
            spawned["cmd"] = cmd
            spawned["env"] = kw.get("env", {})
            return SimpleNamespace(pid=4321, poll=lambda: None)

        monkeypatch.setattr(app_ctrl.subprocess, "Popen", _fake_popen)
        monkeypatch.setattr(app_ctrl.time, "sleep", lambda _s: None)
        res = app_ctrl.launch_application("chrome", ["https://www.google.com"])
        assert res["ok"] is True
        assert spawned["cmd"][0] == "/usr/bin/chromium"
        assert "--no-sandbox" in spawned["cmd"]
        assert "https://www.google.com" in spawned["cmd"]
        assert spawned["env"]["DISPLAY"] == ":99"

        # Missing app returns error instead of false ok:True
        monkeypatch.setattr(app_ctrl.shutil, "which", lambda _n: None)
        missing = app_ctrl.launch_application("nonexistent-app-xyz")
        assert missing["ok"] is False

        # Linux xdotool input forwarding uses active X display
        x_calls = []
        monkeypatch.setattr(input_ctrl, "user32", None)
        monkeypatch.setattr(input_ctrl.shutil, "which", lambda n: "/usr/bin/xdotool" if n == "xdotool" else None)
        monkeypatch.setattr(
            input_ctrl.subprocess,
            "run",
            lambda argv, **kw: x_calls.append((argv, kw.get("env", {}).get("DISPLAY"))) or SimpleNamespace(returncode=0, stdout="", stderr=""),
        )
        input_ctrl.click_mouse(320, 240)
        input_ctrl.send_hotkey(["ctrl", "l"])
        input_ctrl.type_text("google.com", press_enter=True)
        assert any("click" in c[0] and c[1] == ":99" for c in x_calls)
        assert any("Control_L+l" in c[0] for c in x_calls)

        # Linux shell fallback skips Windows powershell binary
        sh_calls = []
        monkeypatch.setattr(shell_ctrl.sys, "platform", "linux")
        monkeypatch.setattr(shell_ctrl.shutil, "which", lambda n: "/bin/bash" if n == "bash" else None)
        monkeypatch.setattr(
            shell_ctrl.subprocess,
            "run",
            lambda argv, **kw: sh_calls.append(argv) or SimpleNamespace(returncode=0, stdout="linux-ok", stderr=""),
        )
        sres = shell_ctrl.run_powershell("echo linux-ok")
        assert sres["ok"] is True and sres["stdout"] == "linux-ok"
        assert sh_calls[0][0] == "/bin/bash"
    finally:
        windows.set_x_display(None)
