"""Interactive Playwright browser session for direct LinkedIn & Naukri login."""

from __future__ import annotations

import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from playwright.sync_api import sync_playwright

from desktop_agent.jobs.playwright_hunter import launch_persistent_browser


LOGIN_URLS = {
    "linkedin": "https://www.linkedin.com/login",
    "naukri": "https://www.naukri.com/nlogin/login",
}


def _find_free_display(start: int = 100, end: int = 199) -> int:
    for d in range(start, end + 1):
        if not Path(f"/tmp/.X{d}-lock").exists() and not Path(f"/tmp/.X11-unix/X{d}").exists():
            return d
    return 100


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_tcp(port: int, timeout: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except OSError:
            time.sleep(0.15)
    return False


class RemoteBrowserLoginSession:
    """Opens an interactive Chrome browser window with LinkedIn & Naukri login pages."""

    def __init__(self, profile_dir: str | Path):
        self.profile_dir = Path(profile_dir).resolve()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._cmd_q: queue.Queue[tuple[str, object]] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.latest_frame: Optional[bytes] = None
        self.current_url: str = ""
        self.last_error: str = ""
        self.platform: str = "both"
        self.active_tab: str = "linkedin"
        self.vnc_port: Optional[int] = None
        self.mode: str = "idle"

    @property
    def active(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop_event.is_set())

    def start(self, platform: str = "both") -> bool:
        norm = (platform or "both").strip().lower()
        if norm not in {"linkedin", "naukri", "both"}:
            norm = "both"
        focus = "naukri" if norm == "naukri" else "linkedin"

        if self.active:
            self.active_tab = focus
            self._cmd_q.put(("tab", focus))
            self.platform = norm
            return True

        self._stop_event.clear()
        self.last_error = ""
        self.latest_frame = None
        self.vnc_port = None
        self.mode = "starting"
        self.platform = norm
        self.active_tab = focus
        while not self._cmd_q.empty():
            try:
                self._cmd_q.get_nowait()
            except queue.Empty:
                break
        self._thread = threading.Thread(
            target=self._worker,
            args=(focus,),
            daemon=True,
            name=f"remote-login-{self.profile_dir.name}",
        )
        self._thread.start()
        return True

    def switch_tab(self, platform: str) -> None:
        focus = "naukri" if (platform or "").strip().lower() == "naukri" else "linkedin"
        self.active_tab = focus
        if self.active:
            self._cmd_q.put(("tab", focus))

    def stop(self) -> None:
        self._stop_event.set()
        self._cmd_q.put(("stop", None))
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=6.0)
        self.vnc_port = None
        self.mode = "idle"

    def send_click(self, x: int, y: int) -> None:
        if self.active:
            self._cmd_q.put(("click", (int(x), int(y))))

    def send_text(self, text: str) -> None:
        if self.active:
            self._cmd_q.put(("type", str(text)))

    def send_key(self, key: str) -> None:
        if self.active:
            self._cmd_q.put(("press", str(key)))

    def status_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "mode": self.mode,
            "vnc_ready": self.vnc_port is not None,
            "active_tab": self.active_tab,
            "current_url": self.current_url,
            "last_error": self.last_error,
        }

    def _capture(self, page: Any) -> None:
        try:
            img = page.screenshot(type="jpeg", quality=68)
            url = str(getattr(page, "url", "") or "")
            with self._lock:
                self.latest_frame = img
                self.current_url = url
        except Exception:
            pass

    def _worker(self, initial_focus: str) -> None:
        procs: list[subprocess.Popen[Any]] = []
        launch_env: Optional[dict[str, str]] = None
        headless: Optional[bool] = None
        viewport_none = False

        try:
            has_xvfb = sys.platform != "win32" and bool(shutil.which("Xvfb")) and bool(shutil.which("x11vnc"))
            if has_xvfb:
                display_num = _find_free_display()
                display_str = f":{display_num}"
                xvfb_proc = subprocess.Popen(
                    ["Xvfb", display_str, "-screen", "0", "1366x840x24", "-ac", "+extension", "RANDR"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                procs.append(xvfb_proc)
                sock_path = Path(f"/tmp/.X11-unix/X{display_num}")
                for _ in range(30):
                    if sock_path.exists():
                        break
                    time.sleep(0.1)

                launch_env = {**os.environ, "DISPLAY": display_str}
                if shutil.which("openbox"):
                    ob_proc = subprocess.Popen(
                        ["openbox"],
                        env=launch_env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    procs.append(ob_proc)
                    time.sleep(0.3)

                port = _find_free_port()
                vnc_proc = subprocess.Popen(
                    [
                        "x11vnc",
                        "-display",
                        display_str,
                        "-listen",
                        "127.0.0.1",
                        "-rfbport",
                        str(port),
                        "-nopw",
                        "-forever",
                        "-shared",
                        "-noxdamage",
                    ],
                    env=launch_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                procs.append(vnc_proc)
                if _wait_tcp(port, timeout=6.0):
                    self.vnc_port = port
                    self.mode = "vnc"
                else:
                    self.mode = "screenshot"
                headless = False
                viewport_none = True
            elif sys.platform == "win32":
                headless = False
                viewport_none = True
                self.mode = "local_gui"
            else:
                self.mode = "screenshot"

            with sync_playwright() as pw:
                context = launch_persistent_browser(
                    pw,
                    self.profile_dir,
                    headless=headless,
                    env=launch_env,
                    viewport_none=viewport_none,
                )
                try:
                    li_page = context.pages[0] if context.pages else context.new_page()
                    nk_page = context.new_page()

                    for p, url in ((li_page, LOGIN_URLS["linkedin"]), (nk_page, LOGIN_URLS["naukri"])):
                        try:
                            p.goto(url, wait_until="domcontentloaded", timeout=25000)
                        except Exception:
                            pass

                    pages_map = {"linkedin": li_page, "naukri": nk_page}
                    active_page = pages_map.get(initial_focus, li_page)
                    try:
                        active_page.bring_to_front()
                    except Exception:
                        pass
                    active_page.wait_for_timeout(800)
                    self._capture(active_page)

                    while not self._stop_event.is_set():
                        try:
                            cmd, arg = self._cmd_q.get(timeout=1.2)
                        except queue.Empty:
                            self._capture(active_page)
                            continue

                        if cmd == "stop":
                            break
                        if cmd == "tab":
                            target_key = "naukri" if str(arg).lower() == "naukri" else "linkedin"
                            active_page = pages_map[target_key]
                            try:
                                active_page.bring_to_front()
                            except Exception:
                                pass
                            active_page.wait_for_timeout(300)
                        elif cmd == "goto":
                            u = str(arg)
                            if "naukri" in u.lower():
                                active_page = nk_page
                            else:
                                active_page = li_page
                            try:
                                active_page.bring_to_front()
                            except Exception:
                                pass
                            active_page.goto(u, wait_until="domcontentloaded", timeout=25000)
                            active_page.wait_for_timeout(800)
                        elif cmd == "click" and isinstance(arg, tuple):
                            x, y = int(arg[0]), int(arg[1])
                            active_page.mouse.click(x, y)
                            active_page.wait_for_timeout(400)
                        elif cmd == "type":
                            active_page.keyboard.type(str(arg), delay=30)
                            active_page.wait_for_timeout(250)
                        elif cmd == "press":
                            active_page.keyboard.press(str(arg))
                            active_page.wait_for_timeout(400)
                        self._capture(active_page)
                finally:
                    context.close()
        except Exception as exc:
            with self._lock:
                self.last_error = str(exc)
        finally:
            self.vnc_port = None
            self.mode = "idle"
            self._stop_event.set()
            for proc in reversed(procs):
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
