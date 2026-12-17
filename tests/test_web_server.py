"""Tests for the FastAPI dashboard, QR pairing, mobile view, and ask_user sync."""

import threading

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from desktop_agent.config import AppConfig
from desktop_agent.ui.web_server import _verify_http_auth, create_app


def test_dashboard_qr_mobile_and_answer_flow(tmp_path):
    cfg = AppConfig()
    cfg.logging.runs_dir = str(tmp_path / "runs")
    app = create_app(cfg)
    client = TestClient(app)

    resp = client.get("/")
    assert resp.status_code == 200
    assert "Autonomous Desktop Agent" in resp.text
    assert "<svg" in resp.text
    assert "/mobile?token=" in resp.text

    qr_resp = client.get("/api/qr")
    assert qr_resp.status_code == 200
    qr_data = qr_resp.json()
    assert qr_data["url"].startswith("http://")
    assert "<svg" in qr_data["svg"]

    mob_resp = client.get(f"/mobile?token={app.state.dashboard.pairing_token}")
    assert mob_resp.status_code == 200
    assert "Desktop Agent Remote" in mob_resp.text

    runs_resp = client.get("/api/runs")
    assert runs_resp.status_code == 200
    assert runs_resp.json() == []

    # Test blocking ask_user unblocked by /api/answer
    answers = []
    t = threading.Thread(target=lambda: answers.append(app.state.dashboard.ask_user("Where is file X?")))
    t.start()
    while app.state.dashboard.pending_question is None:
        pass
    ans_resp = client.post("/api/answer", json={"answer": "D:\\docs"})
    assert ans_resp.status_code == 200
    t.join(timeout=2.0)
    assert answers == ["D:\\docs"]


def test_non_loopback_requires_valid_pairing_token(tmp_path):
    cfg = AppConfig()
    cfg.logging.runs_dir = str(tmp_path / "runs")
    app = create_app(cfg)
    state = app.state.dashboard

    class _FakeClient:
        host = "192.168.1.42"

    class _FakeReq:
        client = _FakeClient()
        query_params = {}
        headers = {}
        cookies = {}

    with pytest.raises(HTTPException) as exc:
        _verify_http_auth(_FakeReq(), state)  # type: ignore[arg-type]
    assert exc.value.status_code == 401

    _FakeReq.query_params = {"token": state.pairing_token}
    _verify_http_auth(_FakeReq(), state)  # type: ignore[arg-type]


def test_multi_user_auth_and_data_isolation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MULTI_USER_REQUIRED", "true")

    cfg = AppConfig()
    cfg.logging.runs_dir = str(tmp_path / "runs")
    app = create_app(cfg)

    client_anon = TestClient(app)
    assert client_anon.get("/login").status_code == 200
    assert client_anon.get("/", follow_redirects=False).status_code == 302
    assert client_anon.get("/api/jobs/tracker").status_code == 401

    # User A registers, saves profile, and records an application
    client_a = TestClient(app)
    reg_a = client_a.post(
        "/api/auth/register",
        json={"email": "alice@example.com", "password": "password123", "name": "Alice"},
    )
    assert reg_a.status_code == 200
    uid_a = reg_a.json()["user"]["id"]
    client_a.post("/api/jobs/profile", json={"keywords": "Python, FastAPI", "experience_years": "3"})
    app.state.dashboard.job_tracker.record_application(
        platform="linkedin",
        company="AlphaTech",
        job_title="Python Engineer",
        hr_email="hr@alphatech.io",
        user_id=uid_a,
    )

    # User B registers, has empty tracker & separate profile
    client_b = TestClient(app)
    reg_b = client_b.post(
        "/api/auth/register",
        json={"email": "bob@example.com", "password": "secret999", "name": "Bob"},
    )
    assert reg_b.status_code == 200
    uid_b = reg_b.json()["user"]["id"]
    assert uid_a != uid_b

    assert client_a.get("/api/jobs/profile").json()["keywords"] == "Python, FastAPI"
    assert client_b.get("/api/jobs/profile").json()["keywords"] == ".NET, C#, SQL, React, Vue.js"
    assert client_a.get("/api/jobs/tracker").json()["stats"]["total_applied"] == 1
    assert client_b.get("/api/jobs/tracker").json()["stats"]["total_applied"] == 0

    login_html = client_anon.get("/login").text
    assert "Annamalai" not in login_html
    assert "Alex Taylor" in login_html

    # Recent Runs isolation per user
    from desktop_agent.logging_utils import RunRecorder

    rec_a = RunRecorder.create(cfg.logging.runs_dir, "Alice task", user_id=uid_a)
    rec_a.finish("success", "done", 1)
    assert len(client_a.get("/api/runs").json()) == 1
    assert client_b.get("/api/runs").json() == []
    assert client_b.get(f"/api/runs/{rec_a.run_dir.name}/events").status_code == 404

    # Logout invalidates session, login restores it
    client_a.post("/api/auth/logout")
    assert client_a.get("/api/jobs/tracker").status_code == 401
    login_a = client_a.post("/api/auth/login", json={"email": "alice@example.com", "password": "password123"})
    assert login_a.status_code == 200
    assert client_a.get("/api/jobs/tracker").json()["stats"]["total_applied"] == 1


def test_remote_browser_login_endpoints_per_user(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MULTI_USER_REQUIRED", "true")

    cfg = AppConfig()
    cfg.logging.runs_dir = str(tmp_path / "runs")
    app = create_app(cfg)
    client = TestClient(app)
    reg = client.post("/api/auth/register", json={"email": "m@example.com", "password": "pass123"})
    uid = reg.json()["user"]["id"]

    ws = app.state.dashboard.for_user(uid)
    calls = []
    ws.remote_login.start = lambda p="linkedin": calls.append(("start", p)) or True  # type: ignore[method-assign]
    ws.remote_login.send_click = lambda x, y: calls.append(("click", x, y))  # type: ignore[method-assign]
    ws.remote_login.send_text = lambda t: calls.append(("type", t))  # type: ignore[method-assign]
    ws.remote_login.send_key = lambda k: calls.append(("key", k))  # type: ignore[method-assign]
    ws.remote_login.stop = lambda: calls.append(("stop",))  # type: ignore[method-assign]
    ws.remote_login.latest_frame = b"jpg-bytes"
    ws.remote_login.current_url = "https://www.linkedin.com/login"

    assert client.post("/api/jobs/browser/start", json={"platform": "linkedin"}).status_code == 200
    frame = client.get("/api/jobs/browser/frame")
    assert frame.status_code == 200
    assert frame.content == b"jpg-bytes"
    assert client.post("/api/jobs/browser/click", json={"x": 400, "y": 250}).status_code == 200
    assert client.post("/api/jobs/browser/type", json={"text": "m@example.com"}).status_code == 200
    assert client.post("/api/jobs/browser/key", json={"key": "Enter"}).status_code == 200
    assert client.post("/api/jobs/browser/stop").status_code == 200

    assert calls == [
        ("start", "linkedin"),
        ("click", 400, 250),
        ("type", "m@example.com"),
        ("key", "Enter"),
        ("stop",),
    ]


def test_job_hunter_live_frame_and_browser_lock_guards(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MULTI_USER_REQUIRED", "true")

    cfg = AppConfig()
    cfg.logging.runs_dir = str(tmp_path / "runs")
    app = create_app(cfg)
    client = TestClient(app)
    reg = client.post("/api/auth/register", json={"email": "tab@example.com", "password": "pass123"})
    uid = reg.json()["user"]["id"]

    ws = app.state.dashboard.for_user(uid)

    # Desktop page has Job Hunter live browser tab preview & direct browser launcher (no password inputs)
    dash_html = client.get("/").text
    assert "hunterScreenPreview" in dash_html
    assert "remoteBrowserStatus" in dash_html
    assert "remoteTypeInput" not in dash_html
    assert "Open LinkedIn &amp; Naukri Browser" in dash_html
    assert 'data-jtab="login"' in dash_html
    assert "1. LinkedIn &amp; Naukri Login" in dash_html
    assert "2A. Resume Upload" in dash_html
    assert "2B. Job Preferences &amp; Experience" in dash_html
    assert "2C. Referral Outreach Settings" in dash_html
    assert "switchJobSection" in dash_html
    assert "table-scroll" in dash_html
    assert "split-live" in dash_html
    assert "openFullscreenPreview" in dash_html
    assert "View Full Screen" in dash_html

    # /browser route requires login when multi-user enabled and loads cleanly when authenticated
    anon = TestClient(app)
    assert anon.get("/browser", follow_redirects=False).status_code == 302
    br_resp = client.get("/browser")
    assert br_resp.status_code == 200
    assert "LinkedIn Login" in br_resp.text
    assert "Naukri Login" in br_resp.text

    # Browser status & tab endpoints
    st_resp = client.get("/api/jobs/browser/status")
    assert st_resp.status_code == 200
    assert "vnc_ready" in st_resp.json()
    tab_resp = client.post("/api/jobs/browser/tab", json={"platform": "naukri"})
    assert tab_resp.status_code == 200
    assert ws.remote_login.active_tab == "naukri"

    # live_frame updates latest_screenshot/latest_browser_url without flooding recent_events
    ws.broadcast({"type": "hunter_cycle_started", "step": 0, "cycle": 1, "run_id": "run_xyz"})
    before_count = len(ws.recent_events)
    ws.broadcast(
        {
            "type": "live_frame",
            "screenshot": "screenshots/live_pw.jpg",
            "url": "https://www.linkedin.com/jobs/view/123/",
            "title": "Software Engineer",
        }
    )
    assert len(ws.recent_events) == before_count
    assert ws.latest_screenshot == "/api/runs/run_xyz/screenshots/live_pw.jpg"
    assert ws.latest_browser_url == "https://www.linkedin.com/jobs/view/123/"

    # Guard prevents profile lock collision when Job Hunter is running
    ws.job_hunter.is_running = True
    conflict = client.post("/api/jobs/browser/start", json={"platform": "linkedin"})
    assert conflict.status_code == 409

    # Frame endpoint surfaces last_error cleanly when frame is not yet ready
    ws.job_hunter.is_running = False
    ws.remote_login.latest_frame = None
    ws.remote_login.last_error = "Playwright missing X server"
    frame_err = client.get("/api/jobs/browser/frame")
    assert frame_err.status_code == 204
    assert frame_err.headers.get("X-Browser-Error") == "Playwright missing X server"

    # Active automation VNC port surfaces cleanly for CAPTCHA/verification completion
    ws.remote_login.last_error = ""
    ws.remote_login.vnc_port = None
    ws.broadcast({"type": "live_vnc", "vnc_port": 5999})
    live_st = client.get("/api/jobs/browser/status")
    assert live_st.status_code == 200
    assert live_st.json()["vnc_ready"] is True
    assert live_st.json()["mode"] == "vnc"
    assert live_st.json()["automation_live"] is True
    ws.broadcast({"type": "run_finished", "status": "success"})
    assert ws.active_vnc_port is None
    after_st = client.get("/api/jobs/browser/status")
    assert after_st.json()["automation_live"] is False

    # UI renders interactive browser verification prompts on desktop, mobile, and /browser
    desk_html = client.get("/").text
    assert "askBrowserBar" in desk_html
    assert "Open Interactive Browser Window" in desk_html
    assert "submitDoneVerification" in desk_html
    mob_html = client.get(f"/mobile?token={app.state.dashboard.pairing_token}").text
    assert "mobBrowserActions" in mob_html
    assert "submitDoneVerification" in mob_html
    assert "Done Verification & Resume" in br_resp.text

