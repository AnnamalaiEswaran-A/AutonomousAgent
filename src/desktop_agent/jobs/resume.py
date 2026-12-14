"""Resume text extraction helper for PDF and plain-text resumes."""

from __future__ import annotations

import re
from pathlib import Path


def clean_resume_path(path: str | Path) -> Path:
    raw = str(path).strip().strip('"').strip("'")
    return Path(raw).expanduser()


def extract_current_company_from_resume(resume_text: str) -> str:
    """Best-effort extraction of the candidate's current employer from resume text."""
    if not resume_text or not resume_text.strip():
        return ""
    lines = [ln.strip() for ln in resume_text.splitlines() if ln.strip()]

    # 1. Explicit label e.g. "Current Company: Acme Corp"
    for ln in lines[:40]:
        m = re.search(
            r"(?:current\s+(?:company|employer|organization)|working\s+at|employed\s+at)\s*[:\-–]\s*([A-Za-z0-9][A-Za-z0-9 &.,'()-]{1,60})",
            ln,
            re.IGNORECASE,
        )
        if m:
            cand = re.split(r"[|•(\[]", m.group(1))[0].strip(" ,.-")
            if len(cand) >= 2:
                return cand

    # 2. Experience entry containing "Present" / "Till Date" / "Current"
    present_re = re.compile(r"\b(?:present|till\s*date|till\s*now|ongoing|currently)\b", re.IGNORECASE)
    for idx, ln in enumerate(lines):
        if not present_re.search(ln):
            continue
        # Check same line before date or delimiters ("Company | Role | 2023 - Present" / "Role at Company")
        at_m = re.search(r"\bat\s+([A-Z][A-Za-z0-9 &.,'()-]{1,50})", ln)
        if at_m:
            cand = re.split(r"\s*[|(–-]\s*(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|\d{4}|present)", at_m.group(1), flags=re.IGNORECASE)[0].strip(" ,.-|")
            if len(cand) >= 2:
                return cand
        parts = [p.strip() for p in re.split(r"\s*[|•–—-]\s*", ln) if p.strip()]
        role_hint = re.compile(r"\b(?:engineer|developer|intern|lead|manager|analyst|consultant|architect|specialist|associate|present|till|20\d{2})\b", re.IGNORECASE)
        for p in parts:
            if not re.search(r"\b(?:present|till|20\d{2}|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b", p, re.IGNORECASE) and not role_hint.search(p):
                if 2 <= len(p) <= 55:
                    return p.strip(" ,.-")
        # Check immediate preceding line (common format: "Acme Corp\nSoftware Engineer | 2024 - Present")
        if idx > 0:
            prev = lines[idx - 1]
            prev_clean = re.split(r"\s*[|•]\s*", prev)[0].strip(" ,.-")
            if 2 <= len(prev_clean) <= 55 and not role_hint.search(prev_clean):
                return prev_clean
    return ""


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
