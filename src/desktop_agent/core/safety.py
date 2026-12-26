"""Safety guardrails: Win32 global kill-switch hotkey, corner failsafe, and stall detection."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from desktop_agent.actions.input_ctrl import get_cursor_pos
from desktop_agent.config import AgentConfig, SafetyConfig

user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012


def _parse_hotkey(spec: str) -> tuple[int, int]:
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    mods = 0
    vk = 0
    for part in parts:
        if part in {"ctrl", "control"}:
            mods |= MOD_CONTROL
        elif part == "alt":
            mods |= MOD_ALT
        elif part == "shift":
            mods |= MOD_SHIFT
        elif part in {"win", "super"}:
            mods |= MOD_WIN
        elif len(part) == 1:
            vk = ord(part.upper())
        else:
            vk = 0x58  # Default 'X'
    return mods, vk or 0x58


@dataclass
class StallDetector:
    """Detects repeated identical/stalled actions and aborts after max_try stuck retries."""

    threshold: int = 3
    max_try: int = 5
    history: list[tuple[str, str, bool]] = field(default_factory=list)
    stuck_tries: int = 0
    should_abort: bool = False

    def record(
        self,
        screen_hash: str,
        tool_name: str,
        args: dict[str, Any],
        ok: bool = True,
    ) -> Optional[str]:
        sig = f"{tool_name}:{json.dumps(args, sort_keys=True, default=str)}"
        prev_hash = self.history[-1][0] if self.history else None
        prev_sig = self.history[-1][1] if self.history else None
        self.history.append((screen_hash, sig, ok))

        # Progress occurred only when both the screen changed AND we aren't repeating the exact same action
        if prev_hash is not None and screen_hash != prev_hash and sig != prev_sig and ok:
            self.stuck_tries = 0
            self.should_abort = False

        if len(self.history) < self.threshold:
            return None

        recent = self.history[-self.threshold :]
        hashes = {h for h, _, _ in recent}
        sigs = {s for _, s, _ in recent}
        all_failed = all(not success for _, _, success in recent)

        stall_reason: Optional[str] = None
        if len(sigs) == 1 and tool_name not in {"scroll", "wait"}:
            stall_reason = (
                f"STALL DETECTED: You repeated {tool_name} with the exact same arguments {self.threshold} times."
            )
        elif len(hashes) == 1 and len(sigs) == 1:
            stall_reason = (
                f"STALL DETECTED: You repeated {tool_name} {self.threshold} times with no screen change."
            )
        elif all_failed:
            stall_reason = (
                f"REPEATED FAILURES: The last {self.threshold} tool calls failed."
            )
        else:
            # Catch repeating multi-step cycles (A->B->A->B or A->B->C->A->B->C) before generic visual stall
            hist_sigs = [s for _, s, _ in self.history]
            hist_hashes = [h for h, _, _ in self.history]
            for period in (2, 3, 4):
                if len(hist_sigs) >= period * 2:
                    tail_a = hist_sigs[-period:]
                    tail_b = hist_sigs[-period * 2 : -period]
                    if tail_a == tail_b and not all(s.startswith(("scroll:", "wait:")) for s in tail_a):
                        if len(set(hist_hashes[-period * 2 :])) <= max(2, period):
                            stall_reason = (
                                f"CYCLE DETECTED: Repeating a {period}-step action loop "
                                f"({', '.join(s.split(':', 1)[0] for s in tail_a)}) without reaching your goal."
                            )
                            break
            if stall_reason is None and len(hashes) == 1 and self.threshold >= 2 and len(self.history) >= self.threshold + 1:
                last_n = {h for h, _, _ in self.history[-(self.threshold + 1) :]}
                if len(last_n) == 1:
                    stall_reason = "VISUAL STALL: The screen has not changed over the last several actions."
            if stall_reason is None and len(self.history) >= max(6, self.threshold * 2):
                recent_w = self.history[-6:]
                uniq_h = {h for h, _, _ in recent_w}
                if len(uniq_h) <= 2 and any(not s.startswith(("scroll:", "wait:")) for _, s, _ in recent_w):
                    stall_reason = "NO-PROGRESS STREAK: 6 consecutive actions left the screen almost unchanged."

        if stall_reason is None:
            return None

        self.stuck_tries += 1
        if self.stuck_tries >= max(1, self.max_try):
            self.should_abort = True
            return (
                f"MAX_TRY REACHED ({self.stuck_tries}/{self.max_try}): {stall_reason} "
                "Exiting stuck loop."
            )

        return (
            f"{stall_reason} (Retry {self.stuck_tries}/{self.max_try}) "
            "Try a different approach: scroll down inside a dialog/page (e.g. scroll dy=-5 at x=500,y=500), "
            "click a UI element by ID, focus_window, or call ask_user(question) for help."
        )


class SafetyController:
    """Manages emergency stop hotkey, mouse corner failsafe, pause/resume, and supervised checks."""

    def __init__(
        self,
        agent_cfg: AgentConfig,
        safety_cfg: SafetyConfig,
        confirm_prompt: Optional[Callable[[str, dict[str, Any]], bool]] = None,
    ):
        self.agent_cfg = agent_cfg
        self.safety_cfg = safety_cfg
        self.confirm_prompt = confirm_prompt
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.stop_reason: str = ""
        self._hotkey_thread: Optional[threading.Thread] = None
        self._hotkey_tid: Optional[int] = None

    def start_hotkey_listener(self) -> None:
        if user32 is None or not hasattr(ctypes, "windll") or self._hotkey_thread is not None:
            return
        mods, vk = _parse_hotkey(self.safety_cfg.kill_hotkey)

        def _worker() -> None:
            self._hotkey_tid = ctypes.windll.kernel32.GetCurrentThreadId()
            hotkey_id = 1
            registered = bool(user32.RegisterHotKey(None, hotkey_id, mods, vk))
            if not registered:
                return
            try:
                msg = wintypes.MSG()
                while not self.stop_event.is_set():
                    res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                    if res <= 0:
                        break
                    if msg.message == WM_HOTKEY and msg.wParam == hotkey_id:
                        self.trigger_stop(f"Emergency hotkey pressed ({self.safety_cfg.kill_hotkey})")
                        break
            finally:
                user32.UnregisterHotKey(None, hotkey_id)

        self._hotkey_thread = threading.Thread(target=_worker, daemon=True, name="kill-hotkey")
        self._hotkey_thread.start()

    def stop_hotkey_listener(self) -> None:
        if self._hotkey_tid is not None:
            try:
                user32.PostThreadMessageW(self._hotkey_tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        self._hotkey_thread = None
        self._hotkey_tid = None

    def trigger_stop(self, reason: str = "Stopped by user") -> None:
        if not self.stop_reason:
            self.stop_reason = reason
        self.stop_event.set()
        self.pause_event.clear()

    def toggle_pause(self) -> bool:
        if self.pause_event.is_set():
            self.pause_event.clear()
            return False
        self.pause_event.set()
        return True

    def check_failsafe(self) -> bool:
        """Return True if execution should halt (stop requested or mouse in top-left corner)."""
        if self.stop_event.is_set():
            return True
        if self.safety_cfg.corner_failsafe:
            pos = get_cursor_pos()
            if pos is not None and pos[0] <= 2 and pos[1] <= 2:
                self.trigger_stop("Corner failsafe triggered (cursor at top-left 0,0)")
                return True
        return False

    def wait_if_paused(self) -> bool:
        """Block while paused; returns False if stop was requested while waiting."""
        while self.pause_event.is_set():
            if self.stop_event.wait(timeout=0.15):
                return False
        return not self.stop_event.is_set()

    def approve_action(self, tool_name: str, args: dict[str, Any]) -> bool:
        """Check whether an action is allowed under current autonomy mode."""
        if self.agent_cfg.mode == "autonomous":
            return True

        needs_confirm = False
        if tool_name == "run_powershell":
            cmd_lower = str(args.get("command", "")).lower()
            for pat in self.safety_cfg.confirm_patterns:
                if pat.lower() in cmd_lower:
                    needs_confirm = True
                    break
        elif tool_name == "write_file":
            needs_confirm = False  # File writes are logged; destructive ones via shell trigger confirm

        if not needs_confirm:
            return True
        if self.confirm_prompt is None:
            return False
        return self.confirm_prompt(tool_name, args)
