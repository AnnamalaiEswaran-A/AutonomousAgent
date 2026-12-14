"""Floating always-on-top Status HUD that never steals focus from active desktop apps."""

from __future__ import annotations

import ctypes
import queue
import threading
try:
    import tkinter as tk
except Exception:
    tk = None  # type: ignore[assignment]
from typing import Optional

from desktop_agent.core.safety import SafetyController

user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080


class StatusHUD:
    """Small floating control pill in the top-right corner."""

    def __init__(self, safety: SafetyController, task: str):
        self.safety = safety
        self.task = task
        self._queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._closed = threading.Event()

    def start(self) -> None:
        if tk is None or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run_tk, daemon=True, name="status-hud")
        self._thread.start()

    def update(self, status_line: str, detail_line: str = "") -> None:
        self._queue.put((status_line, detail_line))

    def close(self) -> None:
        self._closed.set()

    def _run_tk(self) -> None:
        try:
            root = tk.Tk()
        except Exception:
            return

        root.title("Desktop Agent HUD")
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", 0.92)
        root.configure(bg="#141821")

        sw = root.winfo_screenwidth()
        width, height = 340, 112
        root.geometry(f"{width}x{height}+{max(0, sw - width - 16)}+16")

        # Mark window as non-activating so clicks/updates don't steal focus
        root.update_idletasks()
        try:
            hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
            ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        except Exception:
            pass

        header = tk.Label(
            root,
            text=f"AGENT: {self.task[:40]}{'...' if len(self.task) > 40 else ''}",
            fg="#7dd3fc",
            bg="#141821",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        header.pack(fill="x", padx=10, pady=(8, 2))

        status_var = tk.StringVar(value="Starting...")
        detail_var = tk.StringVar(value=f"Kill hotkey: {self.safety.safety_cfg.kill_hotkey}")

        tk.Label(root, textvariable=status_var, fg="#f8fafc", bg="#141821", font=("Segoe UI", 9), anchor="w").pack(
            fill="x", padx=10
        )
        tk.Label(root, textvariable=detail_var, fg="#94a3b8", bg="#141821", font=("Segoe UI", 8), anchor="w").pack(
            fill="x", padx=10, pady=(0, 6)
        )

        btn_row = tk.Frame(root, bg="#141821")
        btn_row.pack(fill="x", padx=10, pady=(0, 8))

        pause_btn = tk.Button(
            btn_row,
            text="Pause",
            bg="#334155",
            fg="#f8fafc",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            command=lambda: _toggle(),
        )
        pause_btn.pack(side="left")

        stop_btn = tk.Button(
            btn_row,
            text="STOP",
            bg="#dc2626",
            fg="#ffffff",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=12,
            command=lambda: self.safety.trigger_stop("Stopped via HUD button"),
        )
        stop_btn.pack(side="right")

        def _toggle() -> None:
            paused = self.safety.toggle_pause()
            pause_btn.configure(text="Resume" if paused else "Pause", bg="#d97706" if paused else "#334155")
            status_var.set("PAUSED" if paused else "Resumed...")

        def _poll() -> None:
            if self._closed.is_set():
                root.destroy()
                return
            try:
                while True:
                    st, dt = self._queue.get_nowait()
                    status_var.set(st[:48])
                    if dt:
                        detail_var.set(dt[:54])
            except queue.Empty:
                pass
            root.after(120, _poll)

        root.after(120, _poll)
        root.mainloop()
