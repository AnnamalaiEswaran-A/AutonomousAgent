"""Tests for Fresher Funded Startup Discovery, Per-User Config, and LinkedIn Outreach."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from desktop_agent.config import AppConfig
from desktop_agent.jobs.funded_discovery import (
    build_discovery_feed_urls,
    clean_startup_name,
    discover_funded_companies,
    parse_rss_items,
)
from desktop_agent.jobs.fresher_outreach import FresherOutreachEngine
from desktop_agent.jobs.tracker import FresherOutreachConfig, JobProfile, JobTrackerDB
from desktop_agent.llm.base import BaseLLMClient, LLMResponse
from desktop_agent.logging_utils import RunRecorder
from desktop_agent.ui.web_server import create_app


def test_fresher_tracker_per_user_config_and_isolation(tmp_path):
    db = JobTrackerDB(tmp_path / "fresher.db")

    # Defaults use Auto-Pilot and fallback without note when quota is reached
    default_cfg = db.get_fresher_config("usr_a")
    assert default_cfg.outreach_mode == "auto"
    assert default_cfg.requests_per_company == 10
    assert default_cfg.send_without_note_on_quota is True

    db.save_fresher_config(
        "usr_a",
        FresherOutreachConfig(locations="Bengaluru, Remote", outreach_mode="review", requests_per_company=3),
    )
    assert db.get_fresher_config("usr_a").locations == "Bengaluru, Remote"
    assert db.get_fresher_config("usr_a").outreach_mode == "review"
    assert db.get_fresher_config("usr_b").locations == "India, Remote"

    cid_a = db.upsert_funded_company(
        company_name="NovaStack AI",
        user_id="usr_a",
        funding_round="Seed",
        amount="$3M",
        fit_score=88,
        approved=False,
    )
    db.set_funded_company_approved(cid_a, True, user_id="usr_a")
    db.record_fresher_outreach(
        company_name="NovaStack AI",
        person_name="Riya Founder",
        role_tier="Founder / CTO / CEO",
        profile_url="https://linkedin.com/in/riyafounder",
        note_used="Hi Riya...",
        sent_with_note=True,
        user_id="usr_a",
    )

    assert len(db.list_funded_companies(user_id="usr_a")) == 1
    assert db.list_funded_companies(user_id="usr_a")[0]["approved"] is True
    assert db.list_funded_companies(user_id="usr_b") == []
    assert db.has_contacted_outreach("NovaStack AI", profile_url="https://linkedin.com/in/riyafounder", user_id="usr_a")
    assert not db.has_contacted_outreach("NovaStack AI", profile_url="https://linkedin.com/in/riyafounder", user_id="usr_b")
    assert db.get_fresher_summary_stats("usr_a")["invites_sent"] == 1
    assert db.get_fresher_summary_stats("usr_b")["invites_sent"] == 0
    assert "NovaStack AI" in db.export_fresher_csv("usr_a")


def test_parse_rss_window_and_discover_funded_companies(tmp_path):
    now = datetime.now(timezone.utc)
    recent_rfc = (now - timedelta(days=3)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    old_rfc = (now - timedelta(days=75)).strftime("%a, %d %b %Y %H:%M:%S +0000")

    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Startup News</title>
      <item>
        <title>ZapCloud AI raises $4M Seed round for developer tools</title>
        <link>https://example.com/zapcloud</link>
        <description>ZapCloud AI builds cloud automation in Bengaluru.</description>
        <pubDate>{recent_rfc}</pubDate>
      </item>
      <item>
        <title>OldCorp raises $10M Series A</title>
        <link>https://example.com/oldcorp</link>
        <description>Old funding news</description>
        <pubDate>{old_rfc}</pubDate>
      </item>
    </channel></rss>"""

    cutoff = now - timedelta(days=30)
    signals = parse_rss_items(rss_xml, "TestRSS", cutoff)
    assert len(signals) == 1
    assert signals[0].company_hint == "ZapCloud AI"

    in_feeds = build_discovery_feed_urls(
        "India, Remote",
        14,
        preferred_industries="FinTech, AI",
        job_preference="Backend Intern",
    )
    assert any("Inc42" in label for label, _ in in_feeds)
    assert any("FinTech" in url and "Backend+Intern" in url for _, url in in_feeds)
    de_feeds = build_discovery_feed_urls("Berlin", 14)
    assert any("Berlin" in url for _, url in de_feeds)

    class _ExtractLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(
                text=json.dumps(
                    {
                        "companies": [
                            {
                                "idx": 0,
                                "company_name": "ZapCloud AI",
                                "funding_round": "Seed",
                                "amount": "$4M",
                                "funded_date": now.strftime("%Y-%m-%d"),
                                "location": "Bengaluru, India",
                                "sector": "Developer tools & Cloud AI",
                                "founders": "Arjun Mehta",
                                "domain": "zapcloud.ai",
                                "fit_score": 91,
                                "fit_reason": "Matches FinTech/Cloud industry and Python/React preference",
                            }
                        ]
                    }
                )
            )

    db = JobTrackerDB(tmp_path / "disc.db")
    cfg = FresherOutreachConfig(
        locations="India",
        preferred_industries="Cloud, AI",
        job_preference="Python, React",
        funding_window_days=30,
        outreach_mode="auto",
        min_fit_score=50,
    )
    prof = JobProfile(keywords=".NET, Python, React", current_company="OtherCo")
    found = discover_funded_companies(
        llm=_ExtractLLM(),
        tracker=db,
        profile=prof,
        cfg=cfg,
        user_id="usr_1",
        fetcher=lambda _url: rss_xml,
    )
    assert len(found) == 1
    assert found[0]["company_name"] == "ZapCloud AI"
    assert found[0]["approved"] is True

    # Unrelated industry in heuristic fallback is filtered below min_fit_score
    unrelated_rss = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Local Biz</title>
      <item>
        <title>GreenAcres Dairy raises $2M Seed round for cattle farms</title>
        <link>https://example.com/dairy</link>
        <description>Organic milk and cattle supply chain.</description>
        <pubDate>{recent_rfc}</pubDate>
      </item>
    </channel></rss>"""

    class _FailLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            raise RuntimeError("offline")

    db2 = JobTrackerDB(tmp_path / "disc2.db")
    res_unrelated = discover_funded_companies(
        llm=_FailLLM(),
        tracker=db2,
        profile=prof,
        cfg=cfg,
        user_id="usr_2",
        fetcher=lambda _url: unrelated_rss,
    )
    assert res_unrelated == []


def test_fresher_outreach_handles_note_quota_and_normal_employee_top_up(tmp_path):
    class _PitchLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="Hi there, congrats on your Seed round! Would love to connect about an Engineering Internship.")

    db = JobTrackerDB(tmp_path / "outreach.db")
    rec = RunRecorder.create(tmp_path / "runs", "Fresher test")
    cfg = FresherOutreachConfig(
        target_roles=["Founder / CEO / CTO", "Managers / Lead"],
        requests_per_company=3,
        send_without_note_on_quota=True,
    )
    prof = JobProfile(keywords="Python, React", current_company="CurrentCo")

    engine = FresherOutreachEngine(
        profile=prof,
        outreach_cfg=cfg,
        tracker=db,
        llm=_PitchLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        user_id="usr_fresher",
        profile_dir=tmp_path / "pw_fresher",
    )

    state = {"url": "", "connect_clicks": 0, "modal_open": False, "note_clicked": False}
    fake_page = MagicMock()
    fake_page.goto.side_effect = lambda url, **_kw: state.__setitem__("url", url)

    def make_btn(name):
        b = MagicMock()
        b.is_visible.return_value = True
        b.get_attribute.return_value = f"Invite {name} to connect"
        def _click(**_kw):
            state["connect_clicks"] += 1
            state["modal_open"] = True
            state["note_clicked"] = False
        b.click.side_effect = _click
        return b

    founder_btns = [make_btn("Asha Founder")]
    normal_btns = [make_btn("Asha Founder"), make_btn("Vikram Dev"), make_btn("Meera QA")]
    empty_loc = MagicMock()
    empty_loc.count.return_value = 0

    def _loc_list(btns):
        m = MagicMock()
        m.count.return_value = len(btns)
        m.nth.side_effect = lambda i: btns[i]
        return m

    note_btn = MagicMock()
    note_btn.count.return_value = 1
    note_btn.is_visible.return_value = True
    note_btn.is_enabled.return_value = True
    note_btn.click.side_effect = lambda **_kw: state.__setitem__("note_clicked", True)

    textarea = MagicMock()
    textarea.count.return_value = 1
    send_btn = MagicMock()
    send_btn.count.return_value = 1
    send_btn.is_enabled.return_value = True

    send_no_note_btn = MagicMock()
    send_no_note_btn.count.return_value = 1
    send_no_note_btn.is_visible.return_value = True
    send_no_note_btn.is_enabled.return_value = True

    back_btn = MagicMock()
    back_btn.count.return_value = 1
    back_btn.is_visible.return_value = True

    modal = MagicMock()
    # Invite #1 succeeds with note; Invite #2 triggers monthly custom-note limit upsell!
    def modal_txt(**_kw):
        if state["connect_clicks"] >= 2 and state["note_clicked"]:
            return "You've reached the monthly limit for personalized invitations. Upgrade to Premium."
        return "Add a note to your invitation"
    modal.inner_text.side_effect = modal_txt

    def modal_sub(sel):
        sub = MagicMock()
        sub.count.return_value = 0
        if "Add a note" in sel:
            sub.first = note_btn
        elif "textarea" in sel:
            sub.first = textarea
        elif "Send invitation" in sel:
            sub.first = send_btn
        elif "Send without a note" in sel:
            sub.first = send_no_note_btn
        elif "Back" in sel:
            sub.first = back_btn
        return sub

    modal.locator.side_effect = modal_sub

    def page_loc(sel):
        if "Invite " in sel:
            if "keywords=Founder" in state["url"]:
                return _loc_list(founder_btns)
            if state["url"].endswith("/people/"):
                return _loc_list(normal_btns)
            return empty_loc
        m = MagicMock()
        m.count.return_value = 0
        if "dialog:visible" in sel:
            m.first = modal
        return m

    fake_page.locator.side_effect = page_loc

    sent = engine.outreach_company(
        fake_page,
        {
            "company_name": "ZapCloud AI",
            "linkedin_url": "https://www.linkedin.com/company/zapcloud/",
            "funding_round": "Seed",
            "amount": "$4M",
            "sector": "Cloud AI",
        },
    )
    assert sent == 3
    assert engine.note_quota_exhausted is True
    logs = db.list_fresher_outreach_logs("ZapCloud AI", user_id="usr_fresher")
    assert len(logs) == 3
    # First sent with note, next two automatically fell back to without note
    with_notes = [x for x in logs if x["sent_with_note"]]
    without_notes = [x for x in logs if not x["sent_with_note"]]
    assert len(with_notes) == 1
    assert len(without_notes) == 2


def test_web_api_fresher_endpoints(tmp_path, monkeypatch):
    import time
    from contextlib import nullcontext

    monkeypatch.chdir(tmp_path)
    cfg = AppConfig()
    cfg.logging.runs_dir = str(tmp_path / "runs")
    app = create_app(cfg)
    client = TestClient(app)

    home = client.get("/")
    assert home.status_code == 200
    assert "Startup Outreach" in home.text
    assert 'id="tabExplainBanner"' in home.text
    assert 'id="tabBtnAgent"' in home.text and "title=" in home.text
    assert 'id="fIndustries"' in home.text
    assert 'id="fJobPref"' in home.text
    assert 'id="fresherCompaniesBody"' in home.text
    assert 'id="fresherCommonCompaniesBody"' in home.text
    assert "New / Pending Startups Queue" in home.text
    assert "All Processed Startups (Merged After Run)" in home.text
    assert "internship" not in home.text.lower()
    # Primary outreach buttons sit directly ON TOP of the fresherLog window
    assert home.text.index('id="fStartBtn"') < home.text.index('id="fresherLog"')
    assert home.text.index('id="fDiscoverBtn"') < home.text.index('id="fresherLog"')
    assert home.text.index('id="fStopBtn"') < home.text.index('id="fresherLog"')

    cfg_res = client.post(
        "/api/fresher/config",
        json={
            "locations": "Hyderabad, Remote",
            "preferred_industries": "AI, Cloud, SaaS",
            "job_preference": "Software Intern, Python",
            "outreach_mode": "review",
            "requests_per_company": 2,
            "send_without_note_on_quota": True,
        },
    )
    assert cfg_res.status_code == 200
    loaded_cfg = client.get("/api/fresher/config").json()
    assert loaded_cfg["locations"] == "Hyderabad, Remote"
    assert loaded_cfg["preferred_industries"] == "AI, Cloud, SaaS"
    assert loaded_cfg["job_preference"] == "Software Intern, Python"

    add_res = client.post(
        "/api/fresher/companies/manual",
        json={"company_name": "FreshSpark AI", "linkedin_url": "https://www.linkedin.com/company/freshspark/"},
    )
    assert add_res.status_code == 200
    cid = add_res.json()["id"]

    assert client.post(f"/api/fresher/companies/{cid}/approve", json={"approved": False}).json()["ok"] is True
    tracker = client.get("/api/fresher/tracker").json()
    assert tracker["companies"][0]["company_name"] == "FreshSpark AI"
    assert tracker["companies"][0]["approved"] is False

    # Re-approve and exercise full /api/fresher/start button -> runner -> outreach_company flow
    assert client.post(f"/api/fresher/companies/{cid}/approve", json={"approved": True}).json()["ok"] is True

    import desktop_agent.jobs.fresher_outreach as fo_mod
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse

    class _FakeLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="Hi! Congrats on FreshSpark AI's launch. Excited for a Software Intern role.")

    state = {"url": "https://www.linkedin.com/feed/"}
    fake_page = MagicMock()
    fake_page.url = state["url"]
    fake_page.goto.side_effect = lambda url, **_kw: (state.__setitem__("url", url), setattr(fake_page, "url", url))

    def make_btn(name):
        b = MagicMock()
        b.is_visible.return_value = True
        b.get_attribute.return_value = f"Invite {name} to connect"
        return b

    btns = [make_btn("Neha Founder"), make_btn("Rohan Lead")]
    btn_group = MagicMock()
    btn_group.count.return_value = len(btns)
    btn_group.nth.side_effect = lambda i: btns[i]

    modal = MagicMock()
    modal.inner_text.return_value = "Add a note to your invitation"
    note_btn = MagicMock(count=MagicMock(return_value=1), is_visible=MagicMock(return_value=True), is_enabled=MagicMock(return_value=True))
    textarea = MagicMock(count=MagicMock(return_value=1))
    send_btn = MagicMock(count=MagicMock(return_value=1), is_enabled=MagicMock(return_value=True))
    modal.locator.side_effect = lambda sel: MagicMock(
        first=note_btn if "Add a note" in sel else (textarea if "textarea" in sel else send_btn),
        count=MagicMock(return_value=0),
    )

    def page_loc(sel):
        if "Invite " in sel:
            return btn_group if "keywords=Founder" in state["url"] else MagicMock(count=MagicMock(return_value=0))
        m = MagicMock()
        m.count.return_value = 0
        if "dialog:visible" in sel:
            m.first = modal
        return m

    fake_page.locator.side_effect = page_loc
    fake_ctx = MagicMock()
    fake_ctx.pages = [fake_page]

    class _FakePW:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(fo_mod, "create_llm_client", lambda _cfg: _FakeLLM())
    monkeypatch.setattr(fo_mod, "linux_xvfb_display", lambda start_openbox=False: nullcontext(None))
    monkeypatch.setattr(fo_mod, "sync_playwright", lambda: _FakePW())
    monkeypatch.setattr(fo_mod, "launch_persistent_browser", lambda *a, **kw: fake_ctx)

    start_res = client.post("/api/fresher/start", json={"provider": "openai", "model": "test-model"})
    assert start_res.status_code == 200
    assert start_res.json()["ok"] is True
    assert start_res.json()["run_id"]

    # Wait briefly for background outreach thread to complete
    for _ in range(40):
        tr = client.get("/api/fresher/tracker").json()
        if not tr["running"] and tr["stats"]["invites_sent"] >= 2:
            break
        time.sleep(0.1)

    final_tr = client.get("/api/fresher/tracker").json()
    assert final_tr["running"] is False
    assert final_tr["stats"]["invites_sent"] == 2
    assert {r["person_name"] for r in final_tr["outreach_logs"]} == {"Neha Founder", "Rohan Lead"}

    csv_res = client.get("/api/fresher/export.csv")
    assert csv_res.status_code == 200
    assert "FreshSpark AI" in csv_res.text


def test_fresher_outreach_clicks_employees_count_link_after_keywords(tmp_path):
    class _PitchLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="Hi, congrats on AgentPhone's launch! Would love to connect for an internship.")

    db = JobTrackerDB(tmp_path / "emp_count.db")
    rec = RunRecorder.create(tmp_path / "runs", "Employees count link")
    cfg = FresherOutreachConfig(
        target_roles=["Founder / CEO / CTO"],
        requests_per_company=3,
        send_without_note_on_quota=True,
    )
    engine = FresherOutreachEngine(
        profile=JobProfile(keywords="Python, AI"),
        outreach_cfg=cfg,
        tracker=db,
        llm=_PitchLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        user_id="usr_emp",
        profile_dir=tmp_path / "pw_emp",
    )

    state = {"url": "", "visited": [], "clicked_emp": False}
    fake_page = MagicMock()

    def _goto(url, **_kw):
        state["url"] = url
        state["visited"].append(url)
        fake_page.url = url

    fake_page.goto.side_effect = _goto

    def make_btn(name):
        b = MagicMock()
        b.is_visible.return_value = True
        b.get_attribute.return_value = f"Invite {name} to connect"
        return b

    emp_search_btns = [make_btn("Jane CoFounder"), make_btn("Sam Engineer"), make_btn("Kiran Builder")]
    emp_list_loc = MagicMock()
    emp_list_loc.count.return_value = len(emp_search_btns)
    emp_list_loc.nth.side_effect = lambda i: emp_search_btns[i]

    emp_count_link = MagicMock()
    emp_count_link.count.return_value = 1
    emp_count_link.get_attribute.return_value = 'https://www.linkedin.com/search/results/people/?currentCompany=%5B"9999"%5D'

    def _click_emp(**_kw):
        state["clicked_emp"] = True
        _goto('https://www.linkedin.com/search/results/people/?currentCompany=%5B"9999"%5D')

    emp_count_link.click.side_effect = _click_emp

    modal = MagicMock()
    modal.inner_text.return_value = "Add a note to your invitation"
    note_btn = MagicMock(count=MagicMock(return_value=1), is_visible=MagicMock(return_value=True), is_enabled=MagicMock(return_value=True))
    textarea = MagicMock(count=MagicMock(return_value=1))
    send_btn = MagicMock(count=MagicMock(return_value=1), is_enabled=MagicMock(return_value=True))
    modal.locator.side_effect = lambda sel: MagicMock(
        first=note_btn if "Add a note" in sel else (textarea if "textarea" in sel else send_btn),
        count=MagicMock(return_value=0),
    )

    def page_loc(sel):
        if "currentCompany" in sel and "search/results/people" in sel:
            m = MagicMock()
            m.first = emp_count_link if "/people/" in state["url"] or state["url"].endswith("/agentphone/") else MagicMock(count=MagicMock(return_value=0))
            return m
        if "Invite " in sel:
            if "/search/results/people/?currentCompany=" in state["url"]:
                return emp_list_loc
            return MagicMock(count=MagicMock(return_value=0))
        m = MagicMock()
        m.count.return_value = 0
        if "dialog:visible" in sel:
            m.first = modal
        return m

    fake_page.locator.side_effect = page_loc

    sent = engine.outreach_company(
        fake_page,
        {
            "company_name": "AgentPhone",
            "linkedin_url": "https://www.linkedin.com/company/agentphone/",
            "funding_round": "Pre-Seed",
        },
    )
    assert state["clicked_emp"] is True
    assert sent == 3
    logs = db.list_fresher_outreach_logs("AgentPhone", user_id="usr_emp")
    assert {r["person_name"] for r in logs} == {"Jane CoFounder", "Sam Engineer", "Kiran Builder"}


def test_fresher_outreach_opens_profile_more_connect_when_cards_show_follow_or_message(tmp_path):
    class _PitchLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="Hi Loic, congrats on Coprod! Looking for an Engineering Internship.")

    db = JobTrackerDB(tmp_path / "more_conn.db")
    rec = RunRecorder.create(tmp_path / "runs", "More connect fallback")
    cfg = FresherOutreachConfig(
        target_roles=["Founder / CEO / CTO"],
        requests_per_company=2,
        send_without_note_on_quota=True,
    )
    engine = FresherOutreachEngine(
        profile=JobProfile(keywords="Python, Robotics"),
        outreach_cfg=cfg,
        tracker=db,
        llm=_PitchLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        user_id="usr_coprod",
        profile_dir=tmp_path / "pw_coprod",
    )

    state = {"url": "", "prof_url": "", "more_clicked": False}
    fake_page = MagicMock()
    prof_page = MagicMock()
    fake_page.context.new_page.return_value = prof_page

    def _goto_main(url, **_kw):
        state["url"] = url
        fake_page.url = url

    fake_page.goto.side_effect = _goto_main

    emp_count_link = MagicMock()
    emp_count_link.count.return_value = 1
    emp_count_link.get_attribute.return_value = 'https://www.linkedin.com/search/results/people/?currentCompany=%5B"101781384"%5D'
    emp_count_link.click.side_effect = lambda **_kw: _goto_main(
        'https://www.linkedin.com/search/results/people/?currentCompany=%5B"101781384"%5D'
    )

    def _main_evaluate(script, *_a):
        if "/in/" in str(script):
            if "currentCompany" in state["url"]:
                return [
                    {"name": "Loïc Delineau", "href": "https://www.linkedin.com/in/loicdelineau", "cardText": "Building coprod Inc."},
                    {"name": "Vincent Nguyen", "href": "https://www.linkedin.com/in/tvvincent-nguyen", "cardText": "CTO @ coprod"},
                ]
            return []
        return {}

    fake_page.evaluate.side_effect = _main_evaluate

    def main_loc(sel):
        m = MagicMock()
        m.count.return_value = 0
        if "currentCompany" in sel and "search/results/people" in sel:
            m.first = emp_count_link if ("/people/" in state["url"] or state["url"].endswith("/coprod-inc/")) else MagicMock(count=MagicMock(return_value=0))
        return m

    fake_page.locator.side_effect = main_loc

    # Profile page has NO direct Connect button, only More -> Connect dropdown item
    prof_page.goto.side_effect = lambda url, **_kw: state.__setitem__("prof_url", url)
    more_btn = MagicMock(count=MagicMock(return_value=1), is_visible=MagicMock(return_value=True))
    more_btn.click.side_effect = lambda **_kw: state.__setitem__("more_clicked", True)
    menu_conn = MagicMock(count=MagicMock(return_value=1), is_visible=MagicMock(return_value=True))

    modal = MagicMock()
    modal.inner_text.return_value = "Add a note to your invitation"
    note_btn = MagicMock(count=MagicMock(return_value=1), is_visible=MagicMock(return_value=True), is_enabled=MagicMock(return_value=True))
    textarea = MagicMock(count=MagicMock(return_value=1))
    send_btn = MagicMock(count=MagicMock(return_value=1), is_enabled=MagicMock(return_value=True))
    modal.locator.side_effect = lambda sel: MagicMock(
        first=note_btn if "Add a note" in sel else (textarea if "textarea" in sel else send_btn),
        count=MagicMock(return_value=0),
    )

    def prof_loc(sel):
        m = MagicMock()
        m.count.return_value = 0
        if sel == "main button:visible":
            filtered = MagicMock()
            filtered.first = more_btn
            m.filter.return_value = filtered
        elif "More" in sel:
            m.first = more_btn
        elif "[role='menu']" in sel:
            m.first = menu_conn
        elif "dialog:visible" in sel:
            m.first = modal
        else:
            m.first = MagicMock(count=MagicMock(return_value=0))
        return m

    prof_page.locator.side_effect = prof_loc

    sent = engine.outreach_company(
        fake_page,
        {
            "company_name": "Coprod",
            "linkedin_url": "https://www.linkedin.com/company/coprod-inc/",
            "funding_round": "Seed",
        },
    )
    assert sent == 2
    assert state["more_clicked"] is True
    logs = db.list_fresher_outreach_logs("Coprod", user_id="usr_coprod")
    assert {r["person_name"] for r in logs} == {"Loïc Delineau", "Vincent Nguyen"}


def test_discovery_auto_selects_all_even_in_review_and_autopilot_ignores_old_unchecked(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from datetime import datetime, timedelta, timezone
    import desktop_agent.jobs.fresher_outreach as fo_mod

    now = datetime.now(timezone.utc)
    recent_rfc = (now - timedelta(days=2)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Startup News</title>
      <item>
        <title>BeamPulse AI raises $3M Seed round</title>
        <link>https://example.com/beampulse</link>
        <description>AI workflow startup</description>
        <pubDate>{recent_rfc}</pubDate>
      </item>
    </channel></rss>"""

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text='{"companies":[{"idx":0,"company_name":"BeamPulse AI","funding_round":"Seed","amount":"$3M","location":"India","sector":"AI SaaS","fit_score":85}]}')

    db = JobTrackerDB(tmp_path / "auto_sel.db")
    review_cfg = FresherOutreachConfig(outreach_mode="review", min_fit_score=40)
    res_rev = discover_funded_companies(
        llm=_DummyLLM(),
        tracker=db,
        profile=JobProfile(keywords="Python, AI"),
        cfg=review_cfg,
        user_id="usr_rev",
        fetcher=lambda _u: rss_xml,
    )
    assert len(res_rev) == 1
    assert res_rev[0]["approved"] is True

    # Auto-Pilot still contacts discovered startups even if an earlier DB row had approved=False
    db.upsert_funded_company(
        company_name="Aries Global",
        user_id="usr_auto",
        linkedin_url="https://www.linkedin.com/company/aries-global/",
        fit_score=90,
        approved=False,
        status="discovered",
    )
    rec = RunRecorder.create(tmp_path / "runs", "Autopilot")
    auto_cfg = FresherOutreachConfig(outreach_mode="auto", max_companies_per_run=1, min_fit_score=40)
    engine = FresherOutreachEngine(
        profile=JobProfile(keywords="Python"),
        outreach_cfg=auto_cfg,
        tracker=db,
        llm=_DummyLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        user_id="usr_auto",
        profile_dir=tmp_path / "pw_auto",
    )
    fake_page = MagicMock()
    fake_page.url = "https://www.linkedin.com/feed/"
    fake_page.locator.return_value.count.return_value = 0
    fake_ctx = MagicMock()
    fake_ctx.pages = [fake_page]

    class _FakePW:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(fo_mod, "linux_xvfb_display", lambda start_openbox=False: nullcontext(None))
    monkeypatch.setattr(fo_mod, "sync_playwright", lambda: _FakePW())
    monkeypatch.setattr(fo_mod, "launch_persistent_browser", lambda *a, **kw: fake_ctx)
    monkeypatch.setattr(engine, "outreach_company", lambda _p, c: 1 if c["company_name"] == "Aries Global" else 0)

    out = engine.run_once()
    assert out == {"companies_processed": 1, "invites_sent": 1}


def test_clean_startup_name_vc_filter_and_requeue_logging(tmp_path):
    assert clean_startup_name("Network visibility startup NetBox Labs") == "NetBox Labs"
    assert clean_startup_name("AI rollup startup Aries Global") == "Aries Global"
    assert clean_startup_name("Mumbai brothers-founded AgentPhone") == "AgentPhone"
    assert clean_startup_name("Startup AgentPhone") == "AgentPhone"
    assert clean_startup_name("ZapCloud AI") == "ZapCloud AI"

    now = datetime.now(timezone.utc)
    recent_rfc = (now - timedelta(days=1)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Startup News</title>
      <item>
        <title>Network visibility startup NetBox Labs raises $85M Series B for cloud AI</title>
        <link>https://example.com/netbox</link>
        <description>AI software startup building cloud network automation.</description>
        <pubDate>{recent_rfc}</pubDate>
      </item>
      <item>
        <title>T. Rowe Price raises $880M for late-stage startups</title>
        <link>https://example.com/trowe</link>
        <description>Asset manager growth fund for startups.</description>
        <pubDate>{recent_rfc}</pubDate>
      </item>
    </channel></rss>"""

    class _FailLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            raise RuntimeError("boom")

    db = JobTrackerDB(tmp_path / "clean.db")
    db.upsert_funded_company(company_name="NetBox Labs", user_id="u1", fit_score=60, status="contacted")

    logs: list[str] = []
    cfg = FresherOutreachConfig(locations="Remote", preferred_industries="AI, Cloud", min_fit_score=40)
    res = discover_funded_companies(
        llm=_FailLLM(),
        tracker=db,
        profile=JobProfile(keywords="Python, Cloud"),
        cfg=cfg,
        user_id="u1",
        on_log=logs.append,
        fetcher=lambda _u: rss_xml,
    )

    assert len(res) == 1
    assert res[0]["company_name"] == "NetBox Labs"
    assert res[0]["status"] == "contacted"
    assert any("falling back to heuristic" in m for m in logs)
    assert any("already processed earlier; 0 new startup(s) added to queue" in m for m in logs)


def test_fresher_outreach_reports_skipped_when_people_tab_missing(tmp_path, monkeypatch):
    from contextlib import nullcontext
    import desktop_agent.jobs.fresher_outreach as fo_mod

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="ok")

    db = JobTrackerDB(tmp_path / "skip.db")
    db.upsert_funded_company(company_name="MissingCo", user_id="u_skip", fit_score=80, approved=True, status="discovered")
    rec = RunRecorder.create(tmp_path / "runs", "SkipTest")
    engine = FresherOutreachEngine(
        profile=JobProfile(keywords="Python"),
        outreach_cfg=FresherOutreachConfig(outreach_mode="review", min_fit_score=40),
        tracker=db,
        llm=_DummyLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        user_id="u_skip",
        profile_dir=tmp_path / "pw_skip",
    )

    fake_page = MagicMock()
    fake_page.url = "https://www.linkedin.com/feed/"
    fake_page.locator.return_value.count.return_value = 0
    fake_ctx = MagicMock()
    fake_ctx.pages = [fake_page]

    class _FakePW:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(fo_mod, "linux_xvfb_display", lambda start_openbox=False: nullcontext(None))
    monkeypatch.setattr(fo_mod, "sync_playwright", lambda: _FakePW())
    monkeypatch.setattr(fo_mod, "launch_persistent_browser", lambda *a, **kw: fake_ctx)
    monkeypatch.setattr(engine._helper, "_ensure_linkedin_login", lambda _p: True)
    monkeypatch.setattr(engine._helper, "_resolve_company_people_base", lambda *_a, **_kw: "")

    out = engine.run_once()
    assert out == {"companies_processed": 0, "companies_skipped": 1, "invites_sent": 0}
    assert db.list_funded_companies(user_id="u_skip")[0]["status"] == "skipped"


def test_fresher_outreach_handles_instant_connect_pending_and_intercepted_click(tmp_path):
    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="ok")

    db = JobTrackerDB(tmp_path / "inst_fo.db")
    rec = RunRecorder.create(tmp_path / "runs", "InstFresherTest")
    engine = FresherOutreachEngine(
        profile=JobProfile(keywords="Python"),
        outreach_cfg=FresherOutreachConfig(outreach_mode="auto", requests_per_company=2),
        tracker=db,
        llm=_DummyLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        user_id="usr_inst_fo",
        profile_dir=tmp_path / "pw_inst_fo",
    )

    state = {"clicked": False}
    conn_btn = MagicMock()
    conn_btn.is_visible.return_value = True
    conn_btn.get_attribute.return_value = "Invite Rhea Kapoor to connect"

    def _btn_eval(js, *_a):
        if "scrollIntoView" in js:
            return None
        if "!el || !el.isConnected" in js:
            return state["clicked"]
        return {"name": "Rhea Kapoor", "href": "https://www.linkedin.com/in/rhea-kapoor", "cardText": "Founder"}

    # Simulate normal click timing out under sticky header, recovered by force=True
    conn_btn.evaluate.side_effect = _btn_eval
    conn_btn.click.side_effect = [TimeoutError("sticky header"), state.__setitem__("clicked", True)]

    btn_group = MagicMock()
    btn_group.count.return_value = 1
    btn_group.nth.return_value = conn_btn

    pend_btn = MagicMock()
    pend_btn.get_attribute.return_value = "Pending, click to withdraw invitation sent to Rhea Kapoor"
    pend_group = MagicMock()
    pend_group.count.side_effect = lambda: 1 if state["clicked"] else 0
    pend_group.nth.return_value = pend_btn

    empty_loc = MagicMock(count=MagicMock(return_value=0), first=MagicMock(count=MagicMock(return_value=0)))
    page = MagicMock()
    page.url = "https://www.linkedin.com/company/zapcloud/people/"
    page.locator.side_effect = lambda sel: (
        btn_group if "Invite " in sel else (pend_group if "Pending" in sel else empty_loc)
    )
    engine._handle_connect_modal = MagicMock(return_value=(False, False))

    sent, hard_stop = engine._invite_from_page(
        page, {"company_name": "ZapCloud AI"}, "Founder / CTO / CEO", 1, set(), 9999999999.0
    )
    assert sent == 1
    assert hard_stop is False
    logs = db.list_fresher_outreach_logs("ZapCloud AI", user_id="usr_inst_fo")
    assert len(logs) == 1
    assert logs[0]["person_name"] == "Rhea Kapoor"
    assert logs[0]["sent_with_note"] is False

