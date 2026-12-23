"""PowerShell execution controller with timeout and output truncation."""

from __future__ import annotations

import shutil
import subprocess
import sys
from typing import Optional

from desktop_agent.perception import windows


def _truncate(text: str, limit: int = 8000) -> str:
    if len(text) <= limit:
        return text
    head = text[: limit // 2]
    tail = text[-limit // 2 :]
    return f"{head}\n... [truncated {len(text) - limit} chars] ...\n{tail}"


def run_powershell(command: str, timeout: int = 30, cwd: Optional[str] = None) -> dict:
    """Execute PowerShell on Windows, or fall back to bash/sh inside Linux containers."""
    try:
        ps_bin = shutil.which("powershell") or shutil.which("pwsh")
        if ps_bin:
            argv = [ps_bin, "-NoProfile", "-NonInteractive", "-Command", command]
        elif sys.platform != "win32":
            shell_bin = shutil.which("bash") or "/bin/sh"
            argv = [shell_bin, "-lc" if "bash" in shell_bin else "-c", command]
        else:
            argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]

        proc = subprocess.run(
            argv,
            cwd=cwd or None,
            env=windows.get_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=max(1, min(timeout, 300)),
        )
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": _truncate((proc.stdout or "").strip()),
            "stderr": _truncate((proc.stderr or "").strip()),
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "exit_code": -1,
            "stdout": _truncate((exc.stdout or "") if isinstance(exc.stdout, str) else ""),
            "stderr": f"Command timed out after {timeout}s",
        }
    except Exception as exc:
        return {
            "ok": False,
            "exit_code": -1,
            "stdout": "",
            "stderr": str(exc),
        }
