"""Application launching and Windows clipboard utilities."""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

from desktop_agent.perception import windows

_BROWSER_ALIASES = {
    "chrome",
    "chrome.exe",
    "google-chrome",
    "chromium",
    "chromium-browser",
    "msedge",
    "msedge.exe",
    "edge",
    "browser",
}


def _find_linux_browser() -> Optional[str]:
    for cand in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        path = shutil.which(cand)
        if path:
            return path
    search_globs = [
        "/root/.cache/ms-playwright/chromium-*/chrome-linux*/chrome",
        str(Path.home() / ".cache/ms-playwright/chromium-*/chrome-linux*/chrome"),
        "/ms-playwright/chromium-*/chrome-linux*/chrome",
    ]
    for pattern in search_globs:
        matches = sorted(glob.glob(pattern), reverse=True)
        if matches and os.access(matches[0], os.X_OK):
            return matches[0]
    return None


def launch_application(command: str, args: Optional[list[str]] = None) -> dict:
    """Launch a desktop application or executable asynchronously."""
    try:
        cmd_clean = (command or "").strip()
        if sys.platform != "win32":
            env = windows.get_subprocess_env()
            disp_tag = (windows.get_x_display() or "default").replace(":", "_")
            if cmd_clean.lower() in _BROWSER_ALIASES:
                browser_bin = _find_linux_browser()
                if not browser_bin:
                    return {"ok": False, "error": "No Chromium/Chrome executable found on Linux container."}
                profile_dir = Path(tempfile.gettempdir()) / f"desktop-agent-chrome-{disp_tag}"
                profile_dir.mkdir(parents=True, exist_ok=True)
                cmd_list = [
                    browser_bin,
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--window-size=1280,800",
                    "--window-position=0,0",
                    f"--user-data-dir={profile_dir}",
                    *(args or []),
                ]
                proc = subprocess.Popen(
                    cmd_list,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                time.sleep(0.8)
                rc = proc.poll()
                if rc is not None and rc != 0:
                    return {"ok": False, "error": f"Chromium exited immediately with code {rc}"}
                return {"ok": True, "pid": proc.pid, "command": browser_bin, "display": env.get("DISPLAY")}

            resolved = shutil.which(cmd_clean) or (cmd_clean if Path(cmd_clean).is_file() else None)
            if not resolved and not args:
                # Avoid spawning `/bin/sh` only to silently fail when an executable is missing
                first_tok = cmd_clean.split()[0] if cmd_clean else ""
                if not (first_tok and shutil.which(first_tok)):
                    return {"ok": False, "error": f"[Errno 2] Executable not found: {cmd_clean!r}"}
            cmd_list = [resolved or cmd_clean, *(args or [])]
            proc = subprocess.Popen(
                cmd_list if (args or resolved) else cmd_clean,
                shell=bool(not args and not resolved),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(0.25)
            rc = proc.poll()
            if rc is not None and rc != 0:
                return {"ok": False, "error": f"Process exited immediately with code {rc}"}
            return {"ok": True, "pid": proc.pid, "command": resolved or cmd_clean}

        cmd_list = [cmd_clean, *(args or [])]
        proc = subprocess.Popen(
            cmd_list if args else cmd_clean,
            shell=not bool(args),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"ok": True, "pid": proc.pid, "command": cmd_clean}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def get_clipboard_text() -> dict:
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", "Get-Clipboard -Raw"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {"ok": proc.returncode == 0, "text": proc.stdout or ""}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def set_clipboard_text(text: str) -> dict:
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; Set-Clipboard -Value ([Console]::In.ReadToEnd())",
            ],
            input=text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {"ok": proc.returncode == 0, "error": (proc.stderr or "").strip() or None}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
