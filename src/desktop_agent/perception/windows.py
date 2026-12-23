"""Win32 window enumeration, inspection, and focus helpers."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import Optional

_display_tls = threading.local()


def set_x_display(display: Optional[str]) -> None:
    """Bind an X11 DISPLAY string (e.g. ':99') for the current worker thread."""
    _display_tls.display = display


def get_x_display() -> Optional[str]:
    """Return the active thread's X11 DISPLAY or process-wide DISPLAY."""
    val = getattr(_display_tls, "display", None)
    if val:
        return str(val)
    env_val = (os.environ.get("DISPLAY") or "").strip()
    return env_val or None


def get_subprocess_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    """Build a subprocess environment containing the active DISPLAY when present."""
    env = dict(os.environ)
    disp = get_x_display()
    if disp:
        env["DISPLAY"] = disp
    if extra:
        env.update(extra)
    return env

user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None
kernel32 = ctypes.windll.kernel32 if hasattr(ctypes, "windll") else None
psapi = ctypes.windll.psapi if hasattr(ctypes, "windll") else None

SW_MINIMIZE = 6
SW_MAXIMIZE = 3
SW_RESTORE = 9


def enable_dpi_awareness() -> None:
    """Enable Per-Monitor V2 DPI awareness so coordinates match physical pixels."""
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


@dataclass
class WindowInfo:
    hwnd: int
    title: str
    pid: int
    process_name: str
    rect: tuple[int, int, int, int]  # left, top, right, bottom

    @property
    def width(self) -> int:
        return max(0, self.rect[2] - self.rect[0])

    @property
    def height(self) -> int:
        return max(0, self.rect[3] - self.rect[1])

    def to_dict(self) -> dict:
        return {
            "hwnd": self.hwnd,
            "title": self.title,
            "pid": self.pid,
            "process_name": self.process_name,
            "rect": list(self.rect),
        }


def _get_process_name(pid: int) -> str:
    if pid <= 0:
        return ""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value.rsplit("\\", 1)[-1]
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _get_window_info(hwnd: int) -> Optional[WindowInfo]:
    if not hwnd or not user32.IsWindow(hwnd):
        return None
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return None
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    title = buf.value.strip()
    if not title:
        return None

    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    proc_name = _get_process_name(pid.value)
    return WindowInfo(
        hwnd=int(hwnd),
        title=title,
        pid=int(pid.value),
        process_name=proc_name,
        rect=(rect.left, rect.top, rect.right, rect.bottom),
    )


def get_active_window() -> Optional[WindowInfo]:
    if user32 is not None:
        hwnd = user32.GetForegroundWindow()
        return _get_window_info(hwnd)
    return _linux_get_active_window()


def list_windows(visible_only: bool = True) -> list[WindowInfo]:
    if user32 is None:
        return _linux_list_windows()
    windows: list[WindowInfo] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd: int, _lparam: int) -> bool:
        if visible_only and not user32.IsWindowVisible(hwnd):
            return True
        info = _get_window_info(hwnd)
        if info and info.width > 0 and info.height > 0:
            windows.append(info)
        return True

    user32.EnumWindows(EnumWindowsProc(_callback), 0)
    return windows


def focus_window(title_substring: Optional[str] = None, hwnd: Optional[int] = None) -> Optional[WindowInfo]:
    if user32 is None:
        return _linux_focus_window(title_substring=title_substring, hwnd=hwnd)
    target: Optional[WindowInfo] = None
    if hwnd is not None:
        target = _get_window_info(hwnd)
    elif title_substring:
        needle = title_substring.lower()
        for win in list_windows(visible_only=True):
            if needle in win.title.lower() or needle in win.process_name.lower():
                target = win
                break
    if target is None:
        return None

    if user32.IsIconic(target.hwnd):
        user32.ShowWindow(target.hwnd, SW_RESTORE)

    fg_hwnd = user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
    cur_tid = kernel32.GetCurrentThreadId()
    attached = False
    if fg_tid and fg_tid != cur_tid:
        attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
    try:
        user32.BringWindowToTop(target.hwnd)
        user32.SetForegroundWindow(target.hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(cur_tid, fg_tid, False)
    return _get_window_info(target.hwnd)


def set_window_state(hwnd: int, state: str) -> bool:
    if user32 is None:
        return _linux_set_window_state(hwnd, state)
    mapping = {
        "minimize": SW_MINIMIZE,
        "maximize": SW_MAXIMIZE,
        "restore": SW_RESTORE,
    }
    cmd = mapping.get(state.lower())
    if cmd is None or not user32.IsWindow(hwnd):
        return False
    return bool(user32.ShowWindow(hwnd, cmd))


def _xdotool_out(*args: str) -> str:
    if sys.platform == "win32" or not get_x_display() or not shutil.which("xdotool"):
        return ""
    try:
        proc = subprocess.run(
            ["xdotool", *args],
            env=get_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=3,
        )
        return (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def _linux_window_info(wid: int) -> Optional[WindowInfo]:
    title = _xdotool_out("getwindowname", str(wid))
    if not title:
        return None
    geo_raw = _xdotool_out("getwindowgeometry", "--shell", str(wid))
    geo: dict[str, int] = {}
    for line in geo_raw.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            try:
                geo[k.strip()] = int(v.strip())
            except ValueError:
                pass
    x = geo.get("X", 0)
    y = geo.get("Y", 0)
    w = geo.get("WIDTH", 0)
    h = geo.get("HEIGHT", 0)
    if w <= 0 or h <= 0:
        return None
    pid_raw = _xdotool_out("getwindowpid", str(wid))
    pid = int(pid_raw) if pid_raw.isdigit() else 0
    return WindowInfo(
        hwnd=int(wid),
        title=title,
        pid=pid,
        process_name="chrome" if "chrom" in title.lower() else "x11-app",
        rect=(x, y, x + w, y + h),
    )


def _linux_get_active_window() -> Optional[WindowInfo]:
    raw = _xdotool_out("getactivewindow")
    if raw.isdigit():
        return _linux_window_info(int(raw))
    wins = _linux_list_windows()
    return wins[0] if wins else None


def _linux_list_windows() -> list[WindowInfo]:
    raw = _xdotool_out("search", "--onlyvisible", "--name", ".*")
    wins: list[WindowInfo] = []
    for tok in raw.splitlines():
        tok = tok.strip()
        if tok.isdigit():
            info = _linux_window_info(int(tok))
            if info:
                wins.append(info)
    return wins


def _linux_focus_window(title_substring: Optional[str] = None, hwnd: Optional[int] = None) -> Optional[WindowInfo]:
    target_id: Optional[int] = hwnd
    if target_id is None and title_substring:
        needle = title_substring.lower()
        for w in _linux_list_windows():
            if needle in w.title.lower() or needle in w.process_name.lower():
                target_id = w.hwnd
                break
    if target_id is None:
        return None
    _xdotool_out("windowactivate", "--sync", str(target_id))
    return _linux_window_info(target_id)


def _linux_set_window_state(hwnd: int, state: str) -> bool:
    st = state.lower()
    if st == "minimize":
        _xdotool_out("windowminimize", str(hwnd))
        return True
    if st == "maximize":
        _xdotool_out("windowsize", str(hwnd), "100%", "100%")
        return True
    if st == "restore":
        _xdotool_out("windowactivate", str(hwnd))
        return True
    return False
