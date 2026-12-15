"""Free multi-source discovery engine for recently funded and newly founded startups."""

from __future__ import annotations

import email.utils
import json
import re
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import unescape
from typing import Any, Callable, Optional
from urllib.parse import quote_plus

from desktop_agent.jobs.tracker import FresherOutreachConfig, JobProfile, JobTrackerDB
from desktop_agent.llm.base import BaseLLMClient, ChatTurn


_USER_AGENT = "Mozilla/5.0 (compatible; AutonomousJobAgent/1.0; +https://github.com/AnnamalaiEswaran-A/AutonomousAgent)"

_RAISE_HEADLINE_RE = re.compile(
    r"^(?P<company>[A-Z][A-Za-z0-9&.\- ]{1,45}?)\s+(?:raises|raised|secures|secured|closes|closed|bags|gets|lands|nabs|announces)\s+"
    r"(?P<amount>[\$₹€£]?\s*\d+(?:\.\d+)?\s*(?:M|Mn|million|B|Bn|K|Cr|crore|lakh)?)",
    re.IGNORECASE,
)
_ROUND_RE = re.compile(r"\b(pre-?seed|seed|angel|series\s+[a-c]|newly\s+founded|stealth)\b", re.IGNORECASE)
_TECH_HINT_RE = re.compile(
    r"\b(ai|saas|software|cloud|fintech|healthtech|edtech|devtools|developer|api|data|cyber|automation|web|app|tech|platform|robot|commerce)\b",
    re.IGNORECASE,
)


@dataclass
class RawStartupSignal:
    title: str
    summary: str
    url: str
    published_at: datetime
    source: str
    location_hint: str = ""
    company_hint: str = ""
    round_hint: str = ""
    amount_hint: str = ""
    domain_hint: str = ""


def _strip_html(raw: str) -> str:
    txt = unescape(re.sub(r"<[^>]+>", " ", raw or ""))
    return re.sub(r"\s+", " ", txt).strip()


def _http_get_text(url: str, timeout: float = 12.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_rss_items(xml_text: str, source_name: str, cutoff_dt: datetime) -> list[RawStartupSignal]:
    """Parse RSS 2.0 or Atom feeds into recent `RawStartupSignal` entries."""
    signals: list[RawStartupSignal] = []
    if not xml_text or not xml_text.strip():
        return signals
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return signals

    # Handle RSS <item> and Atom <entry>
    items = root.findall(".//item")
    is_atom = False
    if not items:
        items = root.findall(".//{http://www.w3.org/2005/Atom}entry")
        is_atom = True

    for item in items:
        if is_atom:
            title = (item.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
            link_el = item.find("{http://www.w3.org/2005/Atom}link")
            link = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
            desc = (
                item.findtext("{http://www.w3.org/2005/Atom}summary")
                or item.findtext("{http://www.w3.org/2005/Atom}content")
                or ""
            )
            pub_raw = (
                item.findtext("{http://www.w3.org/2005/Atom}updated")
                or item.findtext("{http://www.w3.org/2005/Atom}published")
                or ""
            ).strip()
        else:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            desc = item.findtext("description") or ""
            pub_raw = (item.findtext("pubDate") or "").strip()

        pub_dt = datetime.now(timezone.utc)
        if pub_raw:
            try:
                parsed = email.utils.parsedate_to_datetime(pub_raw)
                pub_dt = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except Exception:
                try:
                    iso = datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
                    pub_dt = iso if iso.tzinfo else iso.replace(tzinfo=timezone.utc)
                except Exception:
                    pub_dt = datetime.now(timezone.utc)

        if pub_dt < cutoff_dt:
            continue

        clean_title = _strip_html(title)
        clean_desc = _strip_html(desc)[:380]
        if not clean_title:
            continue
        blob = f"{clean_title} {clean_desc}"
        if not (
            any(k in blob.lower() for k in ("raise", "funding", "seed", "series", "ventures", "founded", "startup", "launch", "yc ", "backed"))
        ):
            continue

        m = _RAISE_HEADLINE_RE.search(clean_title)
        rm = _ROUND_RE.search(blob)
        signals.append(
            RawStartupSignal(
                title=clean_title,
                summary=clean_desc,
                url=link,
                published_at=pub_dt,
                source=source_name,
                company_hint=m.group("company").strip(" -:") if m else "",
                amount_hint=m.group("amount").strip() if m else "",
                round_hint=rm.group(1).title() if rm else "",
            )
        )
    return signals


def build_discovery_feed_urls(
    locations: str,
    window_days: int,
    preferred_industries: str = "",
    job_preference: str = "",
) -> list[tuple[str, str]]:
    """Return `(source_label, url)` RSS feeds tailored to the user's location, industry, and job preference."""
    days = max(1, min(int(window_days or 30), 180))
    locs = [loc.strip() for loc in re.split(r"[,;/|]+", locations or "") if loc.strip()]
    if not locs:
        locs = ["India", "Remote"]

    ind_terms = [t.strip() for t in re.split(r"[,;/|]+", preferred_industries or "") if len(t.strip()) > 1][:4]
    if not ind_terms:
        ind_terms = ["software", "AI", "SaaS", "tech"]
    ind_clause = " OR ".join(f'"{t}"' if " " in t else t for t in ind_terms)

    role_terms = [t.strip() for t in re.split(r"[,;/|]+", job_preference or "") if len(t.strip()) > 1][:2]
    role_hint = f" ({' OR '.join(role_terms)})" if role_terms else ""

    feeds: list[tuple[str, str]] = []
    seen_urls: set[str] = set()

    def _add(label: str, url: str) -> None:
        if url not in seen_urls:
            seen_urls.add(url)
            feeds.append((label, url))

    for loc in locs[:4]:
        loc_low = loc.lower()
        region_q = "" if loc_low in {"global", "worldwide", "remote", "anywhere"} else loc
        q_funded = f'("raised" OR "seed funding" OR "pre-seed" OR "series A") (startup OR {ind_clause}){role_hint} {region_q} when:{days}d'.strip()
        q_founded = f'("new startup" OR "just launched" OR "recently founded" OR "YC backed") ({ind_clause}){role_hint} {region_q} when:{days}d'.strip()
        gl = "IN" if "india" in loc_low else "US"
        _add(
            f"Google News Funded ({loc})",
            f"https://news.google.com/rss/search?q={quote_plus(q_funded)}&hl=en-{gl}&gl={gl}&ceid={gl}:en",
        )
        _add(
            f"Google News New Startups ({loc})",
            f"https://news.google.com/rss/search?q={quote_plus(q_founded)}&hl=en-{gl}&gl={gl}&ceid={gl}:en",
        )
        if "india" in loc_low:
            _add("Inc42 Startups", "https://inc42.com/feed/")
            _add("YourStory", "https://yourstory.com/feed")

    _add("TechCrunch Venture", "https://techcrunch.com/category/venture/feed/")
    _add("Crunchbase News", "https://news.crunchbase.com/feed/")
    return feeds


def fetch_yc_recent_companies(
    locations: str,
    tech_keywords: str,
    preferred_industries: str = "",
    limit: int = 12,
) -> list[RawStartupSignal]:
    """Fetch recently launched/funded Y Combinator startups matching user location, industry, and stack."""
    urls = [
        "https://yc-oss.github.io/api/companies/w25.json",
        "https://yc-oss.github.io/api/companies/s24.json",
        "https://yc-oss.github.io/api/companies/f24.json",
    ]
    loc_tokens = [t.strip().lower() for t in re.split(r"[,;/|]+", locations or "") if t.strip()]
    want_global = not loc_tokens or any(t in {"global", "worldwide", "remote", "anywhere"} for t in loc_tokens)
    pref_blob = f"{tech_keywords} {preferred_industries}".strip()
    kw_tokens = [t.strip().lower() for t in re.split(r"[\s,/|]+", pref_blob) if len(t.strip()) > 1]

    collected: list[RawStartupSignal] = []
    now = datetime.now(timezone.utc)
    for api_url in urls:
        try:
            raw = _http_get_text(api_url, timeout=8.0)
            items = json.loads(raw)
        except Exception:
            continue
        if not isinstance(items, list):
            continue
        for c in items:
            if not isinstance(c, dict):
                continue
            name = str(c.get("name") or "").strip()
            if not name:
                continue
            team_size = int(c.get("team_size") or 0)
            if team_size > 250:
                continue
            all_locs = str(c.get("all_locations") or "").lower()
            if not want_global and not any(lt in all_locs or "remote" in all_locs for lt in loc_tokens):
                continue
            one_liner = str(c.get("one_liner") or "").strip()
            long_desc = str(c.get("long_description") or "").strip()
            inds = " ".join(str(x) for x in (c.get("industries") or []))
            blob = f"{name} {inds} {one_liner} {long_desc}".lower()
            if kw_tokens and not any(k in blob for k in kw_tokens):
                continue
            collected.append(
                RawStartupSignal(
                    title=f"{name} (YC {c.get('batch', 'Recent')}) — {one_liner}",
                    summary=long_desc[:320] or one_liner,
                    url=str(c.get("url") or c.get("website") or ""),
                    published_at=now,
                    source="Y Combinator",
                    location_hint=str(c.get("all_locations") or "Remote"),
                    company_hint=name,
                    round_hint="Seed / YC",
                    amount_hint="$500K+ (YC)",
                    domain_hint=str(c.get("website") or ""),
                )
            )
            if len(collected) >= limit:
                return collected
    return collected


def _heuristic_extract(sig: RawStartupSignal, profile: JobProfile, cfg: FresherOutreachConfig) -> Optional[dict[str, Any]]:
    name = sig.company_hint.strip()
    if not name:
        m = _RAISE_HEADLINE_RE.search(sig.title)
        if m:
            name = m.group("company").strip(" -:")
    if not name or len(name) < 2 or len(name) > 55:
        return None
    blob = f"{sig.title} {sig.summary}".lower()
    ind_tokens = [t.strip().lower() for t in re.split(r"[,;/|]+", cfg.preferred_industries or "") if len(t.strip()) > 1]
    job_pref_str = f"{cfg.job_preference or ''} {profile.keywords or ''}"
    kw_tokens = [t.strip().lower() for t in re.split(r"[\s,/|]+", job_pref_str) if len(t.strip()) > 1]
    ind_hits = sum(1 for t in ind_tokens if t in blob)
    kw_hits = sum(1 for k in kw_tokens if k in blob)

    score = 30
    if _TECH_HINT_RE.search(blob):
        score += 18
    if ind_hits > 0:
        score += min(30, ind_hits * 18)
    elif ind_tokens and not _TECH_HINT_RE.search(blob):
        score = 20
    score += min(25, kw_hits * 10)
    loc_txt = sig.location_hint or ""
    if not loc_txt:
        for loc in re.split(r"[,;/|]+", cfg.locations or ""):
            if loc.strip() and loc.strip().lower() in blob:
                loc_txt = loc.strip()
                break
    return {
        "company_name": name,
        "funding_round": sig.round_hint or ("Newly Founded" if "founded" in blob else "Seed"),
        "amount": sig.amount_hint,
        "funded_date": sig.published_at.strftime("%Y-%m-%d"),
        "location": loc_txt or cfg.locations.split(",")[0].strip(),
        "sector": sig.title[:100],
        "founders": "",
        "domain": sig.domain_hint,
        "source_url": sig.url,
        "fit_score": min(98, score),
        "fit_reason": f"Matched {sig.source} (industry hits: {ind_hits}, preference hits: {kw_hits})",
    }


def extract_startups_with_ai(
    llm: BaseLLMClient,
    signals: list[RawStartupSignal],
    profile: JobProfile,
    cfg: FresherOutreachConfig,
) -> list[dict[str, Any]]:
    """Batch-extract structured funded/new startup records and score fresher internship fit."""
    if not signals:
        return []

    batch_payload = [
        {
            "idx": i,
            "source": s.source,
            "date": s.published_at.strftime("%Y-%m-%d"),
            "title": s.title[:180],
            "summary": s.summary[:240],
            "url": s.url,
            "location_hint": s.location_hint,
            "company_hint": s.company_hint,
            "domain_hint": s.domain_hint,
        }
        for i, s in enumerate(signals[:25])
    ]

    prompt = f"""You are helping a fresher/student discover recently funded or newly founded companies for internships that strictly match their preferred industries and job preferences.
CANDIDATE PROFILE:
- Preferred Startup Locations: {cfg.locations}
- Preferred Industries / Domains: {cfg.preferred_industries or 'Software, AI, SaaS, Tech'}
- Job / Internship Preference: {cfg.job_preference or profile.keywords}
- Target Funding Stages: {', '.join(cfg.funding_stages)}
- Skills / Stack: {profile.keywords}
- Resume Excerpt: {(profile.resume_text or '')[:1600]}

NEWS / DIRECTORY ITEMS (JSON):
{json.dumps(batch_payload, ensure_ascii=False, indent=2)}

TASK:
Extract genuine companies that recently raised funding OR were recently founded/launched.
Skip investment funds/VCs unless they are a tech startup themselves, and skip generic listicles.
Score `fit_score` strictly (0-100):
- Give 75-100 ONLY if the startup's industry clearly matches Preferred Industries AND has internship/engineering alignment with the user's Job Preference & Skills/Resume.
- Give 40-74 for adjacent/partially matching tech companies.
- Give 0-25 if the startup is in an unrelated industry (e.g. FMCG/food, traditional construction, offline retail) that does NOT match Preferred Industries or Job Preference.
For each valid company return:
- idx (matching input idx)
- company_name (ONLY the short official brand name — strip descriptors like "Indian AI startup", "Physical AI startup", "fintech platform")
- funding_round ("Pre-Seed" | "Seed" | "Series A" | "Newly Founded" | other stage)
- amount (e.g. "$2.5M" or "₹12 Cr" or "")
- funded_date (YYYY-MM-DD)
- location (city/country or "Remote")
- sector (concise 3-8 words)
- founders (comma-separated founder names if mentioned, else "")
- domain (website URL/domain if known, else "")
- fit_score (0-100 for fresher tech internship alignment & location match)
- fit_reason (concise 1-line reason)

Return STRICT JSON ONLY:
{{"companies": [...]}}"""

    extracted: list[dict[str, Any]] = []
    try:
        resp = llm.generate(
            "Return strictly valid JSON only.",
            [ChatTurn(role="user", text=prompt)],
            [],
        )
        m = re.search(r"\{.*\}", (resp.text or "").strip(), re.DOTALL)
        if m:
            parsed = json.loads(m.group(0))
            for item in parsed.get("companies") or []:
                if not isinstance(item, dict):
                    continue
                cname = str(item.get("company_name") or "").strip()
                if not cname:
                    continue
                idx = int(item.get("idx", -1)) if str(item.get("idx", "")).lstrip("-").isdigit() else -1
                src_sig = signals[idx] if 0 <= idx < len(signals) else None
                extracted.append(
                    {
                        "company_name": cname,
                        "funding_round": str(item.get("funding_round") or (src_sig.round_hint if src_sig else "Seed")).strip(),
                        "amount": str(item.get("amount") or (src_sig.amount_hint if src_sig else "")).strip(),
                        "funded_date": str(item.get("funded_date") or (src_sig.published_at.strftime("%Y-%m-%d") if src_sig else "")).strip(),
                        "location": str(item.get("location") or (src_sig.location_hint if src_sig else cfg.locations)).strip(),
                        "sector": str(item.get("sector") or "").strip(),
                        "founders": str(item.get("founders") or "").strip(),
                        "domain": str(item.get("domain") or (src_sig.domain_hint if src_sig else "")).strip(),
                        "source_url": src_sig.url if src_sig else "",
                        "fit_score": max(0, min(100, int(item.get("fit_score") or 60))),
                        "fit_reason": str(item.get("fit_reason") or "").strip(),
                    }
                )
    except Exception:
        extracted = []

    if not extracted:
        for sig in signals[:25]:
            h = _heuristic_extract(sig, profile, cfg)
            if h:
                extracted.append(h)

    return extracted


def discover_funded_companies(
    *,
    llm: BaseLLMClient,
    tracker: JobTrackerDB,
    profile: JobProfile,
    cfg: FresherOutreachConfig,
    user_id: str = "default",
    on_log: Optional[Callable[[str], None]] = None,
    fetcher: Optional[Callable[[str], str]] = None,
) -> list[dict[str, Any]]:
    """Fetch recent funding/startup feeds, extract companies, and store in SQLite for `user_id`."""
    log = on_log or (lambda _m: None)
    get_text = fetcher or _http_get_text
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(cfg.funding_window_days or 30)))

    feeds = build_discovery_feed_urls(
        cfg.locations,
        cfg.funding_window_days,
        preferred_industries=cfg.preferred_industries,
        job_preference=cfg.job_preference or profile.keywords,
    )
    raw_signals: list[RawStartupSignal] = []
    for label, url in feeds:
        try:
            xml_txt = get_text(url)
            found = parse_rss_items(xml_txt, label, cutoff)
            if found:
                log(f"Found {len(found)} recent signal(s) from {label}.")
            raw_signals.extend(found)
        except Exception as exc:
            log(f"Feed skipped ({label}): {exc}")

    if fetcher is None and any("newly founded" in s.lower() or "seed" in s.lower() for s in cfg.funding_stages):
        try:
            yc_items = fetch_yc_recent_companies(
                cfg.locations,
                f"{cfg.job_preference or ''} {profile.keywords or ''}".strip(),
                preferred_industries=cfg.preferred_industries,
                limit=10,
            )
            if yc_items:
                log(f"Loaded {len(yc_items)} recent Y Combinator startup(s) matching filters.")
                raw_signals.extend(yc_items)
        except Exception:
            pass

    if not raw_signals:
        log("No matching recent startup signals fetched in this window.")
        return tracker.list_funded_companies(limit=100, user_id=user_id)

    # Round-robin across sources so Google News, Inc42, YourStory, TechCrunch, Crunchbase, and YC all get represented
    by_source: dict[str, list[RawStartupSignal]] = {}
    for s in raw_signals:
        by_source.setdefault(s.source, []).append(s)

    interleaved: list[RawStartupSignal] = []
    source_lists = list(by_source.values())
    idx = 0
    while len(interleaved) < len(raw_signals):
        progressed = False
        for lst in source_lists:
            if idx < len(lst):
                interleaved.append(lst[idx])
                progressed = True
        if not progressed:
            break
        idx += 1

    deduped_signals: list[RawStartupSignal] = []
    seen_titles: set[str] = set()
    seen_comp_hints: set[str] = set()
    for s in interleaved:
        tk = re.sub(r"\W+", "", s.title.lower())[:60]
        ch = re.sub(r"\W+", "", (s.company_hint or "").lower())
        if ch and ch in seen_comp_hints:
            continue
        if tk and tk not in seen_titles:
            seen_titles.add(tk)
            if ch:
                seen_comp_hints.add(ch)
            deduped_signals.append(s)

    log(f"Analyzing {len(deduped_signals[:30])} startup signals with AI...")
    companies = extract_startups_with_ai(llm, deduped_signals[:30], profile, cfg)

    cur_comp = (profile.current_company or "").strip().lower()
    saved_count = 0
    for c in companies:
        cname = re.sub(
            r"^(?:(?:indian|us|uk|global|early-stage|physical|generative|enterprise|b2b|saas|fintech|healthtech|edtech|semiconductor|ai)\s+)*(?:startup|company|platform|firm|maker|app)\s+",
            "",
            c["company_name"].strip(),
            flags=re.IGNORECASE,
        ).strip(" -:")
        if not cname:
            continue
        if cur_comp and (cur_comp in cname.lower() or cname.lower() in cur_comp):
            continue
        if int(c.get("fit_score") or 0) < int(cfg.min_fit_score or 0):
            continue
        tracker.upsert_funded_company(
            company_name=cname,
            user_id=user_id,
            domain=c.get("domain", ""),
            funding_round=c.get("funding_round", ""),
            amount=c.get("amount", ""),
            funded_date=c.get("funded_date", ""),
            location=c.get("location", ""),
            sector=c.get("sector", ""),
            founders=c.get("founders", ""),
            source_url=c.get("source_url", ""),
            fit_score=int(c.get("fit_score") or 60),
            fit_reason=c.get("fit_reason", ""),
            approved=True,
            status="discovered",
        )
        saved_count += 1

    log(f"Saved {saved_count} recently funded / newly founded startup(s) to queue.")
    return tracker.list_funded_companies(limit=150, user_id=user_id)
