"""Interactive remote Playwright browser login session for mobile and cloud users."""

from __future__ import annotations

import queue
import threading
from pathlib import Path
from typing import Optional

from playwright.sync_api import sync_playwright

from desktop_agent.jobs.playwright_hunter import launch_persistent_browser


LOGIN_URLS = {
    "linkedin": "https://www.linkedin.com/login",
    "naukri": "https://www.naukri.com/nlogin/login",
}


class RemoteBrowserLoginSession:
    """Streams screenshots & forwards tap/type events so mobile/AWS users can sign in remotely."""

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
        self.platform: str = ""

    @property
    def active(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop_event.is_set())

    def start(self, platform: str = "linkedin") -> bool:
        target = LOGIN_URLS.get(platform.strip().lower(), LOGIN_URLS["linkedin"])
        if self.active:
            self._cmd_q.put(("goto", target))
            self.platform = platform.strip().lower()
            return True

        self._stop_event.clear()
        self.last_error = ""
        self.latest_frame = None
        self.platform = platform.strip().lower()
        while not self._cmd_q.empty():
            try:
                self._cmd_q.get_nowait()
            except queue.Empty:
                break
        self._thread = threading.Thread(
            target=self._worker,
            args=(target,),
            daemon=True,
            name=f"remote-login-{self.profile_dir.name}",
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        self._cmd_q.put(("stop", None))
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)

    def send_click(self, x: int, y: int) -> None:
        if self.active:
            self._cmd_q.put(("click", (int(x), int(y))))

    def send_text(self, text: str) -> None:
        if self.active:
            self._cmd_q.put(("type", str(text)))

    def send_key(self, key: str) -> None:
        if self.active:
            self._cmd_q.put(("press", str(key)))

    def _capture(self, page: object) -> None:
        try:
            img = page.screenshot(type="jpeg", quality=68)  # type: ignore[attr-defined]
            url = str(getattr(page, "url", "") or "")
            with self._lock:
                self.latest_frame = img
                self.current_url = url
        except Exception:
            pass

    def _worker(self, start_url: str) -> None:
        try:
            with sync_playwright() as pw:
                context = launch_persistent_browser(pw, self.profile_dir)
                try:
                    page = context.pages[0] if context.pages else context.new_page()
                    page.goto(start_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1200)
                    self._capture(page)

                    while not self._stop_event.is_set():
                        try:
                            cmd, arg = self._cmd_q.get(timeout=1.2)
                        except queue.Empty:
                            self._capture(page)
                            continue

                        if cmd == "stop":
                            break
                        if cmd == "goto":
                            page.goto(str(arg), wait_until="domcontentloaded", timeout=25000)
                            page.wait_for_timeout(900)
                        elif cmd == "click" and isinstance(arg, tuple):
                            x, y = int(arg[0]), int(arg[1])
                            page.mouse.click(x, y)
                            page.wait_for_timeout(500)
                        elif cmd == "type":
                            page.keyboard.type(str(arg), delay=35)
                            page.wait_for_timeout(300)
                        elif cmd == "press":
                            page.keyboard.press(str(arg))
                            page.wait_for_timeout(500)
                        self._capture(page)
                finally:
                    context.close()
        except Exception as exc:
            with self._lock:
                self.last_error = str(exc)
        finally:
            self._stop_event.set()
