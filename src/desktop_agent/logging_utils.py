"""Structured run logging and replay utilities."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class RunRecorder:
    """Records agent steps, tool calls, and screenshots to disk."""

    run_dir: Path
    save_screenshots: bool = True

    @classmethod
    def create(
        cls,
        runs_root: str | Path,
        task: str,
        save_screenshots: bool = True,
        user_id: Optional[str] = None,
    ) -> "RunRecorder":
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        short_id = uuid.uuid4().hex[:6]
        run_dir = Path(runs_root) / f"{stamp}_{short_id}"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "screenshots").mkdir(exist_ok=True)
        meta: dict[str, Any] = {
            "run_id": run_dir.name,
            "task": task,
            "created_at": _utc_now(),
        }
        if user_id:
            meta["user_id"] = user_id
        (run_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return cls(run_dir=run_dir, save_screenshots=save_screenshots)

    @property
    def events_path(self) -> Path:
        return self.run_dir / "events.jsonl"

    def save_screenshot(self, step: int, image_bytes: bytes, suffix: str = "obs") -> Optional[str]:
        if not self.save_screenshots:
            return None
        filename = f"step_{step:03d}_{suffix}.jpg"
        path = self.run_dir / "screenshots" / filename
        path.write_bytes(image_bytes)
        return f"screenshots/{filename}"

    def log_event(self, event_type: str, step: int, payload: dict[str, Any]) -> None:
        record = {
            "ts": _utc_now(),
            "step": step,
            "type": event_type,
            **payload,
        }
        with self.events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def finish(self, status: str, summary: str, steps_taken: int) -> None:
        meta_path = self.run_dir / "meta.json"
        meta = {}
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta.update(
            {
                "finished_at": _utc_now(),
                "status": status,
                "summary": summary,
                "steps_taken": steps_taken,
            }
        )
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def get_run_owner(run_dir: str | Path) -> str:
    meta_path = Path(run_dir) / "meta.json"
    if not meta_path.exists():
        return "default"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        return str(meta.get("user_id") or "default")
    except Exception:
        return "default"


def list_runs(runs_root: str | Path = "runs", user_id: Optional[str] = None) -> list[dict[str, Any]]:
    root = Path(runs_root)
    if not root.exists():
        return []
    runs: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), reverse=True):
        meta_path = child / "meta.json"
        if child.is_dir() and meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if user_id is not None:
                    owner = str(meta.get("user_id") or "default")
                    if owner != user_id:
                        continue
                runs.append(meta)
            except Exception:
                continue
    return runs


def load_run_events(run_dir: str | Path) -> list[dict[str, Any]]:
    events_path = Path(run_dir) / "events.jsonl"
    if not events_path.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in events_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            events.append(json.loads(line))
    return events


def format_tool_call_human(name: str, args: dict[str, Any]) -> str:
    """Format a tool invocation as a concise plain-English phrase."""
    if name == "click":
        x = args.get("x")
        if isinstance(x, (list, tuple)) and len(x) >= 2:
            return f"Clicked at ({x[0]}, {x[1]})"
        return f"Clicked at ({x}, {args.get('y')})"
    if name == "click_ui_element":
        return f"Clicked UI element #{args.get('element_id')}"
    if name == "type_text":
        suffix = " + Enter" if args.get("press_enter") else ""
        return f'Typed "{args.get("text", "")}"{suffix}'
    if name == "hotkey":
        keys = " + ".join(str(k).capitalize() for k in args.get("keys", []))
        return f"Pressed {keys}"
    if name == "press_key":
        return f"Pressed key {args.get('key')}"
    if name == "scroll":
        dy = int(args.get("dy", 0))
        direction = "up" if dy > 0 else "down"
        return f"Scrolled {direction}"
    if name == "launch_app":
        return f'Launching "{args.get("command", "")}"'
    if name == "focus_window":
        target = args.get("title_substring") or args.get("hwnd")
        return f'Focusing window "{target}"'
    if name == "list_windows":
        return "Checked open desktop windows"
    if name == "run_powershell":
        cmd = str(args.get("command", "")).strip()
        return f"Ran PowerShell: {cmd[:110]}"
    if name == "read_file":
        return f'Read file "{args.get("path", "")}"'
    if name == "write_file":
        return f'Wrote file "{args.get("path", "")}"'
    if name == "list_dir":
        return f'Listed folder "{args.get("path", ".")}"'
    if name == "wait":
        return f"Waited {args.get('seconds', 2)}s"
    if name == "update_plan":
        return f"Updated task plan ({len(args.get('steps', []))} steps)"
    if name == "ask_user":
        return f'Asked user: "{args.get("question", "")}"'
    if name == "check_already_applied":
        return f'Checked if already applied at "{args.get("company", "")}"'
    if name == "record_job_application":
        return f'Recorded {args.get("status", "applied")} job: {args.get("job_title", "")} at {args.get("company", "")} ({args.get("platform", "")})'
    if name == "record_referral_sent":
        return f'Recorded referral request to {args.get("person_name", "")} ({args.get("role_category", "")}) at {args.get("company", "")}'
    if name == "record_finding":
        return f'Saved finding: {str(args.get("note", ""))[:140]}'
    if name == "finish_task":
        return f"Finished ({args.get('status', 'done')}): {args.get('summary', '')}"
    return f"{name}: {args}"


def format_event_human(ev: dict[str, Any]) -> Optional[str]:
    """Return a clean human-readable log line for an event, or None if redundant."""
    etype = ev.get("type", "")
    step = ev.get("step", 0)
    if etype == "run_started":
        return f'Started task: "{ev.get("task", "")}" (model: {ev.get("model", "")})'
    if etype == "observation":
        win = ev.get("active_window") or "Desktop"
        err = ev.get("capture_error")
        base = f'Step {step} • Viewing "{win}" ({ev.get("ui_element_count", 0)} UI items)'
        return f"{base} — Screen warning: {err}" if err else base
    if etype == "llm_response":
        parts: list[str] = []
        if ev.get("thought"):
            parts.append(f"Step {step} • Note: {ev['thought']}")
        for tc in ev.get("tool_calls", []):
            parts.append(f"Step {step} • {format_tool_call_human(tc.get('name', ''), tc.get('args', {}))}")
        return "\n".join(parts) if parts else None
    if etype == "tool_result":
        tool = ev.get("tool", "")
        res = ev.get("result") or {}
        ok = res.get("ok", True)
        if not ok:
            return f"Step {step} • {tool} failed: {res.get('error') or res.get('stderr') or 'Unknown error'}"
        if tool == "ask_user":
            return f'Step {step} • User answered: "{res.get("answer", "")}"'
        if tool == "focus_window":
            w = res.get("window") or {}
            return f'Step {step} • Focused window "{w.get("title", "")}"'
        if tool == "click_ui_element":
            el = res.get("element") or {}
            return f'Step {step} • Clicked {el.get("control_type", "element")} "{el.get("name", "")}"'
        if tool == "list_windows":
            wins = [w.get("title") for w in (res.get("windows") or [])[:5] if w.get("title")]
            return f"Step {step} • Found {len(res.get('windows') or [])} open windows ({', '.join(wins)})"
        if tool == "run_powershell":
            out = (res.get("stdout") or "").strip()
            return f"Step {step} • PowerShell output: {out[:160]}" if out else None
        return None
    if etype == "ask_user":
        return f'Agent asks: "{ev.get("question", "")}"'
    if etype == "user_answered":
        return f'You answered: "{ev.get("answer", "")}"'
    if etype == "stopped":
        return f"Stopped: {ev.get('reason', '')}"
    if etype == "meta_reflection":
        return f"Meta-Reasoner (Step {step}): {ev.get('reason', '')}"
    if etype == "finding_recorded":
        return f"Finding saved: {ev.get('finding', '')}"
    if etype == "run_finished":
        return f"Completed ({ev.get('status', '')}): {ev.get('summary', '')}"
    return None
