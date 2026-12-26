"""Tests for the Job Hunter tracker DB, tools, prompts, and dashboard endpoints."""

from fastapi.testclient import TestClient

from desktop_agent.actions.registry import ToolExecutionContext, execute_tool
from desktop_agent.config import AppConfig
from desktop_agent.jobs.prompts import build_job_hunt_task
from desktop_agent.jobs.tracker import JobProfile, JobTrackerDB
from desktop_agent.ui.web_server import create_app


def test_job_tracker_db_and_referral_counts(tmp_path):
    db = JobTrackerDB(tmp_path / "tracker.db")
    assert db.has_applied("Acme Corp", ".NET Developer") is False

    app_id = db.record_application(
        platform="linkedin",
        company="Acme Corp",
        job_title=".NET Developer",
        job_url="https://www.linkedin.com/jobs/view/12345",
    )
    assert app_id > 0
    assert db.has_applied(company="Acme Corp", job_title=".NET Developer") is True
    assert db.has_applied(job_url="https://www.linkedin.com/jobs/view/12345") is True

    db.record_referral("Acme Corp", "Alice HR", "HR / Recruiter", ".NET Developer")
    db.record_referral("Acme Corp", "Bob CEO", "Founder / CEO", ".NET Developer")
    db.record_referral("Acme Corp", "Carol Dev", "Same Role Employee", ".NET Developer")

    apps = db.list_applications()
    assert len(apps) == 1
    assert apps[0]["company"] == "Acme Corp"
    assert apps[0]["referral_count"] == 3
    assert apps[0]["referral_breakdown"] == {
        "HR / Recruiter": 1,
        "Founder / CEO": 1,
        "Same Role Employee": 1,
    }

    stats = db.get_summary_stats()
    assert stats["total_applied"] == 1
    assert stats["total_referrals"] == 3
    assert stats["companies_count"] == 1

    csv_text = db.export_csv()
    assert "Acme Corp" in csv_text
    assert "3" in csv_text


def test_job_tools_via_registry(tmp_path):
    db = JobTrackerDB(tmp_path / "tools.db")
    ctx = ToolExecutionContext(job_tracker=db)

    chk1 = execute_tool("check_already_applied", {"company": "Contoso", "job_title": "SDE"}, ctx)
    assert chk1 == {"ok": True, "already_applied": False}

    rec = execute_tool(
        "record_job_application",
        {"platform": "naukri", "company": "Contoso", "job_title": "SDE", "job_url": "https://naukri.com/job/9"},
        ctx,
    )
    assert rec["ok"] is True

    chk2 = execute_tool("check_already_applied", {"company": "Contoso", "job_title": "SDE"}, ctx)
    assert chk2 == {"ok": True, "already_applied": True}

    ref = execute_tool(
        "record_referral_sent",
        {"company": "Contoso", "person_name": "Rajesh", "role_category": "Founder / CEO", "job_title": "SDE"},
        ctx,
    )
    assert ref["ok"] is True


def test_build_job_hunt_task_includes_resume_and_platforms():
    profile = JobProfile(
        resume_path="C:\\Downloads\\Resume.pdf",
        resume_text="2 years experience in .NET Core, C#, React, Vue.js",
        keywords=".NET, C#",
        platforms=["linkedin", "naukri"],
    )
    prompt = build_job_hunt_task(profile)
    assert "f_AL=true" in prompt
    assert "naukri.com" in prompt
    assert "2 years experience in .NET Core" in prompt
    assert "HR / Recruiter" in prompt


def test_job_hunter_web_endpoints(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = AppConfig()
    cfg.logging.runs_dir = str(tmp_path / "runs")
    app = create_app(cfg)
    client = TestClient(app)

    home = client.get("/")
    assert home.status_code == 200
    assert "Job Hunter (LinkedIn & Naukri)" in home.text

    save_res = client.post(
        "/api/jobs/profile",
        json={
            "keywords": ".NET, C#, SQL",
            "experience_years": "2",
            "expected_ctc": "12",
            "notice_period_days": "30",
            "platforms": ["linkedin", "naukri"],
        },
    )
    assert save_res.status_code == 200

    tracker_res = client.get("/api/jobs/tracker")
    assert tracker_res.status_code == 200
    assert tracker_res.json()["stats"]["total_applied"] == 0

    csv_res = client.get("/api/jobs/export.csv")
    assert csv_res.status_code == 200
    assert "Referrals Sent" in csv_res.text


def test_clean_resume_path_and_playwright_qa(tmp_path):
    import threading
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.jobs.resume import clean_resume_path
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    assert str(clean_resume_path('"C:\\Users\\acer\\Downloads\\Annamalai Resume.pdf"')).endswith("Annamalai Resume.pdf")

    class _MockFormLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(
                text='{"answers":{"inp_0":{"status":"ok","value":"2"}},"questions_for_user":[{"field_id":"inp_1","question":"Expected monthly USD?"}]}',
                tool_calls=[],
            )

    db = JobTrackerDB(tmp_path / "qa.db")
    rec = RunRecorder.create(tmp_path / "runs", "QA test")
    asked = []
    hunter = PlaywrightJobHunter(
        profile=JobProfile(experience_years="2", auto_fill_all=False),
        tracker=db,
        llm=_MockFormLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda q: asked.append(q) or "2500",
        profile_dir=tmp_path / "pw",
    )
    fields = [
        {"id": "inp_0", "kind": "number", "label": "Years of .NET experience", "value": "", "options": []},
        {"id": "inp_1", "kind": "text", "label": "Expected monthly USD", "value": "", "options": []},
    ]
    ans = hunter._resolve_field_answers(fields)
    assert ans == {"inp_0": "2", "inp_1": "2500"}
    assert len(asked) == 1

    # Second time asking same question reuses qa_cache without prompting user again
    ans2 = hunter._resolve_field_answers([fields[1]])
    assert ans2 == {"inp_1": "2500"}
    assert len(asked) == 1

    # With auto_fill_all=True (default), never prompts user for screening questions
    asked_auto = []
    hunter_auto = PlaywrightJobHunter(
        profile=JobProfile(experience_years="2", auto_fill_all=True),
        tracker=db,
        llm=_MockFormLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda q: asked_auto.append(q) or "x",
        profile_dir=tmp_path / "pw_auto",
    )
    ans_auto = hunter_auto._resolve_field_answers(fields)
    assert ans_auto == {"inp_0": "2"}
    assert asked_auto == []


def test_naukri_chatbot_handles_questions_and_completes(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _ChatLLM(BaseLLMClient):
        def __init__(self):
            self.calls = 0

        def generate(self, system_prompt, messages, tools):
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(text='{"action":"ask_user","question":"What is your current CTC?"}')
            return LLMResponse(text='{"action":"done"}')

    fake_page = MagicMock()
    fake_page.inner_text.return_value = "Please answer the below questions"
    fake_page.evaluate.return_value = {"text": "What is your current CTC?", "chips": [], "inputs": [{"idx": 0}]}
    fake_page.locator.return_value.first.count.return_value = 1

    db = JobTrackerDB(tmp_path / "naukri.db")
    rec = RunRecorder.create(tmp_path / "runs", "Naukri chat")
    asked = []
    hunter = PlaywrightJobHunter(
        profile=JobProfile(),
        tracker=db,
        llm=_ChatLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda q: asked.append(q) or "9 LPA",
        profile_dir=tmp_path / "pw2",
    )
    assert hunter._handle_naukri_chatbot(fake_page, ".NET Dev", "Webashlar") is True
    assert asked == ["What is your current CTC?"]


def test_send_linkedin_referrals_uses_scoped_modal_and_handles_weekly_limit(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="{}")

    db = JobTrackerDB(tmp_path / "refs.db")
    rec = RunRecorder.create(tmp_path / "runs", "Referral test")
    hunter = PlaywrightJobHunter(
        profile=JobProfile(enable_referrals=True, referrals_per_company=2, referral_targets=["HR / Recruiter"]),
        tracker=db,
        llm=_DummyLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_ref",
    )

    fake_page = MagicMock()
    fake_page.url = "https://www.linkedin.com/company/acme/people/?keywords=HR"

    connect_btn = MagicMock()
    connect_btn.is_visible.return_value = True
    connect_btn.get_attribute.return_value = "Invite Alice Smith to connect"

    connect_locator = MagicMock()
    connect_locator.count.return_value = 1
    connect_locator.nth.return_value = connect_btn

    modal = MagicMock()
    modal.inner_text.return_value = "Add a note to your invitation?"
    modal.locator.return_value.count.return_value = 0  # no email input

    note_btn = MagicMock()
    note_btn.count.return_value = 1
    note_btn.is_visible.return_value = True
    note_btn.is_enabled.return_value = True

    textarea = MagicMock()
    textarea.count.return_value = 1

    send_btn = MagicMock()
    send_btn.count.return_value = 1
    send_btn.is_enabled.return_value = True

    def modal_sublocator(selector):
        sub = MagicMock()
        if "Add a note" in selector:
            sub.first = note_btn
        elif "textarea" in selector:
            sub.first = textarea
        elif "Send invitation" in selector:
            sub.first = send_btn
        else:
            sub.count.return_value = 0
        return sub

    modal.locator.side_effect = modal_sublocator

    def page_locator(selector):
        loc = MagicMock()
        if "Invite " in selector:
            return connect_locator
        if "dialog:visible" in selector:
            loc.first = modal
            return loc
        return loc

    fake_page.locator.side_effect = page_locator

    sent = hunter._send_linkedin_referrals(fake_page, "https://www.linkedin.com/company/acme/", "Acme", ".NET Dev")
    assert sent == 1
    refs = db.list_referrals("Acme")
    assert len(refs) == 1
    assert refs[0]["person_name"] == "Alice Smith"
    assert refs[0]["role_category"] == "HR / Recruiter"
    textarea.fill.assert_called_once()
    send_btn.click.assert_called_once()

    # Weekly limit short-circuits immediately
    modal.inner_text.return_value = "You have reached the weekly invitation limit."
    sent2 = hunter._send_linkedin_referrals(fake_page, "https://www.linkedin.com/company/acme/", "Acme", ".NET Dev")
    assert sent2 == 0


def test_hunt_linkedin_no_referral_or_nameerror_when_easy_apply_not_submitted(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="{}")

    db = JobTrackerDB(tmp_path / "li.db")
    rec = RunRecorder.create(tmp_path / "runs", "LinkedIn test")
    hunter = PlaywrightJobHunter(
        profile=JobProfile(enable_referrals=True, max_jobs_per_cycle=5),
        tracker=db,
        llm=_DummyLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_li",
    )

    referral_calls = []
    hunter._ensure_linkedin_login = lambda _p: True  # type: ignore[method-assign]
    hunter._send_linkedin_referrals = lambda *a, **kw: referral_calls.append(a) or 0  # type: ignore[method-assign]

    fake_page = MagicMock()
    fake_page.url = "https://www.linkedin.com/jobs/search/?keywords=dotnet"
    fake_page.title.return_value = "Jobs | LinkedIn"
    fake_page.screenshot.return_value = b"jpg"
    fake_page.locator.return_value.first.count.return_value = 1
    fake_page.locator.return_value.first.is_visible.return_value = True
    # 1st evaluate: job_items (with duplicate jobId to verify dedup), 2nd: pane_txt, 3rd: detail
    fake_page.evaluate.side_effect = [
        [
            {"jobId": "4499", "componentKey": "job-card-component-ref-4499", "title": "DotNet Dev", "company": "DotNet Dev", "href": "https://www.linkedin.com/jobs/view/4499/"},
            {"jobId": "4499", "componentKey": "job-card-component-ref-4499", "title": "DotNet Dev", "company": "DotNet Dev", "href": "https://www.linkedin.com/jobs/view/4499/"},
        ],
        "DotNet Dev",
        {"title": "DotNet Dev", "company": "", "compHref": "", "pageTitle": "DotNet Dev | Quick Placements | LinkedIn"},
    ]

    # Easy Apply modal never opens -> wait_for_selector raises on modal_wait_sel
    def wait_for_selector_side_effect(sel, **_kw):
        if "Submit application" in sel:
            raise TimeoutError("modal did not open")
        return None

    fake_page.wait_for_selector.side_effect = wait_for_selector_side_effect

    logs = []
    hunter._log = lambda msg, **_kw: logs.append(msg)  # type: ignore[method-assign]

    applied = hunter._hunt_linkedin(fake_page, 0)
    assert applied == 0
    assert referral_calls == []
    assert any("Easy Apply modal did not open for DotNet Dev at Quick Placements" in m for m in logs)
    assert not any("LinkedIn card error" in m for m in logs)


def test_extract_hr_emails_and_tracker_persistence(tmp_path):
    from desktop_agent.jobs.playwright_hunter import extract_hr_emails

    jd = """
    Hiring .NET Developer! Send resume to careers@acme.in or john.doe@acme.in.
    Ignore noreply@naukri.com, test@example.com, and icon@2x.png.
    """
    emails = extract_hr_emails(jd)
    assert emails == ["careers@acme.in", "john.doe@acme.in"]

    db = JobTrackerDB(tmp_path / "hr.db")
    db.record_hr_contact(company="Acme", hr_email="careers@acme.in", job_title=".NET Dev", platform="linkedin")
    db.record_hr_contact(company="Acme", hr_email="careers@acme.in", job_title=".NET Dev", platform="linkedin")
    db.record_application(
        platform="linkedin",
        company="Acme",
        job_title=".NET Dev",
        job_url="https://linkedin.com/jobs/view/99",
        hr_email="careers@acme.in",
    )
    assert db.get_summary_stats()["hr_emails_count"] == 1
    assert db.list_applications()[0]["hr_email"] == "careers@acme.in"
    assert "careers@acme.in" in db.export_csv()


def test_evaluate_job_match_relevance_and_experience():
    from desktop_agent.jobs.playwright_hunter import evaluate_job_match

    profile = JobProfile(keywords=".NET, C#, SQL, React, Vue.js", experience_years="2")

    ok1, _ = evaluate_job_match("Full Stack Developer (.NET / C#)", "Requires 1-3 years of experience in .NET and SQL.", profile)
    assert ok1 is True

    ok2, _ = evaluate_job_match("DotNet Engineer", "10+ years established company. 2+ years in C# required. 4+ years cloud nice to have.", profile)
    assert ok2 is True

    ok3, reason3 = evaluate_job_match("Talent Acquisition Executive - Entry Level", "Recruiting HR coordination role.", profile)
    assert ok3 is False
    assert "Irrelevant" in reason3

    ok4, reason4 = evaluate_job_match("Senior .NET Developer", "Must have 4-6 years of experience in .NET Core.", profile)
    assert ok4 is False
    assert "Experience mismatch" in reason4

    ok5, reason5 = evaluate_job_match("Graduate Trainee (.NET)", "0-1 yrs experience.", profile, listed_exp="0-1 Yrs")
    assert ok5 is False
    assert "Experience mismatch" in reason5


def test_send_linkedin_referrals_falls_back_to_company_people_tab(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="{}")

    db = JobTrackerDB(tmp_path / "refs_fb.db")
    rec = RunRecorder.create(tmp_path / "runs", "Referral fallback")
    hunter = PlaywrightJobHunter(
        profile=JobProfile(enable_referrals=True, referrals_per_company=2, referral_targets=["HR / Recruiter"]),
        tracker=db,
        llm=_DummyLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_ref_fb",
    )

    state = {"url": ""}
    fake_page = MagicMock()

    def goto_side_effect(url, **_kw):
        state["url"] = url
        fake_page.url = url

    fake_page.goto.side_effect = goto_side_effect

    def make_btn(name):
        b = MagicMock()
        b.is_visible.return_value = True
        b.get_attribute.return_value = f"Invite {name} to connect"
        return b

    empty_loc = MagicMock()
    empty_loc.count.return_value = 0

    people_btns = [make_btn("Bob Dev"), make_btn("Carol QA")]
    people_loc = MagicMock()
    people_loc.count.return_value = 2
    people_loc.nth.side_effect = lambda idx: people_btns[idx]

    modal = MagicMock()
    modal.inner_text.return_value = "Add a note?"
    modal.locator.return_value.count.return_value = 0
    note_btn = MagicMock(is_visible=MagicMock(return_value=True), is_enabled=MagicMock(return_value=True))
    note_btn.count.return_value = 1
    textarea = MagicMock()
    textarea.count.return_value = 1
    send_btn = MagicMock(is_enabled=MagicMock(return_value=True))
    send_btn.count.return_value = 1

    def modal_sub(sel):
        sub = MagicMock()
        if "Add a note" in sel:
            sub.first = note_btn
        elif "textarea" in sel:
            sub.first = textarea
        elif "Send invitation" in sel:
            sub.first = send_btn
        else:
            sub.count.return_value = 0
        return sub

    modal.locator.side_effect = modal_sub

    def page_loc(sel):
        if "Invite " in sel:
            # Keyword search returns 0, but /people/ (no keywords) returns 2 employees
            if state["url"].endswith("/people/"):
                return people_loc
            return empty_loc
        loc = MagicMock()
        if "dialog:visible" in sel:
            loc.first = modal
        return loc

    fake_page.locator.side_effect = page_loc

    sent = hunter._send_linkedin_referrals(fake_page, "https://www.linkedin.com/company/acme/", "Acme", ".NET Dev")
    assert sent == 2
    refs = db.list_referrals("Acme")
    assert len(refs) == 2
    assert {r["person_name"] for r in refs} == {"Bob Dev", "Carol QA"}
    assert all(r["role_category"] == "Company Employee" for r in refs)


def test_hunt_linkedin_skips_experience_mismatch_and_saves_hr_email(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="{}")

    db = JobTrackerDB(tmp_path / "li_exp.db")
    rec = RunRecorder.create(tmp_path / "runs", "LinkedIn exp filter")
    hunter = PlaywrightJobHunter(
        profile=JobProfile(keywords=".NET, C#", experience_years="2", max_jobs_per_cycle=5),
        tracker=db,
        llm=_DummyLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_li_exp",
    )
    hunter._ensure_linkedin_login = lambda _p: True  # type: ignore[method-assign]

    fake_page = MagicMock()
    fake_page.url = "https://www.linkedin.com/jobs/search/?keywords=dotnet"
    fake_page.title.return_value = "Jobs | LinkedIn"
    fake_page.screenshot.return_value = b"jpg"
    fake_page.locator.return_value.first.count.return_value = 1
    fake_page.locator.return_value.first.is_visible.return_value = True
    fake_page.evaluate.side_effect = [
        [{"jobId": "777", "componentKey": "job-card-component-ref-777", "title": "Senior .NET Lead", "company": "Acme", "href": "https://www.linkedin.com/jobs/view/777/"}],
        "Senior .NET Lead",
        {
            "title": "Senior .NET Lead",
            "company": "Acme",
            "compHref": "https://www.linkedin.com/company/acme/",
            "pageTitle": "Senior .NET Lead | Acme | LinkedIn",
            "jdText": "Must have 5-8 years of .NET Core experience. Contact hr@acme.com.",
        },
    ]

    logs = []
    hunter._log = lambda msg, **_kw: logs.append(msg)  # type: ignore[method-assign]

    applied = hunter._hunt_linkedin(fake_page, 0)
    assert applied == 0
    assert any("Skipped job (Experience mismatch" in m for m in logs)
    assert db.list_hr_contacts()[0]["hr_email"] == "hr@acme.com"


def test_score_job_with_ai_uses_resume_and_handles_secondary_years():
    from desktop_agent.jobs.playwright_hunter import evaluate_job_match, score_job_with_ai
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse

    class _ScoreLLM(BaseLLMClient):
        def __init__(self, payload: str):
            self.payload = payload

        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text=self.payload)

    profile = JobProfile(
        keywords=".NET, C#",
        experience_years="2",
        min_match_score=50,
        resume_text="2 years experience in .NET Core, C#, TypeScript, React, REST API, SQL Server.",
    )

    jd_react = "Looking for a TypeScript & React Developer with REST API experience for 1-3 years to build modern UIs."
    res_good = score_job_with_ai(
        _ScoreLLM('{"match_score": 82, "experience_match": true, "required_experience": "1-3 yrs", "matched_skills": ["TypeScript", "React", "REST API"], "reason": "Strong frontend match with resume"}'),
        "Frontend Engineer",
        "Contoso",
        jd_react,
        profile,
    )
    assert res_good["ok"] is True
    assert res_good["score"] == 82
    assert "82/100" in res_good["reason"]

    res_low = score_job_with_ai(
        _ScoreLLM('{"match_score": 25, "experience_match": true, "required_experience": "2 yrs", "matched_skills": [], "reason": "Unrelated SAP role"}'),
        "SAP Consultant",
        "BigCo",
        jd_react,
        profile,
    )
    assert res_low["ok"] is False
    assert "25/100" in res_low["reason"]

    # Deterministic fallback: secondary 5+ yrs lead clause shouldn't override primary 2+ yrs requirement,
    # and resume skills (TypeScript/React) match even though keywords only say ".NET, C#"
    ok_fb, _ = evaluate_job_match(
        "Full Stack Developer",
        "2+ years in TypeScript and React required (5+ years lead experience is a bonus).",
        profile,
    )
    assert ok_fb is True


def test_send_linkedin_referrals_never_uses_global_people_search(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="{}")

    db = JobTrackerDB(tmp_path / "refs_strict.db")
    rec = RunRecorder.create(tmp_path / "runs", "Strict company tab")
    hunter = PlaywrightJobHunter(
        profile=JobProfile(enable_referrals=True, referrals_per_company=3, referral_targets=["HR / Recruiter"]),
        tracker=db,
        llm=_DummyLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_ref_strict",
    )

    visited: list[str] = []
    fake_page = MagicMock()
    fake_page.goto.side_effect = lambda url, **_kw: visited.append(url)
    fake_page.locator.return_value.count.return_value = 0

    sent = hunter._send_linkedin_referrals(fake_page, "https://www.linkedin.com/company/acme/jobs/", "Acme", ".NET Dev")
    assert sent == 0
    assert visited == [
        "https://www.linkedin.com/company/acme/people/?keywords=HR+Recruiter+Talent",
        "https://www.linkedin.com/company/acme/people/",
    ]
    assert all("/search/results/people/" not in u for u in visited)

    visited.clear()
    fake_page.evaluate.return_value = []
    sent_no_comp = hunter._send_linkedin_referrals(fake_page, "", "UnknownStartup", ".NET Dev")
    assert sent_no_comp == 0
    assert visited == ["https://www.linkedin.com/search/results/companies/?keywords=UnknownStartup"]
    assert all("/search/results/people/" not in u for u in visited)


def test_extract_modal_fields_root_selector_is_valid_css():
    from pathlib import Path

    src = Path("src/desktop_agent/jobs/playwright_hunter.py").read_text(encoding="utf-8")
    assert 'page.evaluate(_EXTRACT_MODAL_FIELDS_JS, "dialog[open], div.jobs-easy-apply-modal, div[role=\'dialog\']")' in src
    assert "page.evaluate(_EXTRACT_MODAL_FIELDS_JS, modal_sel)" not in src


def test_ai_recovery_receives_context_and_executes_actions(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    captured: list[dict] = []

    class _RecoveryLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            captured.append({"text": messages[0].text, "image_bytes": messages[0].image_bytes})
            return LLMResponse(
                text='{"analysis": "Notice period field needs filling before Next", "status": "recover", "actions": [{"type": "fill_by_label", "label": "Notice period", "value": "30"}, {"type": "click_text", "text": "Next"}]}'
            )

    db = JobTrackerDB(tmp_path / "rec.db")
    rec = RunRecorder.create(tmp_path / "runs", "AI Recovery test")
    hunter = PlaywrightJobHunter(
        profile=JobProfile(notice_period_days="30", experience_years="2"),
        tracker=db,
        llm=_RecoveryLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_rec",
    )

    fake_page = MagicMock()
    fake_page.screenshot.return_value = b"jpeg-screen"
    fake_page.evaluate.return_value = {
        "url": "https://www.linkedin.com/jobs/view/999/",
        "title": "DotNet Developer",
        "errors": ["Please enter a valid number"],
        "buttons": [{"text": "Next", "aria": "Continue", "disabled": False, "x": 700, "y": 600}],
        "inputs": [{"tag": "input", "type": "text", "label": "Notice period", "value": "", "checked": False, "x": 500, "y": 400}],
        "viewText": "Notice period required",
    }

    label_loc = MagicMock()
    label_loc.count.return_value = 1
    fake_page.get_by_label.return_value.first = label_loc

    btn_loc = MagicMock()
    btn_loc.count.return_value = 1
    fake_page.locator.return_value.first.count.return_value = 1
    fake_page.locator.return_value.first.locator.return_value.filter.return_value.first = btn_loc

    res = hunter._ask_ai_recovery_action(
        fake_page,
        "LinkedIn Easy Apply step 2",
        "DotNet Developer",
        "Acme",
        "Validation error on Notice period",
        fields=[{"id": "inp_0", "label": "Notice period", "value": ""}],
    )
    assert res["status"] == "recover"
    assert res["executed"] == 2
    assert captured[0]["image_bytes"] == b"jpeg-screen"
    assert "Please enter a valid number" in captured[0]["text"]
    assert "Validation error on Notice period" in captured[0]["text"]
    label_loc.fill.assert_called_once_with("30", timeout=3000)
    btn_loc.click.assert_called_once_with(timeout=3500)


def test_resolve_month_year_selects_and_fieldset_nth_and_maxlen(tmp_path):
    import json
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    asked_ids = []

    class _FieldLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            asked_ids.append(messages[0].text)
            return LLMResponse(
                text=json.dumps({
                    "answers": {
                        "sel_0": {"status": "ok", "value": "October"},
                        "inp_0": {"status": "ok", "value": "A" * 500},
                        "fs_1": {"status": "ok", "value": "Yes"},
                    },
                    "questions_for_user": [],
                })
            )

    hunter = PlaywrightJobHunter(
        profile=JobProfile(),
        tracker=JobTrackerDB(tmp_path / "f.db"),
        llm=_FieldLLM(),
        recorder=RunRecorder.create(tmp_path / "runs", "Field test"),
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_f",
    )

    fields = [
        {"id": "sel_0", "kind": "select", "label": "From Month", "options": ["Month", "October"], "value": "Month", "elId": "m"},
        {"id": "inp_0", "kind": "textarea", "label": "Cover note", "options": [], "value": "X" * 450, "elId": "c", "maxLen": 400},
        {"id": "fs_1", "kind": "radio", "label": "Open to Bengaluru?", "options": ["Yes", "No"], "value": ""},
    ]
    answers = hunter._resolve_field_answers(fields)
    assert answers["sel_0"] == "October"
    assert answers["fs_1"] == "Yes"
    assert "sel_0" in asked_ids[0] and "inp_0" in asked_ids[0]

    fake_page = MagicMock()
    modal = MagicMock()
    modal.count.return_value = 1
    fake_page.locator.return_value.first = modal
    fs_loc = MagicMock()
    lbl_loc = MagicMock()
    lbl_loc.count.return_value = 1
    fs_loc.locator.return_value.first = lbl_loc
    modal.locator.return_value.nth.return_value = fs_loc

    hunter._fill_modal_fields(fake_page, "dialog[open]", fields, answers)
    # Cover note filled at most 400 chars
    fill_call = [c for c in modal.locator.return_value.fill.call_args_list]
    assert len(fill_call) == 1
    assert len(fill_call[0].args[0]) <= 400
    # Radio used modal.locator("fieldset").nth(1)
    modal.locator.assert_any_call("fieldset")
    modal.locator.return_value.nth.assert_any_call(1)


def test_check_control_handles_intercepted_consent_checkbox(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="{}")

    hunter = PlaywrightJobHunter(
        profile=JobProfile(),
        tracker=JobTrackerDB(tmp_path / "chk.db"),
        llm=_DummyLLM(),
        recorder=RunRecorder.create(tmp_path / "runs", "Checkbox fallback"),
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_chk",
    )

    fake_page = MagicMock()
    scope = MagicMock()
    chk_loc = MagicMock()
    chk_loc.count.return_value = 1
    chk_loc.check.side_effect = RuntimeError("intercepts pointer events")

    lbl_loc = MagicMock()
    lbl_loc.count.return_value = 1
    lbl_loc.click.side_effect = RuntimeError("click intercepted too")
    lbl_loc.bounding_box.return_value = {"x": 240.0, "y": 310.0, "width": 80.0, "height": 20.0}

    scope.locator.return_value.nth.return_value = chk_loc
    scope.locator.return_value.filter.return_value.first = lbl_loc

    assert hunter._check_control(fake_page, scope, el_id="", label="I consent", fallback_idx=0) is True
    fake_page.mouse.click.assert_called_once_with(258.0, 320.0)


def test_naukri_experience_filter_url_and_slider_fallback(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="{}")

    hunter = PlaywrightJobHunter(
        profile=JobProfile(keywords=".net developer", experience_years="2", platforms=["naukri"]),
        tracker=JobTrackerDB(tmp_path / "nk_exp.db"),
        llm=_DummyLLM(),
        recorder=RunRecorder.create(tmp_path / "runs", "Naukri exp filter"),
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_nk_exp",
    )

    fake_page = MagicMock()
    visited = []
    fake_page.goto.side_effect = lambda url, **_kw: visited.append(url)
    fake_page.title.return_value = "Naukri"
    fake_page.screenshot.return_value = b"jpg"
    fake_page.evaluate.return_value = []  # no listings

    login_loc = MagicMock()
    login_loc.count.return_value = 0
    handle_loc = MagicMock()
    handle_loc.count.return_value = 1
    handle_loc.inner_text.return_value = "Any"  # not yet at "2" -> trigger slider click
    rail_loc = MagicMock()
    rail_loc.count.return_value = 1
    rail_loc.bounding_box.return_value = {"x": 100.0, "y": 425.0, "width": 300.0, "height": 4.0}

    def page_loc(sel):
        loc = MagicMock()
        if "login_Layer" in sel:
            loc.first = login_loc
        elif "handle" in sel:
            loc.first = handle_loc
        elif "rc-slider" in sel:
            loc.first = rail_loc
        return loc

    fake_page.locator.side_effect = page_loc

    hunter._hunt_naukri(fake_page, 0)
    assert visited[0] == "https://www.naukri.com/net-developer-jobs?experience=2&jobAge=1"
    # Clicking at 2/30 * 300 = 20px past x=100 -> (120.0, 427.0)
    fake_page.mouse.click.assert_called_once_with(120.0, 427.0)

    # When slider handle already equals "2", no extra slider click
    fake_page.mouse.click.reset_mock()
    handle_loc.inner_text.return_value = "2"
    hunter._apply_naukri_experience_slider(fake_page, 2)
    fake_page.mouse.click.assert_not_called()


def test_resolve_field_answers_falls_back_on_llm_auth_error(tmp_path):
    import threading
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient
    from desktop_agent.logging_utils import RunRecorder

    class _AuthFailLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            raise RuntimeError("Error code: 401 - Invalid bearer token")

    db = JobTrackerDB(tmp_path / "fallback.db")
    rec = RunRecorder.create(tmp_path / "runs", "Auth fail fallback")
    hunter = PlaywrightJobHunter(
        profile=JobProfile(experience_years="2", expected_ctc="10 LPA", notice_period_days="15", locations="Chennai"),
        tracker=db,
        llm=_AuthFailLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_fb",
    )
    fields = [
        {"id": "inp_0", "kind": "number", "label": "Years of experience in .NET?", "value": "", "options": []},
        {"id": "inp_1", "kind": "text", "label": "Expected CTC", "value": "", "options": []},
        {"id": "rad_0", "kind": "radio", "label": "Are you willing to relocate?", "value": "", "options": ["No", "Yes"]},
        {"id": "chk_0", "kind": "checkbox", "label": "Accept terms", "value": "", "options": ["checked"]},
    ]
    ans = hunter._resolve_field_answers(fields)
    assert ans["inp_0"] == "2"
    assert ans["inp_1"] == "10 LPA"
    assert ans["rad_0"] == "Yes"
    assert ans["chk_0"] == "checked"


def test_cleanup_stale_profile_locks_handles_docker_hostname_change(tmp_path, monkeypatch):
    import os
    from desktop_agent.jobs.playwright_hunter import _cleanup_stale_profile_locks

    prof = tmp_path / "prof"
    prof.mkdir()
    cookie = prof / "SingletonCookie"
    sock = prof / "SingletonSocket"
    lock = prof / "SingletonLock"
    cookie.write_text("123")
    sock.write_text("abc")

    # Simulate symlink created by a previous Docker container hostname
    monkeypatch.setattr(os.path, "islink", lambda p: str(p).endswith("SingletonLock"))
    monkeypatch.setattr(os, "readlink", lambda _p: "oldcontainer123-448")
    lock.write_text("placeholder")

    _cleanup_stale_profile_locks(prof)
    assert not lock.exists()
    assert not cookie.exists()
    assert not sock.exists()


def test_select_radio_option_verifies_checked_and_falls_back(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="{}")

    db = JobTrackerDB(tmp_path / "radio.db")
    rec = RunRecorder.create(tmp_path / "runs", "Radio fallback")
    hunter = PlaywrightJobHunter(
        profile=JobProfile(),
        tracker=db,
        llm=_DummyLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "Yes",
        profile_dir=tmp_path / "pw_rad",
    )

    checked_state = {"val": False}
    radio_loc = MagicMock()
    radio_loc.count.return_value = 1
    radio_loc.is_checked.side_effect = lambda: checked_state["val"]
    # check() and label click fail to check the radio, but Space sets it
    lbl_loc = MagicMock()
    lbl_loc.count.return_value = 1

    fake_page = MagicMock()
    fake_page.keyboard.press.side_effect = lambda key: checked_state.__setitem__("val", key == "Space")

    modal = MagicMock()
    def modal_locator(sel):
        m = MagicMock()
        if 'input[type="radio"]' in sel:
            m.first = radio_loc
        elif 'label[for=' in sel:
            m.first = lbl_loc
        return m
    modal.locator.side_effect = modal_locator

    field = {
        "id": "fs_0",
        "kind": "radio",
        "label": "Do you have at least 4 years of professional experience?",
        "options": ["Yes", "No"],
        "optionItems": [
            {"text": "Yes", "elId": "radio-yes", "name": "q1", "value": "Yes"},
            {"text": "No", "elId": "radio-no", "name": "q1", "value": "No"},
        ],
        "fsIdx": 0,
    }
    assert hunter._select_radio_option(fake_page, modal, field, "Yes") is True
    assert checked_state["val"] is True
    fake_page.keyboard.press.assert_called_with("Space")


def test_never_apply_or_refer_to_current_company(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter, is_same_company
    from desktop_agent.jobs.resume import extract_current_company_from_resume
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text='{"ok": true, "score": 90}')

    assert extract_current_company_from_resume("Experience\nAcme Corp | .NET Developer | Jan 2024 - Present") == "Acme Corp"
    assert is_same_company("Acme Technologies Pvt. Ltd.", ["Acme Corp"]) is True
    assert is_same_company("Persistent Systems", ["Acme Corp"]) is False

    db = JobTrackerDB(tmp_path / "curr.db")
    rec = RunRecorder.create(tmp_path / "runs", "Current company exclusion")
    logs = []
    hunter = PlaywrightJobHunter(
        profile=JobProfile(
            resume_text="Experience\nWebashlar Technologies\n.NET Developer | 2024 - Present",
            keywords=".NET, C#",
            enable_referrals=True,
        ),
        tracker=db,
        llm=_DummyLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda e: logs.append(e.get("human", "")),
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_curr",
    )
    assert any("webashlar" in c.lower() for c in hunter._blocked_companies)

    # Referrals are skipped immediately for current company (including slug match)
    fake_page = MagicMock()
    assert hunter._send_linkedin_referrals(fake_page, "https://www.linkedin.com/company/webashlar-technologies/", "Webashlar", ".NET Dev") == 0
    fake_page.goto.assert_not_called()

    # Naukri search card belonging to current company is skipped before opening job_page
    nk_page = MagicMock()
    nk_page.title.return_value = "Naukri"
    nk_page.locator.return_value.first.count.return_value = 0
    nk_page.evaluate.return_value = [
        {"title": ".NET Developer", "company": "Webashlar Pvt Ltd", "href": "https://www.naukri.com/job-1"}
    ]
    assert hunter._hunt_naukri(nk_page, 0) == 0
    nk_page.context.new_page.assert_not_called()
    assert any("Skipped current company Naukri job" in m for m in logs)


def test_min_match_score_enforced_in_heuristic_fallback_and_sales_blocked():
    from desktop_agent.jobs.playwright_hunter import score_job_with_ai
    from desktop_agent.llm.base import BaseLLMClient

    class _FailLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            raise RuntimeError("AI down")

    profile = JobProfile(
        keywords=".NET, C#, SQL, React",
        experience_years="2",
        min_match_score=75,
        resume_text="2 years experience building .NET Core APIs, C#, SQL Server, React.",
    )
    # 1 matching skill only -> 63/100 (< 75 threshold -> must reject!)
    res_63 = score_job_with_ai(
        _FailLLM(),
        "Cloud Migration Engineer",
        "Beyondsoft",
        "Looking for someone with general cloud migration knowledge and some SQL reporting.",
        profile,
    )
    assert res_63["ok"] is False
    assert res_63["score"] < 75

    # Unrelated sales manager title -> rejected even if JD empty
    res_sales = score_job_with_ai(_FailLLM(), "Regional Sales Manager", "AxxonSoft", "", profile)
    assert res_sales["ok"] is False

    # 3+ matching skills -> >= 79/100 (>= 75 threshold -> allowed!)
    res_high = score_job_with_ai(
        _FailLLM(),
        "Full Stack .NET Engineer",
        "Contoso",
        "2+ years in .NET, C#, SQL, and React web development.",
        profile,
    )
    assert res_high["ok"] is True
    assert res_high["score"] >= 75


def test_resolve_field_answers_auto_fill_fallback_for_skipped_sponsorship_radio(tmp_path):
    import json
    import threading
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _PuntingLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            # Even when LLM puts sponsorship in questions_for_user instead of answers
            return LLMResponse(
                text=json.dumps({
                    "answers": {},
                    "questions_for_user": [{"field_id": "fs_0", "question": "Require sponsorship?"}],
                })
            )

    db = JobTrackerDB(tmp_path / "autofill.db")
    rec = RunRecorder.create(tmp_path / "runs", "Autofill fallback")
    hunter = PlaywrightJobHunter(
        profile=JobProfile(auto_fill_all=True, locations="India"),
        tracker=db,
        llm=_PuntingLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "ShouldNotAsk",
        profile_dir=tmp_path / "pw_af",
    )
    fields = [
        {
            "id": "fs_0",
            "kind": "radio",
            "label": "Will you now or in the future require sponsorship for employment visa status?",
            "options": ["Yes", "No"],
            "value": "",
        }
    ]
    resolved = hunter._resolve_field_answers(fields)
    assert resolved.get("fs_0") == "No"


def test_linkedin_sdui_hidden_radio_extraction_and_selection(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter, _EXTRACT_MODAL_FIELDS_JS
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    assert "getRadioOptionText" in _EXTRACT_MODAL_FIELDS_JS
    assert "rawVal.toLowerCase() !== 'on'" in _EXTRACT_MODAL_FIELDS_JS

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="{}")

    db = JobTrackerDB(tmp_path / "sdui.db")
    rec = RunRecorder.create(tmp_path / "runs", "SDUI radio")
    hunter = PlaywrightJobHunter(
        profile=JobProfile(),
        tracker=db,
        llm=_DummyLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "No",
        profile_dir=tmp_path / "pw_sdui",
    )

    state = {"checked": False, "id_renamed": False}
    stale_radio_loc = MagicMock()
    stale_radio_loc.count.side_effect = lambda: 0 if state["id_renamed"] else 1
    stale_radio_loc.is_checked.side_effect = lambda: state["checked"]

    fs_radio_loc = MagicMock()
    fs_radio_loc.count.return_value = 1
    fs_radio_loc.is_checked.side_effect = lambda: state["checked"]

    lbl_loc = MagicMock()
    lbl_loc.count.return_value = 1
    def _on_lbl_click(**_kwargs):
        # Clicking label[for="_r_1g_"] selects the radio and React re-generates input id to _r_1l_
        state["checked"] = True
        state["id_renamed"] = True
    lbl_loc.click.side_effect = _on_lbl_click

    modal = MagicMock()
    def modal_locator(sel):
        m = MagicMock()
        if 'input[type="radio"][id="_r_1g_"]' in sel:
            m.first = stale_radio_loc
        elif 'label[for="_r_1g_"]' in sel:
            m.first = lbl_loc
        elif sel == "fieldset":
            fs_item = MagicMock()
            inp_group = MagicMock()
            inp_group.nth.return_value = fs_radio_loc
            fs_item.locator.return_value = inp_group
            m.nth.return_value = fs_item
        return m
    modal.locator.side_effect = modal_locator

    field = {
        "id": "fs_0",
        "kind": "radio",
        "label": "Will you now or in the future require sponsorship for employment visa status?",
        "options": ["Yes", "No"],
        "optionItems": [
            {"text": "Yes", "elId": "_r_1e_", "name": "radio-group-_r_1c_", "value": "on"},
            {"text": "No", "elId": "_r_1g_", "name": "radio-group-_r_1c_", "value": "on"},
        ],
        "fsIdx": 0,
    }
    assert hunter._select_radio_option(MagicMock(), modal, field, "No") is True
    assert state["checked"] is True
    stale_radio_loc.check.assert_not_called()


def test_send_linkedin_referrals_searches_managers_lead_and_tops_up_with_normal_people(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="{}")

    db = JobTrackerDB(tmp_path / "mgr_lead.db")
    rec = RunRecorder.create(tmp_path / "runs", "Managers Lead referral")
    prof = JobProfile(
        enable_referrals=True,
        referrals_per_company=4,
        referral_targets=["Managers / Lead"],
        referral_keywords="Architect",
    )
    assert "Managers / Lead" in JobProfile().referral_targets

    hunter = PlaywrightJobHunter(
        profile=prof,
        tracker=db,
        llm=_DummyLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_mgr_lead",
    )

    state = {"url": "", "visited": []}
    fake_page = MagicMock()

    def goto_side_effect(url, **_kw):
        state["url"] = url
        state["visited"].append(url)
        fake_page.url = url

    fake_page.goto.side_effect = goto_side_effect

    def make_btn(name):
        b = MagicMock()
        b.is_visible.return_value = True
        b.get_attribute.return_value = f"Invite {name} to connect"
        return b

    mgr_btns = [make_btn("Alice Manager")]
    normal_btns = [make_btn("Alice Manager"), make_btn("Bob Normal"), make_btn("Carol Normal"), make_btn("Dave Normal")]
    empty_loc = MagicMock()
    empty_loc.count.return_value = 0

    def _loc_for_list(btns):
        loc = MagicMock()
        loc.count.return_value = len(btns)
        loc.nth.side_effect = lambda idx: btns[idx]
        return loc

    modal = MagicMock()
    modal.inner_text.return_value = "Add a note?"
    modal.locator.return_value.count.return_value = 0
    note_btn = MagicMock(is_visible=MagicMock(return_value=True), is_enabled=MagicMock(return_value=True))
    note_btn.count.return_value = 1
    textarea = MagicMock()
    textarea.count.return_value = 1
    send_btn = MagicMock(is_enabled=MagicMock(return_value=True))
    send_btn.count.return_value = 1

    def modal_sub(sel):
        sub = MagicMock()
        if "Add a note" in sel:
            sub.first = note_btn
        elif "textarea" in sel:
            sub.first = textarea
        elif "Send invitation" in sel:
            sub.first = send_btn
        else:
            sub.count.return_value = 0
        return sub

    modal.locator.side_effect = modal_sub

    def page_loc(sel):
        if "Invite " in sel:
            if "keywords=Manager" in state["url"]:
                return _loc_for_list(mgr_btns)
            if state["url"].endswith("/people/"):
                return _loc_for_list(normal_btns)
            return empty_loc
        loc = MagicMock()
        loc.count.return_value = 0
        if "dialog:visible" in sel:
            loc.first = modal
        return loc

    fake_page.locator.side_effect = page_loc

    sent = hunter._send_linkedin_referrals(fake_page, "https://www.linkedin.com/company/acme/", "Acme", ".NET Dev")
    assert sent == 4
    assert state["visited"] == [
        "https://www.linkedin.com/company/acme/people/?keywords=Manager",
        "https://www.linkedin.com/company/acme/people/?keywords=Lead",
        "https://www.linkedin.com/company/acme/people/?keywords=Architect",
        "https://www.linkedin.com/company/acme/people/",
    ]
    refs = db.list_referrals("Acme")
    assert len(refs) == 4
    assert {r["person_name"] for r in refs} == {"Alice Manager", "Bob Normal", "Carol Normal", "Dave Normal"}
    assert [r["role_category"] for r in refs].count("Managers / Lead") == 1
    assert [r["role_category"] for r in refs].count("Company Employee") == 3


def test_job_hunter_referrals_use_more_connect_and_sdui_note_fallback(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _DummyLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text="{}")

    db = JobTrackerDB(tmp_path / "jh_more.db")
    rec = RunRecorder.create(tmp_path / "runs", "Job hunter more connect")
    hunter = PlaywrightJobHunter(
        profile=JobProfile(enable_referrals=True, referrals_per_company=2, referral_targets=["HR / Recruiter"]),
        tracker=db,
        llm=_DummyLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_jh_more",
    )

    state = {"url": "", "more_clicked": False}
    fake_page = MagicMock()
    prof_page = MagicMock()
    fake_page.context.new_page.return_value = prof_page
    fake_page.goto.side_effect = lambda url, **_kw: state.__setitem__("url", url)
    fake_page.locator.return_value.count.return_value = 0

    def _main_eval(script, *_a):
        if "/in/" in str(script) and "keywords=HR" in state["url"]:
            return [
                {"name": "Nisha HR", "href": "https://www.linkedin.com/in/nishahr", "cardText": "Technical Recruiter"},
                {"name": "Arun Lead", "href": "https://www.linkedin.com/in/arunlead", "cardText": "Engineering Lead"},
            ]
        return []

    fake_page.evaluate.side_effect = _main_eval

    more_btn = MagicMock(count=MagicMock(return_value=1), is_visible=MagicMock(return_value=True))
    more_btn.click.side_effect = lambda **_kw: state.__setitem__("more_clicked", True)
    menu_conn = MagicMock(count=MagicMock(return_value=1), is_visible=MagicMock(return_value=True))

    modal = MagicMock()
    modal.inner_text.return_value = "Add a note to your invitation"
    note_btn = MagicMock(count=MagicMock(return_value=1), is_visible=MagicMock(return_value=True), is_enabled=MagicMock(return_value=True))
    textbox = MagicMock(count=MagicMock(return_value=1))
    send_btn = MagicMock(count=MagicMock(return_value=1), is_enabled=MagicMock(return_value=True))
    modal.locator.side_effect = lambda sel: MagicMock(
        first=note_btn if "Add a note" in sel else (textbox if "contenteditable" in sel else send_btn),
        count=MagicMock(return_value=0),
    )

    def prof_loc(sel):
        m = MagicMock()
        m.count.return_value = 0
        if sel == "main button:visible":
            filt = MagicMock()
            filt.first = more_btn
            m.filter.return_value = filt
        elif "More actions" in sel:
            m.first = more_btn
        elif "[role='menu']" in sel:
            m.first = menu_conn
        elif "dialog:visible" in sel:
            m.first = modal
        else:
            m.first = MagicMock(count=MagicMock(return_value=0))
        return m

    prof_page.locator.side_effect = prof_loc

    sent = hunter._send_linkedin_referrals(fake_page, "https://www.linkedin.com/company/acme/", "Acme", ".NET Dev")
    assert sent == 2
    assert state["more_clicked"] is True
    refs = db.list_referrals("Acme")
    assert {r["person_name"] for r in refs} == {"Nisha HR", "Arun Lead"}


def test_detect_verification_challenge_and_wait_resume(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter, detect_verification_challenge
    from desktop_agent.logging_utils import RunRecorder

    # 1) URL checkpoint detection
    p_chk = MagicMock(url="https://www.linkedin.com/checkpoint/challenge/AgHx")
    assert "checkpoint" in (detect_verification_challenge(p_chk) or "").lower()

    # 2) Clean page vs Naukri reCAPTCHA page
    p_clean = MagicMock(url="https://www.naukri.com/dotnet-jobs")
    p_clean.evaluate.return_value = {"detected": False, "label": ""}
    assert detect_verification_challenge(p_clean) is None

    state = {"blocked": True}
    asked: list[str] = []

    def _ask(q: str) -> str:
        asked.append(q)
        state["blocked"] = False
        return "done"

    p_recap = MagicMock(url="https://www.naukri.com/dotnet-jobs")
    p_recap.screenshot.return_value = b"img"
    p_recap.title.return_value = "Naukri Verification"
    p_recap.evaluate.side_effect = lambda *_a: (
        {"detected": True, "label": "reCAPTCHA human verification"}
        if state["blocked"]
        else {"detected": False, "label": ""}
    )

    class _DummyLLM:
        def generate(self, *_a, **_kw):
            raise AssertionError("LLM should not solve CAPTCHA")

    hunter = PlaywrightJobHunter(
        profile=JobProfile(),
        tracker=JobTrackerDB(tmp_path / "recap.db"),
        llm=_DummyLLM(),  # type: ignore[arg-type]
        recorder=RunRecorder.create(tmp_path / "runs", "Recap test"),
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=_ask,
        profile_dir=tmp_path / "pw_recap",
    )

    assert hunter._wait_if_verification_challenge(p_recap, "Naukri Job Search") is True
    assert len(asked) == 1
    assert "Open Interactive Browser Window" in asked[0]

    # Second CAPTCHA in the same run must still pause (never cached in qa_cache)
    state["blocked"] = True
    assert hunter._wait_if_verification_challenge(p_recap, "Naukri Job (Acme)") is True
    assert len(asked) == 2


def test_hunt_linkedin_rejects_stale_split_pane_job_id_and_ai_upsell_heading(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _ScoreLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text='{"match_score": 88, "reason": "Strong fit", "experience_match": true}')

    db = JobTrackerDB(tmp_path / "li_pane.db")
    rec = RunRecorder.create(tmp_path / "runs", "Split pane test")
    hunter = PlaywrightJobHunter(
        profile=JobProfile(keywords="Software Engineer", experience_years="2", min_match_score=50, enable_referrals=False, refer_external_jobs=False),
        tracker=db,
        llm=_ScoreLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_pane",
    )
    hunter._ensure_linkedin_login = lambda _p: True  # type: ignore[method-assign]

    nav_urls = []
    state = {"url": "https://www.linkedin.com/jobs/search/?keywords=Software%20Engineer"}
    fake_page = MagicMock()
    fake_page.title.return_value = "Jobs | LinkedIn"
    fake_page.screenshot.return_value = b"jpg"
    fake_page.goto.side_effect = lambda u, **_kw: (nav_urls.append(u), state.__setitem__("url", u), setattr(fake_page, "url", u))
    fake_page.url = state["url"]

    # First detail call has stale paneJobId=111 ("Stale Corp"), triggering goto(/jobs/view/222/) -> Real Corp
    # Even if DOM returned "Use AI to assess how you fit", card title "Software Engineer" must be preserved
    fake_page.evaluate.side_effect = [
        [{"jobId": "222", "componentKey": "job-card-component-ref-222", "title": "Software Engineer", "company": "Real Corp", "href": "https://www.linkedin.com/jobs/view/222/"}],
        "Software Engineer",
        {"title": "Software Engineer", "company": "Stale Corp", "compHref": "https://www.linkedin.com/company/stale/", "paneJobId": "111", "pageTitle": "Software Engineer | Stale Corp | LinkedIn", "jdText": "Stale JD"},
        {"title": "Use AI to assess how you fit", "company": "Real Corp", "compHref": "https://www.linkedin.com/company/realcorp/", "paneJobId": "222", "pageTitle": "Software Engineer | Real Corp | LinkedIn", "jdText": "Build scalable .NET Core, C#, SQL, and Python backend microservices for enterprise customers."},
    ]

    # Easy Apply not present on this mock -> skips cleanly without error; inspect HR/tracker/logs
    easy_loc = MagicMock()
    easy_loc.count.return_value = 0
    card_loc = MagicMock()
    card_loc.count.return_value = 1

    def _loc(sel):
        m = MagicMock()
        if "componentkey" in sel:
            m.first = card_loc
        elif "Easy Apply" in sel:
            m.first = easy_loc
        else:
            m.first = MagicMock(count=MagicMock(return_value=0))
        return m

    fake_page.locator.side_effect = _loc
    logs = []
    hunter._log = lambda msg, **_kw: logs.append(msg)  # type: ignore[method-assign]

    hunter._hunt_linkedin(fake_page, 0)
    assert "https://www.linkedin.com/jobs/view/222/" in nav_urls
    assert any("job 111 instead of 222" in m for m in logs)
    assert any("JD Match" in m and "Software Engineer at Real Corp" in m for m in logs)
    assert not any("Use AI to assess how you fit" in m for m in logs)
    assert not any("Stale Corp" in m for m in logs)


def test_hunt_linkedin_and_naukri_use_parsed_user_locations(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.logging_utils import RunRecorder

    class _DummyLLM:
        def generate(self, *_a, **_kw):
            raise AssertionError("No LLM call needed")

    hunter = PlaywrightJobHunter(
        profile=JobProfile(
            keywords=".net developer",
            experience_years="2",
            locations="Chennai, Bengaluru, Remote",
            platforms=["linkedin", "naukri"],
        ),
        tracker=JobTrackerDB(tmp_path / "locs.db"),
        llm=_DummyLLM(),  # type: ignore[arg-type]
        recorder=RunRecorder.create(tmp_path / "runs", "Locations test"),
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_locs",
    )
    hunter._ensure_linkedin_login = lambda _p: True  # type: ignore[method-assign]

    visited = []
    fake_page = MagicMock()
    fake_page.url = "https://www.linkedin.com/jobs/search/"
    fake_page.title.return_value = "Jobs"
    fake_page.goto.side_effect = lambda u, **_kw: visited.append(u)
    fake_page.evaluate.return_value = []
    fake_page.locator.return_value.first.count.return_value = 0

    hunter._hunt_linkedin(fake_page, 0)
    assert any("location=Chennai&" in u for u in visited)
    assert any("location=Bengaluru&" in u for u in visited)
    assert any("f_WT=2" in u for u in visited)

    nk_visited = []
    nk_page = MagicMock()
    nk_page.title.return_value = "Naukri"
    nk_page.goto.side_effect = lambda u, **_kw: nk_visited.append(u)
    nk_page.evaluate.return_value = []
    nk_page.locator.return_value.first.count.return_value = 0
    hunter._apply_naukri_experience_slider = lambda _p, _e: None  # type: ignore[method-assign]
    hunter._hunt_naukri(nk_page, 0)
    assert nk_visited[0] == "https://www.naukri.com/net-developer-jobs-in-chennai-bengaluru?experience=2&jobAge=1"


def test_hunt_linkedin_rejects_more_jobs_heading_on_view_page(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    class _ScoreLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text='{"match_score": 88, "reason": "Good fit", "experience_match": true}')

    hunter = PlaywrightJobHunter(
        profile=JobProfile(keywords="Software Engineer", experience_years="2", min_match_score=50, enable_referrals=False, refer_external_jobs=False),
        tracker=JobTrackerDB(tmp_path / "more_jobs.db"),
        llm=_ScoreLLM(),
        recorder=RunRecorder.create(tmp_path / "runs", "More jobs heading test"),
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_mj",
    )
    hunter._ensure_linkedin_login = lambda _p: True  # type: ignore[method-assign]

    fake_page = MagicMock()
    fake_page.url = "https://www.linkedin.com/jobs/view/4505157180/"
    fake_page.title.return_value = "Junior Software Engineer | Gini Talent | LinkedIn"
    fake_page.screenshot.return_value = b"jpg"
    fake_page.evaluate.side_effect = [
        [{"jobId": "4505157180", "componentKey": "job-card-component-ref-4505157180", "title": "Junior Software Engineer", "company": "Gini Talent", "href": "https://www.linkedin.com/jobs/view/4505157180/"}],
        {"title": "More jobs", "company": "Gini Talent", "compHref": "https://www.linkedin.com/company/gini-talent/", "paneJobId": "4505157180", "pageTitle": "Junior Software Engineer | Gini Talent | LinkedIn", "jdText": "Develop .NET, C#, SQL Server APIs and React applications for Gini Talent enterprise clients."},
    ]
    fake_page.locator.return_value.first.count.return_value = 0

    logs = []
    hunter._log = lambda msg, **_kw: logs.append(msg)  # type: ignore[method-assign]
    hunter._hunt_linkedin(fake_page, 0)

    assert any("Junior Software Engineer at Gini Talent" in m for m in logs)
    assert not any("More jobs" in m for m in logs)


def test_external_site_job_saves_link_and_sends_aligned_referral(tmp_path):
    import threading
    from unittest.mock import MagicMock
    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.llm.base import BaseLLMClient, LLMResponse
    from desktop_agent.logging_utils import RunRecorder

    # 1) Default profile enables external referrals with non-"and applied" note template
    default_prof = JobProfile()
    assert default_prof.refer_external_jobs is True
    assert "and applied" not in default_prof.external_referral_message_template.lower()
    assert "before applying" in default_prof.external_referral_message_template.lower()

    class _ScoreLLM(BaseLLMClient):
        def generate(self, system_prompt, messages, tools):
            return LLMResponse(text='{"match_score": 86, "reason": "Strong fit", "experience_match": true}')

    db = JobTrackerDB(tmp_path / "ext_ref.db")
    rec = RunRecorder.create(tmp_path / "runs", "External ref test")
    hunter = PlaywrightJobHunter(
        profile=JobProfile(
            keywords=".NET, React",
            experience_years="2",
            min_match_score=50,
            referrals_per_company=1,
            referral_targets=["HR / Recruiter"],
        ),
        tracker=db,
        llm=_ScoreLLM(),
        recorder=rec,
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        profile_dir=tmp_path / "pw_ext",
        user_id="usr_ext",
    )
    hunter._ensure_linkedin_login = lambda _p: True  # type: ignore[method-assign]

    filled_notes = []
    fake_page = MagicMock()
    fake_page.url = "https://www.linkedin.com/jobs/view/4509998888/"
    fake_page.title.return_value = "Backend Engineer | ExternalCorp | LinkedIn"
    fake_page.screenshot.return_value = b"jpg"
    fake_page.evaluate.side_effect = [
        [{"jobId": "4509998888", "componentKey": "job-card-component-ref-4509998888", "title": "Backend Engineer", "company": "ExternalCorp", "href": "https://www.linkedin.com/jobs/view/4509998888/"}],
        {"title": "Backend Engineer", "company": "ExternalCorp", "compHref": "https://www.linkedin.com/company/externalcorp/", "paneJobId": "4509998888", "pageTitle": "Backend Engineer | ExternalCorp | LinkedIn", "jdText": "Build .NET and React backend services for global customers."},
    ]
    fake_page.locator.return_value.first.count.return_value = 0

    ref_page = MagicMock()
    ref_page.url = "https://www.linkedin.com/company/externalcorp/people/?keywords=HR"
    fake_page.context.new_page.return_value = ref_page

    conn_btn = MagicMock()
    conn_btn.is_visible.return_value = True
    conn_btn.get_attribute.return_value = "Invite Priya Sharma to connect"
    conn_group = MagicMock()
    conn_group.count.return_value = 1
    conn_group.nth.return_value = conn_btn

    modal = MagicMock()
    modal.inner_text.return_value = "Add a note to your invitation"
    note_btn = MagicMock(count=MagicMock(return_value=1), is_visible=MagicMock(return_value=True), is_enabled=MagicMock(return_value=True))
    textarea = MagicMock(count=MagicMock(return_value=1))
    textarea.fill.side_effect = lambda val, **_kw: filled_notes.append(val)
    send_btn = MagicMock(count=MagicMock(return_value=1), is_enabled=MagicMock(return_value=True))
    modal.locator.side_effect = lambda sel: MagicMock(
        first=note_btn if "Add a note" in sel else (textarea if "textarea" in sel else send_btn),
        count=MagicMock(return_value=0),
    )

    def _ref_loc(sel):
        if "Invite " in sel:
            return conn_group
        m = MagicMock()
        m.count.return_value = 0
        if "dialog:visible" in sel:
            m.first = modal
        return m

    ref_page.locator.side_effect = _ref_loc

    hunter._hunt_linkedin(fake_page, 0)

    apps = db.list_applications(user_id="usr_ext")
    assert len(apps) == 1
    assert apps[0]["status"] == "external_referral"
    assert apps[0]["job_url"] == "https://www.linkedin.com/jobs/view/4509998888/"
    assert apps[0]["company"] == "ExternalCorp"
    assert apps[0]["referral_count"] == 1
    assert len(filled_notes) == 1
    assert "before applying" in filled_notes[0].lower()
    assert "and applied" not in filled_notes[0].lower()
    assert db.has_applied(job_url="https://www.linkedin.com/jobs/view/4509998888/", user_id="usr_ext", include_external=True) is True
    assert db.get_summary_stats(user_id="usr_ext")["total_applied"] == 0

    # 2) When refer_external_jobs=False, external job is skipped without saving or referring
    hunter.profile.refer_external_jobs = False
    db2 = JobTrackerDB(tmp_path / "ext_off.db")
    hunter.tracker = db2
    fake_page.evaluate.side_effect = [
        [{"jobId": "4507776666", "componentKey": "job-card-component-ref-4507776666", "title": "Platform Engineer", "company": "SkipCorp", "href": "https://www.linkedin.com/jobs/view/4507776666/"}],
        {"title": "Platform Engineer", "company": "SkipCorp", "compHref": "https://www.linkedin.com/company/skipcorp/", "paneJobId": "4507776666", "pageTitle": "Platform Engineer | SkipCorp | LinkedIn", "jdText": "Build .NET and React platform services."},
    ]
    hunter._hunt_linkedin(fake_page, 0)
    assert db2.list_applications(user_id="usr_ext") == []


def test_referral_note_quota_fallback_custom_invite_and_fast_fail(tmp_path):
    """Referrals must fall back via Back -> Send without a note on monthly quota, handle <a> custom-invite, and exit fast on failing profile tabs."""
    import threading
    from unittest.mock import MagicMock

    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.logging_utils import RunRecorder

    db = JobTrackerDB(tmp_path / "ref_quota.db")
    prof = JobProfile(
        keywords="Software Engineer in india, .NET",
        enable_referrals=True,
        referrals_per_company=5,
        referral_targets=["HR / Recruiter", "Managers / Lead", "Same Role Employee"],
    )
    hunter = PlaywrightJobHunter(
        profile=prof,
        tracker=db,
        llm=MagicMock(),
        recorder=RunRecorder.create(tmp_path / "runs", "RefQuotaTest"),
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        user_id="usr_rq",
        profile_dir=tmp_path / "pw_rq",
    )

    # 1) Quota exhausted after clicking Add a note -> Back reveals Send without a note, and marks quota exhausted
    page = MagicMock()
    page.url = "https://www.linkedin.com/in/arpit-s/"
    modal = MagicMock()
    modal_texts = [
        "Invite Arpit S to connect",
        "You've reached the monthly limit of personalized invitations. Upgrade to Premium.",
    ]
    modal.inner_text.side_effect = lambda **_kw: modal_texts.pop(0) if modal_texts else "quota"

    note_btn = MagicMock(count=MagicMock(return_value=1), is_visible=MagicMock(return_value=True), is_enabled=MagicMock(return_value=True))
    back_btn = MagicMock(count=MagicMock(return_value=1), is_visible=MagicMock(return_value=True))
    send_no_note_calls = [0]
    send_no_note = MagicMock()
    send_no_note.count.side_effect = lambda: 0 if send_no_note_calls[0] == 0 else 1
    send_no_note.is_visible.return_value = True
    send_no_note.is_enabled.return_value = True
    back_btn.click.side_effect = lambda **_kw: send_no_note_calls.__setitem__(0, 1)

    empty_loc = MagicMock(count=MagicMock(return_value=0), first=MagicMock(count=MagicMock(return_value=0)))

    def _modal_loc(sel):
        if "Add a note" in sel:
            return MagicMock(first=note_btn, count=MagicMock(return_value=1))
        if "Back" in sel:
            return MagicMock(first=back_btn, count=MagicMock(return_value=1))
        if "Send without a note" in sel:
            return MagicMock(first=send_no_note, count=MagicMock(return_value=0))
        return empty_loc

    modal.locator.side_effect = _modal_loc
    page.locator.side_effect = lambda sel: MagicMock(first=modal) if "dialog:visible" in sel else empty_loc

    sent, weekly = hunter._send_referral_connect_modal(
        page, "HR / Recruiter", "Postman", "Software Engineer", "Arpit S", "https://www.linkedin.com/in/arpit-s/"
    )
    assert sent is True
    assert weekly is False
    assert hunter.referral_note_quota_exhausted is True
    back_btn.click.assert_called_once()
    send_no_note.click.assert_called_once()
    assert len(db.list_referrals("Postman", user_id="usr_rq")) == 1

    # 2) /preload/custom-invite/ URL uses <main> instead of <dialog> and respects referral_note_quota_exhausted
    ci_page = MagicMock()
    ci_page.url = "https://www.linkedin.com/preload/custom-invite/?vanityName=priya"
    ci_main = MagicMock()
    ci_main.inner_text.return_value = "Send without a note"
    ci_send = MagicMock(count=MagicMock(return_value=1), is_visible=MagicMock(return_value=True), is_enabled=MagicMock(return_value=True))
    ci_main.locator.side_effect = lambda sel: (
        MagicMock(first=ci_send, count=MagicMock(return_value=1))
        if "Send without a note" in sel
        else MagicMock(first=MagicMock(count=MagicMock(return_value=0)), count=MagicMock(return_value=0))
    )
    ci_page.locator.side_effect = lambda sel: MagicMock(first=ci_main) if sel == "main" else empty_loc
    sent2, weekly2 = hunter._send_referral_connect_modal(
        ci_page, "Managers / Lead", "Luxoft", "Back End Developer", "Priya", "https://www.linkedin.com/in/priya/"
    )
    assert sent2 is True
    assert weekly2 is False
    ci_send.click.assert_called_once()

    # 3) _invite_referrals_via_profiles exits fast after 4 consecutive failures instead of hanging on 20 tabs
    people_page = MagicMock()
    people_page.evaluate.return_value = [
        {"name": f"Person {i}", "href": f"https://www.linkedin.com/in/person-{i}", "cardText": ""}
        for i in range(15)
    ]
    prof_tab = MagicMock()
    people_page.context.new_page.return_value = prof_tab
    hunter.click_profile_top_card_connect = MagicMock(return_value=False)
    sent3, weekly3 = hunter._invite_referrals_via_profiles(
        people_page, "HR / Recruiter", "Trilegal", "Full Stack Engineer", 10, set(), 9999999999.0
    )
    assert sent3 == 0
    assert weekly3 is False
    assert hunter.click_profile_top_card_connect.call_count == 4

    # 4) Same Role Employee strips trailing " in india" from keyword when building People tab URLs
    visited_urls: list[str] = []
    search_page = MagicMock()
    search_page.url = "https://www.linkedin.com/company/luxoft/people/"
    search_page.goto.side_effect = lambda u, **_kw: visited_urls.append(u)
    search_page.locator.return_value.count.return_value = 0
    search_page.evaluate.return_value = []
    hunter._send_linkedin_referrals(search_page, "https://www.linkedin.com/company/luxoft/", "Luxoft", "Back End Developer")
    assert any("keywords=Software+Engineer" in u and "in+india" not in u for u in visited_urls)


def test_referral_skips_linkedin_member_and_tries_next_employee(tmp_path):
    """If the first member is 'LinkedIn Member' or an unavailable profile, skip it and invite the next real employee."""
    import threading
    from unittest.mock import MagicMock

    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.logging_utils import RunRecorder

    db = JobTrackerDB(tmp_path / "li_member.db")
    prof = JobProfile(keywords="Software Engineer", enable_referrals=True, referrals_per_company=3)
    hunter = PlaywrightJobHunter(
        profile=prof,
        tracker=db,
        llm=MagicMock(),
        recorder=RunRecorder.create(tmp_path / "runs", "LIMemberTest"),
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        user_id="usr_lm",
        profile_dir=tmp_path / "pw_lm",
    )

    # 1) Inline card loop: card 0 is 'LinkedIn Member', card 1 is 'Priya Nair'
    lm_btn = MagicMock()
    lm_btn.is_visible.return_value = True
    lm_btn.get_attribute.return_value = "Invite LinkedIn Member to connect"
    lm_btn.evaluate.return_value = {"name": "LinkedIn Member", "href": "", "cardText": "LinkedIn Member • Software Engineer"}

    real_btn = MagicMock()
    real_btn.is_visible.return_value = True
    real_btn.get_attribute.return_value = "Invite Priya Nair to connect"
    real_btn.evaluate.return_value = {"name": "Priya Nair", "href": "https://www.linkedin.com/in/priya-nair", "cardText": "Priya Nair"}

    btn_group = MagicMock()
    btn_group.count.return_value = 2
    btn_group.nth.side_effect = lambda i: lm_btn if i == 0 else real_btn

    page = MagicMock()
    page.url = "https://www.linkedin.com/company/acme/people/"
    page.locator.side_effect = lambda sel: btn_group if "Invite " in sel else MagicMock(count=MagicMock(return_value=0))
    hunter._send_referral_connect_modal = MagicMock(return_value=(True, False))

    sent, weekly = hunter._invite_from_current_page(
        page, "HR / Recruiter", "Acme", "Software Engineer", 1, set(), 9999999999.0
    )
    assert sent == 1
    assert weekly is False
    lm_btn.click.assert_not_called()
    real_btn.click.assert_called_once()

    # 2) Profile-link fallback: 5 'LinkedIn Member'/unavailable profiles before 'Ananya Rao' -> still reaches Ananya
    people_page = MagicMock()
    people_page.evaluate.return_value = [
        {"name": "LinkedIn Member", "href": "https://www.linkedin.com/in/unavailable", "cardText": "LinkedIn Member"},
        {"name": "Hidden 1", "href": "https://www.linkedin.com/in/hidden-1", "cardText": "Hidden 1"},
        {"name": "Hidden 2", "href": "https://www.linkedin.com/in/hidden-2", "cardText": "Hidden 2"},
        {"name": "Hidden 3", "href": "https://www.linkedin.com/in/hidden-3", "cardText": "Hidden 3"},
        {"name": "Hidden 4", "href": "https://www.linkedin.com/in/hidden-4", "cardText": "Hidden 4"},
        {"name": "Ananya Rao", "href": "https://www.linkedin.com/in/ananya-rao", "cardText": "Engineering Manager"},
    ]
    prof_tab = MagicMock()
    prof_tab.url = "https://www.linkedin.com/in/ananya-rao"
    main_loc = MagicMock()
    main_loc.first.inner_text.side_effect = [
        "This profile is not available",
        "This profile is not available",
        "This profile is not available",
        "This profile is not available",
        "Ananya Rao Engineering Manager",
    ]
    prof_tab.locator.return_value = main_loc
    people_page.context.new_page.return_value = prof_tab

    hunter.click_profile_top_card_connect = MagicMock(return_value=True)
    hunter._send_referral_connect_modal = MagicMock(return_value=(True, False))

    sent2, weekly2 = hunter._invite_referrals_via_profiles(
        people_page, "Managers / Lead", "Acme", "Software Engineer", 1, set(), 9999999999.0
    )
    assert sent2 == 1
    assert weekly2 is False
    hunter.click_profile_top_card_connect.assert_called_once_with(prof_tab, "Ananya Rao")


def test_instant_connect_without_modal_and_center_scroll_fallback(tmp_path):
    """LinkedIn Company People instant-Connect (flips to Pending with no modal) and intercepted clicks must succeed & record referral."""
    import threading
    from unittest.mock import MagicMock

    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.logging_utils import RunRecorder

    db = JobTrackerDB(tmp_path / "inst_conn.db")
    prof = JobProfile(keywords="Software Engineer", enable_referrals=True, referrals_per_company=3)
    hunter = PlaywrightJobHunter(
        profile=prof,
        tracker=db,
        llm=MagicMock(),
        recorder=RunRecorder.create(tmp_path / "runs", "InstantConnTest"),
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        user_id="usr_ic",
        profile_dir=tmp_path / "pw_ic",
    )

    # 1) _click_locator_robust falls back to force=True when normal click times out, after center scroll
    flaky_btn = MagicMock()
    flaky_btn.click.side_effect = [TimeoutError("intercepted by header"), None]
    assert hunter._click_locator_robust(MagicMock(), flaky_btn) is True
    assert flaky_btn.evaluate.called
    assert flaky_btn.click.call_count == 2
    assert flaky_btn.click.call_args_list[1].kwargs.get("force") is True

    # 2) _invite_from_current_page records referral when Connect flips directly to Pending with no dialog
    conn_btn = MagicMock()
    conn_btn.is_visible.return_value = True
    conn_btn.get_attribute.return_value = "Invite Shezan BAIG to connect"

    state = {"clicked": False}

    def _btn_eval(js, *_a):
        if "scrollIntoView" in js:
            return None
        if "!el || !el.isConnected" in js:
            return state["clicked"]
        return {"name": "Shezan BAIG", "href": "https://www.linkedin.com/in/shezan-baig", "cardText": "Shezan BAIG"}

    conn_btn.evaluate.side_effect = _btn_eval
    conn_btn.click.side_effect = lambda **_kw: state.__setitem__("clicked", True)

    btn_group = MagicMock()
    btn_group.count.return_value = 1
    btn_group.nth.return_value = conn_btn

    pend_btn = MagicMock()
    pend_btn.get_attribute.return_value = "Pending, click to withdraw invitation sent to Shezan BAIG"
    pend_group = MagicMock()
    pend_group.count.side_effect = lambda: 1 if state["clicked"] else 0
    pend_group.nth.return_value = pend_btn

    empty_loc = MagicMock(count=MagicMock(return_value=0), first=MagicMock(count=MagicMock(return_value=0)))
    page = MagicMock()
    page.url = "https://www.linkedin.com/company/nielsen/people/"
    page.locator.side_effect = lambda sel: (
        btn_group
        if "Invite " in sel
        else (pend_group if "Pending" in sel else empty_loc)
    )
    hunter._send_referral_connect_modal = MagicMock(return_value=(False, False))

    sent, weekly = hunter._invite_from_current_page(
        page, "HR / Recruiter", "NIELSEN", "Member Technical Staff II", 1, set(), 9999999999.0
    )
    assert sent == 1
    assert weekly is False
    recs = db.list_referrals("NIELSEN", user_id="usr_ic")
    assert len(recs) == 1
    assert recs[0]["person_name"] == "Shezan BAIG"


def test_pending_profile_skipped_without_burning_failure_budget_and_follow_sorted_first(tmp_path):
    """Follow cards are tried before Message cards, and already-Pending profile pages do not burn the 4-failure cap."""
    import threading
    from unittest.mock import MagicMock

    from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
    from desktop_agent.logging_utils import RunRecorder

    db = JobTrackerDB(tmp_path / "pend_skip.db")
    prof = JobProfile(keywords="Software Engineer", enable_referrals=True, referrals_per_company=2)
    hunter = PlaywrightJobHunter(
        profile=prof,
        tracker=db,
        llm=MagicMock(),
        recorder=RunRecorder.create(tmp_path / "runs", "PendSkipTest"),
        stop_event=threading.Event(),
        on_event=lambda _e: None,
        ask_user_callback=lambda _q: "done",
        user_id="usr_ps",
        profile_dir=tmp_path / "pw_ps",
    )

    people_page = MagicMock()
    people_page.evaluate.return_value = [
        {"name": f"Pend {i}", "href": f"https://www.linkedin.com/in/pend-{i}", "cardText": "Message", "action": "message"}
        for i in range(5)
    ] + [
        {"name": "Akriti Dwivedi", "href": "https://www.linkedin.com/in/akriti-dwivedi", "cardText": "Follow", "action": "follow"}
    ]

    prof_tab = MagicMock()
    prof_tab.url = "https://www.linkedin.com/in/akriti-dwivedi"
    pend_loc = MagicMock(count=MagicMock(return_value=1))
    main_loc = MagicMock()
    main_loc.first.inner_text.return_value = "Akriti Dwivedi Talent Acquisition"
    prof_tab.locator.side_effect = lambda sel: pend_loc if "Pending" in sel else main_loc
    people_page.context.new_page.return_value = prof_tab

    order_called: list[str] = []

    def _click_top(_p, pname):
        order_called.append(pname)
        return pname == "Akriti Dwivedi"

    hunter.click_profile_top_card_connect = MagicMock(side_effect=_click_top)
    hunter._send_referral_connect_modal = MagicMock(return_value=(True, False))

    sent, weekly = hunter._invite_referrals_via_profiles(
        people_page, "HR / Recruiter", "NIELSEN", "Member Technical Staff II", 1, set(), 9999999999.0
    )
    assert sent == 1
    assert weekly is False
    # Follow card ('Akriti Dwivedi') was prioritized first before any 'Message' card
    assert order_called == ["Akriti Dwivedi"]






