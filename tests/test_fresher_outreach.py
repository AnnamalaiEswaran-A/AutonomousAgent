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

    in_feeds = build_discovery_feed_urls("India, Remote", 14)
    assert any("Inc42" in label for label, _ in in_feeds)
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
                                "fit_reason": "Matches Python/React stack and India preference",
                            }
                        ]
                    }
                )
            )

    db = JobTrackerDB(tmp_path / "disc.db")
    cfg = FresherOutreachConfig(locations="India", funding_window_days=30, outreach_mode="auto", min_fit_score=50)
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
    monkeypatch.setenv("JOB_TRACKER_DB", str(tmp_path / "web_fresher.db"))
    app = create_app(AppConfig())
    client = TestClient(app)

    home = client.get("/")
    assert home.status_code == 200
    assert "Fresher Startups" in home.text

    cfg_res = client.post(
        "/api/fresher/config",
        json={"locations": "Hyderabad, Remote", "outreach_mode": "review", "send_without_note_on_quota": True},
    )
    assert cfg_res.status_code == 200
    assert client.get("/api/fresher/config").json()["locations"] == "Hyderabad, Remote"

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

    csv_res = client.get("/api/fresher/export.csv")
    assert csv_res.status_code == 200
    assert "FreshSpark AI" in csv_res.text
