"""Pure Win32 SendInput mouse and keyboard controller (DPI-aware, zero C-extension deps)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import shutil
import subprocess
import sys
import time

from desktop_agent.perception import windows

user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None

_X11_KEY_MAP: dict[str, str] = {
    "backspace": "BackSpace",
    "tab": "Tab",
    "enter": "Return",
    "return": "Return",
    "shift": "Shift_L",
    "ctrl": "Control_L",
    "control": "Control_L",
    "alt": "Alt_L",
    "menu": "Alt_L",
    "pause": "Pause",
    "capslock": "Caps_Lock",
    "esc": "Escape",
    "escape": "Escape",
    "space": "space",
    "pageup": "Prior",
    "pagedown": "Next",
    "end": "End",
    "home": "Home",
    "left": "Left",
    "up": "Up",
    "right": "Right",
    "down": "Down",
    "printscreen": "Print",
    "insert": "Insert",
    "delete": "Delete",
    "del": "Delete",
    "win": "Super_L",
    "lwin": "Super_L",
    "rwin": "Super_R",
    **{f"f{i}": f"F{i}" for i in range(1, 13)},
}


def _xdotool(*args: str, timeout: float = 10.0) -> str:
    if not shutil.which("xdotool"):
        raise RuntimeError("xdotool is required for GUI mouse/keyboard control on Linux.")
    proc = subprocess.run(
        ["xdotool", *args],
        env=windows.get_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        err = (proc.stderr or "").strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"xdotool {' '.join(args[:2])} failed: {err}")
    return (proc.stdout or "").strip()


def _resolve_x_key(key: str) -> str:
    k = key.strip()
    low = k.lower()
    if low in _X11_KEY_MAP:
        return _X11_KEY_MAP[low]
    if len(k) == 1:
        return k
    return k

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "printscreen": 0x2C,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
    "apps": 0x5D,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
}

EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C}


def get_cursor_pos() -> tuple[int, int] | None:
    if user32 is None:
        if sys.platform == "win32" or not windows.get_x_display() or not shutil.which("xdotool"):
            return None
        try:
            out = _xdotool("getmouselocation", "--shell", timeout=3.0)
            vals: dict[str, int] = {}
            for line in out.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    try:
                        vals[k.strip()] = int(v.strip())
                    except ValueError:
                        pass
            if "X" in vals and "Y" in vals:
                return vals["X"], vals["Y"]
        except Exception:
            return None
        return None
    pt = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        return None
    return int(pt.x), int(pt.y)


def _send_input(*inputs: INPUT) -> None:
    if user32 is None:
        raise RuntimeError("Win32 SendInput is only supported on Windows.")
    arr = (INPUT * len(inputs))(*inputs)
    user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


def _to_absolute_virtual(x: int, y: int) -> tuple[int, int]:
    if user32 is None:
        return int(x), int(y)
    vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    vw = max(1, user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    vh = max(1, user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    ax = int(round(((x - vx) * 65535) / max(1, vw - 1)))
    ay = int(round(((y - vy) * 65535) / max(1, vh - 1)))
    return max(0, min(65535, ax)), max(0, min(65535, ay))


def move_mouse(x: int, y: int) -> None:
    if user32 is None:
        _xdotool("mousemove", "--sync", str(int(x)), str(int(y)))
        return
    ax, ay = _to_absolute_virtual(x, y)
    inp = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=MOUSEINPUT(
                dx=ax,
                dy=ay,
                mouseData=0,
                dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                time=0,
                dwExtraInfo=0,
            )
        ),
    )
    _send_input(inp)


def click_mouse(x: int, y: int, button: str = "left", clicks: int = 1) -> None:
    if user32 is None:
        btn_map = {"left": "1", "middle": "2", "right": "3"}
        xbtn = btn_map.get(button.lower(), "1")
        _xdotool("mousemove", "--sync", str(int(x)), str(int(y)), "click", "--repeat", str(max(1, clicks)), xbtn)
        return
    move_mouse(x, y)
    time.sleep(0.03)
    btn = button.lower()
    if btn == "right":
        down_flag, up_flag = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    elif btn == "middle":
        down_flag, up_flag = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
    else:
        down_flag, up_flag = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

    for i in range(max(1, clicks)):
        _send_input(
            INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=down_flag))),
            INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=up_flag))),
        )
        if i + 1 < clicks:
            time.sleep(0.06)


def drag_mouse(x1: int, y1: int, x2: int, y2: int, duration: float = 0.25) -> None:
    if user32 is None:
        _xdotool("mousemove", "--sync", str(int(x1)), str(int(y1)), "mousedown", "1", "mousemove", "--sync", str(int(x2)), str(int(y2)), "mouseup", "1")
        return
    move_mouse(x1, y1)
    time.sleep(0.03)
    _send_input(INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN))))
    steps = max(5, int(duration / 0.02))
    for i in range(1, steps + 1):
        nx = int(round(x1 + (x2 - x1) * (i / steps)))
        ny = int(round(y1 + (y2 - y1) * (i / steps)))
        move_mouse(nx, ny)
        time.sleep(duration / steps)
    _send_input(INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP))))


def scroll_mouse(dx: int = 0, dy: int = 0, x: int | None = None, y: int | None = None) -> None:
    if user32 is None:
        if x is not None and y is not None:
            _xdotool("mousemove", "--sync", str(int(x)), str(int(y)))
        if dy != 0:
            btn = "4" if dy > 0 else "5"
            reps = max(1, min(12, abs(int(dy))))
            _xdotool("click", "--repeat", str(reps), btn)
        if dx != 0:
            btn = "6" if dx < 0 else "7"
            reps = max(1, min(12, abs(int(dx))))
            _xdotool("click", "--repeat", str(reps), btn)
        return
    if x is not None and y is not None:
        move_mouse(x, y)
        time.sleep(0.02)
    if dy != 0:
        _send_input(
            INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(mi=MOUSEINPUT(mouseData=ctypes.c_ulong(dy * 120).value, dwFlags=MOUSEEVENTF_WHEEL)),
            )
        )
    if dx != 0:
        _send_input(
            INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(mi=MOUSEINPUT(mouseData=ctypes.c_ulong(dx * 120).value, dwFlags=MOUSEEVENTF_HWHEEL)),
            )
        )


def _resolve_vk(key: str) -> int:
    k = key.strip().lower()
    if k in VK_MAP:
        return VK_MAP[k]
    if len(k) == 1:
        vk = user32.VkKeyScanW(ord(k)) & 0xFF
        if vk != 0xFF:
            return vk
        return ord(k.upper())
    raise ValueError(f"Unsupported key name: {key!r}")


def _key_event(vk: int, key_up: bool = False) -> INPUT:
    flags = KEYEVENTF_KEYUP if key_up else 0
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    return INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(wVk=vk, dwFlags=flags)))


def press_key(key: str) -> None:
    if user32 is None:
        _xdotool("key", "--clearmodifiers", _resolve_x_key(key))
        return
    vk = _resolve_vk(key)
    _send_input(_key_event(vk, False), _key_event(vk, True))


def send_hotkey(keys: list[str]) -> None:
    if not keys:
        return
    if user32 is None:
        combo = "+".join(_resolve_x_key(k) for k in keys)
        _xdotool("key", "--clearmodifiers", combo)
        return
    vks = [_resolve_vk(k) for k in keys]
    for vk in vks:
        _send_input(_key_event(vk, False))
        time.sleep(0.015)
    for vk in reversed(vks):
        _send_input(_key_event(vk, True))
        time.sleep(0.015)


def type_text(text: str, press_enter: bool = False, interval: float = 0.004) -> None:
    if user32 is None:
        if text:
            _xdotool("type", "--clearmodifiers", "--delay", "10", "--", text)
        if press_enter:
            time.sleep(0.03)
            press_key("enter")
        return
    for ch in text:
        if ch == "\n":
            press_key("enter")
            continue
        if ch == "\t":
            press_key("tab")
            continue
        code = ord(ch)
        down = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(wScan=code, dwFlags=KEYEVENTF_UNICODE)))
        up = INPUT(
            type=INPUT_KEYBOARD,
            union=_INPUT_UNION(ki=KEYBDINPUT(wScan=code, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)),
        )
        _send_input(down, up)
        if interval > 0:
            time.sleep(interval)
    if press_enter:
        time.sleep(0.02)
        press_key("enter")
