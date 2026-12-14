"""Win32 window enumeration, inspection, and focus helpers."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
from dataclasses import dataclass
from typing import Optional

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
    if user32 is None:
        return None
    hwnd = user32.GetForegroundWindow()
    return _get_window_info(hwnd)


def list_windows(visible_only: bool = True) -> list[WindowInfo]:
    if user32 is None:
        return []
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
        return None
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
    mapping = {
        "minimize": SW_MINIMIZE,
        "maximize": SW_MAXIMIZE,
        "restore": SW_RESTORE,
    }
    cmd = mapping.get(state.lower())
    if cmd is None or not user32.IsWindow(hwnd):
        return False
    return bool(user32.ShowWindow(hwnd, cmd))
