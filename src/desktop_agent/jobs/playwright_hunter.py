"""Playwright DOM automation engine for LinkedIn Easy Apply, Naukri, and LinkedIn Referrals."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from urllib.parse import quote_plus

from playwright.sync_api import BrowserContext, Page, sync_playwright

from desktop_agent.jobs.resume import (
    clean_resume_path,
    extract_current_company_from_resume,
    extract_resume_text,
)
from desktop_agent.jobs.tracker import JobProfile, JobTrackerDB
from desktop_agent.llm.base import BaseLLMClient, ChatTurn
from desktop_agent.logging_utils import RunRecorder


_EXTRACT_MODAL_FIELDS_JS = r"""
(rootSelector) => {
  const candidates = Array.from(document.querySelectorAll(rootSelector));
  const isVisible = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    return (el.offsetParent !== null || el.open) && r.width > 0 && r.height > 0;
  };
  const root =
    candidates.find(el => isVisible(el) && el.querySelector('form, input, select, fieldset')) ||
    candidates.find(el => isVisible(el)) ||
    candidates[0] ||
    document;
  const fields = [];
  const seen = new Set();

  const getLabel = (el) => {
    if (el.id) {
      const lbl = root.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
    }
    const parentLabel = el.closest('label');
    if (parentLabel && parentLabel.innerText.trim()) return parentLabel.innerText.trim();
    const fs = el.closest('fieldset');
    if (fs && fs.querySelectorAll('fieldset').length <= 1) {
      const leg = fs.querySelector('legend, span[aria-hidden="true"], .fb-dash-form-element__label');
      if (leg && leg.innerText.trim()) return leg.innerText.trim();
    }
    const dedicated = el.closest('.fb-dash-form-element, .jobs-easy-apply-form-element, .form-group');
    if (dedicated && dedicated.querySelectorAll('input:not([type="hidden"]), select, textarea').length <= 1) {
      const lbl = dedicated.querySelector('label, span.t-14, span.fb-dash-form-element__label');
      if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
    }
    let p = el.parentElement;
    for (let depth = 0; p && p !== root && depth < 4; depth++, p = p.parentElement) {
      if (p.querySelectorAll('input:not([type="hidden"]), select, textarea').length > 1) break;
      const lbl = p.querySelector('label, span.t-14, span.fb-dash-form-element__label');
      if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
    }
    return el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.name || '';
  };

  // Radio groups (fieldsets, role="radiogroup", or ungrouped name sets)
  const getRadioOptionText = (r) => {
    const lbl = r.id ? root.querySelector(`label[for="${CSS.escape(r.id)}"]`) : r.closest('label');
    const lblTxt = lbl ? (lbl.innerText || '').trim() : '';
    if (lblTxt) return lblTxt;
    // LinkedIn SDUI renders an empty <label for="..."> circle next to a sibling wrapper containing <p>Yes</p>
    let anc = r.parentElement;
    for (let d = 0; d < 5 && anc && anc !== root; d++, anc = anc.parentElement) {
      if (anc.tagName === 'FIELDSET' || anc.getAttribute('role') === 'radiogroup') break;
      if (anc.querySelectorAll('input[type="radio"]').length > 1) break;
      const t = (anc.innerText || '').trim().replace(/\s+/g, ' ');
      if (t) return t;
    }
    const rawVal = (r.value || '').trim();
    return (rawVal && rawVal.toLowerCase() !== 'on') ? rawVal : '';
  };
  const addRadioGroup = (radios, labelHint, fsIdx) => {
    if (!radios.length) return;
    const label = (labelHint || getLabel(radios[0])).slice(0, 220);
    const key = 'radio:' + label;
    if (seen.has(key)) return;
    seen.add(key);
    const checked = radios.find(r => r.checked);
    const optionItems = radios.map(r => ({
      text: getRadioOptionText(r),
      elId: r.id || '',
      name: r.name || '',
      value: r.value || ''
    })).filter(x => x.text);
    const options = optionItems.map(x => x.text);
    fields.push({
      id: fsIdx >= 0 ? `fs_${fsIdx}` : `rg_${fields.length}`,
      kind: 'radio',
      label,
      options,
      optionItems,
      fsIdx,
      value: checked ? (getRadioOptionText(checked) || checked.value || 'checked') : '',
      selector: fsIdx >= 0 ? `fieldset:nth-of-type(${fsIdx + 1})` : ''
    });
  };
  root.querySelectorAll('fieldset').forEach((fs, idx) => {
    const leg = fs.querySelector('legend, span[aria-hidden="true"], .fb-dash-form-element__label');
    addRadioGroup(Array.from(fs.querySelectorAll('input[type="radio"]')), leg ? leg.innerText.trim() : '', idx);
  });
  root.querySelectorAll('[role="radiogroup"]').forEach(rg => {
    addRadioGroup(Array.from(rg.querySelectorAll('input[type="radio"]')), rg.getAttribute('aria-label') || '', -1);
  });
  const byName = new Map();
  root.querySelectorAll('input[type="radio"]').forEach(r => {
    if (r.closest('fieldset') || r.closest('[role="radiogroup"]')) return;
    const k = r.name || ('anon_' + (r.id || fields.length));
    if (!byName.has(k)) byName.set(k, []);
    byName.get(k).push(r);
  });
  byName.forEach(radios => addRadioGroup(radios, '', -1));

  // Select dropdowns
  root.querySelectorAll('select').forEach((sel, idx) => {
    const label = getLabel(sel).slice(0, 220);
    const options = Array.from(sel.options).map(o => o.text.trim()).filter(Boolean);
    const val = sel.selectedIndex >= 0 ? (sel.options[sel.selectedIndex]?.text.trim() || '') : '';
    fields.push({
      id: `sel_${idx}`,
      kind: 'select',
      label,
      options,
      value: val,
      name: sel.name || '',
      elId: sel.id || ''
    });
  });

  // Checkboxes (native input[type="checkbox"] OR custom role="checkbox"; skip Top Choice or Follow credits)
  root.querySelectorAll('input[type="checkbox"], [role="checkbox"]').forEach((chk, idx) => {
    const isRole = chk.getAttribute('role') === 'checkbox';
    const isChecked = isRole ? (chk.getAttribute('aria-checked') === 'true') : Boolean(chk.checked);
    const label = (getLabel(chk) || chk.innerText || '').trim().slice(0, 220);
    if (!label || /follow\s+|top choice/i.test(label)) return;
    if (isChecked) return;
    fields.push({
      id: `chk_${idx}`,
      kind: 'checkbox',
      label,
      options: ['checked'],
      value: isChecked ? 'checked' : '',
      name: chk.name || '',
      elId: chk.id || '',
      isRoleCheckbox: isRole
    });
  });

  // Text / number / tel / email / textarea
  root.querySelectorAll('input:not([type="hidden"]):not([type="radio"]):not([type="checkbox"]):not([type="file"]):not([type="submit"]), textarea').forEach((inp, idx) => {
    const r = inp.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) return;
    const label = getLabel(inp).slice(0, 220);
    const isCombobox = inp.getAttribute('role') === 'combobox' || Boolean(inp.getAttribute('aria-autocomplete'));
    const containerText = (inp.closest('.fb-dash-form-element, .jobs-easy-apply-form-element, .form-group, div')?.innerText || '');
    const mMax = containerText.match(/Maximum\s+(\d+)\s+characters/i) || containerText.match(/(\d+)\s*\/\s*(\d+)/);
    const maxLen = inp.maxLength > 0 && inp.maxLength < 10000 ? inp.maxLength : (mMax ? parseInt(mMax[mMax.length - 1], 10) : 0);
    fields.push({
      id: `inp_${idx}`,
      kind: inp.tagName.toLowerCase() === 'textarea' ? 'textarea' : (inp.type || 'text'),
      label,
      options: [],
      value: (inp.value || '').trim(),
      name: inp.name || '',
      elId: inp.id || '',
      isCombobox,
      maxLen: maxLen || 0
    });
  });

  // File inputs
  root.querySelectorAll('input[type="file"]').forEach((inp, idx) => {
    fields.push({
      id: `file_${idx}`,
      kind: 'file',
      label: getLabel(inp).slice(0, 220) || 'Resume upload',
      options: [],
      value: inp.files?.length ? inp.files[0].name : '',
      elId: inp.id || ''
    });
  });

  return fields;
}
"""


_NAUKRI_DRAWER_SELECTOR = (
    "div[class*='chatbot'], div.chatbot_Drawer, div[class*='apply-questions'], "
    "div[class*='botDrawer'], div[class*='questionnaire'], "
    "div[role='dialog']:has(input, button, textarea, label)"
)

_EXTRACT_NAUKRI_CHAT_JS = r"""
() => {
  const candidates = Array.from(document.querySelectorAll(
    'div[class*="chatbot"], div.chatbot_Drawer, div[class*="apply-questions"], div[class*="botDrawer"], div[class*="questionnaire"], div[role="dialog"]'
  ));
  const isVisible = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    return (el.offsetParent !== null || getComputedStyle(el).position === 'fixed') && r.width > 40 && r.height > 40;
  };
  const drawer = candidates.find(el => isVisible(el) && (el.innerText || '').trim().length > 0) || candidates.find(isVisible);
  if (!drawer) return null;
  const text = (drawer.innerText || '').trim();
  const chips = Array.from(drawer.querySelectorAll('button, span[class*="chip"], div[class*="chip"], label, li, input[type="radio"] + label, input[type="checkbox"] + label')).map(el => ({
    tag: el.tagName.toLowerCase(),
    text: (el.innerText || '').trim()
  })).filter(x => x.text && x.text.length < 80);
  const inputs = Array.from(drawer.querySelectorAll(
    'input:not([type="hidden"]):not([type="file"]):not([type="radio"]):not([type="checkbox"]), textarea, [contenteditable="true"]'
  )).filter(el => el.offsetParent !== null).map((el, i) => ({
    idx: i,
    placeholder: el.getAttribute('placeholder') || el.getAttribute('data-placeholder') || '',
    value: (el.value || el.innerText || '').trim(),
    type: el.type || (el.isContentEditable ? 'contenteditable' : 'text')
  }));
  return { text: text.slice(-1200), chips: chips.slice(0, 20), inputs };
}
"""


_NON_CANDIDATE_EXP_RE = re.compile(
    r"\b(?:in\s+business|established|founded|legacy|serving\s+clients|industry\s+leader|years\s+old|celebrating|history|401k|notice\s+period|bond)\b",
    re.IGNORECASE,
)
_OPTIONAL_EXP_RE = re.compile(
    r"\b(?:preferred|nice\s+to\s+have|good\s+to\s+have|bonus|optional|advantage)\b",
    re.IGNORECASE,
)
_EXP_RANGE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:-|–|to)\s*(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_EXP_MIN_PHRASE_RE = re.compile(
    r"(?:minimum|min\.?|at\s+least|requires?|required|mandatory|must\s+have)\s+(?:of\s+)?(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_EXP_PLUS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*\+\s*(?:years?|yrs?)\b", re.IGNORECASE)
_EXP_OF_RE = re.compile(
    r"(?:(?:experience|exp)\s*(?:of|:|-)?\s*(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)\b|(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\s+(?:of\s+)?(?:[\w-]+\s+){0,3}(?:experience|exp)\b)",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,12}\b")
_IGNORE_EMAIL_DOMAINS = {
    "example.com", "example.org", "email.com", "domain.com",
    "company.com", "test.com", "yourcompany.com", "sentry.io",
}
_IGNORE_EMAIL_LOCAL = {"noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "privacy", "abuse", "postmaster"}
_HR_EMAIL_HINTS = ("hr", "recruit", "talent", "career", "hiring", "jobs", "people", "staffing", "resume", "apply")
_STOPWORDS = {
    "with", "in", "and", "or", "for", "of", "the", "to", "on", "at", "by", "a", "an",
    "years", "year", "yrs", "yr", "exp", "experience", "india", "remote", "hybrid", "onsite",
    "job", "jobs", "role", "opening", "position",
}
_GENERIC_ROLE_WORDS = {
    "software", "engineer", "developer", "programmer", "full", "stack", "fullstack",
    "backend", "back", "frontend", "front", "web", "senior", "junior", "associate",
    "lead", "intern", "trainee", "specialist", "consultant", "analyst",
}
_UNRELATED_TITLE_RE = re.compile(
    r"\b(?:talent\s+acquisition|recruiter|hr|human\s+resources|sales\s+executive|sales\s+manager|regional\s+sales|area\s+sales|account\s+manager|territory\s+manager|inside\s+sales|field\s+sales|marketing\s+manager|relationship\s+manager|store\s+manager|business\s+development|telecaller|bpo|marketing|accountant|teacher|nurse|driver|delivery)\b",
    re.IGNORECASE,
)
_COMPANY_SUFFIXES = {
    "pvt", "private", "ltd", "limited", "inc", "incorporated", "corp", "corporation",
    "llp", "llc", "co", "company", "india", "technologies", "technology", "solutions",
    "systems", "services", "software", "labs", "global", "group",
}


def _normalize_company_name(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()
    tokens = [t for t in cleaned.split() if t]
    while len(tokens) > 1 and tokens[-1] in _COMPANY_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def is_same_company(candidate_company: str, blocked_companies: list[str]) -> bool:
    """Return True if candidate_company matches any excluded/current employer name."""
    if not candidate_company or not blocked_companies:
        return False
    raw_cand = re.sub(r"[^a-z0-9]+", " ", candidate_company.lower()).strip()
    norm_cand = _normalize_company_name(candidate_company)
    if not raw_cand or raw_cand == "unknown company":
        return False

    for blk in blocked_companies:
        raw_blk = re.sub(r"[^a-z0-9]+", " ", (blk or "").lower()).strip()
        norm_blk = _normalize_company_name(blk)
        for target_c, target_b in ((norm_cand, norm_blk), (raw_cand, raw_blk)):
            if not target_c or not target_b or len(target_b) < 2:
                continue
            if target_c == target_b:
                return True
            if len(target_b) >= 3 and re.search(rf"(?:^|\s){re.escape(target_b)}(?:\s|$)", target_c):
                return True
            if len(target_c) >= 4 and re.search(rf"(?:^|\s){re.escape(target_c)}(?:\s|$)", target_b):
                return True
    return False


def extract_hr_emails(jd_text: str) -> list[str]:
    """Extract and prioritize likely HR/recruiter emails from a job description."""
    if not jd_text:
        return []
    seen: set[str] = set()
    preferred: list[str] = []
    other: list[str] = []
    for raw in _EMAIL_RE.findall(jd_text):
        email = raw.strip().rstrip(".,;:")
        low = email.lower()
        if low in seen or "@" not in low:
            continue
        local, domain = low.split("@", 1)
        if domain in _IGNORE_EMAIL_DOMAINS or local in _IGNORE_EMAIL_LOCAL:
            continue
        if domain.endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")):
            continue
        if domain in {"naukri.com", "linkedin.com"} and local in {"support", "help", "info", "feedback", "customercare", "grievance"}:
            continue
        seen.add(low)
        if any(h in local for h in _HR_EMAIL_HINTS):
            preferred.append(email)
        else:
            other.append(email)
    return preferred + other


def _parse_user_experience(raw: str) -> float | None:
    m = re.search(r"(\d+(?:\.\d+)?)", raw or "")
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _fmt_yr(val: float) -> str:
    return str(int(val)) if val.is_integer() else f"{val:g}"


def extract_required_experience_range(
    text: str, listed_exp: str = ""
) -> tuple[float, float | None, str] | None:
    """Parse required experience years `(min_yrs, max_yrs_or_None, display_label)`."""
    if listed_exp:
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|–|to)\s*(\d+(?:\.\d+)?)", listed_exp, re.IGNORECASE)
        if m:
            lo, hi = float(m.group(1)), float(m.group(2))
            if 0 <= lo <= hi <= 30:
                return lo, hi, f"{_fmt_yr(lo)}-{_fmt_yr(hi)} yrs"
        m2 = re.search(r"(\d+(?:\.\d+)?)\s*\+?", listed_exp)
        if m2:
            lo = float(m2.group(1))
            if 0 <= lo <= 30:
                return lo, None, f"{_fmt_yr(lo)}+ yrs"

    if not text:
        return None

    candidates: list[tuple[float, float | None, str]] = []
    for clause in re.split(r"[\n.!?;]+", text):
        cl = clause.strip()
        if not cl or _NON_CANDIDATE_EXP_RE.search(cl) or _OPTIONAL_EXP_RE.search(cl):
            continue
        masked_cl = _EXP_RANGE_RE.sub(" ", cl)
        for m in _EXP_RANGE_RE.finditer(cl):
            lo, hi = float(m.group(1)), float(m.group(2))
            if 0 <= lo <= hi <= 30:
                candidates.append((lo, hi, f"{_fmt_yr(lo)}-{_fmt_yr(hi)} yrs"))
        for pat in (_EXP_MIN_PHRASE_RE, _EXP_PLUS_RE):
            for m in pat.finditer(masked_cl):
                lo = float(m.group(1))
                if 0 < lo <= 30:
                    candidates.append((lo, None, f"{_fmt_yr(lo)}+ yrs"))
        for m in _EXP_OF_RE.finditer(masked_cl):
            num = m.group(1) or m.group(2)
            if num:
                lo = float(num)
                if 0 <= lo <= 30:
                    candidates.append((lo, None, f"{_fmt_yr(lo)}+ yrs"))

    if not candidates:
        return None
    # Use the lowest explicit minimum threshold so secondary "5+ yrs lead" clauses don't reject 2-yr roles
    return min(candidates, key=lambda item: (item[0], 0 if item[1] is not None else 1))


def _keyword_variants(token: str) -> list[str]:
    t = token.strip().lower()
    if t in {".net", "dotnet", "asp.net", "aspnet"}:
        return [".net", "dotnet", "asp.net", "aspnet"]
    if t in {"c#", "csharp"}:
        return ["c#", "csharp"]
    if t in {"vue", "vue.js", "vuejs"}:
        return ["vue.js", "vuejs", "vue"]
    if t in {"node", "node.js", "nodejs"}:
        return ["node.js", "nodejs", "node"]
    if t in {"react", "react.js", "reactjs"}:
        return ["react.js", "reactjs", "react"]
    if t in {"c++", "cpp"}:
        return ["c++", "cpp"]
    return [t]


def _text_has_token(haystack_lower: str, token: str) -> bool:
    for var in _keyword_variants(token):
        if re.search(rf"(?<![a-z0-9]){re.escape(var)}(?![a-z0-9])", haystack_lower):
            return True
    return False


_COMMON_RESUME_SKILLS = (
    ".net", "c#", "sql", "react", "vue", "angular", "typescript", "javascript",
    "python", "java", "node.js", "html", "css", "azure", "aws", "docker",
    "git", "rest", "api", "mvc", "ef core", "entity framework", "postgresql",
    "mysql", "mongodb", "linq", "blazor", "microservices",
)


def _extract_profile_skills(profile: JobProfile) -> list[str]:
    skills: list[str] = []
    seen: set[str] = set()
    for tok in re.split(r"[\s,/|]+", profile.keywords or ""):
        t = tok.strip().lower()
        if not t or t in _STOPWORDS or re.fullmatch(r"\d+(?:\.\d+)?\+?", t) or t in _GENERIC_ROLE_WORDS:
            continue
        if t not in seen:
            seen.add(t)
            skills.append(t)
    resume_low = (profile.resume_text or "").lower()
    if resume_low:
        for sk in _COMMON_RESUME_SKILLS:
            if sk not in seen and _text_has_token(resume_low, sk):
                seen.add(sk)
                skills.append(sk)
    return skills


def evaluate_job_match(
    job_title: str,
    jd_text: str,
    profile: JobProfile,
    listed_exp: str = "",
) -> tuple[bool, str]:
    """Deterministic fallback check for relevance (keywords + resume skills) and experience."""
    raw_tokens = [
        tok.strip().lower()
        for tok in re.split(r"[\s,/|]+", profile.keywords or "")
        if tok.strip()
    ]
    meaningful = [t for t in raw_tokens if t not in _STOPWORDS and not re.fullmatch(r"\d+(?:\.\d+)?\+?", t)]
    specific_skills = _extract_profile_skills(profile)
    role_words = [t for t in meaningful if t in _GENERIC_ROLE_WORDS]

    title_lower = (job_title or "").lower()
    jd_clean = (jd_text or "").strip()
    haystack = f"{title_lower}\n{jd_clean.lower()}"

    if specific_skills:
        title_has_skill = any(_text_has_token(title_lower, tok) for tok in specific_skills)
        if not title_has_skill and _UNRELATED_TITLE_RE.search(title_lower):
            return False, f"Irrelevant role title: {job_title}"
        # If JD text is present, verify overlap with keywords or resume skills;
        # if JD text is missing/too short, require skill or role match in the title itself.
        if jd_clean:
            if not any(_text_has_token(haystack, tok) for tok in specific_skills):
                if not (role_words and any(_text_has_token(title_lower, rw) for rw in role_words)):
                    return False, f"Irrelevant job (no matching resume/keyword skills)"
        elif not title_has_skill and not (role_words and any(_text_has_token(title_lower, rw) for rw in role_words)):
            return False, f"No matching skills in title (JD text unavailable)"
    elif role_words and jd_clean:
        if not any(_text_has_token(haystack, tok) for tok in role_words):
            return False, f"Irrelevant job (no role match for '{profile.keywords}')"

    user_exp = _parse_user_experience(profile.experience_years)
    if user_exp is not None:
        req = extract_required_experience_range(f"{job_title}\n{jd_clean}", listed_exp=listed_exp)
        if req is not None:
            min_yrs, max_yrs, label = req
            if user_exp < min_yrs:
                return False, f"Experience mismatch: requires {label}, profile has {profile.experience_years} yrs"
            if max_yrs is not None and user_exp > max_yrs:
                return False, f"Experience mismatch: max {label}, profile has {profile.experience_years} yrs"

    return True, "Relevant & experience matched"


def score_job_with_ai(
    llm: BaseLLMClient,
    job_title: str,
    company: str,
    jd_text: str,
    profile: JobProfile,
    listed_exp: str = "",
) -> dict[str, Any]:
    """Compare JD against full candidate resume & experience using AI, returning match score & decision."""
    resume_txt = (profile.resume_text or "").strip()
    if not resume_txt and profile.resume_path:
        resume_txt = extract_resume_text(profile.resume_path)
        if resume_txt:
            profile.resume_text = resume_txt

    jd_clean = (jd_text or "").strip()
    if len(jd_clean) >= 40:
        prompt = f"""Compare this Job Description against the Candidate's FULL Resume and Experience.

CANDIDATE:
- Total Experience: {profile.experience_years} years
- Target Keywords: {profile.keywords}
- Extra Facts: {profile.extra_facts or 'None'}

CANDIDATE RESUME:
\"\"\"
{resume_txt[:4500]}
\"\"\"

JOB POSTING:
- Title: {job_title}
- Company: {company}
- Listed Experience: {listed_exp or 'Not listed separately'}
- Job Description:
\"\"\"
{jd_clean[:5000]}
\"\"\"

SCORING & EXPERIENCE RULES:
1. match_score (0-100): Score how well the candidate's RESUME skills, projects, and role fit this JD.
   - 75-100: Strong/good match with resume stack/domain.
   - 50-74: Reasonable transferable match (candidate knows the core stack/role even if some extra tools are nice-to-have).
   - 0-49: Unrelated domain/role (e.g., HR, Sales, Mainframe COBOL, SAP, Civil) or completely different tech stack.
2. experience_match (true/false): Compare required years of experience in JD vs Candidate's {profile.experience_years} years.
   - True if JD specifies no years, or {profile.experience_years} fits inside the required range (or is within +/- 0.5 yr of minimum, e.g., 2 yrs fits "1-3 yrs", "2-4 yrs", "2+ yrs", "0-2 yrs").
   - Ignore company age ("10+ years in business") and optional "nice to have" years.
   - False if JD clearly requires noticeably more years (e.g., 4+ or 5-8 years when candidate has 2) or strictly fresher-only (<1 yr when candidate has 3+).

Return STRICT JSON ONLY:
{{"match_score": 0, "experience_match": true, "required_experience": "e.g. 1-3 yrs or Not specified", "matched_skills": ["skill1", "skill2"], "reason": "short 1-line explanation"}}"""

        try:
            resp = llm.generate(
                "You are a technical recruiter matcher. Return strictly valid JSON only.",
                [ChatTurn(role="user", text=prompt)],
                [],
            )
            m = re.search(r"\{.*\}", (resp.text or "").strip(), re.DOTALL)
            if m:
                parsed = json.loads(m.group(0))
                if isinstance(parsed, dict) and "match_score" in parsed:
                    score = max(0, min(100, int(float(parsed["match_score"]))))
                    exp_ok = bool(parsed.get("experience_match", True))
                    req_exp = str(parsed.get("required_experience") or "Not specified").strip()
                    skills = [str(s).strip() for s in (parsed.get("matched_skills") or []) if str(s).strip()]
                    reason_text = str(parsed.get("reason") or "").strip()
                    min_threshold = int(getattr(profile, "min_match_score", 50) or 50)

                    if not exp_ok:
                        return {
                            "ok": False,
                            "score": score,
                            "reason": f"Experience mismatch ({req_exp} vs {profile.experience_years} yrs) — {reason_text}".strip(" —"),
                            "matched_skills": skills,
                        }
                    if score < min_threshold:
                        return {
                            "ok": False,
                            "score": score,
                            "reason": f"Low resume match score {score}/100 (< {min_threshold}) — {reason_text}".strip(" —"),
                            "matched_skills": skills,
                        }
                    skills_txt = ", ".join(skills[:5])
                    detail = f"Score {score}/100" + (f" ({skills_txt})" if skills_txt else "") + (f" — {reason_text}" if reason_text else "")
                    return {"ok": True, "score": score, "reason": detail, "matched_skills": skills}
        except Exception:
            pass

    min_threshold = int(getattr(profile, "min_match_score", 50) or 50)
    ok, fb_reason = evaluate_job_match(job_title, jd_clean, profile, listed_exp=listed_exp)
    if ok:
        skills = [sk for sk in _extract_profile_skills(profile) if _text_has_token(f"{job_title}\n{jd_clean}".lower(), sk)]
        if skills:
            heuristic_score = min(90, 55 + len(skills) * 8)
        elif len(jd_clean) >= 40:
            heuristic_score = 55
        else:
            heuristic_score = 40
        if heuristic_score < min_threshold:
            return {
                "ok": False,
                "score": heuristic_score,
                "reason": f"Low resume match score {heuristic_score}/100 (< {min_threshold}) — {fb_reason}",
                "matched_skills": skills,
            }
        return {"ok": True, "score": heuristic_score, "reason": f"Score {heuristic_score}/100 — {fb_reason}", "matched_skills": skills}
    return {"ok": False, "score": 0, "reason": fb_reason, "matched_skills": []}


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


def _find_free_x_display(start: int = 100, end: int = 199) -> int:
    for d in range(start, end + 1):
        if not Path(f"/tmp/.X{d}-lock").exists() and not Path(f"/tmp/.X11-unix/X{d}").exists():
            return d
    return start


@contextmanager
def linux_xvfb_display(
    start_openbox: bool = False,
    expose_vnc: bool = True,
) -> Iterator[Optional[dict[str, Any]]]:
    """Spin up an isolated Xvfb virtual display on Linux (and optional x11vnc) for headed Chromium."""
    if sys.platform == "win32" or not shutil.which("Xvfb"):
        yield None
        return

    display_num = _find_free_x_display()
    display_str = f":{display_num}"
    procs: list[subprocess.Popen[Any]] = []
    try:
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

        env = {**os.environ, "DISPLAY": display_str}
        if (start_openbox or expose_vnc) and shutil.which("openbox"):
            ob_proc = subprocess.Popen(
                ["openbox"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            procs.append(ob_proc)
            time.sleep(0.3)

        vnc_port: Optional[int] = None
        if expose_vnc and shutil.which("x11vnc"):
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
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            procs.append(vnc_proc)
            if _wait_tcp(port, timeout=6.0):
                vnc_port = port

        yield {"display": display_str, "env": env, "vnc_port": vnc_port}
    finally:
        for proc in reversed(procs):
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def _cleanup_stale_profile_locks(profile_dir: Path) -> None:
    """Remove Chromium Singleton* lock files left behind by dead processes or recreated Docker containers."""
    lock_file = profile_dir / "SingletonLock"
    cookie_file = profile_dir / "SingletonCookie"
    sock_file = profile_dir / "SingletonSocket"

    if not lock_file.exists() and not os.path.islink(lock_file):
        for extra in (cookie_file, sock_file):
            if extra.exists() or os.path.islink(extra):
                try:
                    extra.unlink()
                except OSError:
                    pass
        return

    stale = False
    if os.path.islink(lock_file):
        try:
            target = os.readlink(lock_file)
            if "-" in target:
                lock_host, lock_pid = target.rsplit("-", 1)
                if lock_host and lock_host != socket.gethostname():
                    stale = True
                elif sys.platform != "win32" and lock_pid.isdigit() and Path("/proc").exists():
                    if not Path(f"/proc/{lock_pid}").exists():
                        stale = True
        except OSError:
            stale = True

    if stale:
        for f in (lock_file, cookie_file, sock_file):
            if f.exists() or os.path.islink(f):
                try:
                    f.unlink()
                except OSError:
                    pass


def launch_persistent_browser(
    pw: Any,
    profile_dir: Path,
    headless: bool | None = None,
    env: dict[str, str] | None = None,
    viewport_none: bool = False,
) -> BrowserContext:
    """Launch persistent Chromium/Chrome across Windows desktop and Linux/AWS Docker containers."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_profile_locks(profile_dir)
    env_hl = os.getenv("PLAYWRIGHT_HEADLESS", "").strip().lower()
    if headless is None:
        if env_hl in {"1", "true", "yes"}:
            headless = True
        elif env_hl in {"0", "false", "no"}:
            headless = False
        else:
            headless = sys.platform != "win32" and not (env or {}).get("DISPLAY") and not os.getenv("DISPLAY")

    args = ["--disable-blink-features=AutomationControlled"]
    if not headless:
        args.extend(["--window-size=1366,840", "--window-position=0,0"])
    if sys.platform != "win32":
        args.extend(["--no-sandbox", "--disable-dev-shm-usage"])

    launch_kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": headless,
        "viewport": None if viewport_none else {"width": 1366, "height": 820},
        "args": args,
    }
    if env is not None:
        launch_kwargs["env"] = env
    if sys.platform == "win32" and not headless:
        try:
            ctx = pw.chromium.launch_persistent_context(channel="chrome", **launch_kwargs)
            ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
            return ctx
        except Exception:
            pass
    ctx = pw.chromium.launch_persistent_context(**launch_kwargs)
    ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
    return ctx


def _parse_user_locations(raw: str) -> list[str]:
    """Split user-configured locations string (e.g. 'Chennai, Bengaluru') into deduplicated list."""
    parts = [p.strip() for p in re.split(r"[,;\n/|]+", raw or "") if p.strip()]
    out: list[str] = []
    for p in parts:
        if p.lower() not in {x.lower() for x in out}:
            out.append(p)
    return out or ["India"]


def detect_verification_challenge(page: Any) -> Optional[str]:
    """Detect visible reCAPTCHA / human-verification / security checkpoints without bypassing them."""
    url = str(getattr(page, "url", "") or "").lower()
    if "/checkpoint/challenge" in url or "/checkpoint/lg/" in url:
        return "LinkedIn security verification checkpoint"
    if any(tok in url for tok in ("/recaptcha", "/captcha", "challenges.cloudflare.com")):
        return "reCAPTCHA / anti-bot verification"

    try:
        res = page.evaluate(
            r"""() => {
                const isVis = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 8 && r.height > 8;
                };
                for (const fr of document.querySelectorAll('iframe')) {
                    if (!isVis(fr)) continue;
                    const s = ((fr.src || '') + ' ' + (fr.title || '')).toLowerCase();
                    if (s.includes('recaptcha') || s.includes('hcaptcha') || s.includes('turnstile') || s.includes('challenges.cloudflare') || s.includes('captcha')) {
                        return { detected: true, label: 'reCAPTCHA / CAPTCHA verification' };
                    }
                }
                const txt = (document.body ? document.body.innerText : '').toLowerCase();
                if (txt.includes("check the box to let us know you're human") || txt.includes("let us know you're human") || txt.includes("i'm not a robot") || txt.includes('i am not a robot')) {
                    return { detected: true, label: 'reCAPTCHA human verification' };
                }
                if (txt.includes('verify you are human') || txt.includes("verify that you're human") || txt.includes('human verification') || txt.includes('performing security verification') || txt.includes('complete the security check')) {
                    return { detected: true, label: 'Human verification challenge' };
                }
                const hasChallengeInput = !!Array.from(document.querySelectorAll('input[name*="captcha" i], input[id*="captcha" i], input[name="pin"], input[id*="verification" i]')).find(isVis);
                if (hasChallengeInput && (txt.includes('verification') || txt.includes('captcha') || txt.includes('security check'))) {
                    return { detected: true, label: 'Security verification input' };
                }
                return { detected: false, label: '' };
            }"""
        )
        if isinstance(res, dict) and res.get("detected"):
            return str(res.get("label") or "Human verification challenge")
    except Exception:
        pass
    return None


class PlaywrightJobHunter:
    """Drives Chrome via Playwright DOM for reliable job applications and LinkedIn referrals."""

    def __init__(
        self,
        profile: JobProfile,
        tracker: JobTrackerDB,
        llm: BaseLLMClient,
        recorder: RunRecorder,
        stop_event: threading.Event,
        on_event: Callable[[dict[str, Any]], None],
        ask_user_callback: Callable[[str], str],
        profile_dir: str | Path | None = None,
        user_id: str = "default",
    ):
        self.profile = profile
        self.tracker = tracker
        self.llm = llm
        self.recorder = recorder
        self.stop_event = stop_event
        self.on_event = on_event
        self.ask_user_callback = ask_user_callback
        self.user_id = (user_id or "default").strip() or "default"
        resolved_dir = (
            Path(profile_dir)
            if profile_dir is not None
            else (Path("data/browser_profile") if self.user_id == "default" else Path("data/browser_profiles") / self.user_id)
        )
        self.profile_dir = resolved_dir.resolve()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.qa_cache: dict[str, str] = {}
        self.step = 0
        self.referral_note_quota_exhausted = False
        self._blocked_companies: list[str] = self._resolve_blocked_companies()

    def _resolve_blocked_companies(self) -> list[str]:
        """Collect current/excluded employer names from profile, extra_facts, and resume."""
        found: list[str] = []
        seen: set[str] = set()

        def _add(val: str) -> None:
            for part in re.split(r"[,;\n]+", val or ""):
                item = part.strip()
                low = item.lower()
                if item and len(item) >= 2 and low not in {"none", "n/a", "na", "fresher", "self", "unknown company"} and low not in seen:
                    seen.add(low)
                    found.append(item)

        _add(getattr(self.profile, "current_company", "") or "")
        extra = getattr(self.profile, "extra_facts", "") or ""
        m_extra = re.search(r"current\s+(?:company|employer)\s*[:\-]\s*([^,;\n]+)", extra, re.IGNORECASE)
        if m_extra:
            _add(m_extra.group(1))

        resume_txt = (getattr(self.profile, "resume_text", "") or "").strip()
        if resume_txt:
            _add(extract_current_company_from_resume(resume_txt))
            if not found:
                try:
                    resp = self.llm.generate(
                        "Return strictly ONLY the candidate's current/ongoing employer company name, or NONE if unemployed/not mentioned.",
                        [ChatTurn(role="user", text=resume_txt[:4000])],
                        [],
                    )
                    ans = (resp.text or "").strip().splitlines()[0].strip(" .\"'")
                    if ans and ans.upper() != "NONE" and len(ans) <= 60:
                        _add(ans)
                except Exception:
                    pass
        return found

    def _is_current_company(self, company_name: str, company_url: str = "") -> bool:
        if not self._blocked_companies:
            return False
        if is_same_company(company_name, self._blocked_companies):
            return True
        if company_url and "/company/" in company_url.lower():
            m = re.search(r"/company/([^/?#]+)", company_url, re.IGNORECASE)
            if m:
                slug = m.group(1).replace("-", " ")
                if is_same_company(slug, self._blocked_companies):
                    return True
        return False

    def _human_pause(self, page: Page, low_ms: int = 900, high_ms: int = 2100) -> None:
        page.wait_for_timeout(random.randint(low_ms, high_ms))

    def _log(self, message: str, event_type: str = "observation", **extra: Any) -> None:
        self.step += 1
        payload = {"type": event_type, "step": self.step, "human": message, **extra}
        self.recorder.log_event(event_type, self.step, payload)
        self.on_event(payload)

    def _snap(self, page: Page, label: str = "") -> None:
        try:
            img = page.screenshot(type="jpeg", quality=75)
            rel = self.recorder.save_screenshot(self.step + 1, img, suffix="pw")
            self._log(
                f"Step {self.step + 1} • {label or page.title() or 'Browser'}",
                event_type="observation",
                active_window=page.title(),
                url=getattr(page, "url", "") or "",
                ui_element_count=0,
                screenshot=rel,
            )
        except Exception:
            if label:
                self._log(label)

    def _emit_live_frame(self, page: Page) -> None:
        """Emit a lightweight live browser tab preview frame without altering step counts or logs."""
        try:
            img = page.screenshot(type="jpeg", quality=65)
            if not isinstance(img, (bytes, bytearray)):
                return
            shot_dir = self.recorder.run_dir / "screenshots"
            shot_dir.mkdir(parents=True, exist_ok=True)
            (shot_dir / "live_pw.jpg").write_bytes(bytes(img))
            url = getattr(page, "url", "") or ""
            try:
                title = page.title() or ""
            except Exception:
                title = ""
            self.on_event(
                {
                    "type": "live_frame",
                    "screenshot": "screenshots/live_pw.jpg",
                    "url": str(url),
                    "title": str(title),
                }
            )
        except Exception:
            pass

    def _ask_user(self, question: str, use_cache: bool = True) -> str:
        norm_q = question.strip().lower()
        if use_cache and norm_q in self.qa_cache:
            return self.qa_cache[norm_q]
        self._log(f'Asked user: "{question}"', event_type="observation")
        answer = self.ask_user_callback(question)
        if use_cache and answer and not answer.startswith("[User stopped"):
            self.qa_cache[norm_q] = answer.strip()
        return answer

    def _wait_if_verification_challenge(
        self,
        page: Page,
        stage_label: str,
        reload_url: Optional[str] = None,
        max_attempts: int = 3,
    ) -> bool:
        """Pause and expose the live browser window whenever a human verification/reCAPTCHA appears."""
        for _ in range(max_attempts):
            reason = detect_verification_challenge(page)
            if not reason:
                return True
            self._snap(page, f"Paused for {reason} ({stage_label})")
            self._emit_live_frame(page)
            self._log(
                f"Blocked by {reason} at {stage_label} — open Live Browser Window to complete it, then click 'Done — Resume'."
            )
            answer = self._ask_user(
                f"{reason} appeared at {stage_label}. Click 'Open Interactive Browser Window', complete the checkbox/verification, then click 'Done — Resume' or reply 'done'.",
                use_cache=False,
            )
            if self.stop_event.is_set() or str(answer or "").startswith("[User stopped"):
                return False
            self._human_pause(page, 1200, 1800)
            self._emit_live_frame(page)
            if not detect_verification_challenge(page):
                return True
            if reload_url:
                try:
                    page.goto(reload_url, wait_until="domcontentloaded", timeout=25000)
                    self._human_pause(page, 1200, 1800)
                    self._emit_live_frame(page)
                except Exception:
                    pass
                if not detect_verification_challenge(page):
                    return True
        return not bool(detect_verification_challenge(page))

    def _resolve_field_answers(self, fields: list[dict[str, Any]]) -> dict[str, str]:
        """Use resume + profile (and ask_user if uncertain) to answer unfilled form fields."""
        unfilled: list[dict[str, Any]] = []
        for f in fields:
            if f["kind"] == "file":
                continue
            val = (f.get("value") or "").strip()
            max_len = int(f.get("maxLen") or 0)
            if f["kind"] == "select" and (
                val.lower() in {"", "select an option", "-- select --", "month", "year", "day", "select"}
                or val.lower().startswith("select ")
            ):
                unfilled.append(f)
            elif f["kind"] == "radio" and not val:
                unfilled.append(f)
            elif f["kind"] == "checkbox" and not val:
                unfilled.append(f)
            elif f["kind"] in {"text", "number", "tel", "email", "textarea"} and (
                not val or (max_len > 0 and len(val) > max_len)
            ):
                unfilled.append(f)

        if not unfilled:
            return {}

        resolved: dict[str, str] = {}
        remaining: list[dict[str, Any]] = []
        for f in unfilled:
            qkey = (f.get("label") or "").strip().lower()
            if qkey in self.qa_cache:
                resolved[f["id"]] = self.qa_cache[qkey]
            else:
                remaining.append(f)

        if not remaining:
            return resolved

        resume_txt = (self.profile.resume_text or "").strip()
        if not resume_txt and self.profile.resume_path:
            resume_txt = extract_resume_text(self.profile.resume_path)
            if resume_txt:
                self.profile.resume_text = resume_txt

        if self.profile.auto_fill_all:
            mode_rules = f"""- AUTO-FILL MODE IS ENABLED: You MUST fill EVERY field yourself. NEVER return "questions_for_user" (keep "questions_for_user": []).
- Derive answers from the Candidate Profile, Resume, and Extra Facts:
  * Years of experience with a skill/technology: if present in Skills/Resume, use "{self.profile.experience_years}" (or matching duration from resume); if NOT in resume, answer "0" (or "No" for yes/no).
  * Expected CTC / Salary: use "{self.profile.expected_ctc}" (if asked in full INR use 1200000 for 12 LPA; if asked monthly INR use 100000; if asked yearly USD ~14400 or monthly USD ~1200).
  * Current CTC: use "{self.profile.current_ctc or '0'}" if numeric required, or extract from resume if mentioned.
  * Notice period: "{self.profile.notice_period_days}" days (or closest option like "30 days" / "1 month").
  * Location / City / Phone / Email / Name / Education: extract directly from the Resume Excerpt above or "{self.profile.locations}".
  * Relocation / Hybrid / Onsite / Shifts / Legally authorized / Background check: answer "Yes" (or positive option).
  * Visa sponsorship (e.g. "require sponsorship"): if the candidate's Preferred Locations include the job location or Extra Facts confirm no visa needed, answer "No"; otherwise answer "Yes" or "No" decisively — NEVER leave a required radio button unanswered.
  * EEO / Diversity / Gender / Veteran / Disability: pick "Decline to self-identify" / "Prefer not to say" if available.
- For "select" or "radio" fields, "value" MUST exactly match one of the provided "options"."""
        else:
            mode_rules = """- NEVER invent facts not in the Candidate Profile or Resume.
- If a field is NOT clearly known from the profile/resume, add it to "questions_for_user" instead of guessing.
- For "select" or "radio" fields, "value" MUST exactly match one of the provided "options"."""

        prompt = f"""You are filling out a job application form on behalf of the candidate.
CANDIDATE PROFILE:
- Experience: {self.profile.experience_years} years
- Skills / Keywords: {self.profile.keywords}
- Expected CTC: {self.profile.expected_ctc}
- Current CTC: {self.profile.current_ctc or 'Not specified'}
- Notice Period (days): {self.profile.notice_period_days}
- Preferred Locations: {self.profile.locations}
- Extra Facts: {self.profile.extra_facts or 'None'}

RESUME CONTENT:
\"\"\"
{resume_txt[:6000] or '(Not available)'}
\"\"\"

FORM FIELDS TO FILL (JSON):
{json.dumps(remaining, ensure_ascii=False, indent=2)}

RULES:
{mode_rules}
- Return ONLY valid JSON with this exact schema:
{{
  "answers": {{
    "<field_id>": {{"status": "ok", "value": "<string>"}}
  }},
  "questions_for_user": [
    {{"field_id": "<field_id>", "question": "<concise question>"}}
  ]
}}"""

        try:
            resp = self.llm.generate(
                "Return strictly valid JSON only. No markdown fences.",
                [ChatTurn(role="user", text=prompt)],
                [],
            )
            raw = (resp.text or "").strip()
        except Exception as exc:
            self._log(f"Form auto-fill AI unavailable ({exc}) — using profile/deterministic fallback.")
            exp_val = str(_parse_user_experience(self.profile.experience_years) or self.profile.experience_years or "2").rstrip(".0") or "2"
            for f in remaining:
                lbl = (f.get("label") or "").lower()
                kind = f.get("kind") or "text"
                opts = f.get("options") or []
                if kind == "checkbox":
                    resolved[f["id"]] = "checked"
                elif kind == "radio" and opts:
                    yes_opt = next((o for o in opts if o.strip().lower() in {"yes", "true", "agree"}), opts[0])
                    resolved[f["id"]] = yes_opt
                elif kind == "select" and opts:
                    non_empty = [o for o in opts if "select" not in o.lower()]
                    if non_empty:
                        resolved[f["id"]] = non_empty[0]
                elif any(k in lbl for k in ("experience", "years")):
                    resolved[f["id"]] = exp_val
                elif "expected" in lbl and any(k in lbl for k in ("ctc", "salary", "compensation")):
                    resolved[f["id"]] = str(self.profile.expected_ctc or "12")
                elif "current" in lbl and any(k in lbl for k in ("ctc", "salary", "compensation")):
                    resolved[f["id"]] = str(self.profile.current_ctc or "8")
                elif "notice" in lbl:
                    resolved[f["id"]] = str(self.profile.notice_period_days or "30")
                elif any(k in lbl for k in ("city", "location")):
                    resolved[f["id"]] = str(self.profile.locations or "India")
            return resolved
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            return resolved
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return resolved

        for fid, item in (data.get("answers") or {}).items():
            if isinstance(item, dict) and item.get("status") == "ok" and item.get("value") is not None:
                resolved[fid] = str(item["value"])

        for qobj in data.get("questions_for_user") or []:
            if self.profile.auto_fill_all:
                break
            fid = qobj.get("field_id")
            qtext = (qobj.get("question") or "").strip()
            if not fid or not qtext or self.stop_event.is_set():
                continue
            field_meta = next((f for f in remaining if f["id"] == fid), None)
            opts_hint = ""
            if field_meta and field_meta.get("options"):
                opts_hint = f" (Options: {', '.join(field_meta['options'][:8])})"
            ans = self._ask_user(f"{qtext}{opts_hint}")
            if ans and not ans.startswith("[User stopped"):
                resolved[fid] = ans
                if field_meta and field_meta.get("label"):
                    self.qa_cache[field_meta["label"].strip().lower()] = ans

        if self.profile.auto_fill_all:
            # Guarantee every unfilled radio/select/checkbox receives a concrete choice even if the LLM skipped it
            for f in remaining:
                fid = f.get("id")
                if not fid or fid in resolved:
                    continue
                kind = f.get("kind") or "text"
                opts = [str(o).strip() for o in (f.get("options") or []) if str(o).strip()]
                lbl_low = (f.get("label") or "").lower()
                if kind == "checkbox":
                    resolved[fid] = "checked"
                elif kind == "radio" and opts:
                    if "sponsor" in lbl_low or "visa" in lbl_low:
                        pick = next((o for o in opts if o.lower() in {"no", "false"}), None)
                        resolved[fid] = pick or opts[0]
                    else:
                        pick = next((o for o in opts if o.lower() in {"yes", "true", "agree"}), opts[0])
                        resolved[fid] = pick
                elif kind == "select" and opts:
                    non_empty = [o for o in opts if "select" not in o.lower()]
                    if non_empty:
                        resolved[fid] = non_empty[0]
        return resolved

    def _fill_modal_fields(self, page: Page, root_selector: str, fields: list[dict[str, Any]], answers: dict[str, str]) -> None:
        modal = page.locator(root_selector).first
        if modal.count() == 0:
            return
        resume_file = clean_resume_path(self.profile.resume_path) if self.profile.resume_path else None
        for f in fields:
            if f["kind"] == "file" and resume_file and resume_file.exists():
                try:
                    loc = modal.locator("input[type='file']").first
                    if loc.count() > 0:
                        loc.set_input_files(str(resume_file), timeout=5000)
                        self._log(f"Uploaded resume: {resume_file.name}")
                except Exception:
                    pass

        if not answers:
            return

        for f in fields:
            if f["id"] not in answers:
                continue
            val = str(answers[f["id"]]).strip()
            max_len = int(f.get("maxLen") or 0)
            if max_len > 0 and len(val) > max_len:
                val = val[: max(1, max_len - 3)].rsplit(" ", 1)[0] if max_len > 20 else val[:max_len]
            el_id = str(f.get("elId") or "").replace('"', '\\"')
            try:
                if f["kind"] == "select":
                    sel = modal.locator(f'[id="{el_id}"]') if el_id else modal.locator("select").nth(int(f["id"].split("_")[1]))
                    try:
                        sel.select_option(label=val, timeout=3500)
                    except Exception:
                        for opt in f.get("options", []):
                            if val.lower() in opt.lower() or opt.lower() in val.lower():
                                sel.select_option(label=opt, timeout=3500)
                                break
                elif f["kind"] == "radio":
                    if not self._select_radio_option(page, modal, f, val):
                        self._log(f"Radio option not verified for '{f.get('label', '')[:45]}' -> '{val}'")
                elif f["kind"] == "checkbox":
                    if val.lower() in {"true", "yes", "checked", "1", "on"} or not val:
                        self._check_control(page, modal, el_id=el_id, label=f.get("label", ""), fallback_idx=int(f["id"].split("_")[1]))
                else:
                    idx = int(f["id"].split("_")[1])
                    inp = (
                        modal.locator(f'[id="{el_id}"]')
                        if el_id
                        else modal.locator(
                            "input:not([type='hidden']):not([type='radio']):not([type='checkbox']):not([type='file']):not([type='submit']), textarea"
                        ).nth(idx)
                    )
                    inp.fill(val, timeout=3500)
                    if f.get("isCombobox"):
                        page.wait_for_timeout(600)
                        try:
                            inp.press("ArrowDown")
                            page.wait_for_timeout(200)
                            inp.press("Enter")
                        except Exception:
                            pass
            except Exception:
                continue

    def _select_radio_option(self, page: Page, modal: Any, field: dict[str, Any], val: str) -> bool:
        """Select a radio option reliably and verify it stays checked (handles LinkedIn SDUI & React radios)."""
        fs_idx = int(field.get("fsIdx") if field.get("fsIdx") is not None else (int(field["id"].split("_")[1]) if field["id"].startswith("fs_") else -1))
        items = field.get("optionItems") or [{"text": o, "elId": "", "name": "", "value": o} for o in (field.get("options") or [])]
        low = val.strip().lower()
        chosen_idx = 0
        for idx, item in enumerate(items):
            opt_low = str(item.get("text") or "").strip().lower()
            if opt_low == low:
                chosen_idx = idx
                break
        else:
            for idx, item in enumerate(items):
                opt_low = str(item.get("text") or "").strip().lower()
                if low and (low in opt_low or opt_low in low):
                    chosen_idx = idx
                    break
        if not items and fs_idx < 0 and not low:
            return False

        chosen = items[chosen_idx] if items and chosen_idx < len(items) else {"text": val, "elId": "", "name": "", "value": val}
        opt_text = str(chosen.get("text") or val).strip()
        opt_id = str(chosen.get("elId") or "").replace('"', '\\"')
        opt_name = str(chosen.get("name") or "").replace('"', '\\"')
        opt_val = str(chosen.get("value") or "").replace('"', '\\"')

        radio_inp = None
        if opt_id:
            loc = modal.locator(f'input[type="radio"][id="{opt_id}"]').first
            if loc.count() == 0:
                loc = page.locator(f'input[type="radio"][id="{opt_id}"]').first
            if loc.count() > 0:
                radio_inp = loc
        if radio_inp is None and opt_name and opt_val:
            loc = modal.locator(f'input[type="radio"][name="{opt_name}"][value="{opt_val}"]').first
            if loc.count() > 0:
                radio_inp = loc
        if radio_inp is None and fs_idx >= 0:
            loc = modal.locator("fieldset").nth(fs_idx).locator("input[type='radio']").nth(chosen_idx)
            if loc.count() > 0:
                radio_inp = loc

        lbl_loc = None
        if opt_id:
            loc = modal.locator(f'label[for="{opt_id}"]').first
            if loc.count() == 0:
                loc = page.locator(f'label[for="{opt_id}"]').first
            if loc.count() > 0:
                lbl_loc = loc
        if lbl_loc is None and opt_text:
            pat = re.compile(rf"^\s*{re.escape(opt_text)}\s*$", re.IGNORECASE)
            scope = modal.locator("fieldset").nth(fs_idx) if fs_idx >= 0 else modal
            loc = scope.locator("label").filter(has_text=pat).first
            if loc.count() == 0:
                loc = scope.locator("label").filter(has_text=re.compile(re.escape(opt_text), re.IGNORECASE)).first
            if loc.count() > 0:
                lbl_loc = loc

        def _is_checked() -> bool:
            if radio_inp is not None:
                try:
                    if radio_inp.count() > 0:
                        return bool(radio_inp.is_checked())
                except Exception:
                    pass
            # React useId() can regenerate input IDs on click, so re-resolve by fieldset + index
            if fs_idx >= 0:
                try:
                    fs_radio = modal.locator("fieldset").nth(fs_idx).locator("input[type='radio']").nth(chosen_idx)
                    if fs_radio.count() > 0:
                        return bool(fs_radio.is_checked())
                except Exception:
                    pass
            return False

        # 1. Click visible <label> first (LinkedIn SDUI renders 0x0 pointer-events:none <input> paired with visible <label>)
        if lbl_loc is not None:
            self._click_locator_robust(page, lbl_loc)
            try:
                page.wait_for_timeout(120)
            except Exception:
                pass
            if _is_checked():
                return True

        # 2. Click visible option text (<p>/<span>) inside the fieldset option row when <label> is only the icon box
        if opt_text and fs_idx >= 0:
            try:
                fs_scope = modal.locator("fieldset").nth(fs_idx)
                opt_pat = re.compile(rf"^\s*{re.escape(opt_text)}\s*$", re.IGNORECASE)
                txt_loc = fs_scope.locator("p:visible, span:visible, label:visible").filter(has_text=opt_pat).first
                if txt_loc.count() > 0:
                    self._click_locator_robust(page, txt_loc)
                    try:
                        page.wait_for_timeout(120)
                    except Exception:
                        pass
                    if _is_checked():
                        return True
            except Exception:
                pass

        # 3. Native Playwright check() for standard visible radios
        if radio_inp is not None:
            try:
                if radio_inp.count() > 0:
                    radio_inp.scroll_into_view_if_needed(timeout=1500)
                    radio_inp.check(force=True, timeout=2500)
                    if _is_checked():
                        return True
            except Exception:
                pass

        # 4. Keyboard Space when radio is focused (fixes focused-but-unchecked SDUI radios)
        target_inp = None
        if radio_inp is not None:
            try:
                if radio_inp.count() > 0:
                    target_inp = radio_inp
            except Exception:
                pass
        if target_inp is None and fs_idx >= 0:
            target_inp = modal.locator("fieldset").nth(fs_idx).locator("input[type='radio']").nth(chosen_idx)
        if target_inp is not None:
            try:
                if target_inp.count() > 0:
                    target_inp.focus()
                    page.keyboard.press("Space")
                    page.wait_for_timeout(150)
                    if _is_checked():
                        return True
            except Exception:
                pass

        # 5. React-safe JS fallback: click paired <label> from DOM, or use native checked setter before dispatching events
        if target_inp is not None:
            try:
                if target_inp.count() > 0:
                    target_inp.evaluate(
                        """el => {
                            const lbl = el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : el.closest('label');
                            if (lbl) { lbl.click(); return; }
                            const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'checked')?.set;
                            if (setter) setter.call(el, true); else el.checked = true;
                            el.dispatchEvent(new Event('input', {bubbles: true}));
                            el.dispatchEvent(new Event('change', {bubbles: true}));
                        }"""
                    )
                    return _is_checked()
            except Exception:
                pass
        return _is_checked()

    def _click_locator_robust(self, page: Page, loc: Any) -> bool:
        """Center-scroll (avoids sticky header interception) and click via normal, force, mouse, or JS fallback."""
        try:
            loc.evaluate("el => el && el.scrollIntoView({block: 'center', inline: 'nearest'})")
        except Exception:
            try:
                loc.scroll_into_view_if_needed(timeout=2000)
            except Exception:
                pass
        try:
            loc.click(timeout=3500)
            return True
        except Exception:
            pass
        try:
            loc.click(force=True, timeout=3500)
            return True
        except Exception:
            pass
        try:
            box = loc.bounding_box()
            if isinstance(box, dict) and box.get("width", 0) > 0 and box.get("height", 0) > 0:
                page.mouse.click(box["x"] + min(18.0, box["width"] / 2.0), box["y"] + box["height"] / 2.0)
                return True
        except Exception:
            pass
        try:
            loc.evaluate("el => el && el.click()")
            return True
        except Exception:
            pass
        return False

    def _count_pending_buttons(self, page: Page) -> int:
        """Count visible Pending/withdraw invitation controls on the current page."""
        try:
            cnt = page.locator("button:text-is('Pending'), button[aria-label*='Pending' i]").count()
            return cnt if isinstance(cnt, int) else 0
        except Exception:
            return 0

    def _confirm_instant_connect_pending(
        self,
        page: Page,
        person_name: str,
        clicked_btn: Any = None,
        pending_before: int = 0,
    ) -> tuple[bool, bool]:
        """Verify LinkedIn SDUI instant-Connect (no modal opened; button flipped to Pending).

        Returns `(sent_without_modal, weekly_hit)`.
        """
        cur_url = (getattr(page, "url", "") or "").lower()
        if "/login" in cur_url or "/authwall" in cur_url or "/checkpoint" in cur_url:
            return False, False
        try:
            body_txt = (page.locator("body").inner_text(timeout=1200) or "").lower()
            if "weekly invitation limit" in body_txt or "reached the weekly" in body_txt:
                self._log("LinkedIn weekly invitation limit reached — stopping referrals safely.")
                return False, True
        except Exception:
            pass

        if clicked_btn is not None:
            try:
                changed = clicked_btn.evaluate(
                    "el => !el || !el.isConnected || /pending|withdraw/i.test(((el.innerText||'') + ' ' + (el.getAttribute('aria-label')||'')))"
                )
                if changed is True and self._count_pending_buttons(page) > pending_before:
                    return True, False
            except Exception:
                pass

        tokens = [t.lower().strip(".") for t in (person_name or "").split() if len(t.strip(".")) >= 2]
        if tokens:
            try:
                pend_loc = page.locator("button[aria-label*='Pending' i]")
                p_cnt = pend_loc.count()
                if isinstance(p_cnt, int) and p_cnt > 0:
                    for pi in range(min(p_cnt, 30)):
                        aria = (pend_loc.nth(pi).get_attribute("aria-label", timeout=500) or "").lower()
                        if "pending" in aria and tokens[0] in aria:
                            return True, False
            except Exception:
                pass

        if self._count_pending_buttons(page) > pending_before:
            return True, False
        return False, False

    def _check_control(self, page: Page, scope: Any, el_id: str = "", label: str = "", fallback_idx: int = 0) -> bool:
        """Check custom/hidden checkboxes (like LinkedIn 'I consent') via check(), label click, mouse click, and JS fallback."""
        chk = (
            scope.locator(f'[id="{el_id}"]')
            if el_id
            else scope.locator("input[type='checkbox'], [role='checkbox']").nth(fallback_idx)
        )
        if chk.count() > 0:
            try:
                chk.check(force=True, timeout=2500)
                if chk.is_checked():
                    return True
            except Exception:
                pass
        if el_id:
            lbl_for = scope.locator(f'label[for="{el_id}"]').first
            if lbl_for.count() > 0 and self._click_locator_robust(page, lbl_for):
                return True
        if label:
            lbl_pat = re.compile(re.escape(label[:60]), re.IGNORECASE)
            lbl_loc = scope.locator("label:visible, [role='checkbox']:visible").filter(has_text=lbl_pat).first
            if lbl_loc.count() == 0:
                lbl_loc = page.locator("label:visible, [role='checkbox']:visible").filter(has_text=lbl_pat).first
            if lbl_loc.count() > 0 and self._click_locator_robust(page, lbl_loc):
                return True
        if chk.count() > 0:
            try:
                chk.evaluate(
                    "el => { if ('checked' in el) el.checked = true; el.click(); el.dispatchEvent(new Event('change', {bubbles: true})); el.dispatchEvent(new Event('input', {bubbles: true})); }"
                )
                return True
            except Exception:
                pass
        return False

    def _ask_ai_recovery_action(
        self,
        page: Page,
        stage: str,
        job_title: str,
        company: str,
        problem: str,
        fields: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """When automation gets stuck, send full DOM + screenshot context to the AI and execute its recovery plan."""
        img_bytes: bytes | None = None
        try:
            raw_img = page.screenshot(type="jpeg", quality=72)
            if isinstance(raw_img, (bytes, bytearray)):
                img_bytes = bytes(raw_img)
        except Exception:
            pass

        dom_ctx: dict[str, Any] = {"url": str(getattr(page, "url", "") or "")}
        try:
            eval_res = page.evaluate(
                r"""() => {
                    const vis = (el) => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    };
                    const errors = [];
                    for (const el of document.querySelectorAll('[role="alert"], .artdeco-inline-feedback__message, p[class*="error"], div[class*="error"]')) {
                        if (vis(el)) {
                            const t = (el.innerText || '').trim();
                            if (t && t.length < 240) errors.push(t);
                        }
                    }
                    const buttons = [];
                    for (const b of document.querySelectorAll('button, a[role="button"], input[type="submit"]')) {
                        if (!vis(b)) continue;
                        const r = b.getBoundingClientRect();
                        const t = (b.innerText || b.value || '').trim().replace(/\s+/g, ' ').slice(0, 60);
                        const aria = (b.getAttribute('aria-label') || '').trim().slice(0, 80);
                        if (!t && !aria) continue;
                        buttons.push({ text: t, aria, disabled: Boolean(b.disabled), x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2) });
                        if (buttons.length >= 25) break;
                    }
                    const inputs = [];
                    for (const inp of document.querySelectorAll('input:not([type="hidden"]), select, textarea, [role="checkbox"], [role="radio"]')) {
                        const isChkOrRadio = inp.type === 'checkbox' || inp.type === 'radio' || inp.getAttribute('role') === 'checkbox' || inp.getAttribute('role') === 'radio';
                        const lblEl = (inp.labels && inp.labels[0]) || (inp.id ? document.querySelector(`label[for="${CSS.escape(inp.id)}"]`) : inp.closest('label'));
                        let rowOptTxt = '';
                        if (isChkOrRadio) {
                            let anc = inp.parentElement;
                            for (let d = 0; d < 5 && anc; d++, anc = anc.parentElement) {
                                if (anc.tagName === 'FIELDSET') break;
                                if (anc.querySelectorAll('input[type="radio"], input[type="checkbox"]').length > 1) break;
                                const t = (anc.innerText || '').trim().replace(/\s+/g, ' ');
                                if (t) { rowOptTxt = t; break; }
                            }
                        }
                        const rectEl = vis(inp) ? inp : (lblEl && vis(lblEl) ? lblEl : null);
                        if (!rectEl && !isChkOrRadio) continue;
                        const r = (rectEl || inp).getBoundingClientRect();
                        if (r.width === 0 && r.height === 0 && !lblEl) continue;
                        const lr = (lblEl || rectEl || inp).getBoundingClientRect();
                        const rawLbl = (lblEl ? lblEl.innerText : '') || rowOptTxt || inp.getAttribute('aria-label') || inp.placeholder || inp.innerText || inp.name || '';
                        const lbl = (rowOptTxt && rawLbl && rowOptTxt !== rawLbl ? `${rowOptTxt} (${rawLbl})` : rawLbl).trim().replace(/\s+/g, ' ').slice(0, 80);
                        const checked = inp.getAttribute('role') ? (inp.getAttribute('aria-checked') === 'true') : Boolean(inp.checked);
                        inputs.push({ tag: inp.tagName.toLowerCase(), type: inp.type || inp.getAttribute('role') || '', label: lbl, value: (inp.value || '').slice(0, 60), checked, x: Math.round(lr.left + Math.min(20, lr.width/2)), y: Math.round(lr.top + lr.height/2) });
                        if (inputs.length >= 25) break;
                    }
                    const labels = [];
                    for (const l of document.querySelectorAll('dialog[open] label, div.jobs-easy-apply-modal label, div[role="dialog"] label')) {
                        if (!vis(l)) continue;
                        const r = l.getBoundingClientRect();
                        const t = (l.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 80);
                        if (t) labels.push({ text: t, x: Math.round(r.left + Math.min(18, r.width/2)), y: Math.round(r.top + r.height/2) });
                        if (labels.length >= 20) break;
                    }
                    const activeModal = document.querySelector('dialog[open], div.jobs-easy-apply-modal, div[class*="chatbot"], div[role="dialog"]');
                    const viewTxt = ((activeModal || document.body)?.innerText || '').trim().slice(0, 2600);
                    return { url: location.href, title: document.title, errors: errors.slice(0, 8), buttons, inputs, labels, viewText: viewTxt };
                }"""
            )
            if isinstance(eval_res, dict):
                dom_ctx = eval_res
        except Exception:
            pass

        prompt = f"""Job application automation got STUCK. Inspect the screenshot + live page state and tell Playwright what concrete recovery steps to perform right now to complete the application.

CONTEXT:
- Stage: {stage}
- Job: {job_title} at {company}
- What went wrong: {problem}

CANDIDATE PROFILE:
- Experience: {self.profile.experience_years} years | Keywords: {self.profile.keywords}
- Expected CTC: {self.profile.expected_ctc} | Current CTC: {self.profile.current_ctc or '0'} | Notice: {self.profile.notice_period_days} days
- Location: {self.profile.locations} | Extra Facts: {self.profile.extra_facts or 'None'}
- Resume Excerpt: {(self.profile.resume_text or '')[:1800]}

EXTRACTED FORM FIELDS:
{json.dumps(fields or [], ensure_ascii=False, indent=2)[:1800]}

LIVE DOM SNAPSHOT:
{json.dumps(dom_ctx, ensure_ascii=False, indent=2)[:3500]}

SUPPORTED ACTION TYPES (choose up to 3 minimal concrete steps):
- {{"type": "fill_by_label", "label": "<exact/partial field label>", "value": "<answer from profile/resume>"}}
- {{"type": "select_option", "label": "<field label>", "value": "<option text>"}}
- {{"type": "check", "label": "<checkbox label>"}}
- {{"type": "click_text", "text": "<visible button or option text>"}}
- {{"type": "click_xy", "x": <int>, "y": <int>}}
- {{"type": "press_key", "key": "Enter|ArrowDown|Tab|Escape"}}
- {{"type": "scroll", "delta_y": 350}}

Return STRICT JSON ONLY:
{{
  "analysis": "<concise 1-sentence diagnosis>",
  "status": "recover" | "done_submitted" | "give_up",
  "actions": [ ... ]
}}"""

        self._log(f"Asking AI recovery for {job_title} ({stage}): {problem}")
        try:
            resp = self.llm.generate(
                "You are an expert browser-automation recovery agent. Return strictly valid JSON only.",
                [ChatTurn(role="user", text=prompt, image_bytes=img_bytes)],
                [],
            )
            raw_txt = (resp.text or "").strip()
            m = re.search(r"\{.*\}", raw_txt, re.DOTALL)
            if not m:
                if raw_txt:
                    self._log(f"AI Recovery ({job_title}): non-JSON reply: {raw_txt[:140]}")
                return {"status": "none", "analysis": "", "executed": 0}
            plan = json.loads(m.group(0))
        except Exception as exc:
            self._log(f"AI recovery error ({job_title}): {exc}")
            return {"status": "none", "analysis": "", "executed": 0}

        if not isinstance(plan, dict) or "status" not in plan:
            return {"status": "none", "analysis": "", "executed": 0}

        status = str(plan.get("status") or "recover").strip().lower()
        analysis = str(plan.get("analysis") or "").strip()
        if analysis:
            self._log(f"AI Recovery ({job_title}): {analysis}")

        if status in {"done_submitted", "give_up"}:
            return {"status": status, "analysis": analysis, "executed": 0}

        executed = 0
        for act in (plan.get("actions") or [])[:4]:
            if not isinstance(act, dict) or self.stop_event.is_set():
                continue
            atype = str(act.get("type") or "").strip().lower()
            try:
                if atype == "click_text":
                    txt = str(act.get("text") or "").strip()
                    if not txt:
                        continue
                    exact_pat = re.compile(rf"^\s*{re.escape(txt)}\s*$", re.IGNORECASE)
                    pat = re.compile(re.escape(txt), re.IGNORECASE)
                    target = page.locator("dialog[open], div.jobs-easy-apply-modal, div[class*='chatbot'], div[role='dialog']").first
                    scope = target if target.count() > 0 else page
                    ctrl_sel = "button:visible, a:visible, label:visible, span[role='button']:visible, div[role='button']:visible, [role='checkbox']:visible, [role='radio']:visible, fieldset p:visible, fieldset span:visible"
                    btn = scope.locator(ctrl_sel).filter(has_text=exact_pat).first
                    if btn.count() == 0:
                        btn = scope.locator("button:visible, a:visible, label:visible, span[role='button']:visible, div[role='button']:visible, [role='checkbox']:visible, [role='radio']:visible").filter(has_text=pat).first
                    if btn.count() == 0:
                        btn = page.locator("button:visible, a:visible, label:visible, [role='checkbox']:visible").filter(has_text=exact_pat).first
                    if btn.count() == 0:
                        btn = page.locator("button:visible, a:visible, label:visible, [role='checkbox']:visible").filter(has_text=pat).first
                    if btn.count() > 0 and self._click_locator_robust(page, btn):
                        executed += 1
                elif atype == "click_xy":
                    x, y = int(act.get("x", 0)), int(act.get("y", 0))
                    if x > 0 and y > 0:
                        page.mouse.click(x, y)
                        executed += 1
                elif atype == "fill_by_label":
                    lbl = str(act.get("label") or "").strip()
                    val = str(act.get("value") or "").strip()
                    if lbl:
                        loc = page.get_by_label(lbl, exact=False).first
                        if loc.count() == 0:
                            loc = page.get_by_placeholder(lbl, exact=False).first
                        if loc.count() > 0:
                            try:
                                loc.fill(val, timeout=3000)
                            except Exception:
                                if self._click_locator_robust(page, loc):
                                    page.keyboard.press("Control+a")
                                    page.keyboard.type(val)
                            page.wait_for_timeout(300)
                            try:
                                is_cb = loc.get_attribute("role") == "combobox" or bool(loc.get_attribute("aria-autocomplete"))
                                if is_cb:
                                    page.wait_for_timeout(400)
                                    loc.press("ArrowDown")
                                    page.wait_for_timeout(150)
                                    loc.press("Enter")
                            except Exception:
                                pass
                            executed += 1
                elif atype == "select_option":
                    lbl = str(act.get("label") or "").strip()
                    val = str(act.get("value") or "").strip()
                    if lbl and val:
                        loc = page.get_by_label(lbl, exact=False).first
                        if loc.count() > 0:
                            loc.select_option(label=val, timeout=3000)
                            executed += 1
                elif atype == "check":
                    lbl = str(act.get("label") or "").strip()
                    target = page.locator("dialog[open], div.jobs-easy-apply-modal, div[class*='chatbot'], div[role='dialog']").first
                    scope = target if target.count() > 0 else page
                    if lbl and self._check_control(page, scope, label=lbl):
                        executed += 1
                    else:
                        loc = page.get_by_label(lbl, exact=False).first if lbl else None
                        if loc and loc.count() > 0:
                            try:
                                loc.check(force=True, timeout=3000)
                                executed += 1
                            except Exception:
                                pass
                elif atype == "press_key":
                    key = str(act.get("key") or "Enter").strip()
                    page.keyboard.press(key)
                    executed += 1
                elif atype == "scroll":
                    dy = int(act.get("delta_y", 350))
                    page.evaluate(
                        """(dy) => {
                            const m = document.querySelector('dialog[open] div[class*="content"], dialog[open], div.jobs-easy-apply-modal, div[class*="chatbot"]');
                            if (m && m.scrollHeight > m.clientHeight) m.scrollBy(0, dy);
                            else window.scrollBy(0, dy);
                        }""",
                        dy,
                    )
                    executed += 1
                page.wait_for_timeout(500)
            except Exception:
                continue

        if executed > 0:
            self._log(f"AI Recovery executed {executed} action(s) for {job_title}")
        else:
            self._log(f"AI Recovery executed 0 action(s) for {job_title} (plan actions: {plan.get('actions')})")
        return {"status": status, "analysis": analysis, "executed": executed}

    def _ensure_linkedin_login(self, page: Page) -> bool:
        page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=30000)
        self._human_pause(page, 1800, 2800)
        if "/login" in page.url or "/checkpoint" in page.url or page.locator("input[name='session_key']").count() > 0 or detect_verification_challenge(page):
            self._log("LinkedIn login / verification required — pausing for user in Live Browser window.")
            self._ask_user(
                "Please sign in to LinkedIn in the Live Browser window (or finish any reCAPTCHA / 2FA checkpoint), then click 'Done — Resume' or reply 'done' to continue.",
                use_cache=False,
            )
            page.wait_for_timeout(1500)
        if detect_verification_challenge(page):
            if not self._wait_if_verification_challenge(page, "LinkedIn Sign-In"):
                return False
        return "/login" not in page.url

    def _dismiss_linkedin_modal(self, page: Page) -> None:
        """Best-effort fast dismiss of any open LinkedIn modal/dialog."""
        try:
            modal = page.locator("dialog[open]:visible, dialog:visible, div[role='dialog']:visible").first
            if modal.count() == 0:
                return
            dismiss = modal.locator("button[aria-label='Dismiss'], button[aria-label='Close'], button:has-text('Dismiss')").first
            if dismiss.count() > 0 and dismiss.is_visible():
                dismiss.click(timeout=2000)
                page.wait_for_timeout(300)
                discard = page.locator("button:has-text('Discard'):visible").first
                if discard.count() > 0 and discard.is_visible():
                    discard.click(timeout=2000)
        except Exception:
            pass

    def _invite_from_current_page(
        self,
        page: Page,
        role_cat: str,
        company_name: str,
        job_title: str,
        remaining_limit: int,
        attempted_keys: set[str],
        deadline: float,
        is_external: bool = False,
    ) -> tuple[int, bool]:
        """Send up to `remaining_limit` Connect invitations from the currently open LinkedIn page."""
        sent_now = 0
        consecutive_failures = 0
        scroll_attempts = 0
        max_attempts = max(12, remaining_limit * 4)
        for _attempt in range(max_attempts):
            if sent_now >= remaining_limit or self.stop_event.is_set() or time.monotonic() > deadline:
                break
            if consecutive_failures >= 3:
                break

            connect_btns = page.locator(
                "button[aria-label^='Invite ']:visible, button:text-is('Connect'):visible, "
                "a[aria-label^='Invite ']:visible, a[href*='/preload/custom-invite/']:visible, a:text-is('Connect'):visible"
            )
            btn_total = min(connect_btns.count(), 40)
            target_btn = None
            person_name = "Colleague"
            prof_url = ""
            btn_key = ""

            for idx in range(btn_total):
                try:
                    cand = connect_btns.nth(idx)
                    if not cand.is_visible():
                        continue
                    aria_lbl = (cand.get_attribute("aria-label", timeout=2000) or "").strip()
                    m_inv = re.match(r"Invite\s+(.+?)\s+to connect", aria_lbl, re.IGNORECASE)
                    card_info = cand.evaluate(
                        r"""(el) => {
                            const card = el.closest('li, div[data-view-name], div[componentkey], div[role="listitem"]') || el.parentElement?.parentElement;
                            if (!card) return { name: '', href: '', cardText: '' };
                            const a = card.querySelector('a[href*="/in/"]');
                            const nameEl = card.querySelector('.org-people-profile-card__profile-title, span[aria-hidden="true"], a[href*="/in/"]');
                            return {
                                name: nameEl ? (nameEl.innerText || '').trim().split('\n')[0] : '',
                                href: a ? a.href.split('?')[0] : '',
                                cardText: (card.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 200)
                            };
                        }"""
                    )
                    if m_inv:
                        cand_name = m_inv.group(1).strip()
                        cand_href = (card_info.get("href") or "") if isinstance(card_info, dict) else ""
                    else:
                        cand_name = ((card_info.get("name") or "").strip() if isinstance(card_info, dict) else "") or "Colleague"
                        cand_href = (card_info.get("href") or "") if isinstance(card_info, dict) else ""
                    card_txt = (card_info.get("cardText") or "") if isinstance(card_info, dict) else ""
                    if "linkedin member" in cand_name.lower() or "linkedin member" in card_txt.lower() or "/in/unavailable" in cand_href.lower():
                        continue
                    cand_key = cand_href or (cand_name.lower() if cand_name != "Colleague" else f"colleague::{role_cat}::{idx}")
                    if cand_key in attempted_keys:
                        continue
                    target_btn = cand
                    person_name = cand_name
                    prof_url = cand_href
                    btn_key = cand_key
                    break
                except Exception:
                    continue

            if target_btn is None:
                # Scroll down, click "Show more results", or advance pagination ("Next") on search/results/people
                if scroll_attempts >= 3:
                    break
                scroll_attempts += 1
                loaded_more = False
                try:
                    show_more = page.locator("button:has-text('Show more results'):visible").first
                    if show_more.count() > 0 and show_more.is_visible():
                        show_more.scroll_into_view_if_needed(timeout=2000)
                        show_more.click(timeout=3000)
                        loaded_more = True
                    else:
                        scroll_info = page.evaluate(
                            "() => { const prev = window.scrollY; window.scrollBy(0, 750); return { moved: window.scrollY > prev, y: window.scrollY }; }"
                        )
                        if isinstance(scroll_info, dict) and scroll_info.get("moved"):
                            loaded_more = True
                        elif "/search/results/people/" in (getattr(page, "url", "") or ""):
                            next_pg = page.locator("button[aria-label='Next']:visible").first
                            if next_pg.count() > 0 and next_pg.is_visible() and next_pg.is_enabled():
                                if self._click_locator_robust(page, next_pg):
                                    loaded_more = True
                except Exception:
                    loaded_more = False
                if not loaded_more:
                    break
                self._human_pause(page, 900, 1400)
                continue
            scroll_attempts = 0
            attempted_keys.add(btn_key)

            pending_before = self._count_pending_buttons(page)
            try:
                if not self._click_locator_robust(page, target_btn):
                    raise TimeoutError(f"Could not click Connect button for {person_name}")
                self._human_pause(page, 700, 1200)

                if "/in/" in (page.url or "") and "custom-invite" not in (page.url or "").lower():
                    try:
                        page.go_back(wait_until="domcontentloaded", timeout=10000)
                        self._human_pause(page, 700, 1100)
                    except Exception:
                        break
                    continue

                def _reopen_card_btn(btn=target_btn) -> None:
                    self._click_locator_robust(page, btn)

                sent_this, weekly_hit = self._send_referral_connect_modal(
                    page,
                    role_cat,
                    company_name,
                    job_title,
                    person_name,
                    prof_url,
                    is_external=is_external,
                    reopen_fn=_reopen_card_btn,
                )
                if not sent_this and not weekly_hit:
                    inst_sent, inst_weekly = self._confirm_instant_connect_pending(
                        page, person_name, clicked_btn=target_btn, pending_before=pending_before
                    )
                    if inst_weekly:
                        return sent_now, True
                    if inst_sent:
                        self.tracker.record_referral(
                            company=company_name,
                            person_name=person_name,
                            role_category=role_cat,
                            job_title=job_title,
                            profile_url=prof_url,
                            status="sent",
                            user_id=self.user_id,
                        )
                        self._log(
                            f"Sent referral request (direct Connect) to {person_name} ({role_cat}) at {company_name}",
                            event_type="job_tracked",
                        )
                        sent_this = True
                if "custom-invite" in (getattr(page, "url", "") or "").lower():
                    try:
                        page.go_back(wait_until="domcontentloaded", timeout=10000)
                        self._human_pause(page, 900, 1400)
                    except Exception:
                        pass
                if weekly_hit:
                    return sent_now, True
                if sent_this:
                    sent_now += 1
                    consecutive_failures = 0
                else:
                    consecutive_failures += 1
                    self._log(f"Referral modal/Pending check did not confirm for {person_name} at {company_name}.")
                self._human_pause(page, 700, 1200)
            except Exception as exc:
                consecutive_failures += 1
                self._log(f"Referral Connect attempt failed for {person_name} ({company_name}): {exc}")
                self._dismiss_linkedin_modal(page)
                continue

        # Fallback: when cards show Follow/Message instead of inline Connect, open /in/ profile & use Connect or More -> Connect
        if sent_now < remaining_limit and not self.stop_event.is_set() and time.monotonic() <= deadline:
            sent_prof, weekly_hit = self._invite_referrals_via_profiles(
                page, role_cat, company_name, job_title, remaining_limit - sent_now, attempted_keys, deadline, is_external=is_external
            )
            sent_now += sent_prof
            if weekly_hit:
                return sent_now, True
        return sent_now, False

    def _send_referral_connect_modal(
        self,
        page: Page,
        role_cat: str,
        company_name: str,
        job_title: str,
        person_name: str,
        prof_url: str,
        is_external: bool = False,
        reopen_fn: Optional[Callable[[], None]] = None,
    ) -> tuple[bool, bool]:
        """Handle LinkedIn's Connect dialog (or custom-invite view) with note quota & fallback."""
        is_preload = "custom-invite" in (getattr(page, "url", "") or "").lower()
        modal = page.locator("main").first if is_preload else page.locator("dialog:visible, div[role='dialog']:visible").first
        if not is_preload:
            try:
                modal.wait_for(state="visible", timeout=3500)
            except Exception:
                if "custom-invite" in (getattr(page, "url", "") or "").lower():
                    modal = page.locator("main").first
                else:
                    return False, False

        modal_text = (modal.inner_text(timeout=2000) or "").lower()
        if "weekly invitation limit" in modal_text or "reached the weekly" in modal_text:
            self._log("LinkedIn weekly invitation limit reached — skipping further referrals.")
            self._dismiss_linkedin_modal(page)
            return False, True
        if "how do you know" in modal_text or modal.locator("input[type='email']").count() > 0:
            self._dismiss_linkedin_modal(page)
            return False, False

        quota_pats = (
            "free personalized",
            "monthly limit",
            "personalized invitations",
            "upgrade to",
            "try premium",
            "reach more people",
            "out of personalized",
        )
        if any(pat in modal_text for pat in quota_pats):
            if not getattr(self, "referral_note_quota_exhausted", False):
                self.referral_note_quota_exhausted = True
                self._log("LinkedIn personalized note quota reached — sending referrals without a note.")

        sent_this = False
        note_btn = modal.locator(
            "button:has-text('Add a note'), button[aria-label='Add a note'], a:has-text('Add a note'), a[aria-label='Add a note']"
        ).first
        can_try_note = (
            not getattr(self, "referral_note_quota_exhausted", False)
            and note_btn.count() > 0
            and note_btn.is_visible()
            and note_btn.is_enabled()
        )
        if can_try_note:
            note_btn.click(timeout=3000)
            page.wait_for_timeout(450)
            post_click_txt = (modal.inner_text(timeout=1500) or "").lower()
            if any(pat in post_click_txt for pat in quota_pats):
                self.referral_note_quota_exhausted = True
                self._log("LinkedIn free personalized note limit hit — falling back to Send without a note.")
            else:
                raw_tpl = (
                    getattr(self.profile, "external_referral_message_template", "")
                    if is_external
                    else self.profile.referral_message_template
                ) or self.profile.referral_message_template
                fmt_ctx = {
                    "name": person_name.split()[0] if person_name.split() else "there",
                    "company": company_name,
                    "job_title": job_title,
                    "experience": self.profile.experience_years,
                    "keywords": self.profile.keywords,
                }
                try:
                    msg = raw_tpl.format(**fmt_ctx)[:295]
                except Exception:
                    msg = (
                        f"Hi {fmt_ctx['name']}, I noticed the {job_title} opening at {company_name} "
                        f"and have {fmt_ctx['experience']} yrs in {fmt_ctx['keywords']}. Would appreciate a referral!"
                    )[:295]
                textarea = modal.locator(
                    "textarea, textarea[name='message'], #custom-message, [role='textbox'][contenteditable='true'], [contenteditable='true']"
                ).first
                if textarea.count() > 0:
                    try:
                        textarea.click(timeout=2000)
                        textarea.fill(msg, timeout=3000)
                    except Exception:
                        textarea.click(timeout=2000)
                        page.keyboard.type(msg)
                    page.wait_for_timeout(250)
                send_btn = modal.locator(
                    "button:has-text('Send'):not(:has-text('without')), button[aria-label*='Send invitation'], button:text-is('Send')"
                ).first
                if send_btn.count() > 0 and send_btn.is_enabled():
                    send_btn.click(timeout=3000)
                    sent_this = True
        elif note_btn.count() > 0 and note_btn.is_visible() and not note_btn.is_enabled():
            if not getattr(self, "referral_note_quota_exhausted", False):
                self.referral_note_quota_exhausted = True
                self._log("Add a note unavailable (free note quota exhausted) — sending without a note.")

        if not sent_this:
            send_no_note = modal.locator(
                "button:has-text('Send without a note'), button[aria-label*='Send without a note'], button:text-is('Send')"
            ).first
            if send_no_note.count() > 0 and send_no_note.is_visible() and send_no_note.is_enabled():
                send_no_note.click(timeout=3000)
                sent_this = True
            else:
                back_btn = modal.locator(
                    "button[aria-label='Back'], button:has-text('Back'), button:text-is('Cancel')"
                ).first
                if back_btn.count() > 0 and back_btn.is_visible():
                    back_btn.click(timeout=2000)
                    page.wait_for_timeout(300)
                    send_no_note2 = modal.locator(
                        "button:has-text('Send without a note'), button[aria-label*='Send without a note'], button:text-is('Send')"
                    ).first
                    if send_no_note2.count() > 0 and send_no_note2.is_visible() and send_no_note2.is_enabled():
                        send_no_note2.click(timeout=3000)
                        sent_this = True
                if not sent_this:
                    self._dismiss_linkedin_modal(page)
                    if getattr(self, "referral_note_quota_exhausted", False) and can_try_note and reopen_fn:
                        try:
                            page.wait_for_timeout(300)
                            reopen_fn()
                            self._human_pause(page, 600, 1000)
                            modal2 = page.locator("dialog:visible, div[role='dialog']:visible").first
                            send_no_note3 = modal2.locator(
                                "button:has-text('Send without a note'), button[aria-label*='Send without a note'], button:text-is('Send')"
                            ).first
                            if send_no_note3.count() > 0 and send_no_note3.is_visible() and send_no_note3.is_enabled():
                                send_no_note3.click(timeout=3000)
                                sent_this = True
                            else:
                                self._dismiss_linkedin_modal(page)
                        except Exception:
                            self._dismiss_linkedin_modal(page)

        if sent_this:
            self.tracker.record_referral(
                company=company_name,
                person_name=person_name,
                role_category=role_cat,
                job_title=job_title,
                profile_url=prof_url,
                status="sent",
                user_id=self.user_id,
            )
            self._log(
                f"Sent referral request to {person_name} ({role_cat}) at {company_name}",
                event_type="job_tracked",
            )
        return sent_this, False

    def extract_company_people_profiles(self, page: Page) -> list[dict[str, str]]:
        """Extract visible non-sidebar /in/ profile links from a company People or employee search page."""
        try:
            raw = page.evaluate(
                r"""() => {
                    const out = [];
                    const seen = new Set();
                    const scope = document.querySelector('main') || document;
                    const scopeTxt = scope.innerText || '';
                    if (/^\s*0\s+associated\s+members\b/im.test(scopeTxt) || /\b0\s+results\b/i.test(scopeTxt)) {
                        return [];
                    }
                    for (const a of scope.querySelectorAll('a[href*="/in/"]')) {
                        if (a.offsetParent === null) continue;
                        const rect = a.getBoundingClientRect();
                        if (rect.left > 860) continue;
                        const href = (a.href || '').split('?')[0].replace(/\/+$/, '');
                        if (!href.includes('/in/') || /\/in\/unavailable/i.test(href) || seen.has(href.toLowerCase())) continue;
                        const txt = (a.innerText || '').trim().split('\n')[0].replace(/\s*•.*$/, '').trim();
                        if (
                            !txt
                            || txt.length > 70
                            || /post|comment|react/i.test(txt)
                            || /linkedin\s*member/i.test(txt)
                            || /^\d+\s+employee/i.test(txt)
                            || /\battended\b|mutual\s+connection|connections?\s+follow/i.test(txt)
                        ) continue;
                        const card = a.closest('li, div[data-view-name], div[componentkey], div[role="listitem"]') || a.parentElement?.parentElement;
                        const cardTxt = card ? (card.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 180) : '';
                        if (/\bPending\b|\b1st\b|\bLinkedIn\s+Member\b/i.test(cardTxt)) continue;
                        const cardBtns = card ? [...card.querySelectorAll('button, a')].map(b => ((b.innerText||'') + ' ' + (b.getAttribute('aria-label')||'')).toLowerCase()) : [];
                        let action = 'other';
                        if (cardBtns.some(t => /\bfollow\b/.test(t) && !/following/.test(t))) action = 'follow';
                        else if (cardBtns.some(t => /\bmessage\b/.test(t))) action = 'message';
                        seen.add(href.toLowerCase());
                        out.push({ name: txt, href, cardText: cardTxt, action });
                    }
                    return out.slice(0, 20);
                }"""
            )
        except Exception:
            return []
        return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []

    def click_profile_top_card_connect(self, prof_page: Page, person_name: str) -> bool:
        """Click top-card Connect (<button> or <a>), or More -> Connect dropdown item, ignoring right-sidebar suggestions."""
        tokens = [t.lower().strip(".") for t in (person_name or "").split() if t.strip(".")]
        first_tok = next((t for t in tokens if t not in {"mr", "mrs", "ms", "dr", "colleague", "view"}), "")
        cand_direct = prof_page.locator(
            "main button[aria-label^='Invite ']:visible, main button:text-is('Connect'):visible, "
            "main a[aria-label^='Invite ']:visible, main a[href*='/preload/custom-invite/']:visible, main a:text-is('Connect'):visible"
        )
        d_count = min(cand_direct.count(), 12)
        for di in range(d_count):
            dbtn = cand_direct.nth(di)
            try:
                if not dbtn.is_visible() or not dbtn.is_enabled():
                    continue
                aria = (dbtn.get_attribute("aria-label", timeout=1000) or "").lower()
                box = dbtn.bounding_box()
                if isinstance(box, dict) and box.get("x", 0) > 850:
                    continue
                if first_tok and len(first_tok) >= 2 and aria and "invite " in aria and first_tok not in aria:
                    continue
                if self._click_locator_robust(prof_page, dbtn):
                    return True
            except Exception:
                continue

        more_btn = prof_page.locator("main button:visible").filter(has_text=re.compile(r"^\s*More\s*$")).first
        if more_btn.count() == 0:
            more_btn = prof_page.locator(
                "main button[aria-label='More actions']:visible, main button[aria-label='More']:visible"
            ).first
        if more_btn.count() > 0 and more_btn.is_visible():
            if not self._click_locator_robust(prof_page, more_btn):
                return False
            prof_page.wait_for_timeout(700)
            menu_conn = prof_page.locator(
                "[role='menu'] [aria-label^='Invite ']:visible, "
                "[role='menu'] [role='menuitem']:has-text('Connect'):visible, "
                "[role='menu'] a:has-text('Connect'):visible, "
                "div.artdeco-dropdown__content [aria-label^='Invite ']:visible, "
                "div.artdeco-dropdown__content [role='button']:has-text('Connect'):visible, "
                "div.artdeco-dropdown__content a:has-text('Connect'):visible, "
                "div.artdeco-dropdown__content li:has-text('Connect'):visible"
            ).first
            if menu_conn.count() > 0 and menu_conn.is_visible():
                return self._click_locator_robust(prof_page, menu_conn)
        return False

    def _invite_referrals_via_profiles(
        self,
        page: Page,
        role_cat: str,
        company_name: str,
        job_title: str,
        remaining_limit: int,
        attempted_keys: set[str],
        deadline: float,
        is_external: bool = False,
    ) -> tuple[int, bool]:
        """Open /in/ profile tabs for Follow/Message cards and invite via Connect or More -> Connect."""
        raw_profiles = self.extract_company_people_profiles(page)
        if not raw_profiles or remaining_limit <= 0 or self.stop_event.is_set() or time.monotonic() > deadline:
            return 0, False

        candidates: list[dict[str, str]] = []
        for item in raw_profiles:
            href = str(item.get("href") or "").strip()
            pname = str(item.get("name") or "").strip() or "Colleague"
            card_txt = str(item.get("cardText") or "").lower()
            action = str(item.get("action") or "other").lower()
            if "linkedin member" in pname.lower() or "linkedin member" in card_txt or "/in/unavailable" in href.lower():
                continue
            pkey = href.lower()
            if not href or pkey in attempted_keys:
                continue
            candidates.append({"name": pname, "href": href, "key": pkey, "action": action})

        # Prioritize Follow/other profiles over Message cards (frequently 1st-degree or already Pending)
        candidates.sort(key=lambda c: 0 if c.get("action") == "follow" else (1 if c.get("action") == "other" else 2))

        if not candidates:
            return 0, False

        sent_now = 0
        consecutive_failures = 0
        checked = 0
        skipped_pending = 0
        prof_page = None
        try:
            prof_page = page.context.new_page()
            for cand in candidates:
                if (
                    sent_now >= remaining_limit
                    or consecutive_failures >= 4
                    or skipped_pending >= 8
                    or self.stop_event.is_set()
                    or time.monotonic() > deadline
                ):
                    break
                attempted_keys.add(cand["key"])
                checked += 1
                try:
                    prof_page.goto(cand["href"], wait_until="domcontentloaded", timeout=15000)
                    if "/in/unavailable" in (getattr(prof_page, "url", "") or "").lower():
                        continue
                    try:
                        prof_page.wait_for_selector("main button, main a[href*='custom-invite']", timeout=5000)
                    except Exception:
                        pass
                    self._human_pause(prof_page, 900, 1400)
                    try:
                        main_low = (prof_page.locator("main").first.inner_text(timeout=1200) or "").lower()
                        if any(
                            p in main_low
                            for p in (
                                "this profile is not available",
                                "profile isn't available",
                                "don't have access to this profile",
                                "profile was not found",
                            )
                        ):
                            continue
                    except Exception:
                        pass
                    self._emit_live_frame(prof_page)
                    if not self.click_profile_top_card_connect(prof_page, cand["name"]):
                        try:
                            pc = prof_page.locator("main button[aria-label*='Pending' i], main button:text-is('Pending')").count()
                            if isinstance(pc, int) and pc > 0:
                                skipped_pending += 1
                                continue
                        except Exception:
                            pass
                        consecutive_failures += 1
                        continue
                    self._human_pause(prof_page, 600, 1000)
                    sent_this, weekly_hit = self._send_referral_connect_modal(
                        prof_page,
                        role_cat,
                        company_name,
                        job_title,
                        cand["name"],
                        cand["href"],
                        is_external=is_external,
                        reopen_fn=lambda c=cand: self.click_profile_top_card_connect(prof_page, c["name"]),
                    )
                    if sent_this:
                        sent_now += 1
                        consecutive_failures = 0
                    else:
                        consecutive_failures += 1
                    if weekly_hit:
                        return sent_now, True
                    self._human_pause(prof_page, 900, 1500)
                except Exception as exc:
                    consecutive_failures += 1
                    self._log(f"Profile referral failed for {cand['name']} ({company_name}): {exc}")
                    self._dismiss_linkedin_modal(prof_page)
                    continue
        except Exception:
            pass
        finally:
            if prof_page is not None:
                try:
                    prof_page.close()
                except Exception:
                    pass
        if sent_now == 0 and checked > 0:
            self._log(
                f"No sendable Connect modal across {checked} {company_name} profile(s) for {role_cat} — moving to next role/tab."
            )
        return sent_now, False

    def _resolve_company_people_base(self, page: Page, company_url: str, company_name: str) -> str:
        """Return canonical `https://.../company/<slug>` URL so referrals stay strictly on that company's People tab."""
        m = re.match(r"(https?://[^/]+/company/[^/?#]+)", (company_url or "").strip(), re.IGNORECASE)
        if m:
            return m.group(1).rstrip("/")
        if not company_name or company_name == "Unknown Company":
            return ""

        comp_search = f"https://www.linkedin.com/search/results/companies/?keywords={quote_plus(company_name)}"
        try:
            page.goto(comp_search, wait_until="domcontentloaded", timeout=15000)
            self._human_pause(page, 1200, 1800)
            target_low = company_name.strip().lower()
            candidates = page.evaluate(
                r"""() => {
                    const out = [];
                    const seen = new Set();
                    for (const a of document.querySelectorAll('a[href*="/company/"]')) {
                        const raw = (a.href || '').split('?')[0].replace(/\/+$/, '');
                        const m = raw.match(/https?:\/\/[^/]+\/company\/[^/?#]+/i);
                        if (!m || seen.has(m[0].toLowerCase())) continue;
                        seen.add(m[0].toLowerCase());
                        out.push({ url: m[0], text: (a.innerText || '').trim().toLowerCase() });
                    }
                    return out.slice(0, 8);
                }"""
            )
            if isinstance(candidates, list):
                for c in candidates:
                    txt = str(c.get("text") or "")
                    if txt and (target_low in txt or txt in target_low):
                        return str(c["url"]).rstrip("/")
                if candidates and isinstance(candidates[0], dict) and candidates[0].get("url"):
                    return str(candidates[0]["url"]).rstrip("/")
        except Exception:
            pass
        return ""

    def _open_company_employees_list(self, page: Page, people_comp: str, allow_home_fallback: bool = False) -> bool:
        """Click the company's '[2-10 employees]' / '[N employees]' link to view every associated person."""
        def _find_emp_link():
            loc = page.locator("a[href*='/search/results/people/'][href*='currentCompany']:visible").first
            if loc.count() > 0:
                return loc
            pat = re.compile(r"\b\d[\d,\-+Kk]*\s+employees?\b", re.IGNORECASE)
            loc2 = page.locator("a:visible").filter(has_text=pat).first
            if loc2.count() > 0:
                return loc2
            return None

        try:
            emp_link = _find_emp_link()
            if emp_link is None and allow_home_fallback and people_comp:
                cur = (getattr(page, "url", "") or "").rstrip("/")
                if cur != people_comp.rstrip("/"):
                    page.goto(f"{people_comp}/", wait_until="domcontentloaded", timeout=15000)
                    self._human_pause(page, 1200, 1900)
                    emp_link = _find_emp_link()
            if emp_link is None:
                return False

            href = ""
            try:
                href = (emp_link.get_attribute("href", timeout=2000) or "").strip()
            except Exception:
                href = ""
            try:
                emp_link.scroll_into_view_if_needed(timeout=2000)
                emp_link.click(timeout=4000)
                self._human_pause(page, 1500, 2200)
            except Exception:
                pass
            cur_after = getattr(page, "url", "") or ""
            if "/search/results/people/" not in cur_after and href:
                full_url = href if href.startswith("http") else f"https://www.linkedin.com{href}"
                page.goto(full_url, wait_until="domcontentloaded", timeout=15000)
                self._human_pause(page, 1500, 2200)
            try:
                page.wait_for_selector("main a[href*='/in/']", timeout=6000)
            except Exception:
                pass
            self._emit_live_frame(page)
            return True
        except Exception:
            return False

    def _send_linkedin_referrals(
        self,
        page: Page,
        company_url: str,
        company_name: str,
        job_title: str,
        is_external: bool = False,
    ) -> int:
        enabled = getattr(self.profile, "refer_external_jobs", True) if is_external else self.profile.enable_referrals
        if not enabled or not company_name or company_name == "Unknown Company" or self.stop_event.is_set():
            return 0
        if self._is_current_company(company_name, company_url):
            self._log(f"Skipped referrals for current company: {company_name}")
            return 0
        sent_count = 0
        limit = max(1, int(self.profile.referrals_per_company))
        deadline = time.monotonic() + max(90.0, float(limit) * 25.0)
        people_comp = self._resolve_company_people_base(page, company_url, company_name)
        if not people_comp:
            self._log(f"Skipped referrals for {company_name}: could not resolve LinkedIn Company People tab.")
            return 0

        role_queries: list[tuple[str, str]] = []
        seen_q: set[str] = set()
        def _add_role_query(cat: str, kw: str) -> None:
            q_clean = kw.strip()
            if q_clean and q_clean.lower() not in seen_q:
                seen_q.add(q_clean.lower())
                role_queries.append((cat, q_clean))

        for tgt in self.profile.referral_targets:
            if "HR" in tgt:
                _add_role_query("HR / Recruiter", "HR Recruiter Talent")
            elif "Manager" in tgt or "Lead" in tgt:
                _add_role_query("Managers / Lead", "Manager")
                _add_role_query("Managers / Lead", "Lead")
            elif "Founder" in tgt or "CEO" in tgt:
                _add_role_query("Founder / CEO", "Founder CEO")
            else:
                raw_kw = self.profile.keywords.split(",")[0].strip() or "Software Engineer"
                first_kw = re.sub(r"\s+\bin\b\s+.*$", "", raw_kw, flags=re.IGNORECASE).strip() or raw_kw
                _add_role_query("Same Role Employee", first_kw)

        for raw_kw in (getattr(self.profile, "referral_keywords", "") or "").split(","):
            if raw_kw.strip():
                _add_role_query("Custom Keyword", raw_kw.strip())

        attempted_keys: set[str] = set()

        for role_cat, q in role_queries:
            if sent_count >= limit or self.stop_event.is_set() or time.monotonic() > deadline:
                break
            people_url = f"{people_comp}/people/?keywords={quote_plus(q)}"
            self._log(f"Searching {company_name} People tab for {role_cat} ({q})...")
            try:
                page.goto(people_url, wait_until="domcontentloaded", timeout=15000)
                self._human_pause(page, 1400, 2200)
                self._emit_live_frame(page)
            except Exception:
                continue

            sent_now, weekly_hit = self._invite_from_current_page(
                page, role_cat, company_name, job_title, limit - sent_count, attempted_keys, deadline, is_external=is_external
            )
            sent_count += sent_now
            if weekly_hit:
                return sent_count

        # Fallback: stay strictly on that company's People tab (without keyword filter) so only its employees are invited
        if sent_count < limit and not self.stop_event.is_set() and time.monotonic() <= deadline:
            self._log(
                f"Sent {sent_count}/{limit} targeted referrals — opening {company_name} People tab for general employees..."
            )
            try:
                page.goto(f"{people_comp}/people/", wait_until="domcontentloaded", timeout=15000)
                self._human_pause(page, 1400, 2200)
                self._emit_live_frame(page)
                try:
                    page.evaluate("window.scrollBy(0, 600)")
                    page.wait_for_timeout(800)
                except Exception:
                    pass
                sent_now, _weekly_hit = self._invite_from_current_page(
                    page, "Company Employee", company_name, job_title, limit - sent_count, attempted_keys, deadline, is_external=is_external
                )
                sent_count += sent_now
                if sent_count < limit and not self.stop_event.is_set() and time.monotonic() <= deadline:
                    if self._open_company_employees_list(page, people_comp, allow_home_fallback=False):
                        sent_more, _ = self._invite_from_current_page(
                            page, "Company Employee", company_name, job_title, limit - sent_count, attempted_keys, deadline, is_external=is_external
                        )
                        sent_count += sent_more
            except Exception:
                pass

        return sent_count

    def _handle_external_job(
        self,
        page: Page,
        *,
        platform: str,
        company: str,
        job_title: str,
        job_url: str,
        comp_href: str,
        match_score: int,
        match_reason: str,
        hr_email: str,
    ) -> int:
        """Save an external-apply job link to the user's tracker and send aligned LinkedIn referral requests."""
        if not getattr(self.profile, "refer_external_jobs", True):
            self._log(f"Skipped {platform} external-site job (external referrals disabled): {job_title} at {company}")
            return 0
        if self._is_current_company(company, comp_href):
            self._log(f"Skipped current company external job: {job_title} at {company}")
            return 0

        self.tracker.record_application(
            platform=platform,
            company=company,
            job_title=job_title,
            job_url=job_url,
            status="external_referral",
            notes=f"External site apply — {match_reason}"[:220],
            hr_email=hr_email,
            match_score=match_score,
            user_id=self.user_id,
        )
        self._log(
            f"Saved external {platform} job link ({job_title} at {company}) — sending referral requests...",
            event_type="job_tracked",
        )
        if not company or company == "Unknown Company":
            return 0

        sent = 0
        ref_page = page.context.new_page()
        try:
            if platform == "naukri" and not self._ensure_linkedin_login(ref_page):
                return 0
            sent = self._send_linkedin_referrals(ref_page, comp_href, company, job_title, is_external=True)
        finally:
            try:
                ref_page.close()
            except Exception:
                pass
        return sent

    def _hunt_linkedin(self, page: Page, applied_so_far: int) -> int:
        if not self._ensure_linkedin_login(page):
            return applied_so_far

        kw_encoded = quote_plus(self.profile.keywords)
        tpr_seconds = max(3600, int(self.profile.posted_within_hours) * 3600)
        locs = _parse_user_locations(self.profile.locations)[:4]
        seen_job_ids: set[str] = set()
        seen_company_titles: set[tuple[str, str]] = set()

        extract_cards_js = r"""() => {
                const items = [];
                const seenIds = new Set();
                const isBoilerplate = (s) => /^(verified|promoted|viewed|applied|easy apply|actively recruiting|be an early applicant|use ai to assess.*|how your skills match.*|about the job|people also viewed|similar jobs.*)$/i.test((s || '').trim());
                const looksLikeMeta = (s) => !s || isBoilerplate(s) || /\b(ago|applicant|applicants|alumni works here|school alumni|connection)\b/i.test(s) || /^(remote|hybrid|on-site|\u00b7)$/i.test(s.trim()) || /^posted\s+/i.test(s.trim()) || /^\d+\s+notifications?$/i.test(s.trim());
                const cleanLine = (s) => (s || '').replace(/^selected,\s*/i, '').replace(/\s*\(verified job\)\s*$/i, '').trim();
                // 1) New LinkedIn AI search cards: div[role="button"][componentkey^="job-card-component-ref-"]
                for (const el of document.querySelectorAll('div[role="button"][componentkey^="job-card-component-ref-"]')) {
                    const ck = el.getAttribute('componentkey') || '';
                    const innerA = el.querySelector('a[href*="/jobs/view/"]');
                    const mInner = innerA ? (innerA.href || '').match(/\/jobs\/view\/(\d+)/) : null;
                    const rawId = ck.replace('job-card-component-ref-', '').trim();
                    const jobId = (mInner && mInner[1]) ? mInner[1] : rawId;
                    if (!jobId || seenIds.has(jobId)) continue;
                    seenIds.add(jobId);
                    const rawLines = (el.innerText || '').trim().split('\n').map(s => s.trim()).filter(Boolean);
                    const lines = [];
                    for (const rawLn of rawLines) {
                        const ln = cleanLine(rawLn);
                        if (!ln || isBoilerplate(ln)) continue;
                        if (lines.some(prev => prev.toLowerCase() === ln.toLowerCase())) continue;
                        lines.push(ln);
                    }
                    const title = lines[0] || 'Job';
                    let compCand = lines[1] && !looksLikeMeta(lines[1]) ? lines[1] : '';
                    if (!compCand) {
                        const cardCompA = el.querySelector('a[href*="/company/"]');
                        if (cardCompA && (cardCompA.innerText || '').trim()) compCand = (cardCompA.innerText || '').trim().split('\n')[0].trim();
                    }
                    if (!compCand) {
                        const logo = el.querySelector('img[alt^="Company logo"]');
                        if (logo && logo.alt) compCand = logo.alt.replace(/^Company logo for,?\s*/i, '').replace(/\.$/, '').trim();
                    }
                    if (compCand.toLowerCase() === title.toLowerCase()) compCand = '';
                    items.push({
                        jobId,
                        componentKey: ck,
                        title,
                        company: compCand,
                        href: `https://www.linkedin.com/jobs/view/${jobId}/`
                    });
                }
                if (items.length > 0) return items.slice(0, 25);

                // 2) Classic LinkedIn search fallback (left rail / list cards only)
                const hasSplit = Array.from(document.querySelectorAll('a[href*="/jobs/view/"]')).some(a => a.getBoundingClientRect().left < 460);
                for (const a of document.querySelectorAll('a[href*="/jobs/view/"]')) {
                    const r = a.getBoundingClientRect();
                    if (hasSplit && r.left > 480) continue;
                    const m = a.href.match(/\/jobs\/view\/(\d+)/);
                    const jobId = m ? m[1] : a.href.split('?')[0];
                    if (seenIds.has(jobId)) continue;
                    const title = cleanLine((a.innerText || '').trim().split('\n')[0]);
                    if (!title || title.length < 3 || isBoilerplate(title)) continue;
                    seenIds.add(jobId);
                    const card = a.closest('li, div[data-job-id], div.job-card-container');
                    const compEl = card ? card.querySelector('.job-card-container__primary-description, .artdeco-entity-lockup__subtitle, a[href*="/company/"]') : null;
                    const comp = compEl ? (compEl.innerText || '').trim().split('\n')[0].trim() : '';
                    items.push({ jobId, componentKey: '', title, company: looksLikeMeta(comp) ? '' : comp, href: `https://www.linkedin.com/jobs/view/${jobId}/` });
                }
                return items.slice(0, 25);
            }"""

        for loc_val in locs:
            if applied_so_far >= self.profile.max_jobs_per_cycle or self.stop_event.is_set():
                break
            if loc_val.strip().lower() == "remote":
                search_url = (
                    f"https://www.linkedin.com/jobs/search/?keywords={kw_encoded}"
                    f"&location=India&f_WT=2&f_AL=true&f_TPR=r{tpr_seconds}&sortBy=DD"
                )
            else:
                loc_encoded = quote_plus(loc_val)
                search_url = (
                    f"https://www.linkedin.com/jobs/search/?keywords={kw_encoded}"
                    f"&location={loc_encoded}&f_AL=true&f_TPR=r{tpr_seconds}&sortBy=DD"
                )
            self._log(f"Opening LinkedIn Easy Apply search for '{loc_val}' (posted within {self.profile.posted_within_hours}h)...")
            page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
            # Wait for job cards in either new SDUI (componentkey) or classic LinkedIn search
            try:
                page.wait_for_selector(
                    "div[role='button'][componentkey^='job-card-component-ref-'], a[href*='/jobs/view/'], div[data-job-id], li[data-occludable-job-id]",
                    timeout=15000,
                )
            except Exception:
                pass
            self._human_pause(page, 2200, 3200)
            li_url_low = str(getattr(page, "url", "") or "").lower()
            try:
                li_title_low = str(page.title() or "").lower()
            except Exception:
                li_title_low = ""
            if any(t in li_url_low for t in ("/checkpoint", "recaptcha", "captcha")) or any(
                t in li_title_low for t in ("security verification", "captcha")
            ):
                if not self._wait_if_verification_challenge(page, "LinkedIn Job Search", reload_url=search_url):
                    return applied_so_far
            self._snap(page, f"Loaded LinkedIn Jobs search ({loc_val})")

            job_items = page.evaluate(extract_cards_js)
            if not job_items and detect_verification_challenge(page):
                if not self._wait_if_verification_challenge(page, "LinkedIn Job Search", reload_url=search_url):
                    return applied_so_far
                job_items = page.evaluate(extract_cards_js)
            self._log(f"Found {len(job_items)} LinkedIn Easy Apply job cards in '{loc_val}' to inspect.")

            for item in job_items:
                if applied_so_far >= self.profile.max_jobs_per_cycle or self.stop_event.is_set():
                    break
                try:
                    job_id = str(item.get("jobId") or "").strip()
                    if job_id and job_id in seen_job_ids:
                        continue
                    if job_id:
                        seen_job_ids.add(job_id)

                    job_title = item["title"]
                    job_url = item["href"]
                    company = item.get("company") or "Unknown Company"
                    if company.strip().lower() == job_title.strip().lower():
                        company = "Unknown Company"

                    if self._is_current_company(company):
                        self._log(f"Skipped current company job: {job_title} at {company}")
                        continue

                    if self.tracker.has_applied(
                        company=company, job_title=job_title, job_url=job_url, user_id=self.user_id, include_external=True
                    ):
                        self._log(f"Skipped already applied: {job_title} at {company}")
                        continue

                    switched = False
                    if item.get("componentKey"):
                        card_loc = page.locator(f"div[role='button'][componentkey='{item['componentKey']}']").first
                        if card_loc.count() > 0:
                            try:
                                card_loc.scroll_into_view_if_needed(timeout=3000)
                                card_loc.click(timeout=4000)
                                # Wait until right-pane DOM itself renders this job_id (LinkedIn updates ?currentJobId= before DOM hydrates)
                                for _w in range(10):
                                    if self.stop_event.is_set():
                                        break
                                    pane_txt = page.evaluate(
                                        r"""(targetId) => {
                                            const badHeading = (t) => !t || /^\d+\s+notifications?$/i.test(t) || /^(use ai to assess.*|how your skills match.*|about the job|about the company|more jobs.*|recommended jobs.*|jobs you may be interested in.*|people you can reach out to|people also viewed|similar jobs.*|meet the hiring team.*|set alert.*|job search faster.*|application status.*|show more|see more|benefits|qualifications|skills|company insights.*)$/i.test(t);
                                            if (targetId) {
                                                const rightTarget = Array.from(document.querySelectorAll(`a[href*="/jobs/view/${targetId}"]`)).find(a => a.getBoundingClientRect().left > 420 && a.innerText.trim());
                                                if (rightTarget) return rightTarget.innerText.trim().split('\n')[0].trim();
                                                const otherRight = Array.from(document.querySelectorAll('a[href*="/jobs/view/"]')).find(a => {
                                                    const r = a.getBoundingClientRect();
                                                    const m = (a.href || '').match(/\/jobs\/view\/(\d+)/);
                                                    return r.left > 420 && r.top > 90 && r.top < 420 && m && m[1] !== targetId;
                                                });
                                                if (otherRight) return '';
                                                // If no target anchor yet on SDUI split-pane, check if right-pane company/logo is actually rendered
                                                const hasRightCompany = Array.from(document.querySelectorAll('a[href*="/company/"], img[alt^="Company logo"]')).some(el => {
                                                    const r = el.getBoundingClientRect();
                                                    return r.left > 420 && r.top > 90 && r.top < 420;
                                                });
                                                if (!hasRightCompany) return '';
                                            }
                                            for (const h of document.querySelectorAll('h1, a[href*="/jobs/view/"], h2')) {
                                                const r = h.getBoundingClientRect();
                                                const t = (h.innerText || '').trim().split('\n')[0].trim();
                                                if (r.left > 420 && r.top > 100 && !badHeading(t)) {
                                                    return t;
                                                }
                                            }
                                            return '';
                                        }""",
                                        job_id,
                                    )
                                    if pane_txt and (
                                        job_title[:18].lower() in pane_txt.lower()
                                        or pane_txt[:18].lower() in job_title.lower()
                                    ):
                                        switched = True
                                        break
                                    page.wait_for_timeout(450)
                            except Exception:
                                switched = False

                    if not switched:
                        page.goto(job_url, wait_until="domcontentloaded", timeout=20000)
                        try:
                            page.wait_for_selector("a[href*='/company/'], img[alt^='Company logo'], #job-details, div[class*='jobs-description']", timeout=6000)
                        except Exception:
                            pass

                    self._human_pause(page, 1400, 2200)
                    self._emit_live_frame(page)

                    # Extract refined title, company, company URL, and JD text in one DOM read
                    extract_detail_js = r"""(isView) => {
                            let title = '';
                            let company = '';
                            let compHref = '';
                            let paneJobId = '';
                            const minLeft = isView ? 0 : 420;
                            const badHeading = (t) => !t || /^\d+\s+notifications?$/i.test(t) || /^(use ai to assess.*|how your skills match.*|about the job|about the company|more jobs.*|recommended jobs.*|jobs you may be interested in.*|people you can reach out to|people also viewed|similar jobs.*|meet the hiring team.*|set alert.*|job search faster.*|application status.*|show more|see more|benefits|qualifications|skills|company insights.*)$/i.test(t);
                            const badComp = (t) => !t || /^(follow|following|visit website|learn more|show all|show more|apply|easy apply|save|saved|share)$/i.test(t);

                            if (isView) {
                                const urlMatch = (window.location.href || '').match(/\/jobs\/view\/(\d+)/);
                                if (urlMatch) paneJobId = urlMatch[1];
                            } else {
                                // On split-pane, ONLY trust right-pane DOM job link (URL ?currentJobId= changes before DOM renders!)
                                for (const a of document.querySelectorAll('a[href*="/jobs/view/"]')) {
                                    const r = a.getBoundingClientRect();
                                    const hm = (a.href || '').match(/\/jobs\/view\/(\d+)/);
                                    if (r.left >= minLeft && r.top > 90 && r.top < 460 && hm) {
                                        paneJobId = hm[1];
                                        break;
                                    }
                                }
                            }

                            // Prefer primary header link/H1 before generic H2 headings within top job header (top 70..500 avoids "More jobs" at bottom)
                            for (const h of document.querySelectorAll('h1, a[href*="/jobs/view/"], h2')) {
                                const r = h.getBoundingClientRect();
                                const t = (h.innerText || '').trim().split('\n')[0].trim();
                                if (r.left >= minLeft && r.top > 70 && r.top < 500 && r.width > 20 && r.height > 10 && !badHeading(t)) {
                                    title = t;
                                    if (!paneJobId && h.tagName === 'A' && h.href) {
                                        const hm = h.href.match(/\/jobs\/view\/(\d+)/);
                                        if (hm) paneJobId = hm[1];
                                    }
                                    break;
                                }
                            }
                            if (!title && isView && (document.title || '').includes('|')) {
                                const parts = document.title.split('|').map(p => p.trim()).filter(Boolean);
                                if (parts.length >= 2 && parts[parts.length - 1].toLowerCase() === 'linkedin' && !badHeading(parts[0])) {
                                    title = parts[0];
                                }
                            }
                            // Prefer company link near the job header (top 80..520) before falling back lower on the page
                            const compLinks = Array.from(document.querySelectorAll('a[href*="/company/"]'));
                            for (const pass of [1, 2]) {
                                for (const a of compLinks) {
                                    const r = a.getBoundingClientRect();
                                    const t = (a.innerText || '').trim().split('\n')[0].trim();
                                    const topOk = pass === 1 ? (r.top > 80 && r.top < 520) : (r.top > 80);
                                    if (r.left >= minLeft && topOk && !badComp(t)) {
                                        company = t;
                                        compHref = a.href;
                                        break;
                                    }
                                }
                                if (company) break;
                            }
                            if (!company) {
                                for (const im of document.querySelectorAll('img[alt^="Company logo"]')) {
                                    const r = im.getBoundingClientRect();
                                    if (r.left >= minLeft && r.top > 80 && r.top < 460 && im.alt) {
                                        const cand = im.alt.replace(/^Company logo for,?\s*/i, '').replace(/\.$/, '').trim();
                                        if (cand && !badComp(cand)) { company = cand; break; }
                                    }
                                }
                            }
                            let jdText = '';
                            for (const el of document.querySelectorAll('#job-details, div.jobs-description__content, div[class*="jobs-description"], [data-testid*="job-details"]')) {
                                const r = el.getBoundingClientRect();
                                if (r.left >= minLeft && (el.innerText || '').trim().length > 80) {
                                    jdText = (el.innerText || '').trim().slice(0, 8000);
                                    break;
                                }
                            }
                            if (!jdText) {
                                let best = '';
                                for (const el of document.querySelectorAll('div, section, article')) {
                                    const r = el.getBoundingClientRect();
                                    if (r.left < minLeft || r.top < 80 || r.width < 320 || r.width > 980) continue;
                                    const txt = (el.innerText || '').trim();
                                    if (txt.length < 180 || txt.length > 14000) continue;
                                    const low = txt.toLowerCase();
                                    if (low.includes('about the job') || low.includes('responsibilities') || low.includes('requirements') || low.includes('qualifications')) {
                                        if (!best || txt.length < best.length) best = txt;
                                    } else if (!best && txt.length > 300) {
                                        best = txt;
                                    }
                                }
                                jdText = best.slice(0, 8000);
                            }
                            const paneEmpty = !isView && !company && !jdText && !paneJobId;
                            return { title, company, compHref, paneJobId, paneEmpty, pageTitle: document.title || '', jdText };
                        }"""
                    is_view_page = "/jobs/view/" in (page.url or "")
                    detail = page.evaluate(extract_detail_js, is_view_page)
                    pane_job_id = str(detail.get("paneJobId") or "").strip() if isinstance(detail, dict) else ""
                    pane_empty = bool(detail.get("paneEmpty")) if isinstance(detail, dict) else False
                    det_comp_raw = (detail.get("company") or "").strip() if isinstance(detail, dict) else ""
                    card_comp_raw = (item.get("company") or "").strip()
                    comp_mismatch = (
                        not is_view_page
                        and bool(card_comp_raw)
                        and bool(det_comp_raw)
                        and card_comp_raw.lower() not in det_comp_raw.lower()
                        and det_comp_raw.lower() not in card_comp_raw.lower()
                    )
                    if (pane_job_id and job_id.isdigit() and pane_job_id != job_id) or pane_empty or comp_mismatch:
                        reason = (
                            f"job {pane_job_id} instead of {job_id}" if (pane_job_id and pane_job_id != job_id)
                            else (f"company mismatch ({det_comp_raw} vs {card_comp_raw})" if comp_mismatch else "unhydrated right pane")
                        )
                        self._log(f"Split pane stale ({reason}) — opening direct job URL.")
                        page.goto(job_url, wait_until="domcontentloaded", timeout=20000)
                        try:
                            page.wait_for_selector("a[href*='/company/'], img[alt^='Company logo'], #job-details, div[class*='jobs-description']", timeout=6000)
                        except Exception:
                            pass
                        self._human_pause(page, 1400, 2200)
                        self._emit_live_frame(page)
                        is_view_page = True
                        detail = page.evaluate(extract_detail_js, True)

                    det_title = (detail.get("title") or "").strip() if isinstance(detail, dict) else ""
                    page_title_raw = (detail.get("pageTitle") or "") if isinstance(detail, dict) else ""
                    page_title_first = (
                        page_title_raw.split("|")[0].strip()
                        if "|" in page_title_raw and page_title_raw.split("|")[-1].strip().lower() == "linkedin"
                        else ""
                    )
                    bad_heading_re = re.compile(
                        r"^(use ai to assess|how your skills match|about the job|about the company|more jobs|recommended jobs|jobs you may be interested in|people you can reach out to|people also viewed|similar jobs|meet the hiring team|show more|see more|set alert|job search faster|application status|benefits|qualifications|company insights)",
                        re.IGNORECASE,
                    )
                    if det_title and not bad_heading_re.match(det_title):
                        # Only replace card title if it matches card/pageTitle or card title was empty/generic
                        matches_card = (
                            not job_title
                            or job_title.strip().lower() == "job"
                            or job_title[:15].lower() in det_title.lower()
                            or det_title[:15].lower() in job_title.lower()
                        )
                        matches_view_doc = (
                            is_view_page
                            and bool(page_title_first)
                            and (det_title[:12].lower() in page_title_first.lower() or page_title_first[:12].lower() in det_title.lower())
                        )
                        if matches_card or matches_view_doc:
                            job_title = det_title
                    elif is_view_page and page_title_first and not bad_heading_re.match(page_title_first) and (not job_title or job_title.strip().lower() == "job"):
                        job_title = page_title_first
                    norm_title = re.sub(r"\s*\(verified job\)\s*", "", job_title, flags=re.IGNORECASE).strip().lower()
                    det_comp = (detail.get("company") or "").strip() if isinstance(detail, dict) else ""
                    det_comp_norm = re.sub(r"\s*\(verified job\)\s*", "", det_comp, flags=re.IGNORECASE).strip().lower()
                    if det_comp and det_comp_norm and det_comp_norm != norm_title:
                        company = det_comp
                    if (
                        company == "Unknown Company"
                        or re.sub(r"\s*\(verified job\)\s*", "", company, flags=re.IGNORECASE).strip().lower() == norm_title
                    ) and "|" in (detail.get("pageTitle") or ""):
                        # LinkedIn titles look like: "Job Title | Company Name | LinkedIn"
                        # Never trust stale search page document.title unless title segment matches or we're on /jobs/view/
                        parts = [p.strip() for p in detail["pageTitle"].split("|") if p.strip()]
                        if len(parts) >= 2 and parts[-1].lower() == "linkedin":
                            cand_title = parts[0].lower()
                            cand_comp = parts[1] if len(parts) == 3 else parts[-2]
                            if (is_view_page or norm_title[:12] in cand_title or cand_title[:12] in norm_title) and cand_comp.lower() != "linkedin":
                                company = cand_comp
                    comp_href = detail.get("compHref") or ""
                    if self._is_current_company(company, comp_href):
                        self._log(f"Skipped current company job: {job_title} at {company}")
                        if "/jobs/view/" in (page.url or ""):
                            page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                            self._human_pause(page, 1000, 1500)
                        continue
                    jd_text = detail.get("jdText") or ""
                    hr_emails = extract_hr_emails(jd_text)
                    hr_email = ", ".join(hr_emails[:2])
                    if hr_email:
                        self.tracker.record_hr_contact(
                            company=company,
                            hr_email=hr_email,
                            job_title=job_title,
                            job_url=job_url,
                            platform="linkedin",
                            user_id=self.user_id,
                        )
                        self._log(f"Extracted HR email for {company}: {hr_email}", event_type="job_tracked")

                    if self.tracker.has_applied(
                        company=company, job_title=job_title, job_url=job_url, user_id=self.user_id, include_external=True
                    ):
                        self._log(f"Skipped already applied: {job_title} at {company}")
                        continue

                    ct_key = (company.strip().lower(), job_title.strip().lower())
                    if ct_key in seen_company_titles and company != "Unknown Company":
                        self._log(f"Skipped duplicate card in cycle: {job_title} at {company}")
                        continue
                    seen_company_titles.add(ct_key)

                    match_res = score_job_with_ai(self.llm, job_title, company, jd_text, self.profile)
                    match_score = int(match_res.get("score") or 0)
                    match_reason = str(match_res.get("reason") or "")
                    if not match_res.get("ok"):
                        self._log(f"Skipped job ({match_reason}): {job_title} at {company}")
                        if "/jobs/view/" in (page.url or ""):
                            page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                            self._human_pause(page, 1000, 1500)
                        continue
                    self._log(f"JD Match ({match_reason}): {job_title} at {company}")

                    # Wait up to 6s for the Easy Apply button to hydrate in the detail pane
                    easy_sel = "button[aria-label*='Easy Apply']:visible, button.jobs-apply-button:has-text('Easy Apply'):visible"
                    try:
                        page.wait_for_selector(easy_sel, state="visible", timeout=6000)
                    except Exception:
                        pass
                    easy_btn = page.locator(easy_sel).first
                    if easy_btn.count() == 0:
                        self._handle_external_job(
                            page,
                            platform="linkedin",
                            company=company,
                            job_title=job_title,
                            job_url=job_url,
                            comp_href=comp_href,
                            match_score=match_score,
                            match_reason=match_reason,
                            hr_email=hr_email,
                        )
                        if "/jobs/view/" in (page.url or ""):
                            page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                            self._human_pause(page, 1200, 1800)
                        continue

                    self._log(f"Applying via Easy Apply: {job_title} at {company}")
                    easy_btn.scroll_into_view_if_needed(timeout=4000)
                    easy_btn.click(timeout=5000)
                    self._human_pause(page, 1600, 2400)

                    # Wait up to 8s for buttons inside Easy Apply modal (<dialog open>, .jobs-easy-apply-modal, or dialog with form)
                    modal_wait_sel = (
                        "dialog[open] button:has-text('Next'), "
                        "dialog[open] button:has-text('Review'), "
                        "dialog[open] button:has-text('Submit application'), "
                        "dialog[open] button:has-text('Continue applying'), "
                        "div.jobs-easy-apply-modal button:has-text('Next'), "
                        "div.jobs-easy-apply-modal button:has-text('Review'), "
                        "div.jobs-easy-apply-modal button:has-text('Submit application'), "
                        "div[role='dialog'] button:has-text('Next'), "
                        "div[role='dialog'] button:has-text('Submit application')"
                    )
                    modal_sel = (
                        "dialog[open]:has(form, button:has-text('Next'), button:has-text('Review'), button:has-text('Submit'), button:has-text('Continue applying')), "
                        "div.jobs-easy-apply-modal, "
                        "div[role='dialog']:has(form, button:has-text('Next'), button:has-text('Review'), button:has-text('Submit application'))"
                    )
                    try:
                        page.wait_for_selector(modal_wait_sel, state="visible", timeout=8000)
                    except Exception:
                        rec = self._ask_ai_recovery_action(
                            page,
                            "LinkedIn Easy Apply button clicked",
                            job_title,
                            company,
                            "Easy Apply modal/dialog did not appear cleanly within 8s",
                        )
                        modal_opened = False
                        if rec.get("executed", 0) > 0:
                            try:
                                page.wait_for_selector(modal_wait_sel, state="visible", timeout=5000)
                                modal_opened = True
                            except Exception:
                                modal_opened = False
                        if not modal_opened:
                            self._log(f"Easy Apply modal did not open for {job_title} at {company}")
                            self._dismiss_linkedin_modal(page)
                            if "/jobs/view/" in (page.url or ""):
                                page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                                self._human_pause(page, 1200, 1800)
                            continue

                    submitted = False
                    last_sig = ""
                    stagnant_steps = 0
                    ai_recoveries_used = 0
                    modal_exit_reason = "Reached 14-step limit without Submit button"
                    for _modal_step in range(14):
                        if self.stop_event.is_set():
                            modal_exit_reason = "Stopped by user"
                            break
                        modal = page.locator(modal_sel).first
                        if modal.count() == 0:
                            modal_exit_reason = "Easy Apply modal closed unexpectedly"
                            break

                        # Handle LinkedIn safety reminder popup if shown before form
                        cont_btn = modal.locator("button:has-text('Continue applying')").first
                        if cont_btn.count() > 0 and cont_btn.is_visible():
                            self._log(f"Easy Apply step {_modal_step + 1}: clicking 'Continue applying'")
                            cont_btn.click(timeout=4000)
                            self._human_pause(page, 900, 1400)
                            continue

                        fields = page.evaluate(_EXTRACT_MODAL_FIELDS_JS, "dialog[open], div.jobs-easy-apply-modal, div[role='dialog']")
                        answers = self._resolve_field_answers(fields)
                        self._fill_modal_fields(page, modal_sel, fields, answers)
                        self._human_pause(page, 500, 900)
                        self._emit_live_frame(page)

                        sig = json.dumps([(f["id"], f["label"], f.get("value", "")) for f in fields], sort_keys=True)
                        if sig == last_sig:
                            stagnant_steps += 1
                            if stagnant_steps >= 1 and ai_recoveries_used < 2:
                                ai_recoveries_used += 1
                                rec = self._ask_ai_recovery_action(
                                    page,
                                    f"LinkedIn Easy Apply step {_modal_step + 1}",
                                    job_title,
                                    company,
                                    "Form did not advance to the next step after filling fields and clicking Next/Review",
                                    fields=fields,
                                )
                                if rec.get("status") == "done_submitted":
                                    submitted = True
                                    break
                                if rec.get("status") == "give_up":
                                    modal_exit_reason = f"AI gave up on step {_modal_step + 1}: {rec.get('analysis') or 'Blocked'}"
                                    break
                                if rec.get("executed", 0) > 0:
                                    stagnant_steps = 0
                                    continue
                            if stagnant_steps >= 3:
                                err_txt = ""
                                try:
                                    err_el = modal.locator("p.artdeco-inline-feedback__message, span[role='alert'], div[class*='error']").first
                                    if err_el.count() > 0:
                                        err_txt = (err_el.inner_text(timeout=1000) or "").strip()
                                except Exception:
                                    pass
                                unfilled_lbls = [f.get("label", "?")[:40] for f in fields if not f.get("value")][:3]
                                modal_exit_reason = f"Stuck on step {_modal_step + 1}" + (f" ({err_txt})" if err_txt else (f" (unfilled: {', '.join(unfilled_lbls)})" if unfilled_lbls else ""))
                                break
                        else:
                            last_sig = sig
                            stagnant_steps = 0

                        submit_btn = modal.locator(
                            "button:has-text('Submit application'):visible, button[aria-label*='Submit']:visible, button:text-is('Submit'):visible"
                        ).first
                        if submit_btn.count() > 0 and submit_btn.is_enabled():
                            self._log(f"Easy Apply step {_modal_step + 1}: clicking Submit application ({len(fields)} field(s))")
                            submit_btn.scroll_into_view_if_needed(timeout=3000)
                            submit_btn.click(timeout=4000)
                            self._human_pause(page, 2200, 3200)
                            submitted = True
                            break

                        review_btn = modal.locator("button:has-text('Review'):visible").first
                        if review_btn.count() > 0 and review_btn.is_enabled():
                            self._log(f"Easy Apply step {_modal_step + 1}: clicking Review ({len(fields)} field(s))")
                            review_btn.scroll_into_view_if_needed(timeout=3000)
                            review_btn.click(timeout=4000)
                            self._human_pause(page, 1100, 1700)
                            continue

                        next_btn = modal.locator("button:has-text('Next'):visible, button[aria-label*='Continue to next']:visible").first
                        if next_btn.count() > 0 and next_btn.is_enabled():
                            self._log(f"Easy Apply step {_modal_step + 1}: clicking Next ({len(fields)} field(s))")
                            next_btn.scroll_into_view_if_needed(timeout=3000)
                            next_btn.click(timeout=4000)
                            self._human_pause(page, 1100, 1700)
                            continue

                        if ai_recoveries_used < 2:
                            ai_recoveries_used += 1
                            rec = self._ask_ai_recovery_action(
                                page,
                                f"LinkedIn Easy Apply step {_modal_step + 1}",
                                job_title,
                                company,
                                "No enabled Next, Review, or Submit button visible",
                                fields=fields,
                            )
                            if rec.get("status") == "done_submitted":
                                submitted = True
                                break
                            if rec.get("executed", 0) > 0:
                                continue
                        modal_exit_reason = f"No enabled Next/Review/Submit button on step {_modal_step + 1} ({len(fields)} field(s))"
                        break

                    if submitted:
                        self.tracker.record_application(
                            platform="linkedin",
                            company=company,
                            job_title=job_title,
                            job_url=job_url,
                            status="applied",
                            notes=match_reason[:220],
                            hr_email=hr_email,
                            match_score=match_score,
                            user_id=self.user_id,
                        )
                        applied_so_far += 1
                        self._log(f"SUCCESS: Applied to {job_title} at {company}!", event_type="job_tracked")
                        self._snap(page, f"Applied: {company}")

                        try:
                            done_btn = page.locator("dialog button[aria-label='Dismiss'], dialog button:has-text('Done'), div[role='dialog'] button[aria-label='Dismiss']").first
                            if done_btn.count() > 0 and done_btn.is_visible():
                                done_btn.click(timeout=3000)
                                page.wait_for_timeout(500)
                        except Exception:
                            pass

                        if self.profile.enable_referrals:
                            ref_page = page.context.new_page()
                            try:
                                self._send_linkedin_referrals(ref_page, comp_href, company, job_title)
                            finally:
                                try:
                                    ref_page.close()
                                except Exception:
                                    pass

                        # If clicking Easy Apply navigated to /jobs/view/..., return to the search results page for the next card
                        if "/jobs/view/" in (page.url or ""):
                            page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                            self._human_pause(page, 1400, 2200)
                    else:
                        self._log(f"Easy Apply not submitted for {job_title} at {company}: {modal_exit_reason}")
                        self._snap(page, f"Easy Apply Incomplete: {company}")
                        self._dismiss_linkedin_modal(page)
                        if "/jobs/view/" in (page.url or ""):
                            page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                            self._human_pause(page, 1200, 2000)
                except Exception as exc:
                    err_low = str(exc).lower()
                    if "target crashed" in err_low or "target closed" in err_low or "browser has been closed" in err_low:
                        self._log(f"Browser tab crashed ({exc}) — ending cycle cleanly to prevent cascade errors.")
                        break
                    self._log(f"LinkedIn card error: {exc}")
                    self._dismiss_linkedin_modal(page)
                    continue
        return applied_so_far

    def _fill_naukri_chat_input(self, job_page: Page, answer: str) -> None:
        """Fill the visible Naukri chatbot text/contenteditable box (never the hidden file uploader)."""
        sel = (
            "div[class*='chatbot'] [contenteditable='true']:visible, "
            "div[class*='chatbot'] input:not([type='hidden']):not([type='file']):not([type='radio']):not([type='checkbox']):visible, "
            "div[class*='chatbot'] textarea:visible, "
            "div[class*='apply-questions'] input:not([type='hidden']):not([type='file']):not([type='radio']):not([type='checkbox']):visible, "
            "div[class*='apply-questions'] textarea:visible, "
            "div[class*='botDrawer'] input:not([type='hidden']):not([type='file']):not([type='radio']):not([type='checkbox']):visible, "
            "div[class*='questionnaire'] input:not([type='hidden']):not([type='file']):not([type='radio']):not([type='checkbox']):visible, "
            "div[role='dialog'] input:not([type='hidden']):not([type='file']):not([type='radio']):not([type='checkbox']):visible, "
            "div[role='dialog'] textarea:visible"
        )
        inp = job_page.locator(sel).first
        if inp.count() > 0:
            inp.click()
            try:
                inp.fill(answer)
            except Exception:
                job_page.keyboard.type(answer)
            send = job_page.locator(
                "div[class*='chatbot'] div[class*='sendMsg']:visible, "
                "div[class*='chatbot'] button:has-text('Save'):visible, "
                "div[class*='chatbot'] button:has-text('Send'):visible, "
                "div[class*='chatbot'] button:has-text('Submit'):visible, "
                "div[class*='apply-questions'] button:has-text('Save'):visible, "
                "div[class*='apply-questions'] button:has-text('Submit'):visible, "
                "div[role='dialog'] button:has-text('Save'):visible, "
                "div[role='dialog'] button:has-text('Submit'):visible, "
                "div[role='dialog'] button:has-text('Next'):visible"
            ).first
            if send.count() > 0:
                try:
                    send.click(timeout=4000)
                except Exception:
                    # Clicking Save/Send often triggers immediate navigation to /myapply/saveApply
                    pass
            else:
                inp.press("Enter")

    def _handle_naukri_chatbot(self, job_page: Page, job_title: str, company: str) -> bool:
        """Handle Naukri's interactive chatbot/questionnaire drawer after clicking Apply."""
        for _turn in range(10):
            if self.stop_event.is_set():
                return False
            job_page.wait_for_timeout(1200)
            if "/myapply/saveapply" in (job_page.url or "").lower():
                return True
            body_lower = (job_page.inner_text("body") or "").lower()
            if "successfully applied" in body_lower or "you have successfully applied" in body_lower:
                return True
            self._emit_live_frame(job_page)

            chat = job_page.evaluate(_EXTRACT_NAUKRI_CHAT_JS)
            if not chat:
                break

            naukri_rules = (
                """- AUTO-FILL MODE IS ENABLED: Answer EVERY chatbot question directly from Profile & Resume without asking the user (NEVER return "ask_user").
  * If a skill/tool is in Skills/Resume, answer with candidate's experience or "Yes"; if not in resume, answer "0" or "No".
  * Expected CTC: use Expected CTC; Notice period: use Notice Period; Location/Phone/Email/Education: read from Resume."""
                if self.profile.auto_fill_all
                else '- If the answer is NOT known from profile/resume, return {"action": "ask_user", "question": "<question to ask user>"}'
            )
            prompt = f"""You are answering a Naukri job application chatbot drawer for {job_title} at {company}.
CANDIDATE PROFILE:
- Experience: {self.profile.experience_years} years
- Skills: {self.profile.keywords}
- Expected CTC: {self.profile.expected_ctc}
- Current CTC: {self.profile.current_ctc or '0'}
- Notice Period: {self.profile.notice_period_days} days
- Location: {self.profile.locations}
- Extra Facts: {self.profile.extra_facts or 'None'}

RESUME CONTENT:
\"\"\"
{(self.profile.resume_text or '')[:5000]}
\"\"\"

CHATBOT STATE:
{json.dumps(chat, ensure_ascii=False, indent=2)}

Return ONLY JSON:
- If a chip/option button answers the question, return {{"action": "click_chip", "text": "<exact chip text>"}}
- If a text input needs an answer, return {{"action": "fill", "text": "<answer>"}}
{naukri_rules}
- If already done/submitted, return {{"action": "done"}}"""

            dec: dict[str, Any] = {}
            try:
                resp = self.llm.generate("Return strictly valid JSON only.", [ChatTurn(role="user", text=prompt)], [])
                m = re.search(r"\{.*\}", (resp.text or "").strip(), re.DOTALL)
                if m:
                    dec = json.loads(m.group(0))
            except Exception as exc:
                self._log(f"Naukri chatbot AI fallback ({exc}) — answering from profile.")
                chips = chat.get("chips") or []
                txt_low = (chat.get("text") or "").lower()
                if chat.get("inputs"):
                    if "notice" in txt_low:
                        dec = {"action": "fill", "text": str(self.profile.notice_period_days or "30")}
                    elif "expected" in txt_low and any(k in txt_low for k in ("ctc", "salary")):
                        dec = {"action": "fill", "text": str(self.profile.expected_ctc or "12")}
                    elif "current" in txt_low and any(k in txt_low for k in ("ctc", "salary")):
                        dec = {"action": "fill", "text": str(self.profile.current_ctc or "8")}
                    else:
                        dec = {"action": "fill", "text": str(self.profile.experience_years or "2")}
                elif chips:
                    yes_chip = next((c["text"] for c in chips if c["text"].strip().lower() in {"yes", "immediate", "0-15 days"}), chips[0]["text"])
                    dec = {"action": "click_chip", "text": yes_chip}
                else:
                    break
            if not dec:
                break

            action = dec.get("action")
            if action == "done":
                return True
            if action == "ask_user":
                ans = self._ask_user(str(dec.get("question") or f"Question from Naukri ({company}): {chat.get('text', '')[-200:]}"))
                if not ans or ans.startswith("[User stopped"):
                    return False
                self._fill_naukri_chat_input(job_page, ans)
            elif action == "click_chip":
                txt = str(dec.get("text") or "")
                chip = job_page.locator(
                    "div[class*='chatbot'] button:visible, div[class*='chatbot'] label:visible, div[class*='chatbot'] span:visible, div[class*='chatbot'] div[class*='chip']:visible, "
                    "div[class*='apply-questions'] button:visible, div[class*='apply-questions'] label:visible, "
                    "div[role='dialog'] button:visible, div[role='dialog'] label:visible"
                ).filter(has_text=txt).first
                if chip.count() > 0:
                    try:
                        chip.click(timeout=4000)
                    except Exception:
                        pass
                save = job_page.locator(
                    "div[class*='chatbot'] div[class*='sendMsg']:visible, div[class*='chatbot'] button:has-text('Save'):visible, div[class*='chatbot'] button:has-text('Submit'):visible, "
                    "div[class*='apply-questions'] button:has-text('Save'):visible, div[class*='apply-questions'] button:has-text('Submit'):visible, "
                    "div[role='dialog'] button:has-text('Save'):visible, div[role='dialog'] button:has-text('Submit'):visible"
                ).first
                if save.count() > 0:
                    try:
                        save.click(timeout=4000)
                    except Exception:
                        # Clicking Save/Submit often triggers immediate navigation to /myapply/saveApply
                        pass
            elif action == "fill":
                ans = str(dec.get("text") or "")
                self._fill_naukri_chat_input(job_page, ans)
            else:
                rec = self._ask_ai_recovery_action(
                    job_page,
                    f"Naukri chatbot turn {_turn + 1}",
                    job_title,
                    company,
                    f"Chatbot did not advance with action={action}",
                )
                if rec.get("status") == "done_submitted":
                    return True
                if rec.get("executed", 0) > 0:
                    continue
                break
        rec_end = self._ask_ai_recovery_action(
            job_page,
            "Naukri chatbot unfinished",
            job_title,
            company,
            "Chatbot loop ended without detecting submission confirmation",
        )
        if rec_end.get("status") == "done_submitted":
            return True
        if rec_end.get("executed", 0) > 0:
            job_page.wait_for_timeout(1500)
            body_lower = (job_page.inner_text("body") or "").lower()
            if "/myapply/saveapply" in (job_page.url or "").lower() or "successfully applied" in body_lower:
                return True
        return False

    def _apply_naukri_experience_slider(self, page: Page, exp_years: int) -> None:
        """Ensure Naukri's left Experience slider is filtered to 0..exp_years if URL param alone didn't set it."""
        try:
            handle = page.locator("div.slider-Container div.handle, div.slider-Container [role='slider']").first
            if handle.count() > 0:
                cur_txt = (handle.inner_text(timeout=1500) or "").strip()
                if cur_txt == str(exp_years):
                    return
            rail = page.locator("div.slider-Container div.rc-slider").first
            if rail.count() > 0:
                box = rail.bounding_box()
                if box and box["width"] > 0:
                    ratio = max(0.0, min(1.0, float(exp_years) / 30.0))
                    page.mouse.click(box["x"] + box["width"] * ratio, box["y"] + box["height"] / 2.0)
                    self._human_pause(page, 1400, 2200)
                    self._log(f"Applied Naukri left Experience slider filter: 0-{exp_years} yrs")
        except Exception:
            pass

    def _hunt_naukri(self, page: Page, applied_so_far: int) -> int:
        if applied_so_far >= self.profile.max_jobs_per_cycle or self.stop_event.is_set():
            return applied_so_far
        raw_slug = "-".join(
            re.sub(r"\s+", "-", w.strip().lower().replace("#", "sharp").replace(".", ""))
            for w in self.profile.keywords.split(",")
            if w.strip()
        )
        slug = re.sub(r"-{2,}", "-", raw_slug).strip("-")[:60] or "software-developer"
        parsed_exp = _parse_user_experience(self.profile.experience_years)
        exp_int = max(0, min(30, int(round(parsed_exp)))) if parsed_exp is not None else None
        exp_qs = f"experience={exp_int}&" if exp_int is not None else ""
        city_locs = [
            c for c in _parse_user_locations(self.profile.locations)
            if c.lower() not in {"india", "all", "anywhere", "all india", "pan india", "remote"}
        ]
        loc_part = ""
        if city_locs:
            loc_slug = "-".join(
                re.sub(r"[^a-z0-9]+", "-", c.lower()).strip("-") for c in city_locs[:3]
            ).strip("-")[:60]
            if loc_slug:
                loc_part = f"-in-{loc_slug}"
        url = f"https://www.naukri.com/{slug}-jobs{loc_part}?{exp_qs}jobAge=1"
        exp_desc = f"0-{exp_int} yrs, " if exp_int is not None else ""
        loc_desc = f"{', '.join(city_locs[:3])}, " if city_locs else ""
        self._log(f"Opening Naukri search ({loc_desc}{exp_desc}posted within 1 day): {url}")
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        self._human_pause(page, 2200, 3200)

        login_btn = page.locator("a#login_Layer, a:has-text('Login'), button:has-text('Login')").first
        if login_btn.count() > 0 and login_btn.is_visible():
            self._ask_user(
                "Please log in to Naukri in the Live Browser window (if not already logged in), then click 'Done — Resume' or reply 'done' to continue.",
                use_cache=False,
            )
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            self._human_pause(page, 2000, 3000)

        if not self._wait_if_verification_challenge(page, "Naukri Job Search", reload_url=url):
            return applied_so_far

        if exp_int is not None:
            self._apply_naukri_experience_slider(page, exp_int)
        self._snap(page, "Loaded Naukri Jobs search")
        if "access denied" in (page.title() or "").lower():
            self._log("Naukri returned Access Denied (WAF/headless block). Verify Naukri login in Connect Browser and retry.")
            return applied_so_far

        # Extract title, company, and href right from the search result cards
        listings = page.evaluate(
            r"""() => {
                const out = [];
                document.querySelectorAll('a.title').forEach(a => {
                    const card = a.closest('div.srp-jobtuple-wrapper, article, div.cust-job-tuple, div[data-job-id]');
                    const comp = card ? card.querySelector('a.comp-name, span.comp-name, a[class*="comp-name"]') : null;
                    const href = a.href || '';
                    if (href) out.push({
                        title: (a.innerText || '').trim(),
                        company: comp ? (comp.innerText || '').trim() : 'Unknown Company',
                        href
                    });
                });
                return out.slice(0, 20);
            }"""
        )
        self._log(f"Found {len(listings)} Naukri job listings.")

        for item in listings:
            if applied_so_far >= self.profile.max_jobs_per_cycle or self.stop_event.is_set():
                break
            job_title = item["title"]
            company = item["company"] or "Unknown Company"
            href = item["href"]
            if self._is_current_company(company):
                self._log(f"Skipped current company Naukri job: {job_title} at {company}")
                continue
            if self.tracker.has_applied(
                company=company, job_title=job_title, job_url=href, user_id=self.user_id, include_external=True
            ):
                continue

            job_page = page.context.new_page()
            try:
                job_page.goto(href, wait_until="domcontentloaded", timeout=25000)
                self._human_pause(job_page, 1600, 2500)
                self._emit_live_frame(job_page)
                if not self._wait_if_verification_challenge(job_page, f"Naukri Job ({company})", reload_url=href):
                    continue

                if company == "Unknown Company":
                    comp_el = job_page.locator("div[class*='jd-header-comp-name'] a, a[class*='comp-name']").first
                    if comp_el.count() > 0:
                        company = comp_el.inner_text().strip()
                if self._is_current_company(company):
                    self._log(f"Skipped current company Naukri job: {job_title} at {company}")
                    continue

                naukri_jd = job_page.evaluate(
                    r"""() => {
                        const expEl = document.querySelector('div[class*="jhc__exp"], div[class*="exp"] span, span[class*="exp"]');
                        const jdEl = document.querySelector('section[class*="job-desc"], div[class*="dang-inner-html"], div[class*="job-desc"], main');
                        return {
                            exp: expEl ? (expEl.innerText || '').trim() : '',
                            jdText: (jdEl ? jdEl.innerText : (document.body ? document.body.innerText : '')).trim().slice(0, 8000)
                        };
                    }"""
                )
                listed_exp = (naukri_jd.get("exp") or "") if isinstance(naukri_jd, dict) else ""
                jd_text = (naukri_jd.get("jdText") or "") if isinstance(naukri_jd, dict) else ""
                hr_emails = extract_hr_emails(jd_text)
                hr_email = ", ".join(hr_emails[:2])
                if hr_email:
                    self.tracker.record_hr_contact(
                        company=company,
                        hr_email=hr_email,
                        job_title=job_title,
                        job_url=href,
                        platform="naukri",
                        user_id=self.user_id,
                    )
                    self._log(f"Extracted HR email for {company}: {hr_email}", event_type="job_tracked")

                match_res = score_job_with_ai(
                    self.llm, job_title, company, jd_text, self.profile, listed_exp=listed_exp
                )
                match_score = int(match_res.get("score") or 0)
                match_reason = str(match_res.get("reason") or "")
                if not match_res.get("ok"):
                    self._log(f"Skipped Naukri job ({match_reason}): {job_title} at {company}")
                    continue
                self._log(f"Naukri JD Match ({match_reason}): {job_title} at {company}")

                # Only check primary JD header Apply vs Company-Site button (NOT similar jobs sidebar)
                ext_btn = job_page.locator("button#company-site-button, div[class*='jd-header'] button:has-text('Apply on company site')").first
                apply_btn = job_page.locator(
                    "button#apply-button, "
                    "div[class*='jd-header'] button:not(#company-site-button):has-text('Apply'):not(:has-text('company site')), "
                    "button[class*='apply-button']:not(#company-site-button):not(:has-text('company site'))"
                ).first

                if apply_btn.count() == 0 or not apply_btn.is_visible():
                    if ext_btn.count() > 0 and ext_btn.is_visible():
                        self._handle_external_job(
                            page,
                            platform="naukri",
                            company=company,
                            job_title=job_title,
                            job_url=href,
                            comp_href="",
                            match_score=match_score,
                            match_reason=match_reason,
                            hr_email=hr_email,
                        )
                    continue

                btn_label = (apply_btn.inner_text() or "").lower()
                if "already applied" in btn_label:
                    continue
                if "company site" in btn_label:
                    self._handle_external_job(
                        page,
                        platform="naukri",
                        company=company,
                        job_title=job_title,
                        job_url=href,
                        comp_href="",
                        match_score=match_score,
                        match_reason=match_reason,
                        hr_email=hr_email,
                    )
                    continue

                pages_before = len(page.context.pages)
                self._log(f"Clicking Naukri Apply: {job_title} at {company}")
                apply_btn.click(timeout=5000)
                try:
                    job_page.wait_for_selector(_NAUKRI_DRAWER_SELECTOR, state="visible", timeout=3500)
                except Exception:
                    self._human_pause(job_page, 1400, 2200)
                self._emit_live_frame(job_page)
                if not self._wait_if_verification_challenge(job_page, f"Naukri Apply ({company})"):
                    continue

                if len(page.context.pages) > pages_before:
                    new_tab = page.context.pages[-1]
                    try:
                        new_tab.wait_for_load_state("domcontentloaded", timeout=8000)
                    except Exception:
                        pass
                    if "naukri.com" not in (new_tab.url or "").lower():
                        try:
                            new_tab.close()
                        except Exception:
                            pass
                        self._handle_external_job(
                            page,
                            platform="naukri",
                            company=company,
                            job_title=job_title,
                            job_url=href,
                            comp_href="",
                            match_score=match_score,
                            match_reason=match_reason,
                            hr_email=hr_email,
                        )
                        continue
                    job_page = new_tab

                has_drawer = job_page.locator(_NAUKRI_DRAWER_SELECTOR).count() > 0
                if not has_drawer and "naukri.com" not in (job_page.url or "").lower():
                    self._handle_external_job(
                        page,
                        platform="naukri",
                        company=company,
                        job_title=job_title,
                        job_url=href,
                        comp_href="",
                        match_score=match_score,
                        match_reason=match_reason,
                        hr_email=hr_email,
                    )
                    continue

                applied_ok = False
                if has_drawer:
                    applied_ok = self._handle_naukri_chatbot(job_page, job_title, company)
                else:
                    body_txt = (job_page.inner_text("body") or "").lower()
                    btn_txt = (apply_btn.inner_text() or "").lower() if apply_btn.count() > 0 else ""
                    applied_ok = "successfully applied" in body_txt or "applied" in btn_txt

                if not applied_ok and "naukri.com" in (job_page.url or "").lower() and not self.stop_event.is_set():
                    rec = self._ask_ai_recovery_action(
                        job_page,
                        "Naukri Post-Apply",
                        job_title,
                        company,
                        "Clicked Apply on Naukri, but neither chatbot completion nor 'successfully applied' banner was detected",
                    )
                    if rec.get("status") == "done_submitted":
                        applied_ok = True
                    elif rec.get("executed", 0) > 0:
                        job_page.wait_for_timeout(1500)
                        body_txt = (job_page.inner_text("body") or "").lower()
                        applied_ok = "/myapply/saveapply" in (job_page.url or "").lower() or "successfully applied" in body_txt

                if applied_ok:
                    self.tracker.record_application(
                        platform="naukri",
                        company=company,
                        job_title=job_title,
                        job_url=href,
                        status="applied",
                        notes=match_reason[:220],
                        hr_email=hr_email,
                        match_score=match_score,
                        user_id=self.user_id,
                    )
                    applied_so_far += 1
                    self._log(f"SUCCESS: Applied on Naukri to {job_title} at {company}!", event_type="job_tracked")
                    self._snap(job_page, f"Naukri Applied: {company}")
                    job_page.close()
                    if self.profile.enable_referrals:
                        ref_page = page.context.new_page()
                        try:
                            if self._ensure_linkedin_login(ref_page):
                                self._send_linkedin_referrals(ref_page, "", company, job_title)
                        finally:
                            ref_page.close()
                    continue
            except Exception as exc:
                self._log(f"Naukri job error ({job_title}): {exc}")
            finally:
                try:
                    job_page.close()
                except Exception:
                    pass
        return applied_so_far

    def run_cycle(self) -> dict[str, Any]:
        applied = 0
        with linux_xvfb_display() as xv:
            vnc_port = xv.get("vnc_port") if isinstance(xv, dict) else None
            viewport_none = bool(vnc_port)
            if vnc_port:
                self.on_event({"type": "live_vnc", "vnc_port": vnc_port})
            try:
                with sync_playwright() as pw:
                    if xv is not None:
                        context = launch_persistent_browser(
                            pw,
                            self.profile_dir,
                            headless=False,
                            env=xv["env"],
                            viewport_none=viewport_none,
                        )
                    else:
                        context = launch_persistent_browser(pw, self.profile_dir)
                    try:
                        page = context.pages[0] if context.pages else context.new_page()
                        platforms = [p.lower() for p in self.profile.platforms]
                        if "linkedin" in platforms and not self.stop_event.is_set():
                            applied = self._hunt_linkedin(page, applied)
                        if "naukri" in platforms and not self.stop_event.is_set():
                            applied = self._hunt_naukri(page, applied)
                    finally:
                        context.close()
            finally:
                if vnc_port:
                    self.on_event({"type": "live_vnc", "vnc_port": None})

        status = "stopped" if self.stop_event.is_set() else "success"
        summary = f"Applied to {applied} job(s) in this cycle."
        self.recorder.finish(status=status, summary=summary, steps_taken=self.step)
        self._log(summary, event_type="run_finished", status=status, summary=summary, run_dir=str(self.recorder.run_dir))
        return {"status": status, "summary": summary, "applied": applied}
