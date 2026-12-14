"""Direct file system actions for fast, deterministic file manipulation."""

from __future__ import annotations

from pathlib import Path


def read_file_content(path: str, max_chars: int = 16000) -> dict:
    p = Path(path).expanduser()
    if not p.exists():
        return {"ok": False, "error": f"File not found: {p}"}
    if not p.is_file():
        return {"ok": False, "error": f"Not a file: {p}"}
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
        truncated = len(text) > max_chars
        return {
            "ok": True,
            "path": str(p.resolve()),
            "truncated": truncated,
            "content": text[:max_chars],
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def write_file_content(path: str, content: str, append: bool = False) -> dict:
    p = Path(path).expanduser()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if append:
            with p.open("a", encoding="utf-8") as f:
                f.write(content)
        else:
            p.write_text(content, encoding="utf-8")
        return {"ok": True, "path": str(p.resolve()), "bytes_written": len(content.encode("utf-8"))}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def list_directory(path: str = ".", max_entries: int = 200) -> dict:
    p = Path(path).expanduser()
    if not p.exists():
        return {"ok": False, "error": f"Path not found: {p}"}
    if not p.is_dir():
        return {"ok": False, "error": f"Not a directory: {p}"}
    entries = []
    for idx, child in enumerate(sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))):
        if idx >= max_entries:
            break
        entries.append(
            {
                "name": child.name,
                "type": "dir" if child.is_dir() else "file",
                "size": child.stat().st_size if child.is_file() else None,
            }
        )
    return {"ok": True, "path": str(p.resolve()), "entries": entries}
