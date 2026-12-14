"""Resume text extraction helper for PDF and plain-text resumes."""

from __future__ import annotations

from pathlib import Path


def clean_resume_path(path: str | Path) -> Path:
    raw = str(path).strip().strip('"').strip("'")
    return Path(raw).expanduser()


def extract_resume_text(path: str | Path, max_chars: int = 8000) -> str:
    """Extract readable text from a PDF or text resume file."""
    if not str(path).strip():
        return ""
    p = clean_resume_path(path)
    if not p.exists() or not p.is_file():
        return ""
    suffix = p.suffix.lower()
    if suffix == ".pdf":
        try:
            from pypdf import PdfReader

            reader = PdfReader(str(p))
            chunks = [page.extract_text() or "" for page in reader.pages]
            text = "\n".join(chunks).strip()
            return text[:max_chars]
        except Exception:
            return ""
    try:
        return p.read_text(encoding="utf-8", errors="replace").strip()[:max_chars]
    except Exception:
        return ""
