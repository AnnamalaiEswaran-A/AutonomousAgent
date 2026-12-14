"""Application launching and Windows clipboard utilities."""

from __future__ import annotations

import subprocess
from typing import Optional


def launch_application(command: str, args: Optional[list[str]] = None) -> dict:
    """Launch a desktop application or executable asynchronously."""
    try:
        cmd_list = [command, *(args or [])]
        proc = subprocess.Popen(
            cmd_list if args else command,
            shell=not bool(args),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"ok": True, "pid": proc.pid, "command": command}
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
