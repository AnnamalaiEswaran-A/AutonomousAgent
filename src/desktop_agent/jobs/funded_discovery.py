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
_VC_OR_FUND_RE = re.compile(
    r"\b(?:capital|ventures|partners|fund|asset\s+management|equity|rowe\s+price)\b",
    re.IGNORECASE,
)
_STARTUP_PREFIX_RE = re.compile(
    r"^(?:(?:[\w.'&-]+\s+){0,4}?(?:startup|start-up|company|platform|firm|maker|app\s+builder)|"
    r"(?:[\w.'&-]+\s+){0,3}[\w]+-founded)\s+(?=[A-Z0-9])",
    re.IGNORECASE,
)


def clean_startup_name(raw_name: str) -> str:
    """Strip news-headline descriptors (e.g. 'Network visibility startup ') from a brand name."""
    name = (raw_name or "").strip(" -:\"'")
    for _ in range(2):
        stripped = _STARTUP_PREFIX_RE.sub("", name).strip(" -:\"'")
        if stripped and len(stripped) >= 2:
            name = stripped
    return name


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


_TECH_HINT_RE = re.compile(
    r"\b(ai|saas|software|cloud|fintech|healthtech|edtech|devtools|developer|api|data|cyber|automation|web|app|tech|platform|robot|commerce)\b",
    re.IGNORECASE,
)


def _fetch_recent_yc_batch_urls(max_batches: int = 4) -> list[str]:
    """Resolve current YC batch JSON endpoints from yc-oss metadata, with recent fallbacks."""
    try:
        meta = json.loads(_http_get_text("https://yc-oss.github.io/api/meta.json", timeout=6.0))
        batches = meta.get("batches")
        if isinstance(batches, dict):
            urls = [
                str(info.get("api") or "").strip()
                for info in batches.values()
                if isinstance(info, dict) and int(info.get("count") or 0) >= 5 and info.get("api")
            ]
            if urls:
                return urls[:max_batches]
    except Exception:
        pass
    return [
        "https://yc-oss.github.io/api/batches/winter-2027.json",
        "https://yc-oss.github.io/api/batches/fall-2026.json",
        "https://yc-oss.github.io/api/batches/summer-2026.json",
        "https://yc-oss.github.io/api/batches/spring-2026.json",
    ][:max_batches]


def fetch_yc_recent_companies(
    locations: str,
    tech_keywords: str,
    preferred_industries: str = "",
    limit: int = 12,
) -> list[RawStartupSignal]:
    """Fetch recently launched/funded Y Combinator startups matching user location, industry, and stack."""
    urls = _fetch_recent_yc_batch_urls(max_batches=4)
    loc_tokens = [t.strip().lower() for t in re.split(r"[,;/|]+", locations or "") if t.strip()]
    want_global = not loc_tokens or any(t in {"global", "worldwide", "remote", "anywhere"} for t in loc_tokens)
    pref_blob = f"{tech_keywords} {preferred_industries}".strip()
    stop_tokens = {"intern", "internship", "fresher", "job", "role", "entry", "level", "with"}
    raw_tokens = [t.strip().lower() for t in re.split(r"[\s,/|]+", pref_blob) if len(t.strip()) > 1]
    kw_tokens = [t for t in raw_tokens if t not in stop_tokens] or raw_tokens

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
    raw_name = sig.company_hint.strip()
    if not raw_name:
        m = _RAISE_HEADLINE_RE.search(sig.title)
        if m:
            raw_name = m.group("company").strip(" -:")
    name = clean_startup_name(raw_name)
    if not name or len(name) < 2 or len(name) > 55:
        return None
    blob = f"{sig.title} {sig.summary}".lower()
    if _VC_OR_FUND_RE.search(name) or re.search(r"\b(?:raises|closes)\s+[\$₹€£]?\d+.*\b(?:fund|for\s+(?:late-stage\s+)?startups)\b", blob):
        return None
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
    on_log: Optional[Callable[[str], None]] = None,
) -> list[dict[str, Any]]:
    """Batch-extract structured funded/new startup records and score fresher internship fit."""
    if not signals:
        return []
    log = on_log or (lambda _m: None)

    extracted: list[dict[str, Any]] = []
    target_signals = signals[:24]
    chunk_size = 12
    for start in range(0, len(target_signals), chunk_size):
        chunk = target_signals[start : start + chunk_size]
        batch_payload = [
            {
                "idx": i,
                "source": s.source,
                "date": s.published_at.strftime("%Y-%m-%d"),
                "title": s.title[:180],
                "summary": s.summary[:220],
                "location_hint": s.location_hint,
                "company_hint": clean_startup_name(s.company_hint) if s.company_hint else "",
                "domain_hint": s.domain_hint,
            }
            for i, s in enumerate(chunk)
        ]

        prompt = f"""You are helping a candidate discover recently funded or newly founded startups matching their preferred industries and target roles.
CANDIDATE PROFILE:
- Preferred Startup Locations: {cfg.locations}
- Preferred Industries / Domains: {cfg.preferred_industries or 'Software, AI, SaaS, Tech'}
- Target Role Preference: {cfg.job_preference or profile.keywords}
- Target Funding Stages: {', '.join(cfg.funding_stages)}
- Skills / Stack: {profile.keywords}
- Resume Excerpt: {(profile.resume_text or '')[:900]}

NEWS / DIRECTORY ITEMS (JSON):
{json.dumps(batch_payload, ensure_ascii=False, indent=2)}

TASK:
Extract genuine product/tech startups from the items above that recently raised funding OR were recently founded/launched.
Note: Funding news rarely mentions hiring/roles explicitly — DO NOT skip a tech startup just because the headline only announces funding. Skip investment funds, asset managers, VCs (e.g. T. Rowe Price, VC funds), and generic opinion/listicle articles.
Score `fit_score` (0-100):
- Give 75-100 if the startup's industry clearly aligns with Preferred Industries / Tech & engineering roles (e.g. AI, Cloud, SaaS, Software).
- Give 40-74 for adjacent/partially matching tech startups or slight location mismatch.
- Give 0-25 if the startup is in an unrelated non-tech industry (e.g. dairy/food, construction, offline retail).
For each valid startup return:
- idx (matching input idx)
- company_name (ONLY the short official brand name — strip all descriptors like "Network visibility startup", "AI rollup startup", "Mumbai brothers-founded")
- funding_round ("Pre-Seed" | "Seed" | "Series A" | "Newly Founded" | other stage)
- amount (e.g. "$2.5M" or "₹12 Cr" or "")
- funded_date (YYYY-MM-DD)
- location (city/country or "Remote")
- sector (concise 3-8 words describing what the startup builds)
- founders (comma-separated founder names if mentioned, else "")
- domain (website URL/domain if known, else "")
- fit_score (0-100)
- fit_reason (concise 1-line reason)

Return STRICT JSON ONLY:
{{"companies": [...]}}"""

        try:
            resp = llm.generate(
                "Return strictly valid JSON only.",
                [ChatTurn(role="user", text=prompt)],
                [],
            )
            raw_text = (resp.text or "").strip()
            m = re.search(r"\{.*\}", raw_text, re.DOTALL)
            if not m:
                log(f"AI startup extractor returned non-JSON output (len={len(raw_text)}) for batch {start // chunk_size + 1}.")
                continue
            parsed = json.loads(m.group(0))
            for item in parsed.get("companies") or []:
                if not isinstance(item, dict):
                    continue
                cname = clean_startup_name(str(item.get("company_name") or ""))
                if not cname or _VC_OR_FUND_RE.search(cname):
                    continue
                idx = int(item.get("idx", -1)) if str(item.get("idx", "")).lstrip("-").isdigit() else -1
                src_sig = chunk[idx] if 0 <= idx < len(chunk) else None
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
        except Exception as exc:
            log(f"AI startup extraction batch {start // chunk_size + 1} failed ({type(exc).__name__}: {exc}) — falling back to heuristic.")

    if not extracted:
        log("AI startup extraction returned 0 companies — using heuristic fallback.")
        for sig in target_signals:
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

    log(f"Analyzing {len(deduped_signals[:24])} startup signals with AI...")
    companies = extract_startups_with_ai(llm, deduped_signals[:24], profile, cfg, on_log=log)

    existing_status_by_name = {
        str(row.get("company_name") or "").strip().lower(): str(row.get("status") or "discovered")
        for row in tracker.list_funded_companies(limit=500, user_id=user_id)
    }

    cur_comp = (profile.current_company or "").strip().lower()
    queued_count = 0
    already_processed_count = 0
    for c in companies:
        cname = clean_startup_name(c["company_name"])
        if not cname or _VC_OR_FUND_RE.search(cname):
            continue
        if cur_comp and (cur_comp in cname.lower() or cname.lower() in cur_comp):
            continue
        if int(c.get("fit_score") or 0) < int(cfg.min_fit_score or 0):
            continue
        existing_status = existing_status_by_name.get(cname.lower())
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
        if existing_status and existing_status != "discovered":
            already_processed_count += 1
        else:
            existing_status_by_name[cname.lower()] = "discovered"
            queued_count += 1

    if queued_count > 0:
        extra = f" ({already_processed_count} already processed earlier)" if already_processed_count else ""
        log(f"Saved {queued_count} new/pending startup(s) to queue{extra}.")
    elif already_processed_count > 0:
        log(f"All {already_processed_count} matching startup(s) found were already processed earlier; 0 new startup(s) added to queue.")
    else:
        log("No matching startups met the minimum fit score in this discovery batch.")
    return tracker.list_funded_companies(limit=150, user_id=user_id)
