"""PowerShell execution controller with timeout and output truncation."""

from __future__ import annotations

import subprocess
from typing import Optional


def _truncate(text: str, limit: int = 8000) -> str:
    if len(text) <= limit:
        return text
    head = text[: limit // 2]
    tail = text[-limit // 2 :]
    return f"{head}\n... [truncated {len(text) - limit} chars] ...\n{tail}"


def run_powershell(command: str, timeout: int = 30, cwd: Optional[str] = None) -> dict:
    """Execute a PowerShell command and return exit code, stdout, and stderr."""
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            cwd=cwd or None,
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
