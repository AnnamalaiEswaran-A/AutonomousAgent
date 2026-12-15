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

    if cfg.ai_personalize_note:
        prompt = f"""Write a warm, concise LinkedIn connection note (STRICTLY <= 275 characters, plain text, no hashtags, no quotes).
RECIPIENT FIRST NAME: {first_name}
STARTUP: {cname} ({funding_info}, sector: {company.get('sector') or 'tech'})
SENDER: Fresher/student seeking an Engineering/Software Internship
SENDER TOP SKILLS: {skills}
RESUME HIGHLIGHT: {(profile.resume_text or '')[:450]}
TEMPLATE GUIDANCE: {cfg.note_template}

Return ONLY the final note text under 275 characters."""
        try:
            resp = llm.generate("You write concise high-converting startup internship notes.", [ChatTurn(role="user", text=prompt)], [])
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
                first_kw = (self.profile.keywords or "Software Engineer").split(",")[0].strip() or "Software"
                _add("Same Role Employee", first_kw)

        for raw_kw in (self.cfg.extra_keywords or "").split(","):
            if raw_kw.strip():
                _add("Custom Keyword", raw_kw.strip())
        return queries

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
                    if m_inv:
                        cand_name = m_inv.group(1).strip()
                        cand_href = ""
                    else:
                        card_info = cand.evaluate(
                            r"""(el) => {
                                const card = el.closest('li, div[data-view-name], div[componentkey], div[role="listitem"]') || el.parentElement?.parentElement;
                                if (!card) return { name: '', href: '' };
                                const a = card.querySelector('a[href*="/in/"]');
                                const nameEl = card.querySelector('.org-people-profile-card__profile-title, span[aria-hidden="true"], a[href*="/in/"]');
                                return {
                                    name: nameEl ? (nameEl.innerText || '').trim().split('\n')[0] : '',
                                    href: a ? a.href.split('?')[0] : ''
                                };
                            }"""
                        )
                        cand_name = (card_info.get("name") or "").strip() or "Colleague"
                        cand_href = card_info.get("href") or ""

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
                        show_more.scroll_into_view_if_needed(timeout=2000)
                        show_more.click(timeout=3000)
                        loaded_more = True
                    else:
                        scroll_info = page.evaluate(
                            "() => { const prev = window.scrollY; window.scrollBy(0, 750); return { moved: window.scrollY > prev, y: window.scrollY }; }"
                        )
                        if isinstance(scroll_info, dict) and scroll_info.get("moved"):
                            loaded_more = True
                except Exception:
                    loaded_more = False
                if not loaded_more:
                    break
                self._helper._human_pause(page, 900, 1400)
                continue

            scroll_attempts = 0
            attempted_keys.add(btn_key)

            try:
                target_btn.scroll_into_view_if_needed(timeout=3000)
                target_btn.click(timeout=3000)
                self._helper._human_pause(page, 700, 1200)

                if "/in/" in (page.url or ""):
                    consecutive_failures += 1
                    break

                modal = page.locator("dialog:visible, div[role='dialog']:visible").first
                try:
                    modal.wait_for(state="visible", timeout=3000)
                except Exception:
                    consecutive_failures += 1
                    continue

                modal_text = (modal.inner_text(timeout=2000) or "").lower()
                if "weekly invitation limit" in modal_text or "reached the weekly" in modal_text:
                    self._log("LinkedIn weekly invitation limit reached — stopping fresher outreach safely.")
                    self._helper._dismiss_linkedin_modal(page)
                    return sent_now, True
                if "how do you know" in modal_text or modal.locator("input[type='email']").count() > 0:
                    self._helper._dismiss_linkedin_modal(page)
                    consecutive_failures += 1
                    continue

                sent_this = False
                used_note = False
                note_txt = ""

                if any(pat in modal_text for pat in _NOTE_QUOTA_PATTERNS):
                    if not self.note_quota_exhausted:
                        self.note_quota_exhausted = True
                        self._log("LinkedIn personalized note quota reached.")
                    if not self.cfg.send_without_note_on_quota:
                        self._helper._dismiss_linkedin_modal(page)
                        return sent_now, True

                note_btn = modal.locator("button:has-text('Add a note'), button[aria-label='Add a note']").first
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
                            return sent_now, True
                    else:
                        note_txt = build_internship_note(
                            llm=self.llm,
                            cfg=self.cfg,
                            profile=self.profile,
                            person_name=person_name,
                            company=company,
                        )
                        textarea = modal.locator("textarea, textarea[name='message'], #custom-message").first
                        if textarea.count() > 0:
                            textarea.fill(note_txt, timeout=3000)
                        send_btn = modal.locator(
                            "button:has-text('Send'):not(:has-text('without')), button[aria-label*='Send invitation']"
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
                        return sent_now, True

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
                        # Sometimes clicking "Add a note" hit upsell sub-view; go Back or dismiss & retry once without note
                        back_btn = modal.locator("button[aria-label='Back'], button:has-text('Back')").first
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
                    sent_now += 1
                    consecutive_failures = 0
                    mode_lbl = "with note" if used_note else "without note"
                    self._log(
                        f"Sent internship request {mode_lbl} to {person_name} ({role_tier}) at {cname}",
                        event_type="fresher_tracked",
                    )
                else:
                    self._helper._dismiss_linkedin_modal(page)
                    consecutive_failures += 1
                self._helper._human_pause(page, 1200, 2200)
            except Exception:
                consecutive_failures += 1
                self._helper._dismiss_linkedin_modal(page)
                continue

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
            self._log(f"Could not find LinkedIn Company People tab for {cname} — marking skipped.")
            self.tracker.update_funded_company_status(cname, "skipped", user_id=self.user_id)
            return 0

        limit = max(1, int(self.cfg.requests_per_company))
        deadline = time.monotonic() + max(90.0, float(limit) * 28.0)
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
            except Exception:
                continue
            sent_now, hard_stop = self._invite_from_page(
                page, company, role_tier, limit - sent_count, attempted_keys, deadline
            )
            sent_count += sent_now
            if hard_stop:
                break

        # Top-up with general company employees if keyword searches did not hit limit
        if sent_count < limit and not self.stop_event.is_set() and time.monotonic() <= deadline:
            self._log(f"[{cname}] Sent {sent_count}/{limit} targeted invites — checking normal employees on People tab...")
            try:
                page.goto(f"{people_comp}/people/", wait_until="domcontentloaded", timeout=15000)
                self._helper._human_pause(page, 1400, 2100)
                self._helper._emit_live_frame(page)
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
        if self.cfg.outreach_mode == "auto":
            pending = [c for c in companies if c.get("status") == "discovered"]
            if len(pending) < self.cfg.max_companies_per_run:
                self._log(
                    f"Auto-Pilot: discovering recently funded/founded startups (window: {self.cfg.funding_window_days}d, locations: {self.cfg.locations})..."
                )
                companies = discover_funded_companies(
                    llm=self.llm,
                    tracker=self.tracker,
                    profile=self.profile,
                    cfg=self.cfg,
                    user_id=self.user_id,
                    on_log=lambda m: self._log(m),
                )
            queue = [c for c in companies if c.get("status") == "discovered" and c.get("approved", True)]
        else:
            queue = [c for c in companies if c.get("status") == "discovered" and c.get("approved", False)]

        queue = queue[: max(1, int(self.cfg.max_companies_per_run))]
        if not queue:
            self._log("No approved startups in queue to contact. Run discovery or approve companies first.")
            return {"companies_processed": 0, "invites_sent": 0}

        total_sent = 0
        companies_done = 0
        headless_env = os.getenv("JOB_HUNTER_HEADLESS", "").strip().lower()
        headless = True if headless_env in {"1", "true", "yes"} else None
        with linux_xvfb_display(start_openbox=False) as xvfb_info:
            xvfb_env = xvfb_info["env"] if isinstance(xvfb_info, dict) else None
            with sync_playwright() as p:
                ctx = launch_persistent_browser(p, self.profile_dir, headless=headless, env=xvfb_env)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                try:
                    if not self._helper._ensure_linkedin_login(page):
                        self._log("LinkedIn sign-in required in Remote Browser before Fresher Outreach can send invites.")
                        return {"companies_processed": 0, "invites_sent": 0}
                    for comp in queue:
                        if self.stop_event.is_set():
                            break
                        sent = self.outreach_company(page, comp)
                        total_sent += sent
                        companies_done += 1
                finally:
                    try:
                        ctx.close()
                    except Exception:
                        pass

        self._log(f"Fresher Outreach finished: contacted {companies_done} startup(s), sent {total_sent} request(s).")
        return {"companies_processed": companies_done, "invites_sent": total_sent}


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
        self.active_run_id = recorder.run_id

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
                self.on_event({"type": "run_started", "run_id": recorder.run_id, "task": "Fresher Funded Startup Outreach"})
                engine = FresherOutreachEngine(
                    profile=profile,
                    outreach_cfg=outreach_cfg,
                    tracker=self.tracker,
                    llm=llm,
                    recorder=recorder,
                    stop_event=self._stop_event,
                    on_event=self.on_event,
                    ask_user_callback=self.ask_user,
                    user_id=self.user_id,
                    profile_dir=self.profile_dir,
                )
                engine.run_once()
            except Exception as exc:
                self.on_event({"type": "error", "step": 0, "message": str(exc)})
            finally:
                self.running = False
                self.on_event({"type": "run_finished", "status": "stopped" if self._stop_event.is_set() else "completed"})

        self._thread = threading.Thread(target=_worker, daemon=True, name=f"fresher-outreach-{self.user_id}")
        self._thread.start()
        return recorder.run_id

    def stop(self) -> None:
        self._stop_event.set()
