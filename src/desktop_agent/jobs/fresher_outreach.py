"""Automated LinkedIn internship outreach runner targeting recently funded & newly founded startups."""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote_plus

from playwright.sync_api import Page, sync_playwright

from desktop_agent.config import AppConfig
from desktop_agent.jobs.funded_discovery import discover_funded_companies
from desktop_agent.jobs.playwright_hunter import (
    PlaywrightJobHunter,
    launch_persistent_browser,
    linux_xvfb_display,
)
from desktop_agent.jobs.resume import extract_resume_text
from desktop_agent.jobs.tracker import FresherOutreachConfig, JobProfile, JobTrackerDB
from desktop_agent.llm.base import BaseLLMClient, ChatTurn
from desktop_agent.llm.factory import create_llm_client
from desktop_agent.logging_utils import RunRecorder


_NOTE_QUOTA_PATTERNS = (
    "monthly limit",
    "personalized invitations",
    "custom note limit",
    "free personalized",
    "upgrade to premium",
    "out of personalized",
)


def build_internship_note(
    *,
    llm: BaseLLMClient,
    cfg: FresherOutreachConfig,
    profile: JobProfile,
    person_name: str,
    company: dict[str, Any],
) -> str:
    """Create a <=295 char LinkedIn connection note referencing the startup's recent funding/launch."""
    first_name = (person_name or "there").strip().split()[0]
    cname = str(company.get("company_name") or "your team").strip()
    round_txt = str(company.get("funding_round") or "recent launch").strip()
    amt_txt = str(company.get("amount") or "").strip()
    funding_info = f"{amt_txt} {round_txt}".strip() if amt_txt else round_txt
    skills = ", ".join([k.strip() for k in (profile.keywords or "software engineering").split(",") if k.strip()][:4]) or "software engineering"
    job_pref = (cfg.job_preference or "").strip() or (profile.keywords or "Software Engineering")
    exp_years = str(profile.experience_years or "").strip()
    exp_label = f"{exp_years} years experience" if exp_years and exp_years != "0" else "early-career / fresher"

    if cfg.ai_personalize_note:
        prompt = f"""Write a warm, concise LinkedIn connection note (STRICTLY <= 275 characters, plain text, no hashtags, no quotes).
RECIPIENT FIRST NAME: {first_name}
STARTUP: {cname} ({funding_info}, sector: {company.get('sector') or 'tech'})
SENDER TARGET ROLE: {job_pref} ({exp_label})
SENDER TOP SKILLS: {skills}
RESUME HIGHLIGHT: {(profile.resume_text or '')[:450]}
TEMPLATE GUIDANCE: {cfg.note_template}

Return ONLY the final note text under 275 characters."""
        try:
            resp = llm.generate("You write concise high-converting startup outreach notes.", [ChatTurn(role="user", text=prompt)], [])
            ai_txt = re.sub(r"\s+", " ", (resp.text or "").strip().strip('"').strip("'"))
            if 30 <= len(ai_txt) <= 295:
                return ai_txt
            if len(ai_txt) > 295:
                return ai_txt[:292].rsplit(" ", 1)[0] + "..."
        except Exception:
            pass

    fallback = cfg.note_template.format(
        name=first_name,
        company=cname,
        funding_info=funding_info,
        skills=skills,
        experience=profile.experience_years or "0-1",
    )
    fallback = re.sub(r"\s+", " ", fallback).strip()
    return fallback[:292].rsplit(" ", 1)[0] + "..." if len(fallback) > 295 else fallback


class FresherOutreachEngine:
    """Sends internship requests on LinkedIn to employees at recently funded/founded startups."""

    def __init__(
        self,
        *,
        profile: JobProfile,
        outreach_cfg: FresherOutreachConfig,
        tracker: JobTrackerDB,
        llm: BaseLLMClient,
        recorder: RunRecorder,
        stop_event: threading.Event,
        on_event: Callable[[dict[str, Any]], None],
        ask_user_callback: Callable[[str], str],
        user_id: str = "default",
        profile_dir: str | Path = "data/browser_profile",
    ) -> None:
        self.profile = profile
        self.cfg = outreach_cfg
        self.tracker = tracker
        self.llm = llm
        self.recorder = recorder
        self.stop_event = stop_event
        self.on_event = on_event
        self.ask_user = ask_user_callback
        self.user_id = (user_id or "default").strip() or "default"
        self.profile_dir = Path(profile_dir)
        self.note_quota_exhausted = False
        self._step = 0

        # Reuse PlaywrightJobHunter helpers cleanly without duplicating browser/people logic
        self._helper = PlaywrightJobHunter(
            profile=self.profile,
            tracker=self.tracker,
            llm=self.llm,
            recorder=self.recorder,
            stop_event=self.stop_event,
            on_event=self.on_event,
            ask_user_callback=self.ask_user,
            user_id=self.user_id,
            profile_dir=self.profile_dir,
        )

    def _log(self, text: str, event_type: str = "observation") -> None:
        self._helper._log(text, event_type=event_type)

    def _build_role_queries(self) -> list[tuple[str, str]]:
        queries: list[tuple[str, str]] = []
        seen: set[str] = set()

        def _add(tier: str, kw: str) -> None:
            k = kw.strip()
            if k and k.lower() not in seen:
                seen.add(k.lower())
                queries.append((tier, k))

        for role in self.cfg.target_roles:
            low = role.lower()
            if "founder" in low or "ceo" in low or "cto" in low:
                _add("Founder / CTO / CEO", "Founder")
                _add("Founder / CTO / CEO", "CTO")
                _add("Founder / CTO / CEO", "CEO")
            elif "manager" in low or "lead" in low:
                _add("Managers / Lead", "Manager")
                _add("Managers / Lead", "Lead")
            elif "hr" in low or "recruit" in low:
                _add("HR / Recruiter", "HR Recruiter Talent")
            else:
                pref_src = (self.cfg.job_preference or self.profile.keywords or "Software Engineer").strip()
                first_kw = pref_src.split(",")[0].strip() or "Software"
                _add("Same Role Employee", first_kw)

        for raw_kw in (self.cfg.extra_keywords or "").split(","):
            if raw_kw.strip():
                _add("Custom Keyword", raw_kw.strip())
        return queries

    def _handle_connect_modal(
        self,
        page: Page,
        company: dict[str, Any],
        person_name: str,
        role_tier: str,
        prof_url: str,
        reopen_fn: Optional[Callable[[], None]] = None,
    ) -> tuple[bool, bool]:
        """Handle LinkedIn's Connect dialog (or custom-invite view): personalized note, quota fallback, weekly cap.

        Returns `(sent_this, hard_stop)`.
        """
        cname = str(company.get("company_name") or "").strip()
        is_preload = "custom-invite" in (getattr(page, "url", "") or "").lower()
        modal = page.locator("main").first if is_preload else page.locator("dialog:visible, div[role='dialog']:visible").first
        if not is_preload:
            try:
                modal.wait_for(state="visible", timeout=3500)
            except Exception:
                # Some LinkedIn accounts route Connect/<a href="/preload/custom-invite/"> straight into a page view
                if "custom-invite" in (getattr(page, "url", "") or "").lower():
                    modal = page.locator("main").first
                else:
                    return False, False

        modal_text = (modal.inner_text(timeout=2000) or "").lower()
        if "weekly invitation limit" in modal_text or "reached the weekly" in modal_text:
            self._log("LinkedIn weekly invitation limit reached — stopping fresher outreach safely.")
            self._helper._dismiss_linkedin_modal(page)
            return False, True
        if "how do you know" in modal_text or modal.locator("input[type='email']").count() > 0:
            self._helper._dismiss_linkedin_modal(page)
            return False, False

        sent_this = False
        used_note = False
        note_txt = ""

        if any(pat in modal_text for pat in _NOTE_QUOTA_PATTERNS):
            if not self.note_quota_exhausted:
                self.note_quota_exhausted = True
                self._log("LinkedIn personalized note quota reached.")
            if not self.cfg.send_without_note_on_quota:
                self._helper._dismiss_linkedin_modal(page)
                return False, True

        note_btn = modal.locator(
            "button:has-text('Add a note'), button[aria-label='Add a note'], a:has-text('Add a note'), a[aria-label='Add a note']"
        ).first
        can_try_note = (
            not self.note_quota_exhausted
            and note_btn.count() > 0
            and note_btn.is_visible()
            and note_btn.is_enabled()
        )
        if can_try_note:
            note_btn.click(timeout=3000)
            page.wait_for_timeout(450)
            post_click_txt = (modal.inner_text(timeout=1500) or "").lower()
            if any(pat in post_click_txt for pat in _NOTE_QUOTA_PATTERNS):
                self.note_quota_exhausted = True
                self._log("LinkedIn free personalized note limit hit — falling back to Send without a note.")
                if not self.cfg.send_without_note_on_quota:
                    self._helper._dismiss_linkedin_modal(page)
                    return False, True
            else:
                note_txt = build_internship_note(
                    llm=self.llm,
                    cfg=self.cfg,
                    profile=self.profile,
                    person_name=person_name,
                    company=company,
                )
                textarea = modal.locator(
                    "textarea, textarea[name='message'], #custom-message, [role='textbox'][contenteditable='true'], [contenteditable='true']"
                ).first
                if textarea.count() > 0:
                    try:
                        textarea.click(timeout=2000)
                        textarea.fill(note_txt, timeout=3000)
                    except Exception:
                        textarea.click(timeout=2000)
                        page.keyboard.type(note_txt)
                    page.wait_for_timeout(250)
                send_btn = modal.locator(
                    "button:has-text('Send'):not(:has-text('without')), button[aria-label*='Send invitation'], button:text-is('Send')"
                ).first
                if send_btn.count() > 0 and send_btn.is_enabled():
                    send_btn.click(timeout=3000)
                    sent_this = True
                    used_note = True
        elif note_btn.count() > 0 and note_btn.is_visible() and not note_btn.is_enabled():
            if not self.note_quota_exhausted:
                self.note_quota_exhausted = True
                self._log("Add a note unavailable (free note quota exhausted) — sending without a note.")
            if not self.cfg.send_without_note_on_quota:
                self._helper._dismiss_linkedin_modal(page)
                return False, True

        if not sent_this and (not can_try_note or self.cfg.send_without_note_on_quota):
            send_no_note = modal.locator(
                "button:has-text('Send without a note'), button[aria-label*='Send without a note'], button:text-is('Send')"
            ).first
            if send_no_note.count() > 0 and send_no_note.is_visible() and send_no_note.is_enabled():
                send_no_note.click(timeout=3000)
                sent_this = True
                used_note = False
                note_txt = ""
            else:
                back_btn = modal.locator(
                    "button[aria-label='Back'], button:has-text('Back'), button:text-is('Cancel')"
                ).first
                if back_btn.count() > 0 and back_btn.is_visible():
                    back_btn.click(timeout=2000)
                    page.wait_for_timeout(300)
                    send_no_note2 = modal.locator(
                        "button:has-text('Send without a note'), button[aria-label*='Send without a note']"
                    ).first
                    if send_no_note2.count() > 0 and send_no_note2.is_visible() and send_no_note2.is_enabled():
                        send_no_note2.click(timeout=3000)
                        sent_this = True
                        used_note = False
                        note_txt = ""
                if not sent_this:
                    self._helper._dismiss_linkedin_modal(page)
                    if self.note_quota_exhausted and self.cfg.send_without_note_on_quota and can_try_note and reopen_fn:
                        try:
                            page.wait_for_timeout(300)
                            reopen_fn()
                            self._helper._human_pause(page, 600, 1000)
                            modal2 = page.locator("dialog:visible, div[role='dialog']:visible").first
                            send_no_note3 = modal2.locator(
                                "button:has-text('Send without a note'), button[aria-label*='Send without a note'], button:text-is('Send')"
                            ).first
                            if send_no_note3.count() > 0 and send_no_note3.is_visible() and send_no_note3.is_enabled():
                                send_no_note3.click(timeout=3000)
                                sent_this = True
                                used_note = False
                                note_txt = ""
                            else:
                                self._helper._dismiss_linkedin_modal(page)
                        except Exception:
                            self._helper._dismiss_linkedin_modal(page)

        if sent_this:
            self.tracker.record_fresher_outreach(
                company_name=cname,
                person_name=person_name,
                role_tier=role_tier,
                profile_url=prof_url,
                note_used=note_txt,
                sent_with_note=used_note,
                status="sent",
                user_id=self.user_id,
            )
            mode_lbl = "with note" if used_note else "without note"
            self._log(
                f"Sent connection request {mode_lbl} to {person_name} ({role_tier}) at {cname}",
                event_type="fresher_tracked",
            )
        else:
            self._helper._dismiss_linkedin_modal(page)
        return sent_this, False

    def _invite_via_profile_links(
        self,
        page: Page,
        company: dict[str, Any],
        role_tier: str,
        remaining_limit: int,
        attempted_keys: set[str],
        deadline: float,
    ) -> tuple[int, bool]:
        """Fallback for 3rd+/Creator-Mode cards showing 'Follow'/'Message': open /in/ profile and click Connect or More->Connect."""
        if remaining_limit <= 0 or self.stop_event.is_set() or time.monotonic() > deadline:
            return 0, False
        cname = str(company.get("company_name") or "").strip()
        raw_profiles = self._helper.extract_company_people_profiles(page)
        if not raw_profiles:
            return 0, False

        # Prioritize Founders/CTOs/CEOs/Managers/Leads/Engineers before unrelated listings, and Follow cards before Message
        def _priority(item: dict[str, Any]) -> tuple[int, int]:
            ct = str(item.get("cardText") or "").lower()
            act = str(item.get("action") or "").lower()
            msg_tie = 1 if act == "message" else 0
            if any(w in ct for w in ("founder", "co-founder", "cto", "ceo")):
                return (0, msg_tie)
            if any(w in ct for w in ("manager", "lead", "head", "director", "vp")):
                return (1, msg_tie)
            if any(w in ct for w in ("engineer", "developer", "building", "intern", "hr", "recruit")):
                return (2, msg_tie)
            return (3, msg_tie)

        candidates: list[dict[str, Any]] = []
        for item in sorted(raw_profiles, key=_priority):
            if not isinstance(item, dict):
                continue
            href = str(item.get("href") or "").strip()
            pname = str(item.get("name") or "").strip() or "Colleague"
            card_txt = str(item.get("cardText") or "").lower()
            if "linkedin member" in pname.lower() or "linkedin member" in card_txt or "/in/unavailable" in href.lower():
                continue
            pkey = href.lower()
            if not href or pkey in attempted_keys or self.tracker.has_contacted_outreach(
                company_name=cname, profile_url=href, person_name=pname, user_id=self.user_id
            ):
                continue
            candidates.append({"name": pname, "href": href, "key": pkey})

        if not candidates:
            return 0, False

        sent_now = 0
        prof_page = None
        try:
            prof_page = page.context.new_page()
            for cand in candidates:
                if sent_now >= remaining_limit or self.stop_event.is_set() or time.monotonic() > deadline:
                    break
                attempted_keys.add(cand["key"])
                try:
                    prof_page.goto(cand["href"], wait_until="domcontentloaded", timeout=20000)
                    if "/in/unavailable" in (getattr(prof_page, "url", "") or "").lower():
                        continue
                    try:
                        prof_page.wait_for_selector("main button, main a[href*='custom-invite']", timeout=5000)
                    except Exception:
                        pass
                    self._helper._human_pause(prof_page, 1200, 1900)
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
                    self._helper._emit_live_frame(prof_page)
                    if not self._helper.click_profile_top_card_connect(prof_page, cand["name"]):
                        continue
                    self._helper._human_pause(prof_page, 700, 1100)
                    sent_this, hard_stop = self._handle_connect_modal(
                        prof_page,
                        company,
                        cand["name"],
                        role_tier,
                        cand["href"],
                        reopen_fn=lambda name=cand["name"]: self._helper.click_profile_top_card_connect(prof_page, name),
                    )
                    if sent_this:
                        sent_now += 1
                    if hard_stop:
                        return sent_now, True
                    self._helper._human_pause(prof_page, 1200, 2000)
                except Exception:
                    self._helper._dismiss_linkedin_modal(prof_page)
                    continue
        except Exception:
            pass
        finally:
            if prof_page is not None:
                try:
                    prof_page.close()
                except Exception:
                    pass
        return sent_now, False

    def _invite_from_page(
        self,
        page: Page,
        company: dict[str, Any],
        role_tier: str,
        remaining_limit: int,
        attempted_keys: set[str],
        deadline: float,
    ) -> tuple[int, bool]:
        """Send up to `remaining_limit` internship requests on current LinkedIn company People page.

        Returns `(sent_now, hard_stop)` where `hard_stop` triggers on weekly invite limit or
        when note quota is exhausted while `send_without_note_on_quota=False`.
        """
        cname = str(company.get("company_name") or "").strip()
        sent_now = 0
        consecutive_failures = 0
        scroll_attempts = 0
        max_attempts = max(12, remaining_limit * 4)

        for _attempt in range(max_attempts):
            if sent_now >= remaining_limit or self.stop_event.is_set() or time.monotonic() > deadline:
                break
            if consecutive_failures >= 3:
                break

            connect_btns = page.locator("button[aria-label^='Invite ']:visible, button:text-is('Connect'):visible")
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

                    cand_key = cand_href or (cand_name.lower() if cand_name != "Colleague" else f"colleague::{role_tier}::{idx}")
                    if cand_key in attempted_keys or self.tracker.has_contacted_outreach(
                        company_name=cname,
                        profile_url=cand_href,
                        person_name=cand_name,
                        user_id=self.user_id,
                    ):
                        continue
                    target_btn = cand
                    person_name = cand_name
                    prof_url = cand_href
                    btn_key = cand_key
                    break
                except Exception:
                    continue

            if target_btn is None:
                if scroll_attempts >= 3:
                    break
                scroll_attempts += 1
                loaded_more = False
                try:
                    show_more = page.locator("button:has-text('Show more results'):visible").first
                    if show_more.count() > 0 and show_more.is_visible():
                        if self._helper._click_locator_robust(page, show_more):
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
                                if self._helper._click_locator_robust(page, next_pg):
                                    loaded_more = True
                except Exception:
                    loaded_more = False
                if not loaded_more:
                    break
                self._helper._human_pause(page, 900, 1400)
                continue

            scroll_attempts = 0
            attempted_keys.add(btn_key)

            pending_before = self._helper._count_pending_buttons(page)
            try:
                if not self._helper._click_locator_robust(page, target_btn):
                    raise TimeoutError(f"Could not click Connect button for {person_name}")
                self._helper._human_pause(page, 700, 1200)

                if "/in/" in (page.url or "") and "custom-invite" not in (page.url or "").lower():
                    try:
                        page.go_back(wait_until="domcontentloaded", timeout=10000)
                        self._helper._human_pause(page, 700, 1100)
                    except Exception:
                        break
                    continue

                sent_this, hard_stop = self._handle_connect_modal(
                    page,
                    company,
                    person_name,
                    role_tier,
                    prof_url,
                    reopen_fn=lambda b=target_btn: self._helper._click_locator_robust(page, b),
                )
                if not sent_this and not hard_stop:
                    inst_sent, inst_weekly = self._helper._confirm_instant_connect_pending(
                        page, person_name, clicked_btn=target_btn, pending_before=pending_before
                    )
                    if inst_weekly:
                        return sent_now, True
                    if inst_sent:
                        self.tracker.record_fresher_outreach(
                            company_name=cname,
                            person_name=person_name,
                            role_tier=role_tier,
                            profile_url=prof_url,
                            note_used="",
                            sent_with_note=False,
                            status="sent",
                            user_id=self.user_id,
                        )
                        self._log(
                            f"Sent connection request (direct Connect without note) to {person_name} ({role_tier}) at {cname}",
                            event_type="fresher_tracked",
                        )
                        sent_this = True
                if hard_stop:
                    return sent_now, True
                if sent_this:
                    sent_now += 1
                    consecutive_failures = 0
                else:
                    consecutive_failures += 1
                self._helper._human_pause(page, 1200, 2200)
            except Exception as exc:
                consecutive_failures += 1
                self._log(f"Startup Outreach Connect attempt failed for {person_name} ({cname}): {exc}")
                self._helper._dismiss_linkedin_modal(page)
                continue

        # Pass 2: For Creator-Mode / 3rd+ cards showing only Follow/Message, open /in/ profile & use More -> Connect
        if sent_now < remaining_limit and not self.stop_event.is_set() and time.monotonic() <= deadline:
            sent_prof, hard_stop = self._invite_via_profile_links(
                page, company, role_tier, remaining_limit - sent_now, attempted_keys, deadline
            )
            sent_now += sent_prof
            if hard_stop:
                return sent_now, True

        return sent_now, False

    def outreach_company(self, page: Page, company: dict[str, Any]) -> int:
        """Resolve a funded/new startup on LinkedIn and send up to `requests_per_company` internship invites."""
        cname = str(company.get("company_name") or "").strip()
        if not cname or self._helper._is_current_company(cname, str(company.get("linkedin_url") or "")):
            self._log(f"Skipped current/empty company: {cname}")
            return 0

        people_comp = self._helper._resolve_company_people_base(
            page,
            str(company.get("linkedin_url") or ""),
            cname,
        )
        if not people_comp:
            self._last_company_skipped = True
            self._log(f"Could not find LinkedIn Company People tab for {cname} — marking skipped.")
            self.tracker.update_funded_company_status(cname, "skipped", user_id=self.user_id)
            return 0

        limit = max(1, int(self.cfg.requests_per_company))
        deadline = time.monotonic() + max(150.0, float(limit) * 45.0)
        attempted_keys: set[str] = set()
        sent_count = 0

        for role_tier, q in self._build_role_queries():
            if sent_count >= limit or self.stop_event.is_set() or time.monotonic() > deadline:
                break
            people_url = f"{people_comp}/people/?keywords={quote_plus(q)}"
            self._log(f"[{cname}] Searching People tab for {role_tier} ({q})...")
            try:
                page.goto(people_url, wait_until="domcontentloaded", timeout=15000)
                self._helper._human_pause(page, 1400, 2100)
                self._helper._emit_live_frame(page)
                if not self._helper._wait_if_verification_challenge(page, f"LinkedIn Startup Outreach ({cname})", reload_url=people_url):
                    return sent_count
            except Exception:
                continue
            sent_now, hard_stop = self._invite_from_page(
                page, company, role_tier, limit - sent_count, attempted_keys, deadline
            )
            sent_count += sent_now
            if hard_stop:
                break

        # Click the company's "[2-10 employees]" count link after keyword searches so every associated employee is listed
        if sent_count < limit and not self.stop_event.is_set() and time.monotonic() <= deadline:
            if self._helper._open_company_employees_list(page, people_comp, allow_home_fallback=True):
                self._log(
                    f"[{cname}] Sent {sent_count}/{limit} targeted invites — opened company employees list to reach remaining employees..."
                )
                sent_now, hard_stop = self._invite_from_page(
                    page, company, "Company Employee", limit - sent_count, attempted_keys, deadline
                )
                sent_count += sent_now
                if hard_stop:
                    self.tracker.update_funded_company_status(cname, "contacted" if sent_count > 0 else "no_connect_available", linkedin_url=people_comp, user_id=self.user_id)
                    return sent_count

        # Fallback: stay strictly on that company's People tab (without keyword filter) if still below limit
        if sent_count < limit and not self.stop_event.is_set() and time.monotonic() <= deadline:
            self._log(f"[{cname}] Sent {sent_count}/{limit} invites — checking {cname} People tab for remaining employees...")
            try:
                page.goto(f"{people_comp}/people/", wait_until="domcontentloaded", timeout=15000)
                self._helper._human_pause(page, 1400, 2100)
                self._helper._emit_live_frame(page)
                if not self._helper._wait_if_verification_challenge(page, f"LinkedIn Startup Outreach ({cname})", reload_url=people_url):
                    return sent_count
                sent_now, _hard_stop = self._invite_from_page(
                    page, company, "Company Employee", limit - sent_count, attempted_keys, deadline
                )
                sent_count += sent_now
            except Exception:
                pass

        new_status = "contacted" if sent_count > 0 else "no_connect_available"
        self.tracker.update_funded_company_status(
            cname,
            new_status,
            linkedin_url=people_comp,
            user_id=self.user_id,
        )
        return sent_count

    def run_once(self) -> dict[str, Any]:
        """Discover (in Auto-Pilot mode) and send internship requests to funded/new startups."""
        if not self.profile.resume_text and self.profile.resume_path:
            self.profile.resume_text = extract_resume_text(self.profile.resume_path)

        companies = self.tracker.list_funded_companies(limit=150, user_id=self.user_id)
        min_fit = int(self.cfg.min_fit_score or 0)
        if self.cfg.outreach_mode == "auto":
            pending = [
                c for c in companies
                if c.get("status") == "discovered" and int(c.get("fit_score") or 0) >= min_fit
            ]
            if len(pending) < self.cfg.max_companies_per_run:
                self._log(
                    f"Auto-Pilot: discovering recently funded/founded startups (window: {self.cfg.funding_window_days}d, locations: {self.cfg.locations}, industries: {self.cfg.preferred_industries})..."
                )
                companies = discover_funded_companies(
                    llm=self.llm,
                    tracker=self.tracker,
                    profile=self.profile,
                    cfg=self.cfg,
                    user_id=self.user_id,
                    on_log=lambda m: self._log(m),
                )
            queue = [
                c for c in companies
                if c.get("status") == "discovered"
                and int(c.get("fit_score") or 0) >= min_fit
            ]
        else:
            queue = [
                c for c in companies
                if c.get("status") == "discovered"
                and c.get("approved", True)
            ]

        queue.sort(key=lambda c: int(c.get("fit_score") or 0), reverse=True)
        queue = queue[: max(1, int(self.cfg.max_companies_per_run))]
        if not queue:
            self._log("No approved startups in queue to contact. Run discovery or approve companies first.")
            return {"companies_processed": 0, "invites_sent": 0}

        total_sent = 0
        companies_done = 0
        companies_skipped = 0
        headless_env = os.getenv("JOB_HUNTER_HEADLESS", "").strip().lower()
        headless = True if headless_env in {"1", "true", "yes"} else None
        with linux_xvfb_display(start_openbox=False) as xvfb_info:
            xvfb_env = xvfb_info["env"] if isinstance(xvfb_info, dict) else None
            vnc_port = xvfb_info.get("vnc_port") if isinstance(xvfb_info, dict) else None
            viewport_none = bool(vnc_port)
            if vnc_port:
                self.on_event({"type": "live_vnc", "vnc_port": vnc_port})
            try:
                with sync_playwright() as p:
                    ctx = launch_persistent_browser(
                        p,
                        self.profile_dir,
                        headless=headless,
                        env=xvfb_env,
                        viewport_none=viewport_none,
                    )
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    try:
                        if not self._helper._ensure_linkedin_login(page):
                            self._log("LinkedIn sign-in required in Remote Browser before Fresher Outreach can send invites.")
                            return {"companies_processed": 0, "invites_sent": 0}
                        for comp in queue:
                            if self.stop_event.is_set():
                                break
                            self._last_company_skipped = False
                            sent = self.outreach_company(page, comp)
                            total_sent += sent
                            if getattr(self, "_last_company_skipped", False):
                                companies_skipped += 1
                            else:
                                companies_done += 1
                    finally:
                        try:
                            ctx.close()
                        except Exception:
                            pass
            finally:
                if vnc_port:
                    self.on_event({"type": "live_vnc", "vnc_port": None})

        skip_note = f", skipped {companies_skipped}" if companies_skipped else ""
        self._log(f"Fresher Outreach finished: contacted {companies_done} startup(s){skip_note}, sent {total_sent} request(s).")
        out: dict[str, Any] = {"companies_processed": companies_done, "invites_sent": total_sent}
        if companies_skipped:
            out["companies_skipped"] = companies_skipped
        return out


class FresherOutreachRunner:
    """Thread-safe controller managing background Fresher Startup Discovery & LinkedIn Outreach."""

    def __init__(
        self,
        *,
        base_config: AppConfig,
        tracker: JobTrackerDB,
        on_event: Callable[[dict[str, Any]], None],
        ask_user_callback: Callable[[str], str],
        user_id: str = "default",
        profile_dir: str | Path = "data/browser_profile",
    ) -> None:
        self.base_config = base_config
        self.tracker = tracker
        self.on_event = on_event
        self.ask_user = ask_user_callback
        self.user_id = (user_id or "default").strip() or "default"
        self.profile_dir = Path(profile_dir)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.running = False
        self.active_run_id: Optional[str] = None

    def discover_only(self, provider: Optional[str] = None, model: Optional[str] = None) -> list[dict[str, Any]]:
        cfg = self.base_config.model_copy(deep=True)
        if provider:
            cfg.llm.provider = provider  # type: ignore[assignment]
        if model:
            cfg.llm.model = model
        llm = create_llm_client(cfg)
        profile = self.tracker.get_user_profile(user_id=self.user_id)
        outreach_cfg = self.tracker.get_fresher_config(self.user_id)
        return discover_funded_companies(
            llm=llm,
            tracker=self.tracker,
            profile=profile,
            cfg=outreach_cfg,
            user_id=self.user_id,
            on_log=lambda m: self.on_event({"type": "observation", "step": 0, "human": m}),
        )

    def start(self, provider: Optional[str] = None, model: Optional[str] = None) -> str:
        if self.running:
            raise RuntimeError("Fresher Outreach is already running.")
        self._stop_event.clear()
        self.running = True
        recorder = RunRecorder.create(
            self.base_config.logging.runs_dir,
            "Fresher Funded Startup Outreach",
            user_id=self.user_id,
        )
        run_id = recorder.run_dir.name
        self.active_run_id = run_id

        def _emit(ev: dict[str, Any]) -> None:
            ev.setdefault("run_id", run_id)
            self.on_event(ev)

        def _worker() -> None:
            try:
                cfg = self.base_config.model_copy(deep=True)
                if provider:
                    cfg.llm.provider = provider  # type: ignore[assignment]
                if model:
                    cfg.llm.model = model
                llm = create_llm_client(cfg)
                profile = self.tracker.get_user_profile(user_id=self.user_id)
                outreach_cfg = self.tracker.get_fresher_config(self.user_id)
                _emit({"type": "run_started", "run_id": run_id, "model": cfg.llm.model, "task": "Fresher Funded Startup Outreach"})
                engine = FresherOutreachEngine(
                    profile=profile,
                    outreach_cfg=outreach_cfg,
                    tracker=self.tracker,
                    llm=llm,
                    recorder=recorder,
                    stop_event=self._stop_event,
                    on_event=_emit,
                    ask_user_callback=self.ask_user,
                    user_id=self.user_id,
                    profile_dir=self.profile_dir,
                )
                engine.run_once()
            except Exception as exc:
                _emit({"type": "error", "step": 0, "message": str(exc)})
            finally:
                self.running = False
                _emit({"type": "run_finished", "status": "stopped" if self._stop_event.is_set() else "completed"})

        self._thread = threading.Thread(target=_worker, daemon=True, name=f"fresher-outreach-{self.user_id}")
        self._thread.start()
        return run_id

    def stop(self) -> None:
        self._stop_event.set()
