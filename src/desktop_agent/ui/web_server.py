"""Local FastAPI web dashboard & QR-paired mobile companion for live logs, prompts, and Q&A."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import secrets
import socket
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

import qrcode
import qrcode.image.svg
from fastapi import FastAPI, File, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from pydantic import BaseModel

from desktop_agent.config import AppConfig, load_config
from desktop_agent.core.safety import SafetyController
from desktop_agent.jobs.fresher_outreach import FresherOutreachRunner
from desktop_agent.jobs.remote_login import RemoteBrowserLoginSession
from desktop_agent.jobs.resume import extract_current_company_from_resume, extract_resume_text
from desktop_agent.jobs.scheduler import FullDayJobHunter
from desktop_agent.jobs.tracker import FresherOutreachConfig, JobProfile, JobTrackerDB
from desktop_agent.logging_utils import format_event_human, get_run_owner, list_runs, load_run_events


def get_lan_ip() -> str:
    """Detect the machine's primary local network IPv4 address for mobile QR access."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return "127.0.0.1"


def build_qr_svg(url: str) -> str:
    """Render a crisp inline SVG QR code with a white quiet zone."""
    qr = qrcode.QRCode(border=2, box_size=8)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    svg = buf.getvalue().decode("utf-8")
    return svg.replace("<svg ", '<svg style="background:#fff;border-radius:8px;padding:6px;max-width:190px;height:auto;" ', 1)


_DESKTOP_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Autonomous Desktop Agent</title>
  <style>
    :root { --bg:#080d1a; --card:#12192c; --card-alt:#0e1526; --border:#24304d; --text:#e2e8f0; --muted:#94a3b8; --accent:#38bdf8; --accent-2:#0284c7; --danger:#ef4444; --ok:#22c55e; }
    * { box-sizing: border-box; font-family: "Inter", "Segoe UI", system-ui, sans-serif; }
    html, body { margin:0; max-width:100%; overflow-x:hidden; background:radial-gradient(circle at top right, #0f1b38 0%, var(--bg) 55%); color:var(--text); min-height:100vh; }
    header { padding:14px 20px; border-bottom:1px solid var(--border); background:rgba(13, 19, 36, 0.85); backdrop-filter:blur(10px); position:sticky; top:0; z-index:20; display:flex; justify-content:space-between; align-items:center; gap:10px; }
    header h1 { margin:0; font-size:17px; color:var(--accent); letter-spacing:-0.01em; }
    main { display:grid; grid-template-columns: 390px 1fr; gap:16px; padding:16px 24px; max-width:1440px; margin:0 auto; }
    .card:hover { border-color:#334873; }
    .card-title { margin:0 0 4px 0; font-size:15px; color:#f8fafc; display:flex; align-items:center; justify-content:space-between; gap:8px; }
    .card-sub { margin:0 0 12px 0; font-size:12px; color:var(--muted); line-height:1.4; }
    label { display:block; font-size:12px; color:#cbd5e1; font-weight:500; }
    textarea, input, select { width:100%; background:#090f1e; color:var(--text); border:1px solid var(--border); border-radius:8px; padding:9px 11px; margin-top:5px; margin-bottom:12px; transition:border-color .18s ease, box-shadow .18s ease; }
    textarea:focus, input:focus, select:focus { outline:none; border-color:var(--accent); box-shadow:0 0 0 3px rgba(56, 189, 248, 0.14); }
    button { border:none; border-radius:8px; padding:9px 14px; font-weight:600; cursor:pointer; color:#fff; background:linear-gradient(135deg, #0284c7, #0ea5e9); transition:transform .16s ease, opacity .16s ease, box-shadow .18s ease; }
    button:hover { transform:translateY(-1px); box-shadow:0 6px 16px rgba(2, 132, 199, 0.28); }
    button:active { transform:translateY(0); opacity:.92; }
    button.danger { background:linear-gradient(135deg, #dc2626, #ef4444); }
    button.secondary { background:#27344f; box-shadow:none; }
    button.secondary:hover { background:#334366; box-shadow:none; }
    .row { display:flex; gap:8px; align-items:center; }
    .field-grid { display:grid; grid-template-columns:repeat(2, minmax(0, 1fr)); gap:10px; }
    .log { max-height:420px; overflow:auto; font-family:Consolas, monospace; font-size:12px; background:#070b15; padding:10px; border-radius:8px; border:1px solid var(--border); }
    .log-item { padding:6px 0; border-bottom:1px solid #182238; word-break:break-word; }
    img.preview { width:100%; border-radius:8px; border:1px solid var(--border); margin-top:10px; background:#000; }
    .runs-list { max-height:200px; overflow:auto; font-size:13px; }
    .run-row { padding:8px; border-bottom:1px solid var(--border); cursor:pointer; transition:background .15s ease; }
    .run-row:hover { background:#1a233d; }
    .badge { display:inline-block; padding:3px 9px; border-radius:999px; font-size:11px; background:#1e293b; color:var(--accent); font-weight:600; }
    .ask-box { display:none; background:#1e1b4b; border:1px solid #818cf8; border-radius:10px; padding:12px; margin-bottom:12px; animation:cardEnter .25s ease-out; }
    .ask-box h4 { margin:0 0 6px 0; color:#c7d2fe; }
    .qr-box { text-align:center; padding-top:6px; }
    .qr-url { font-size:11px; color:var(--muted); word-break:break-all; margin:8px 0; }
    .tabs { display:flex; gap:8px; padding:12px 24px 0 24px; max-width:1440px; margin:0 auto; overflow-x:auto; overflow-y:visible; }
    .tab-btn { position:relative; background:#131a2e; border:1px solid var(--border); color:var(--muted); border-radius:10px; padding:9px 16px; cursor:pointer; font-weight:600; white-space:nowrap; transition:all .2s ease; box-shadow:none; }
    .tab-btn.active { background:linear-gradient(135deg, #0284c7, #0ea5e9); color:#fff; border-color:transparent; box-shadow:0 4px 14px rgba(14, 165, 233, 0.25); }
    .tab-info-icon { display:inline-flex; align-items:center; justify-content:center; width:16px; height:16px; margin-left:6px; border-radius:999px; font-size:10px; font-weight:700; background:rgba(148,163,184,0.22); color:inherit; vertical-align:middle; }
    .tab-explain { position:relative; height:0; overflow:visible; max-width:1440px; margin:0 auto; }
    .tab-explain-inner { display:none; position:fixed; z-index:90; max-width:390px; pointer-events:none; background:rgba(15, 23, 42, 0.97); border:1px solid rgba(56, 189, 248, 0.45); border-left:3px solid var(--accent); border-radius:10px; padding:10px 14px; font-size:12.5px; color:#e2e8f0; line-height:1.45; box-shadow:0 12px 30px rgba(2, 6, 23, 0.72); }
    .tab-explain-inner.open { display:block; animation:cardEnter .14s ease-out; }
    .tab-explain-inner strong { color:var(--accent); display:block; margin-bottom:3px; }
    .tab-panel { display:none; }
    .tab-panel.active { display:grid; grid-template-columns: 410px 1fr; gap:16px; padding:14px 24px 28px 24px; max-width:1440px; width:100%; margin:0 auto; animation:cardEnter .24s ease-out; }
    .tab-panel.active > *, #jobsLeftCol, #jobsRightCol, #fresherLeftCol, #fresherRightCol { min-width:0; max-width:100%; }
    .card { width:100%; max-width:100%; min-width:0; background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px; margin-bottom:16px; box-shadow:0 8px 24px rgba(2, 6, 23, 0.35); transition:border-color .22s ease, transform .22s ease, box-shadow .22s ease; }
    .jobs-subnav { grid-column: 1 / -1; display:flex; gap:8px; overflow-x:auto; padding:6px; background:rgba(18, 25, 44, 0.9); border:1px solid var(--border); border-radius:12px; scrollbar-width:none; }
    .jobs-subnav::-webkit-scrollbar { display:none; }
    .jtab-btn { background:transparent; color:var(--muted); border:1px solid transparent; padding:8px 13px; border-radius:8px; font-size:12px; font-weight:600; white-space:nowrap; box-shadow:none; transition:all .2s cubic-bezier(.4,0,.2,1); }
    .jtab-btn:hover { color:#fff; background:rgba(56, 189, 248, 0.08); transform:none; box-shadow:none; }
    .jtab-btn.active { background:#0284c7; color:#fff; border-color:rgba(56, 189, 248, 0.4); box-shadow:0 3px 10px rgba(2, 132, 199, 0.3); }
    .jsec-hidden { display:none !important; }
    .jsec-enter { animation:cardEnter .28s cubic-bezier(.22,.61,.36,1); }
    .step-next-row { display:flex; justify-content:space-between; align-items:center; gap:8px; margin-top:10px; padding-top:10px; border-top:1px solid var(--border); }
    .split-live { display:grid; grid-template-columns:minmax(0, 1fr) minmax(0, 1.15fr); gap:14px; align-items:stretch; }
    .split-pane { display:flex; flex-direction:column; min-width:0; background:#090f1e; border:1px solid var(--border); border-radius:10px; padding:12px; }
    .split-pane .log { flex:1; max-height:360px; }
    .split-pane img.preview { margin-top:6px; max-height:360px; object-fit:contain; cursor:zoom-in; }
    .fs-overlay { display:none; position:fixed; inset:0; z-index:9999; background:rgba(2, 6, 23, 0.96); backdrop-filter:blur(6px); flex-direction:column; padding:14px; }
    .fs-overlay.open { display:flex; animation:cardEnter .2s ease-out; }
    .fs-bar { display:flex; justify-content:space-between; align-items:center; gap:10px; padding-bottom:10px; border-bottom:1px solid var(--border); }
    .fs-body { flex:1; display:flex; align-items:center; justify-content:center; overflow:auto; padding-top:10px; }
    .fs-body img { max-width:98vw; max-height:86vh; object-fit:contain; border-radius:8px; border:1px solid var(--border); background:#000; }
    @keyframes cardEnter { from { opacity:0; transform:translateY(10px) scale(0.992); } to { opacity:1; transform:translateY(0) scale(1); } }
    .kpi-grid { display:grid; grid-template-columns: repeat(5, 1fr); gap:10px; margin-bottom:14px; }
    .remote-box { display:none; margin-top:12px; padding:12px; background:#090f1e; border:1px solid var(--accent); border-radius:10px; animation:cardEnter .22s ease-out; }
    .remote-frame { width:100%; border-radius:6px; border:1px solid var(--border); cursor:crosshair; display:block; }
    .kpi { background:#090f1e; border:1px solid var(--border); border-radius:10px; padding:10px 12px; transition:border-color .2s ease; }
    .kpi small { color:var(--muted); display:block; font-size:11px; }
    .kpi strong { font-size:20px; color:var(--accent); }
    .table-scroll { width:100%; max-width:100%; max-height:340px; overflow:auto; -webkit-overflow-scrolling:touch; border:1px solid var(--border); border-radius:8px; }
    .table-scroll table { width:100%; min-width:680px; border-collapse:collapse; font-size:12px; }
    th, td { text-align:left; padding:8px; border-bottom:1px solid var(--border); vertical-align:top; }
    th { color:var(--muted); font-weight:600; }
    .chk-row { display:flex; flex-wrap:wrap; gap:10px; margin:6px 0 12px 0; font-size:13px; }
    .chk-row label { display:flex; align-items:center; gap:6px; width:auto; margin:0; }
    .chk-row input { width:auto; margin:0; }
    @media (max-width: 900px) {
      header { padding:12px 14px; }
      header h1 { font-size:15px; }
      .tabs { padding:10px 12px 0 12px; }
      .tab-panel.active { grid-template-columns: 1fr; padding:10px 12px 24px 12px; gap:12px; }
      .jobs-subnav { position:sticky; top:56px; z-index:15; backdrop-filter:blur(10px); }
      textarea, input, select { font-size:16px; min-height:42px; }
      button { min-height:40px; }
      .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .kpi-grid .kpi:last-child { grid-column: 1 / -1; }
      .split-live { grid-template-columns: 1fr; }
      .card { padding:13px; }
    }
  </style>
</head>
<body>
  <header>
    <h1>Autonomous Desktop Agent</h1>
    <div class="row" style="flex-wrap:wrap;justify-content:flex-end;">
      <span class="badge" style="background:#0f172a;color:#cbd5e1;">__USER_BADGE__</span>
      <a href="/admin" style="display:__ADMIN_DISPLAY__;color:#fbbf24;font-size:13px;font-weight:600;text-decoration:none;border:1px solid rgba(251,191,36,0.35);padding:4px 10px;border-radius:999px;">Admin</a>
      <a href="/login" style="color:var(--accent);font-size:13px;text-decoration:none;">__AUTH_LINK_TEXT__</a>
      <button id="logoutBtn" class="secondary" style="display:__LOGOUT_DISPLAY__;padding:5px 10px;font-size:12px;" onclick="logoutUser()">Sign Out</button>
      <a href="/mobile?token=__PAIR_TOKEN__" style="color:var(--accent);font-size:13px;text-decoration:none;margin-right:4px;">Mobile View</a>
      <span id="statusBadge" class="badge">Idle</span>
    </div>
  </header>

  <div class="tabs">
    <button id="tabBtnAgent" class="tab-btn active" onclick="switchTab('agent')" title="Run general autonomous OS/desktop tasks with live screen preview and QR mobile companion for Q&A.">Desktop Agent<span class="tab-info-icon" aria-hidden="true">?</span></button>
    <button id="tabBtnJobs" class="tab-btn" onclick="switchTab('jobs')" title="Automatically score JDs against your resume, apply to LinkedIn Easy Apply & Naukri jobs all day, extract HR emails, and send referral requests.">Job Hunter (LinkedIn & Naukri)<span class="tab-info-icon" aria-hidden="true">?</span></button>
    <button id="tabBtnFresher" class="tab-btn" onclick="switchTab('fresher')" title="Discover recently funded or newly founded startups matching your industry & role preference, and send personalized LinkedIn connection/referral invites to Founders, Managers & Employees.">Startup Outreach<span class="tab-info-icon" aria-hidden="true">?</span></button>
  </div>

  <div class="tab-explain">
    <div id="tabExplainBanner" class="tab-explain-inner"></div>
  </div>

  <div style="max-width:1440px;margin:12px auto 0 auto;padding:0 24px;">
    <div id="askBox" class="ask-box">
      <h4>Agent Needs Your Input</h4>
      <div id="askQuestion" style="margin-bottom:8px; font-size:14px;"></div>
      <div id="askBrowserBar" style="display:none;margin-bottom:10px;">
        <div class="row" style="flex-wrap:wrap;gap:8px;margin-bottom:8px;">
          <a id="askOpenBrowserBtn" href="/browser" target="LinkedInNaukriBrowser" style="display:inline-flex;align-items:center;padding:8px 14px;border-radius:8px;background:#0284c7;color:#fff;font-size:13px;font-weight:600;text-decoration:none;">Open Interactive Browser Window ↗</a>
          <button type="button" class="secondary" onclick="toggleAskVncFrame()">Show / Hide Live Window Inline</button>
          <button type="button" onclick="submitDoneVerification()" style="background:#16a34a;">Done Verification — Resume ✓</button>
        </div>
        <iframe id="askVncFrame" src="about:blank" style="display:none;width:100%;height:560px;border:1px solid #4c1d95;border-radius:10px;background:#000;"></iframe>
      </div>
      <div class="row">
        <input id="askAnswerInput" placeholder="Type your answer and press Enter..." style="margin:0; flex:1;" onkeydown="if(event.key==='Enter') submitAnswer()" />
        <button onclick="submitAnswer()">Send Answer</button>
      </div>
    </div>
  </div>

  <div id="panelAgent" class="tab-panel active">
    <div>
      <section class="card">
        <h3 style="margin-top:0">Launch Task</h3>
        <label>Task Instruction</label>
        <textarea id="taskInput" rows="4" placeholder="e.g. Open Notepad, write a checklist, and save it to Desktop as checklist.txt"></textarea>
        <div class="row">
          <div style="flex:1">
            <label>Provider</label>
            <select id="providerSelect">
              <option value="openai">openai</option>
              <option value="gemini">gemini</option>
              <option value="ollama">ollama (local $0)</option>
              <option value="anthropic">anthropic</option>
            </select>
          </div>
          <div style="flex:1">
            <label>Mode</label>
            <select id="modeSelect">
              <option value="autonomous">autonomous</option>
              <option value="supervised">supervised</option>
            </select>
          </div>
        </div>
        <label>Model</label>
        <input id="modelInput" list="bedrockModelPresets" value="__DEFAULT_MODEL__" />
        <datalist id="bedrockModelPresets">
          <option value="moonshotai.kimi-k2.5">moonshotai.kimi-k2.5 (Recommended Vision + Deep Reasoning)</option>
          <option value="mistral.mistral-large-3-675b-instruct">mistral.mistral-large-3-675b-instruct (Fast Vision)</option>
          <option value="qwen.qwen3-vl-235b-a22b-instruct">qwen.qwen3-vl-235b-a22b-instruct</option>
          <option value="zai.glm-5">zai.glm-5 (Text Reasoner)</option>
        </datalist>
        <div class="row">
          <button id="startBtn" onclick="startTask()">Run Task</button>
          <button id="pauseBtn" class="secondary" onclick="togglePause()">Pause</button>
          <button id="stopBtn" class="danger" onclick="stopTask()">STOP</button>
        </div>
        <h4 style="margin-bottom:8px">Recent Runs</h4>
        <div id="runsList" class="runs-list"></div>
      </section>

      <section class="card">
        <h3 style="margin-top:0">Mobile Companion (Scan QR)</h3>
        <div class="qr-box">
          __QR_SVG__
          <div class="qr-url"><a id="mobileUrlLink" href="__MOBILE_URL__" target="_blank" style="color:var(--accent)">__MOBILE_URL__</a></div>
          <button class="secondary" style="font-size:12px;padding:6px 10px;" onclick="copyMobileUrl()">Copy Mobile Link</button>
          <p style="font-size:12px;color:var(--muted);margin-bottom:0">
            Scan on the same Wi-Fi to view real-time logs, answer agent questions, and send prompts from your phone.
          </p>
        </div>
      </section>
    </div>

    <section class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:10px;flex-wrap:wrap;gap:8px;">
        <div class="row" style="flex-wrap:wrap;">
          <h3 style="margin:0;margin-right:6px;">Live Execution & Screen</h3>
          <button style="font-size:12px;padding:6px 12px;" onclick="startTask()">Run Task</button>
          <button class="secondary" style="font-size:12px;padding:6px 12px;" onclick="togglePause()">Pause</button>
          <button class="danger" style="font-size:12px;padding:6px 12px;" onclick="stopTask()">STOP</button>
        </div>
        <div class="row">
          <label style="font-size:12px;color:var(--muted);display:flex;align-items:center;gap:6px;margin:0;width:auto;">
            <input id="rawToggle" type="checkbox" style="width:auto;margin:0;" /> Show raw JSON
          </label>
          <button class="secondary" style="font-size:12px;padding:6px 10px;" onclick="openFullscreenPreview('screenPreview', 'Desktop Agent Live Screen')">View Full Screen</button>
        </div>
      </div>
      <div class="split-live">
        <div class="split-pane">
          <strong style="font-size:12px;color:#cbd5e1;margin-bottom:6px;">Live Logs</strong>
          <div id="liveLog" class="log"></div>
        </div>
        <div class="split-pane">
          <strong style="font-size:12px;color:#cbd5e1;margin-bottom:4px;">Live Screen Preview</strong>
          <img id="screenPreview" class="preview" style="display:none" alt="Live screenshot preview" onclick="openFullscreenPreview('screenPreview', 'Desktop Agent Live Screen')" />
        </div>
      </div>
    </section>
  </div>

  <div id="panelJobs" class="tab-panel">
    <div class="jobs-subnav" role="tablist" aria-label="Job Hunter Sections">
      <button class="jtab-btn" data-jtab="login" onclick="switchJobSection('login')">1. Connect Login</button>
      <button class="jtab-btn" data-jtab="profile" onclick="switchJobSection('profile')">2. Profile &amp; Resume</button>
      <button class="jtab-btn" data-jtab="live" onclick="switchJobSection('live')">3. Hunter &amp; Live</button>
      <button class="jtab-btn" data-jtab="tracker" onclick="switchJobSection('tracker')">4. Applied Tracker</button>
      <button class="jtab-btn" data-jtab="all" onclick="switchJobSection('all')">All Cards</button>
    </div>

    <div id="jobsLeftCol">
      <section class="card" data-jsec="login">
        <h3 class="card-title">
          <span>1. LinkedIn &amp; Naukri Login</span>
          <span class="badge">Step 1</span>
        </h3>
        <p class="card-sub">Open the interactive browser to sign in directly on LinkedIn &amp; Naukri (your session stays saved privately).</p>
        <div class="row" style="flex-wrap:wrap;">
          <button onclick="startRemoteBrowser('both')" style="flex:1;min-width:190px;">Open LinkedIn &amp; Naukri Browser</button>
        </div>
        <div class="row" style="flex-wrap:wrap;margin-top:8px;">
          <button class="secondary" style="font-size:12px;padding:7px 11px;flex:1;" onclick="startRemoteBrowser('linkedin')">LinkedIn Tab</button>
          <button class="secondary" style="font-size:12px;padding:7px 11px;flex:1;" onclick="startRemoteBrowser('naukri')">Naukri Tab</button>
          <button class="secondary" style="font-size:12px;padding:7px 11px;flex:1;" onclick="stopRemoteBrowser()">Save &amp; Close</button>
        </div>
        <div id="remoteBrowserBox" class="remote-box">
          <div class="row" style="justify-content:space-between;align-items:center;margin-bottom:6px;flex-wrap:wrap;">
            <span id="remoteBrowserStatus" style="font-size:12px;color:var(--accent);word-break:break-all;">Opening browser window...</span>
            <a href="/browser" target="LinkedInNaukriBrowser" style="font-size:12px;color:var(--accent);font-weight:600;text-decoration:none;">Open Browser Window ↗</a>
          </div>
          <iframe id="remoteBrowserVncFrame" src="about:blank" style="width:100%;height:540px;border:1px solid var(--border);border-radius:8px;background:#000;display:none;"></iframe>
        </div>
        <div class="step-next-row">
          <span style="font-size:11px;color:var(--muted);">Signed in to both portals?</span>
          <button class="secondary" style="font-size:12px;padding:7px 12px;" onclick="switchJobSection('profile')">Next: Profile &amp; Resume →</button>
        </div>
      </section>

      <section class="card" data-jsec="profile">
        <h3 class="card-title">
          <span>2A. Resume Upload</span>
          <span class="badge">Profile</span>
        </h3>
        <p class="card-sub">Upload your latest PDF/TXT resume for AI skill matching and form auto-fill.</p>
        <label>Upload Resume (PDF / TXT)</label>
        <div class="row" style="margin-bottom:10px;flex-wrap:wrap;">
          <input id="resumeFile" type="file" accept=".pdf,.txt" style="margin:0;flex:1;min-width:180px;" />
          <button class="secondary" onclick="uploadResume()">Upload</button>
        </div>
        <label>Saved Resume File Path</label>
        <input id="jobResumePath" placeholder="Uploaded resume path or C:\\Users\\...\\Resume.pdf" />
        <div id="resumeStatus" style="font-size:11px;color:var(--accent);margin:-6px 0 4px 0;"></div>
      </section>

      <section class="card" data-jsec="profile">
        <h3 class="card-title">
          <span>2B. Job Preferences &amp; Experience</span>
          <span class="badge">Matching</span>
        </h3>
        <p class="card-sub">Used to score JDs, filter Naukri experience slider, and auto-fill applications.</p>
        <label>Skills / Target Keywords</label>
        <input id="jobKeywords" placeholder=".NET, C#, SQL, React, Vue.js" />
        <label>Current Company (never apply or send referrals here)</label>
        <input id="jobCurrentCompany" placeholder="Auto-detected from resume or e.g. Acme Corp" />
        <div class="field-grid">
          <div><label>Experience (yrs)</label><input id="jobExp" /></div>
          <div><label>Notice (days)</label><input id="jobNotice" /></div>
          <div><label>Current CTC</label><input id="jobCurrentCtc" placeholder="e.g. 8" /></div>
          <div><label>Expected CTC</label><input id="jobCtc" /></div>
          <div><label>Location</label><input id="jobLocation" /></div>
          <div><label>Posted Within (hrs)</label><input id="jobHours" type="number" /></div>
          <div><label>Jobs / Cycle</label><input id="jobMaxCycle" type="number" /></div>
          <div><label>Min Match (%)</label><input id="jobMinMatch" type="number" min="0" max="100" /></div>
        </div>
        <label>Poll Every (min)</label>
        <input id="jobInterval" type="number" />
        <label>Extra Profile / Auto-Fill Facts</label>
        <input id="jobExtraFacts" placeholder="e.g. City: Chennai, Willing to relocate: Yes, B.E. CSE" />
        <div class="chk-row" style="margin-top:0;">
          <label><input id="jobAutoFill" type="checkbox" checked /> Auto-fill screening questions from profile &amp; resume</label>
        </div>
        <label>Platforms</label>
        <div class="chk-row">
          <label><input id="platLinkedin" type="checkbox" checked /> LinkedIn (Easy Apply)</label>
          <label><input id="platNaukri" type="checkbox" checked /> Naukri (Direct Apply)</label>
        </div>
      </section>

      <section class="card" data-jsec="profile">
        <h3 class="card-title">
          <span>2C. Referral Outreach Settings</span>
          <span class="badge">Referrals</span>
        </h3>
        <p class="card-sub">Automatically send personalized referral notes on LinkedIn to employees at target companies.</p>

        <div style="background:#090f1e;border:1px solid var(--border);border-radius:10px;padding:10px 12px;margin-bottom:12px;">
          <strong style="display:block;font-size:12px;color:var(--accent);margin-bottom:8px;">1. When to Send Referrals</strong>
          <div style="display:flex;flex-direction:column;gap:8px;font-size:13px;">
            <label style="display:flex;align-items:flex-start;gap:8px;margin:0;cursor:pointer;">
              <input id="refEnabled" type="checkbox" checked style="width:auto;margin:2px 0 0 0;" />
              <span><strong>Direct Applications</strong> <span style="color:var(--muted);">(after LinkedIn Easy Apply or Naukri submit)</span></span>
            </label>
            <label style="display:flex;align-items:flex-start;gap:8px;margin:0;cursor:pointer;">
              <input id="refExternal" type="checkbox" checked style="width:auto;margin:2px 0 0 0;" />
              <span><strong>External-Site Redirects</strong> <span style="color:var(--muted);">(save job link &amp; ask for referral before applying externally)</span></span>
            </label>
          </div>
        </div>

        <div style="background:#090f1e;border:1px solid var(--border);border-radius:10px;padding:10px 12px;margin-bottom:12px;">
          <strong style="display:block;font-size:12px;color:var(--accent);margin-bottom:6px;">2. Who to Contact (Priority Order)</strong>
          <div class="chk-row" style="margin:0 0 10px 0;">
            <label><input id="refHr" type="checkbox" checked /> HR / Recruiter</label>
            <label><input id="refManagerLead" type="checkbox" checked /> Managers / Lead</label>
            <label><input id="refFounder" type="checkbox" checked /> Founder / CEO</label>
            <label><input id="refRole" type="checkbox" checked /> Same Role Employee</label>
          </div>
          <div class="field-grid">
            <div>
              <label>Max Requests / Company</label>
              <input id="refPerCompany" type="number" style="margin-bottom:0;" />
            </div>
            <div>
              <label>Extra Search Keywords (optional)</label>
              <input id="refKeywords" type="text" placeholder="e.g. Engineering Manager, Tech Lead" style="margin-bottom:0;" />
            </div>
          </div>
        </div>

        <div style="background:#090f1e;border:1px solid var(--border);border-radius:10px;padding:10px 12px;margin-bottom:12px;">
          <strong style="display:block;font-size:12px;color:var(--accent);margin-bottom:8px;">3. Referral Message Templates</strong>
          <label>Direct-Apply Referral Note</label>
          <textarea id="refTemplate" rows="3"></textarea>
          <label>External-Site Referral Note (Before Applying)</label>
          <textarea id="refExternalTemplate" rows="3" style="margin-bottom:0;"></textarea>
        </div>
        <div class="step-next-row" style="flex-wrap:wrap;">
          <button class="secondary" onclick="saveJobProfile()">Save Profile</button>
          <button onclick="saveJobProfile().then(()=>switchJobSection('live'))">Save &amp; Go to Run →</button>
        </div>
      </section>
    </div>

    <div id="jobsRightCol">
      <section class="card" data-jsec="live">
        <h3 class="card-title">
          <span>3A. Automation Controls</span>
          <span id="hunterStatusBadge" class="badge">Hunter Idle</span>
        </h3>
        <p class="card-sub">Runs in the cloud all day even after closing your mobile browser.</p>
        <div class="row" style="flex-wrap:wrap;">
          <button onclick="startJobHunter(true)" style="flex:1;min-width:150px;">Start Full-Day Hunter</button>
          <button class="secondary" onclick="startJobHunter(false)">Run One Cycle</button>
          <button class="danger" onclick="stopJobHunter()">Stop Hunter</button>
        </div>
        <div class="step-next-row">
          <button class="secondary" style="font-size:12px;padding:6px 10px;" onclick="switchJobSection('profile')">← Edit Profile</button>
          <button class="secondary" style="font-size:12px;padding:6px 10px;" onclick="switchJobSection('tracker')">View Applied Tracker →</button>
        </div>
      </section>

      <section class="card" data-jsec="live">
        <div class="split-live">
          <div class="split-pane">
            <div class="row" style="justify-content:space-between;align-items:center;margin-bottom:6px;">
              <h3 style="margin:0;font-size:15px;">3B. Job Hunter Live Logs</h3>
            </div>
            <div id="hunterLog" class="log" style="max-height:360px;"></div>
          </div>
          <div class="split-pane">
            <div class="row" style="justify-content:space-between;align-items:center;margin-bottom:6px;flex-wrap:wrap;">
              <h3 style="margin:0;font-size:15px;">3C. Live Opened Browser Window</h3>
              <button class="secondary" style="font-size:11px;padding:5px 10px;" onclick="openFullscreenPreview('hunterScreenPreview', 'Live Opened Browser Tab')">View Full Screen</button>
            </div>
            <span id="hunterBrowserUrl" style="font-size:11px;color:var(--muted);word-break:break-all;margin-bottom:6px;">Idle (waiting for browser run)</span>
            <img id="hunterScreenPreview" class="preview" style="display:none;margin-top:4px;" alt="Live Opened Browser Tab" onclick="openFullscreenPreview('hunterScreenPreview', 'Live Opened Browser Tab')" />
          </div>
        </div>
      </section>

      <section class="card" data-jsec="tracker">
        <div class="row" style="justify-content:space-between;margin-bottom:10px;flex-wrap:wrap;">
          <h3 style="margin:0;font-size:15px;">Applied Jobs &amp; Referral Tracker</h3>
          <div class="row">
            <button class="secondary" style="padding:6px 10px;font-size:12px;" onclick="loadJobTracker()">Refresh</button>
            <button class="secondary" style="padding:6px 10px;font-size:12px;" onclick="exportJobsCsv()">Export CSV</button>
          </div>
        </div>
        <div class="kpi-grid">
          <div class="kpi"><small>Total Jobs Applied</small><strong id="kpiTotal">0</strong></div>
          <div class="kpi"><small>Applied Today</small><strong id="kpiToday">0</strong></div>
          <div class="kpi"><small>Referrals Sent (Employees)</small><strong id="kpiReferrals">0</strong></div>
          <div class="kpi"><small>Companies Contacted</small><strong id="kpiCompanies">0</strong></div>
          <div class="kpi"><small>HR Emails Found</small><strong id="kpiHrEmails">0</strong></div>
        </div>
        <input id="trackerFilter" placeholder="Filter by company, job title, or HR email..." oninput="renderTrackerTable()" style="margin-top:0;" />
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>Time</th>
                <th>Platform</th>
                <th>Company Name</th>
                <th>Job Title</th>
                <th>Status</th>
                <th>Match</th>
                <th>HR Email</th>
                <th>Referrals Sent (Employees)</th>
                <th>Job URL</th>
              </tr>
            </thead>
            <tbody id="trackerTableBody"></tbody>
          </table>
        </div>
        <div id="hrContactsBox" style="margin-top:10px;font-size:12px;color:var(--muted);"></div>
      </section>
    </div>
  </div>

  <div id="panelFresher" class="tab-panel">
    <div class="jobs-subnav" role="tablist" aria-label="Fresher Outreach Sections">
      <button class="ftab-btn jtab-btn" data-ftab="setup" onclick="switchFresherSection('setup')">1. Discovery &amp; Rules</button>
      <button class="ftab-btn jtab-btn" data-ftab="live" onclick="switchFresherSection('live')">2. Startups &amp; Live</button>
      <button class="ftab-btn jtab-btn" data-ftab="tracker" onclick="switchFresherSection('tracker')">3. Outreach Tracker</button>
      <button class="ftab-btn jtab-btn" data-ftab="all" onclick="switchFresherSection('all')">All Cards</button>
    </div>

    <div id="fresherLeftCol">
      <section class="card" data-fsec="setup">
        <h3 class="card-title">
          <span>1. Recently Funded &amp; Founded Discovery</span>
          <span class="badge">Free Feeds + AI</span>
        </h3>
        <p class="card-sub">Find startups that just raised funding or launched recently — before roles hit job boards. Works for both experienced engineers and freshers. Make sure LinkedIn is signed in on the Job Hunter Login tab.</p>
        <label>Preferred Startup Locations (per user)</label>
        <input id="fLoc" type="text" value="India, Remote" placeholder="e.g. India, Bengaluru, Remote, US" />
        <label>Preferred Industries / Domains</label>
        <input id="fIndustries" type="text" value="Software, AI, SaaS, FinTech, Cloud" placeholder="e.g. Software, AI, SaaS, FinTech, HealthTech" />
        <label>Target Role Preference (matches skills &amp; JD preference)</label>
        <input id="fJobPref" type="text" placeholder="e.g. Software Engineer, Full Stack, .NET, React (defaults to Job Profile skills)" />
        <div class="field-grid">
          <div>
            <label>Funding / Launch Window</label>
            <select id="fWindow">
              <option value="7">Last 7 days</option>
              <option value="14">Last 14 days</option>
              <option value="30" selected>Last 30 days</option>
              <option value="60">Last 60 days</option>
              <option value="90">Last 90 days</option>
            </select>
          </div>
          <div>
            <label>Min Fit Score (%)</label>
            <input id="fMinFit" type="number" min="0" max="100" value="40" />
          </div>
        </div>
        <label>Target Startup Stages</label>
        <div class="chk-row">
          <label><input id="fStagePre" type="checkbox" checked /> Pre-Seed</label>
          <label><input id="fStageSeed" type="checkbox" checked /> Seed</label>
          <label><input id="fStageSerA" type="checkbox" checked /> Series A</label>
          <label><input id="fStageNew" type="checkbox" checked /> Newly Founded</label>
        </div>
        <label>Outreach Mode</label>
        <select id="fMode">
          <option value="auto" selected>Auto-Pilot (Discover &amp; Send Automatically)</option>
          <option value="review">Review Shortlist First (Send Only Checked Startups)</option>
        </select>
      </section>

      <section class="card" data-fsec="setup">
        <h3 class="card-title">
          <span>2. Outreach Pitch &amp; LinkedIn Controls</span>
          <span class="badge">Outreach</span>
        </h3>
        <label>People Priority Order (LinkedIn Company Tab)</label>
        <div class="chk-row">
          <label><input id="fRoleFounder" type="checkbox" checked /> Founder / CEO / CTO</label>
          <label><input id="fRoleManager" type="checkbox" checked /> Managers / Lead</label>
          <label><input id="fRoleHr" type="checkbox" checked /> HR / Recruiter</label>
          <label><input id="fRoleEmp" type="checkbox" checked /> Same Role / Normal Employee</label>
        </div>
        <label>Extra Role Keywords (comma-separated, optional)</label>
        <input id="fExtraKw" type="text" placeholder="e.g. Engineering Manager, Tech Lead, Architect" />
        <div class="field-grid">
          <div>
            <label>Max Startups / Run</label>
            <input id="fMaxCompanies" type="number" min="1" max="30" value="5" />
          </div>
          <div>
            <label>Requests / Startup</label>
            <input id="fReqPerComp" type="number" min="1" max="25" value="10" />
          </div>
        </div>
        <div class="chk-row">
          <label><input id="fSendNoNote" type="checkbox" checked /> Send without quote if LinkedIn free note quota is reached</label>
          <label><input id="fAiNote" type="checkbox" checked /> AI personalize note with funding details</label>
        </div>
        <label>Fallback Outreach Note Template (&le; 295 chars)</label>
        <textarea id="fNoteTpl" rows="3"></textarea>
        <div class="step-next-row" style="flex-wrap:wrap;">
          <button class="secondary" onclick="saveFresherConfig()">Save Settings</button>
          <button onclick="saveFresherConfig().then(()=>switchFresherSection('live'))">Save &amp; Go to Outreach →</button>
        </div>
      </section>
    </div>

    <div id="fresherRightCol">
      <section class="card" data-fsec="live">
        <div class="row" style="justify-content:space-between;margin-bottom:8px;flex-wrap:wrap;">
          <div>
            <h3 class="card-title" style="margin:0;">
              <span>2A. Outreach Controls</span>
              <span id="fresherRunBadge" class="badge">Idle</span>
            </h3>
            <p class="card-sub" style="margin:4px 0 0 0;">Discover recently funded/founded startups matching your industry &amp; job preference, or launch LinkedIn outreach.</p>
          </div>
          <div class="row">
            <button class="secondary" style="font-size:12px;padding:6px 10px;" onclick="switchFresherSection('setup')">← Settings</button>
            <button class="secondary" style="font-size:12px;padding:6px 10px;" onclick="switchFresherSection('tracker')">Tracker →</button>
          </div>
        </div>
        <div class="row" style="flex-wrap:wrap;margin-top:10px;">
          <button id="fStartBtn" onclick="startFresherOutreach()" style="flex:1;min-width:170px;">Start Startup Outreach</button>
          <button id="fDiscoverBtn" class="secondary" onclick="discoverFresherStartups()">Discover Startups</button>
          <button class="secondary" onclick="saveFresherConfig()">Save Settings</button>
          <button id="fStopBtn" class="danger" onclick="stopFresherOutreach()">Stop</button>
        </div>
        <div id="fStatusMsg" style="margin-top:8px;font-size:12px;color:var(--accent);"></div>
      </section>

      <section class="card" data-fsec="live">
        <div class="row" style="justify-content:space-between;margin-bottom:8px;flex-wrap:wrap;">
          <h3 style="margin:0;font-size:15px;">2B. Live Outreach Logs &amp; Browser Preview</h3>
          <div class="row">
            <button class="secondary" style="font-size:12px;padding:6px 10px;" onclick="openFullscreenPreview('fresherScreenPreview', 'Startup Outreach — Live Browser')">View Full Screen</button>
          </div>
        </div>
        <div class="split-live">
          <div class="split-pane">
            <strong style="font-size:12px;color:#cbd5e1;margin-bottom:6px;">Outreach Logs</strong>
            <div id="fresherLog" class="log"></div>
          </div>
          <div class="split-pane">
            <strong style="font-size:12px;color:#cbd5e1;margin-bottom:4px;">Live Chrome Window</strong>
            <div id="fresherBrowserUrl" style="font-size:11px;color:var(--muted);word-break:break-all;margin-bottom:4px;"></div>
            <img id="fresherScreenPreview" class="preview" style="display:none" alt="Startup outreach live view" onclick="openFullscreenPreview('fresherScreenPreview', 'Startup Outreach — Live Browser')" />
          </div>
        </div>
      </section>

      <section class="card" data-fsec="live">
        <div class="row" style="justify-content:space-between;margin-bottom:10px;flex-wrap:wrap;">
          <h3 style="margin:0;font-size:15px;">
            <span>New / Pending Startups Queue</span>
            <span id="fNewQueueCount" class="badge">0 new</span>
          </h3>
          <div class="row" style="flex-wrap:wrap;">
            <input id="fManualName" placeholder="Add company manually..." style="width:190px;margin:0;padding:7px 9px;" />
            <input id="fManualUrl" placeholder="LinkedIn /company/... (optional)" style="width:200px;margin:0;padding:7px 9px;" />
            <button class="secondary" style="padding:7px 10px;font-size:12px;" onclick="addManualStartup()">+ Add</button>
          </div>
        </div>
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th><label style="display:flex;align-items:center;gap:4px;margin:0;cursor:pointer;"><input id="fSelectAllChk" type="checkbox" checked style="width:auto;margin:0;" onchange="toggleAllStartups(this.checked)" /> Send?</label></th>
                <th>Company</th>
                <th>Round / Amount</th>
                <th>Location</th>
                <th>Fit</th>
                <th>Sent</th>
                <th>Status</th>
                <th>Source</th>
              </tr>
            </thead>
            <tbody id="fresherCompaniesBody"></tbody>
          </table>
        </div>
      </section>

      <section class="card" data-fsec="tracker">
        <div class="row" style="justify-content:space-between;margin-bottom:10px;flex-wrap:wrap;">
          <h3 style="margin:0;font-size:15px;">Startup Outreach Tracker</h3>
          <div class="row">
            <button class="secondary" onclick="loadFresherData()">Refresh</button>
            <a href="/api/fresher/export.csv" style="color:var(--accent);font-size:13px;text-decoration:none;">Export CSV</a>
          </div>
        </div>
        <div class="kpi-grid" style="grid-template-columns:repeat(4, 1fr);">
          <div class="kpi"><small>Startups Found</small><strong id="fKpiFound">0</strong></div>
          <div class="kpi"><small>Startups Contacted</small><strong id="fKpiContacted">0</strong></div>
          <div class="kpi"><small>Invites Sent</small><strong id="fKpiInvites">0</strong></div>
          <div class="kpi"><small>With Note</small><strong id="fKpiNotes">0</strong></div>
        </div>
        <div style="margin:14px 0 6px 0;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <strong style="font-size:13px;color:#cbd5e1;">All Processed Startups (Merged After Run)</strong>
          <span id="fCommonCompaniesCount" class="badge">0</span>
        </div>
        <div class="table-scroll" style="margin-bottom:14px;">
          <table>
            <thead>
              <tr>
                <th>Company</th>
                <th>Round / Amount</th>
                <th>Location</th>
                <th>Fit</th>
                <th>Sent</th>
                <th>Status</th>
                <th>Source</th>
              </tr>
            </thead>
            <tbody id="fresherCommonCompaniesBody"></tbody>
          </table>
        </div>
        <strong style="display:block;font-size:13px;color:#cbd5e1;margin:8px 0 6px 0;">Connection Requests Log</strong>
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>Time</th>
                <th>Company</th>
                <th>Person</th>
                <th>Role Tier</th>
                <th>Mode</th>
                <th>Note Used</th>
                <th>Profile</th>
              </tr>
            </thead>
            <tbody id="fresherLogsBody"></tbody>
          </table>
        </div>
      </section>
    </div>
  </div>

  <script>
    const TOKEN = "__PAIR_TOKEN__";
    const logEl = document.getElementById('liveLog');
    const imgEl = document.getElementById('screenPreview');
    const hunterImgEl = document.getElementById('hunterScreenPreview');
    const hunterUrlEl = document.getElementById('hunterBrowserUrl');
    const fresherImgEl = document.getElementById('fresherScreenPreview');
    const fresherUrlEl = document.getElementById('fresherBrowserUrl');
    const badgeEl = document.getElementById('statusBadge');

    function addLog(text, color = '') {
      const div = document.createElement('div');
      div.className = 'log-item';
      if (color) div.style.color = color;
      div.style.whiteSpace = 'pre-wrap';
      div.textContent = text;
      logEl.prepend(div);
    }

    function isInteractiveBrowserPrompt(q) {
      return /(recaptcha|captcha|verification|verify|human|2fa|checkpoint|chrome|browser|sign in|log in)/i.test(String(q || ''));
    }

    function showAskPrompt(q) {
      document.getElementById('askQuestion').textContent = q || '';
      document.getElementById('askAnswerInput').value = '';
      const bar = document.getElementById('askBrowserBar');
      const linkBtn = document.getElementById('askOpenBrowserBtn');
      const vncFrame = document.getElementById('askVncFrame');
      if (bar) {
        const showBar = isInteractiveBrowserPrompt(q);
        bar.style.display = showBar ? 'block' : 'none';
        if (linkBtn) {
          linkBtn.href = '/browser?token=' + encodeURIComponent(TOKEN);
        }
        if (!showBar && vncFrame) {
          vncFrame.style.display = 'none';
          vncFrame.src = 'about:blank';
        }
      }
      document.getElementById('askBox').style.display = 'block';
    }

    function hideAskPrompt() {
      document.getElementById('askBox').style.display = 'none';
      const vncFrame = document.getElementById('askVncFrame');
      if (vncFrame) {
        vncFrame.style.display = 'none';
        vncFrame.src = 'about:blank';
      }
    }

    function toggleAskVncFrame() {
      const vncFrame = document.getElementById('askVncFrame');
      if (!vncFrame) return;
      if (vncFrame.style.display === 'none' || !vncFrame.src || vncFrame.src === 'about:blank') {
        vncFrame.style.display = 'block';
        vncFrame.src = '/browser?embed=1&token=' + encodeURIComponent(TOKEN) + '&t=' + Date.now();
      } else {
        vncFrame.style.display = 'none';
        vncFrame.src = 'about:blank';
      }
    }

    async function submitDoneVerification() {
      document.getElementById('askAnswerInput').value = 'done';
      await submitAnswer();
    }

    function applyEvent(msg) {
      const showRaw = document.getElementById('rawToggle')?.checked;
      if (msg.type === 'run_started') {
        badgeEl.textContent = `Running (${msg.model})`;
        logEl.innerHTML = '';
        imgEl.style.display = 'none';
        hideAskPrompt();
      } else if (msg.type === 'ask_user') {
        badgeEl.textContent = 'Waiting for input';
        showAskPrompt(msg.question || '');
        document.getElementById('askAnswerInput').focus();
      } else if (msg.type === 'user_answered') {
        hideAskPrompt();
      } else if (msg.type === 'hunter_cycle_started') {
        if (hunterUrlEl) hunterUrlEl.textContent = 'Launching browser...';
      } else if (msg.type === 'live_frame') {
        if (msg.screenshot && msg.run_id) {
          const liveSrc = `/api/runs/${msg.run_id}/${msg.screenshot}?token=${encodeURIComponent(TOKEN)}&t=${Date.now()}`;
          if (hunterImgEl) {
            hunterImgEl.style.display = 'block';
            hunterImgEl.src = liveSrc;
            syncFullscreen('hunterScreenPreview', liveSrc, msg.url || msg.title || '');
          }
          if (fresherImgEl) {
            fresherImgEl.style.display = 'block';
            fresherImgEl.src = liveSrc;
            syncFullscreen('fresherScreenPreview', liveSrc, msg.url || msg.title || '');
          }
        }
        if (hunterUrlEl && (msg.url || msg.title)) {
          hunterUrlEl.textContent = msg.url || msg.title;
        }
        if (fresherUrlEl && (msg.url || msg.title)) {
          fresherUrlEl.textContent = msg.url || msg.title;
        }
      } else if (msg.type === 'observation' || msg.type === 'fresher_tracked') {
        badgeEl.textContent = msg.step ? `Step ${msg.step}` : (badgeEl.textContent || 'Running');
        if (msg.screenshot && msg.run_id) {
          const srcUrl = `/api/runs/${msg.run_id}/${msg.screenshot}?token=${encodeURIComponent(TOKEN)}&t=${Date.now()}`;
          imgEl.style.display = 'block';
          imgEl.src = srcUrl;
          syncFullscreen('screenPreview', srcUrl, msg.url || '');
          if (hunterImgEl) {
            hunterImgEl.style.display = 'block';
            hunterImgEl.src = srcUrl;
            syncFullscreen('hunterScreenPreview', srcUrl, msg.url || '');
          }
          if (fresherImgEl) {
            fresherImgEl.style.display = 'block';
            fresherImgEl.src = srcUrl;
            syncFullscreen('fresherScreenPreview', srcUrl, msg.url || '');
          }
        }
        if (hunterUrlEl && msg.url) {
          hunterUrlEl.textContent = msg.url;
        }
        if (fresherUrlEl && msg.url) {
          fresherUrlEl.textContent = msg.url;
        }
      } else if (msg.type === 'stopped') {
        badgeEl.textContent = 'Stopped';
        hideAskPrompt();
      } else if (msg.type === 'run_finished') {
        badgeEl.textContent = msg.status || 'Done';
        hideAskPrompt();
        loadRuns();
      }

      if (showRaw) {
        addLog(JSON.stringify(msg));
      } else if (msg.human) {
        const isErr = msg.type === 'stopped' || msg.capture_error || (msg.type === 'tool_result' && msg.result?.ok === false);
        const isQ = msg.type === 'ask_user' || msg.type === 'user_answered';
        const isDone = msg.type === 'run_finished' && msg.status === 'success';
        const col = isErr ? '#fca5a5' : (isQ ? '#c4b5fd' : (isDone ? '#86efac' : ''));
        addLog(msg.human, col);
        const hLog = document.getElementById('hunterLog');
        if (hLog) {
          const hd = document.createElement('div');
          hd.className = 'log-item';
          if (col) hd.style.color = col;
          hd.style.whiteSpace = 'pre-wrap';
          hd.textContent = msg.human;
          hLog.prepend(hd);
        }
        const fLog = document.getElementById('fresherLog');
        if (fLog) {
          const fd = document.createElement('div');
          fd.className = 'log-item';
          if (col) fd.style.color = col;
          fd.style.whiteSpace = 'pre-wrap';
          fd.textContent = msg.human;
          fLog.prepend(fd);
        }
      }
      if (msg.type === 'job_tracked' || msg.type === 'hunter_cycle_started' || msg.type === 'hunter_waiting' || msg.type === 'hunter_stopped') {
        loadJobTracker();
      }
      if (msg.type === 'fresher_tracked' || msg.type === 'run_finished') {
        loadFresherData();
      }
    }

    function connectWS() {
      const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';
      const ws = new WebSocket(`${wsProto}//${location.host}/ws?token=${encodeURIComponent(TOKEN)}`);
      ws.onmessage = (ev) => {
        const msg = JSON.parse(ev.data);
        if (msg.type === 'sync') {
          badgeEl.textContent = msg.status || 'Idle';
          logEl.innerHTML = '';
          for (const e of (msg.events || [])) applyEvent(e);
          if (msg.pending_question) {
            showAskPrompt(msg.pending_question);
          }
          if (msg.latest_screenshot) {
            const syncSrc = `${msg.latest_screenshot}?token=${encodeURIComponent(TOKEN)}&t=${Date.now()}`;
            imgEl.style.display = 'block';
            imgEl.src = syncSrc;
            syncFullscreen('screenPreview', syncSrc, msg.latest_browser_url || '');
            if (hunterImgEl) {
              hunterImgEl.style.display = 'block';
              hunterImgEl.src = syncSrc;
              syncFullscreen('hunterScreenPreview', syncSrc, msg.latest_browser_url || '');
            }
            if (fresherImgEl) {
              fresherImgEl.style.display = 'block';
              fresherImgEl.src = syncSrc;
              syncFullscreen('fresherScreenPreview', syncSrc, msg.latest_browser_url || '');
            }
          }
          if (hunterUrlEl && msg.latest_browser_url) {
            hunterUrlEl.textContent = msg.latest_browser_url;
          }
          if (fresherUrlEl && msg.latest_browser_url) {
            fresherUrlEl.textContent = msg.latest_browser_url;
          }
        } else {
          applyEvent(msg);
        }
      };
      ws.onclose = () => setTimeout(connectWS, 2000);
    }

    async function submitAnswer() {
      const inp = document.getElementById('askAnswerInput');
      const answer = inp.value;
      const res = await fetch('/api/answer', { method:'POST', headers:{'Content-Type':'application/json', 'X-Agent-Token': TOKEN}, body:JSON.stringify({ answer }) });
      if (!res.ok) alert(await res.text());
      hideAskPrompt();
    }

    async function startTask() {
      const task = document.getElementById('taskInput').value.trim();
      if (!task) return;
      const body = {
        task,
        provider: document.getElementById('providerSelect').value,
        model: document.getElementById('modelInput').value.trim(),
        mode: document.getElementById('modeSelect').value
      };
      const res = await fetch('/api/run', { method:'POST', headers:{'Content-Type':'application/json', 'X-Agent-Token': TOKEN}, body:JSON.stringify(body) });
      if (!res.ok) alert(await res.text());
    }

    async function stopTask() { await fetch('/api/stop', { method:'POST', headers:{'X-Agent-Token': TOKEN} }); }
    async function togglePause() {
      const res = await fetch('/api/pause', { method:'POST', headers:{'X-Agent-Token': TOKEN} });
      const data = await res.json();
      document.getElementById('pauseBtn').textContent = data.paused ? 'Resume' : 'Pause';
    }

    async function loadRuns() {
      const res = await fetch('/api/runs', { headers:{'X-Agent-Token': TOKEN} });
      const runs = await res.json();
      const box = document.getElementById('runsList');
      box.innerHTML = '';
      for (const r of runs.slice(0, 15)) {
        const div = document.createElement('div');
        div.className = 'run-row';
        div.innerHTML = `<strong>${r.run_id}</strong> <span class="badge">${r.status || 'running'}</span><br/><small>${(r.task || '').slice(0, 70)}</small>`;
        div.onclick = () => inspectRun(r.run_id);
        box.appendChild(div);
      }
    }

    async function inspectRun(runId) {
      const res = await fetch(`/api/runs/${runId}/events`, { headers:{'X-Agent-Token': TOKEN} });
      const events = await res.json();
      logEl.innerHTML = '';
      for (const ev of events) applyEvent(ev);
      const lastShot = events.slice().reverse().find(e => e.screenshot);
      if (lastShot) {
        imgEl.style.display = 'block';
        imgEl.src = `/api/runs/${runId}/${lastShot.screenshot}?token=${encodeURIComponent(TOKEN)}`;
      } else {
        imgEl.style.display = 'none';
      }
    }

    function copyMobileUrl() {
      navigator.clipboard?.writeText(document.getElementById('mobileUrlLink').href);
    }

    let activeJobSec = window.innerWidth <= 900 ? 'login' : 'all';
    function switchJobSection(sec) {
      activeJobSec = sec;
      document.querySelectorAll('.jtab-btn').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.jtab === sec);
      });
      const cards = document.querySelectorAll('#panelJobs [data-jsec]');
      cards.forEach(card => {
        const show = sec === 'all' || card.dataset.jsec === sec;
        card.classList.toggle('jsec-hidden', !show);
        if (show) {
          card.classList.remove('jsec-enter');
          void card.offsetWidth;
          card.classList.add('jsec-enter');
        }
      });
      const leftCol = document.getElementById('jobsLeftCol');
      const rightCol = document.getElementById('jobsRightCol');
      if (leftCol) leftCol.style.display = Array.from(leftCol.querySelectorAll('[data-jsec]')).some(c => !c.classList.contains('jsec-hidden')) ? 'block' : 'none';
      if (rightCol) rightCol.style.display = Array.from(rightCol.querySelectorAll('[data-jsec]')).some(c => !c.classList.contains('jsec-hidden')) ? 'block' : 'none';
      const panel = document.getElementById('panelJobs');
      if (panel) panel.style.gridTemplateColumns = (sec === 'all' && window.innerWidth > 900) ? '420px 1fr' : '1fr';
      if (sec === 'tracker') loadJobTracker();
    }

    const TAB_EXPLANATIONS = {
      agent: {
        name: 'Desktop Agent',
        text: 'Executes any natural-language task directly on your desktop & apps with live logs, screenshot streaming, and mobile QR Q&A whenever input is needed.'
      },
      jobs: {
        name: 'Job Hunter (LinkedIn & Naukri)',
        text: 'Matches JDs against your resume & experience, auto-applies to LinkedIn Easy Apply & Naukri jobs, extracts HR emails, and sends referral requests to company employees.'
      },
      fresher: {
        name: 'Startup Outreach',
        text: 'Discovers recently funded or newly founded startups matching your industry, location & role preference, and sends personalized LinkedIn connection/referral requests to Founders, Managers & Employees.'
      }
    };

    function showTabTooltip(tab, anchorEl) {
      const box = document.getElementById('tabExplainBanner');
      if (!box || !anchorEl) return;
      const info = TAB_EXPLANATIONS[tab] || TAB_EXPLANATIONS.agent;
      box.innerHTML = `<strong>${info.name}</strong><div>${info.text}</div>`;
      const r = anchorEl.getBoundingClientRect();
      const left = Math.max(12, Math.min(r.left, window.innerWidth - 404));
      box.style.left = left + 'px';
      box.style.top = (r.bottom + 8) + 'px';
      box.classList.add('open');
    }

    function hideTabTooltip() {
      const box = document.getElementById('tabExplainBanner');
      if (box) box.classList.remove('open');
    }

    [['tabBtnAgent', 'agent'], ['tabBtnJobs', 'jobs'], ['tabBtnFresher', 'fresher']].forEach(([id, tabKey]) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.addEventListener('mouseenter', () => showTabTooltip(tabKey, el));
      el.addEventListener('focus', () => showTabTooltip(tabKey, el));
      el.addEventListener('mouseleave', hideTabTooltip);
      el.addEventListener('blur', hideTabTooltip);
    });
    window.addEventListener('scroll', hideTabTooltip, { passive: true });

    function switchTab(tab) {
      hideTabTooltip();
      document.getElementById('tabBtnAgent').classList.toggle('active', tab === 'agent');
      document.getElementById('tabBtnJobs').classList.toggle('active', tab === 'jobs');
      document.getElementById('tabBtnFresher').classList.toggle('active', tab === 'fresher');
      document.getElementById('panelAgent').classList.toggle('active', tab === 'agent');
      document.getElementById('panelJobs').classList.toggle('active', tab === 'jobs');
      document.getElementById('panelFresher').classList.toggle('active', tab === 'fresher');
      if (tab === 'jobs') {
        loadJobProfile();
        loadJobTracker();
        switchJobSection(activeJobSec);
      } else if (tab === 'fresher') {
        loadFresherConfig();
        loadFresherData();
        switchFresherSection(activeFresherSec);
      }
    }

    let activeFresherSec = window.innerWidth <= 900 ? 'setup' : 'all';
    function switchFresherSection(sec) {
      activeFresherSec = sec;
      document.querySelectorAll('.ftab-btn').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.ftab === sec);
      });
      document.querySelectorAll('#panelFresher [data-fsec]').forEach(card => {
        const show = sec === 'all' || card.dataset.fsec === sec;
        card.classList.toggle('jsec-hidden', !show);
      });
      const leftCol = document.getElementById('fresherLeftCol');
      const rightCol = document.getElementById('fresherRightCol');
      if (leftCol) leftCol.style.display = Array.from(leftCol.querySelectorAll('[data-fsec]')).some(c => !c.classList.contains('jsec-hidden')) ? 'block' : 'none';
      if (rightCol) rightCol.style.display = Array.from(rightCol.querySelectorAll('[data-fsec]')).some(c => !c.classList.contains('jsec-hidden')) ? 'block' : 'none';
      const panel = document.getElementById('panelFresher');
      if (panel) panel.style.gridTemplateColumns = (sec === 'all' && window.innerWidth > 900) ? '420px 1fr' : '1fr';
      if (sec === 'tracker') loadFresherData();
    }

    function collectFresherConfig() {
      const stages = [];
      if (document.getElementById('fStagePre').checked) stages.push('Pre-Seed');
      if (document.getElementById('fStageSeed').checked) stages.push('Seed');
      if (document.getElementById('fStageSerA').checked) stages.push('Series A');
      if (document.getElementById('fStageNew').checked) stages.push('Newly Founded');
      const target_roles = [];
      if (document.getElementById('fRoleFounder').checked) target_roles.push('Founder / CEO / CTO');
      if (document.getElementById('fRoleManager').checked) target_roles.push('Managers / Lead');
      if (document.getElementById('fRoleHr').checked) target_roles.push('HR / Recruiter');
      if (document.getElementById('fRoleEmp').checked) target_roles.push('Same Role / Normal Employee');
      return {
        locations: document.getElementById('fLoc').value.trim() || 'India, Remote',
        preferred_industries: document.getElementById('fIndustries').value.trim() || 'Software, AI, SaaS, FinTech, Cloud',
        job_preference: document.getElementById('fJobPref').value.trim(),
        funding_window_days: parseInt(document.getElementById('fWindow').value || '30', 10),
        min_fit_score: parseInt(document.getElementById('fMinFit').value || '40', 10),
        funding_stages: stages,
        outreach_mode: document.getElementById('fMode').value || 'auto',
        target_roles,
        extra_keywords: document.getElementById('fExtraKw').value.trim(),
        max_companies_per_run: parseInt(document.getElementById('fMaxCompanies').value || '5', 10),
        requests_per_company: parseInt(document.getElementById('fReqPerComp').value || '10', 10),
        send_without_note_on_quota: document.getElementById('fSendNoNote').checked,
        ai_personalize_note: document.getElementById('fAiNote').checked,
        note_template: document.getElementById('fNoteTpl').value.trim()
      };
    }

    async function loadFresherConfig() {
      const res = await fetch('/api/fresher/config', { headers:{'X-Agent-Token': TOKEN} });
      if (!res.ok) return;
      const c = await res.json();
      document.getElementById('fLoc').value = c.locations || 'India, Remote';
      document.getElementById('fIndustries').value = c.preferred_industries || 'Software, AI, SaaS, FinTech, Cloud';
      document.getElementById('fJobPref').value = c.job_preference || '';
      document.getElementById('fWindow').value = String(c.funding_window_days || 30);
      document.getElementById('fMinFit').value = String(c.min_fit_score ?? 40);
      const stages = c.funding_stages || [];
      document.getElementById('fStagePre').checked = stages.includes('Pre-Seed');
      document.getElementById('fStageSeed').checked = stages.includes('Seed');
      document.getElementById('fStageSerA').checked = stages.includes('Series A');
      document.getElementById('fStageNew').checked = stages.includes('Newly Founded');
      document.getElementById('fMode').value = c.outreach_mode || 'auto';
      const roles = c.target_roles || [];
      document.getElementById('fRoleFounder').checked = roles.includes('Founder / CEO / CTO');
      document.getElementById('fRoleManager').checked = roles.includes('Managers / Lead');
      document.getElementById('fRoleHr').checked = roles.includes('HR / Recruiter');
      document.getElementById('fRoleEmp').checked = roles.some(r => r.includes('Normal') || r.includes('Same Role'));
      document.getElementById('fExtraKw').value = c.extra_keywords || '';
      document.getElementById('fMaxCompanies').value = String(c.max_companies_per_run || 5);
      document.getElementById('fReqPerComp').value = String(c.requests_per_company || 10);
      document.getElementById('fSendNoNote').checked = c.send_without_note_on_quota !== false;
      document.getElementById('fAiNote').checked = c.ai_personalize_note !== false;
      document.getElementById('fNoteTpl').value = c.note_template || '';
    }

    function addFresherLog(text, color = '#93c5fd') {
      const fLog = document.getElementById('fresherLog');
      if (!fLog) return;
      const fd = document.createElement('div');
      fd.className = 'log-item';
      fd.style.color = color;
      fd.style.whiteSpace = 'pre-wrap';
      fd.textContent = text;
      fLog.prepend(fd);
    }

    async function saveFresherConfig() {
      const cfg = collectFresherConfig();
      const res = await fetch('/api/fresher/config', {
        method:'POST',
        headers:{'Content-Type':'application/json', 'X-Agent-Token': TOKEN},
        body:JSON.stringify(cfg)
      });
      const st = document.getElementById('fStatusMsg');
      if (res.ok) {
        if (st) st.textContent = 'Settings saved.';
        return true;
      } else {
        alert(await res.text());
        return false;
      }
    }

    async function discoverFresherStartups() {
      const st = document.getElementById('fStatusMsg');
      const btn = document.getElementById('fDiscoverBtn');
      if (activeFresherSec !== 'all') switchFresherSection('live');
      if (st) st.textContent = 'Discovering recently funded & newly founded startups matching your industry & preference...';
      addFresherLog('[Fresher] Starting startup discovery...');
      if (btn) btn.disabled = true;
      try {
        const saved = await saveFresherConfig();
        if (!saved) return;
        const res = await fetch('/api/fresher/discover', {
          method:'POST',
          headers:{'Content-Type':'application/json', 'X-Agent-Token': TOKEN},
          body:JSON.stringify({
            provider: document.getElementById('providerSelect').value,
            model: document.getElementById('modelInput').value.trim()
          })
        });
        if (!res.ok) {
          const err = await res.text();
          if (st) st.textContent = err;
          addFresherLog('[Fresher] Discovery error: ' + err, '#fca5a5');
          return alert(err);
        }
        const data = await res.json();
        const newCount = (data.companies || []).filter(c => (c.status || 'discovered') === 'discovered').length;
        const msg = `Discovery complete: ${newCount} new startup(s) in queue (${(data.companies || []).length} total).`;
        if (st) st.textContent = msg;
        addFresherLog('[Outreach] ' + msg, '#86efac');
        renderFresherData(data);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function toggleStartupApprove(id, approved) {
      await fetch(`/api/fresher/companies/${id}/approve`, {
        method:'POST',
        headers:{'Content-Type':'application/json', 'X-Agent-Token': TOKEN},
        body:JSON.stringify({ approved })
      });
    }

    async function toggleAllStartups(approved) {
      const boxes = document.querySelectorAll('#fresherCompaniesBody input[type="checkbox"][data-cid]');
      const jobs = [];
      for (const box of boxes) {
        box.checked = approved;
        jobs.push(toggleStartupApprove(box.dataset.cid, approved));
      }
      await Promise.all(jobs);
    }

    async function addManualStartup() {
      const name = document.getElementById('fManualName').value.trim();
      const linkedin_url = document.getElementById('fManualUrl').value.trim();
      if (!name) return;
      const res = await fetch('/api/fresher/companies/manual', {
        method:'POST',
        headers:{'Content-Type':'application/json', 'X-Agent-Token': TOKEN},
        body:JSON.stringify({ company_name: name, linkedin_url })
      });
      if (!res.ok) return alert(await res.text());
      document.getElementById('fManualName').value = '';
      document.getElementById('fManualUrl').value = '';
      loadFresherData();
    }

    async function startFresherOutreach() {
      const st = document.getElementById('fStatusMsg');
      if (activeFresherSec !== 'all') switchFresherSection('live');
      addFresherLog('[Outreach] Saving settings and starting LinkedIn startup outreach...');
      if (st) st.textContent = 'Launching Startup Outreach...';
      const saved = await saveFresherConfig();
      if (!saved) return;
      const res = await fetch('/api/fresher/start', {
        method:'POST',
        headers:{'Content-Type':'application/json', 'X-Agent-Token': TOKEN},
        body:JSON.stringify({
          provider: document.getElementById('providerSelect').value,
          model: document.getElementById('modelInput').value.trim()
        })
      });
      if (!res.ok) {
        const err = await res.text();
        if (st) st.textContent = err;
        addFresherLog('[Fresher] Start failed: ' + err, '#fca5a5');
        return alert(err);
      }
      const out = await res.json();
      if (st) st.textContent = `Outreach running (Run: ${out.run_id || 'active'})...`;
      addFresherLog(`[Fresher] Run ${out.run_id || ''} started.`, '#86efac');
      loadFresherData();
    }

    async function stopFresherOutreach() {
      const st = document.getElementById('fStatusMsg');
      await fetch('/api/fresher/stop', { method:'POST', headers:{'X-Agent-Token': TOKEN} });
      if (st) st.textContent = 'Stopping Startup Outreach...';
      addFresherLog('[Outreach] Stop requested.', '#fcd34d');
      loadFresherData();
    }

    function renderFresherData(data) {
      const s = data.stats || {};
      document.getElementById('fKpiFound').textContent = s.companies_found ?? 0;
      document.getElementById('fKpiContacted').textContent = s.companies_contacted ?? 0;
      document.getElementById('fKpiInvites').textContent = s.invites_sent ?? 0;
      document.getElementById('fKpiNotes').textContent = s.notes_sent ?? 0;
      const runBadge = document.getElementById('fresherRunBadge');
      if (runBadge) runBadge.textContent = data.running ? 'Running' : 'Idle';

      const allCompanies = data.companies || [];
      const newQueue = allCompanies.filter(c => (c.status || 'discovered') === 'discovered');
      const commonMerged = allCompanies.filter(c => (c.status || 'discovered') !== 'discovered');

      const newBadge = document.getElementById('fNewQueueCount');
      if (newBadge) newBadge.textContent = `${newQueue.length} new`;
      const commonBadge = document.getElementById('fCommonCompaniesCount');
      if (commonBadge) commonBadge.textContent = String(commonMerged.length);

      const _companyMetaCells = (c) => {
        const rnd = [c.funding_round, c.amount, c.funded_date].filter(Boolean).join(' · ');
        const src = c.source_url ? `<a href="${c.source_url}" target="_blank" style="color:var(--accent)">News</a>` : '-';
        const li = c.linkedin_url ? `<br/><a href="${c.linkedin_url}" target="_blank" style="color:var(--muted);font-size:11px;">LinkedIn</a>` : '';
        return `<td><strong>${c.company_name}</strong><br/><small style="color:var(--muted)">${(c.sector || '').slice(0, 60)}</small></td>`
          + `<td>${rnd || '-'}</td><td>${c.location || '-'}</td><td><span class="badge">${c.fit_score || 0}%</span></td>`
          + `<td><strong>${c.outreach_sent_count || 0}</strong></td><td><span class="badge">${c.status}</span></td><td>${src}${li}</td>`;
      };

      const cb = document.getElementById('fresherCompaniesBody');
      if (cb) {
        cb.innerHTML = '';
        if (!newQueue.length) {
          cb.innerHTML = '<tr><td colspan="8" style="color:var(--muted);text-align:center;">No new startups in queue. Click Discover Startups or add one manually.</td></tr>';
        } else {
          for (const c of newQueue) {
            const tr = document.createElement('tr');
            tr.innerHTML = `<td><input type="checkbox" data-cid="${c.id}" style="width:auto;margin:0;" ${c.approved ? 'checked' : ''} onchange="toggleStartupApprove(${c.id}, this.checked)" /></td>` + _companyMetaCells(c);
            cb.appendChild(tr);
          }
        }
      }

      const commonBody = document.getElementById('fresherCommonCompaniesBody');
      if (commonBody) {
        commonBody.innerHTML = '';
        if (!commonMerged.length) {
          commonBody.innerHTML = '<tr><td colspan="7" style="color:var(--muted);text-align:center;">Processed startups will automatically merge here after outreach runs.</td></tr>';
        } else {
          for (const c of commonMerged) {
            const tr = document.createElement('tr');
            tr.innerHTML = _companyMetaCells(c);
            commonBody.appendChild(tr);
          }
        }
      }

      const lb = document.getElementById('fresherLogsBody');
      if (lb) {
        lb.innerHTML = '';
        for (const r of (data.outreach_logs || [])) {
          const tr = document.createElement('tr');
          const ts = (r.created_at || '').slice(0, 16).replace('T', ' ');
          const prof = r.profile_url ? `<a href="${r.profile_url}" target="_blank" style="color:var(--accent)">Profile</a>` : '-';
          tr.innerHTML = `<td>${ts}</td><td><strong>${r.company_name}</strong></td><td>${r.person_name}</td><td>${r.role_tier}</td>`
            + `<td><span class="badge">${r.sent_with_note ? 'With Note' : 'No Note'}</span></td>`
            + `<td style="max-width:240px;">${(r.note_used || '-').slice(0, 140)}</td><td>${prof}</td>`;
          lb.appendChild(tr);
        }
      }
    }

    async function loadFresherData() {
      const res = await fetch('/api/fresher/tracker', { headers:{'X-Agent-Token': TOKEN} });
      if (!res.ok) return;
      renderFresherData(await res.json());
    }

    let cachedApps = [];
    async function loadJobProfile() {
      const res = await fetch('/api/jobs/profile', { headers:{'X-Agent-Token': TOKEN} });
      const p = await res.json();
      document.getElementById('jobResumePath').value = p.resume_path || '';
      document.getElementById('resumeStatus').textContent = p.resume_text ? `Extracted ${p.resume_text.length} chars from resume` : 'No resume text extracted yet';
      document.getElementById('jobKeywords').value = p.keywords || '';
      document.getElementById('jobCurrentCompany').value = p.current_company || '';
      document.getElementById('jobExp').value = p.experience_years || '';
      document.getElementById('jobCurrentCtc').value = p.current_ctc || '';
      document.getElementById('jobCtc').value = p.expected_ctc || '';
      document.getElementById('jobNotice').value = p.notice_period_days || '';
      document.getElementById('jobExtraFacts').value = p.extra_facts || '';
      document.getElementById('jobAutoFill').checked = p.auto_fill_all !== false;
      document.getElementById('jobLocation').value = p.locations || '';
      document.getElementById('jobHours').value = p.posted_within_hours || 24;
      document.getElementById('jobMaxCycle').value = p.max_jobs_per_cycle || 10;
      document.getElementById('jobMinMatch').value = p.min_match_score ?? 50;
      document.getElementById('jobInterval').value = p.poll_interval_minutes || 15;
      const plats = (p.platforms || []).map(x => x.toLowerCase());
      document.getElementById('platLinkedin').checked = plats.includes('linkedin');
      document.getElementById('platNaukri').checked = plats.includes('naukri');
      document.getElementById('refEnabled').checked = !!p.enable_referrals;
      document.getElementById('refExternal').checked = p.refer_external_jobs !== false;
      const targets = p.referral_targets || [];
      document.getElementById('refHr').checked = targets.includes('HR / Recruiter');
      document.getElementById('refManagerLead').checked = targets.includes('Managers / Lead');
      document.getElementById('refFounder').checked = targets.includes('Founder / CEO');
      document.getElementById('refRole').checked = targets.includes('Same Role Employee');
      document.getElementById('refKeywords').value = p.referral_keywords || '';
      document.getElementById('refPerCompany').value = p.referrals_per_company || 4;
      document.getElementById('refTemplate').value = p.referral_message_template || '';
      document.getElementById('refExternalTemplate').value = p.external_referral_message_template || '';
    }

    function collectJobProfile() {
      const platforms = [];
      if (document.getElementById('platLinkedin').checked) platforms.push('linkedin');
      if (document.getElementById('platNaukri').checked) platforms.push('naukri');
      const referral_targets = [];
      if (document.getElementById('refHr').checked) referral_targets.push('HR / Recruiter');
      if (document.getElementById('refManagerLead').checked) referral_targets.push('Managers / Lead');
      if (document.getElementById('refFounder').checked) referral_targets.push('Founder / CEO');
      if (document.getElementById('refRole').checked) referral_targets.push('Same Role Employee');
      return {
        resume_path: document.getElementById('jobResumePath').value.trim(),
        keywords: document.getElementById('jobKeywords').value.trim(),
        current_company: document.getElementById('jobCurrentCompany').value.trim(),
        experience_years: document.getElementById('jobExp').value.trim(),
        current_ctc: document.getElementById('jobCurrentCtc').value.trim(),
        expected_ctc: document.getElementById('jobCtc').value.trim(),
        notice_period_days: document.getElementById('jobNotice').value.trim(),
        extra_facts: document.getElementById('jobExtraFacts').value.trim(),
        auto_fill_all: document.getElementById('jobAutoFill').checked,
        locations: document.getElementById('jobLocation').value.trim(),
        posted_within_hours: parseInt(document.getElementById('jobHours').value || '24', 10),
        max_jobs_per_cycle: parseInt(document.getElementById('jobMaxCycle').value || '10', 10),
        min_match_score: parseInt(document.getElementById('jobMinMatch').value || '50', 10),
        poll_interval_minutes: parseInt(document.getElementById('jobInterval').value || '15', 10),
        platforms,
        enable_referrals: document.getElementById('refEnabled').checked,
        refer_external_jobs: document.getElementById('refExternal').checked,
        referral_targets,
        referral_keywords: document.getElementById('refKeywords').value.trim(),
        referrals_per_company: parseInt(document.getElementById('refPerCompany').value || '4', 10),
        referral_message_template: document.getElementById('refTemplate').value,
        external_referral_message_template: document.getElementById('refExternalTemplate').value
      };
    }

    async function saveJobProfile() {
      const res = await fetch('/api/jobs/profile', {
        method:'POST',
        headers:{'Content-Type':'application/json', 'X-Agent-Token': TOKEN},
        body:JSON.stringify(collectJobProfile())
      });
      if (!res.ok) return alert(await res.text());
      await loadJobProfile();
    }

    async function uploadResume() {
      const inp = document.getElementById('resumeFile');
      if (!inp.files.length) return alert('Choose a PDF or TXT resume first.');
      const fd = new FormData();
      fd.append('file', inp.files[0]);
      const res = await fetch('/api/jobs/resume', { method:'POST', headers:{'X-Agent-Token': TOKEN}, body:fd });
      if (!res.ok) return alert(await res.text());
      await loadJobProfile();
    }

    async function startJobHunter(fullDay) {
      await saveJobProfile();
      const res = await fetch('/api/jobs/start', {
        method:'POST',
        headers:{'Content-Type':'application/json', 'X-Agent-Token': TOKEN},
        body:JSON.stringify({ full_day: fullDay })
      });
      if (!res.ok) alert(await res.text());
      else switchJobSection('live');
      loadJobTracker();
    }

    async function stopJobHunter() {
      await fetch('/api/jobs/stop', { method:'POST', headers:{'X-Agent-Token': TOKEN} });
      loadJobTracker();
    }

    async function loadJobTracker() {
      const res = await fetch('/api/jobs/tracker', { headers:{'X-Agent-Token': TOKEN} });
      const data = await res.json();
      document.getElementById('kpiTotal').textContent = data.stats.total_applied;
      document.getElementById('kpiToday').textContent = data.stats.applied_today;
      document.getElementById('kpiReferrals').textContent = data.stats.total_referrals;
      document.getElementById('kpiCompanies').textContent = data.stats.companies_count;
      const hrEl = document.getElementById('kpiHrEmails');
      if (hrEl) hrEl.textContent = data.stats.hr_emails_count ?? (data.hr_contacts || []).length;
      document.getElementById('hunterStatusBadge').textContent = data.hunter?.status || 'Idle';
      cachedApps = data.applications || [];
      renderTrackerTable();
      const box = document.getElementById('hrContactsBox');
      if (box) {
        const hrs = data.hr_contacts || [];
        box.innerHTML = hrs.length
          ? `<strong>Extracted HR Emails:</strong> ` + hrs.slice(0, 12).map(c => `<span class="badge" style="margin:2px;">${c.company}: <a href="mailto:${c.hr_email}" style="color:var(--accent)">${c.hr_email}</a></span>`).join(' ')
          : '';
      }
    }

    function renderTrackerTable() {
      const q = (document.getElementById('trackerFilter').value || '').toLowerCase();
      const body = document.getElementById('trackerTableBody');
      body.innerHTML = '';
      for (const a of cachedApps) {
        if (q && !(a.company || '').toLowerCase().includes(q) && !(a.job_title || '').toLowerCase().includes(q) && !(a.hr_email || '').toLowerCase().includes(q)) continue;
        const tr = document.createElement('tr');
        const bd = Object.entries(a.referral_breakdown || {}).map(([k, v]) => `${k}: ${v}`).join(' • ');
        const ts = (a.created_at || '').slice(0, 16).replace('T', ' ');
        const scoreCell = a.match_score ? `<span class="badge">${a.match_score}%</span>` : '-';
        const emailCell = a.hr_email ? `<a href="mailto:${a.hr_email}" style="color:var(--accent)">${a.hr_email}</a>` : '-';
        const linkCell = a.job_url ? `<a href="${a.job_url}" target="_blank" style="color:var(--accent)">Open Job</a>` : '-';
        tr.innerHTML = `<td>${ts}</td><td>${a.platform}</td><td><strong>${a.company}</strong></td><td>${a.job_title}</td><td><span class="badge">${a.status}</span></td><td>${scoreCell}</td><td>${emailCell}</td><td><strong>${a.referral_count || 0}</strong>${bd ? `<br/><small style="color:var(--muted)">${bd}</small>` : ''}</td><td>${linkCell}</td>`;
        body.appendChild(tr);
      }
    }

    function exportJobsCsv() {
      window.open(`/api/jobs/export.csv?token=${encodeURIComponent(TOKEN)}`, '_blank');
    }

    async function logoutUser() {
      await fetch('/api/auth/logout', { method:'POST', headers:{'X-Agent-Token': TOKEN} });
      location.href = '/login';
    }

    let remotePopup = null;
    async function startRemoteBrowser(platform) {
      const preferInline = window.innerWidth <= 900;
      if (!preferInline) {
        remotePopup = window.open(
          '/browser',
          'LinkedInNaukriBrowser',
          'width=1360,height=860,resizable=yes,scrollbars=yes'
        );
      } else {
        remotePopup = null;
      }
      const res = await fetch('/api/jobs/browser/start', {
        method:'POST',
        headers:{'Content-Type':'application/json', 'X-Agent-Token': TOKEN},
        body:JSON.stringify({ platform })
      });
      if (!res.ok) {
        if (remotePopup && !remotePopup.closed) remotePopup.close();
        return alert(await res.text());
      }
      document.getElementById('remoteBrowserBox').style.display = 'block';
      const st = document.getElementById('remoteBrowserStatus');
      const vncFrame = document.getElementById('remoteBrowserVncFrame');
      if (preferInline || !remotePopup || remotePopup.closed) {
        if (st) st.textContent = 'Browser session opened below (LinkedIn & Naukri tabs):';
        if (vncFrame) {
          vncFrame.style.display = 'block';
          vncFrame.src = '/browser?embed=1&t=' + Date.now();
        }
      } else {
        if (st) st.textContent = 'Browser window opened with LinkedIn & Naukri login pages.';
        if (vncFrame) {
          vncFrame.style.display = 'none';
          vncFrame.src = 'about:blank';
        }
        try { remotePopup.focus(); } catch {}
      }
    }

    async function stopRemoteBrowser() {
      await fetch('/api/jobs/browser/stop', { method:'POST', headers:{'X-Agent-Token': TOKEN} });
      const vncFrame = document.getElementById('remoteBrowserVncFrame');
      if (vncFrame) { vncFrame.src = 'about:blank'; vncFrame.style.display = 'none'; }
      if (remotePopup && !remotePopup.closed) {
        try { remotePopup.close(); } catch {}
      }
      document.getElementById('remoteBrowserBox').style.display = 'none';
    }

    let fsSourceId = null;
    function openFullscreenPreview(elId, title) {
      const srcEl = document.getElementById(elId);
      if (!srcEl || !srcEl.src || srcEl.style.display === 'none') {
        return alert('No live browser screenshot available yet. Start a run first.');
      }
      fsSourceId = elId;
      document.getElementById('fsTitle').textContent = title || 'Live Browser Window';
      document.getElementById('fsUrl').textContent = (elId === 'hunterScreenPreview' && hunterUrlEl)
        ? hunterUrlEl.textContent
        : ((elId === 'fresherScreenPreview' && fresherUrlEl) ? fresherUrlEl.textContent : '');
      document.getElementById('fsPreviewImg').src = srcEl.src;
      const overlay = document.getElementById('fsOverlay');
      overlay.classList.add('open');
      try { overlay.requestFullscreen?.(); } catch {}
    }

    function syncFullscreen(elId, src, urlText) {
      if (fsSourceId !== elId) return;
      const overlay = document.getElementById('fsOverlay');
      if (!overlay || !overlay.classList.contains('open')) return;
      document.getElementById('fsPreviewImg').src = src;
      if (urlText) document.getElementById('fsUrl').textContent = urlText;
    }

    function closeFullscreenPreview() {
      fsSourceId = null;
      const overlay = document.getElementById('fsOverlay');
      overlay.classList.remove('open');
      if (document.fullscreenElement) {
        try { document.exitFullscreen?.(); } catch {}
      }
    }
    window.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeFullscreenPreview(); });

    connectWS();
    loadRuns();
    loadJobProfile();
    loadJobTracker();
    const urlTab = new URLSearchParams(location.search).get('tab');
    if (urlTab === 'fresher') switchTab('fresher');
    else if (urlTab === 'jobs' || window.innerWidth <= 900) switchTab('jobs');
    else switchJobSection(activeJobSec);
  </script>
  <div id="fsOverlay" class="fs-overlay" onclick="if(event.target===this) closeFullscreenPreview()">
    <div class="fs-bar">
      <div style="min-width:0;flex:1;">
        <strong id="fsTitle" style="color:var(--accent);font-size:14px;display:block;">Live Browser Window</strong>
        <span id="fsUrl" style="font-size:11px;color:var(--muted);word-break:break-all;"></span>
      </div>
      <button class="danger" style="padding:7px 14px;font-size:12px;" onclick="closeFullscreenPreview()">Exit Full Screen ✕</button>
    </div>
    <div class="fs-body">
      <img id="fsPreviewImg" alt="Full Screen Preview" />
    </div>
  </div>
</body>
</html>
"""


_MOBILE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0" />
  <title>Desktop Agent — Mobile Remote</title>
  <style>
    :root { --bg:#090d1a; --card:#131a2e; --border:#24304d; --text:#f1f5f9; --muted:#94a3b8; --accent:#38bdf8; --danger:#ef4444; --warn:#f59e0b; }
    * { box-sizing:border-box; font-family:-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
    body { margin:0; background:var(--bg); color:var(--text); padding-bottom:32px; }
    header { position:sticky; top:0; z-index:10; background:#0f172a; border-bottom:1px solid var(--border); padding:12px 14px; display:flex; justify-content:space-between; align-items:center; }
    header h1 { margin:0; font-size:16px; color:var(--accent); }
    .wrap { max-width:600px; margin:0 auto; padding:12px; display:flex; flex-direction:column; gap:12px; }
    .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px; }
    .badge { display:inline-block; padding:4px 10px; border-radius:999px; font-size:12px; background:#1e293b; color:var(--accent); font-weight:600; }
    textarea, input { width:100%; background:#090d1a; color:var(--text); border:1px solid var(--border); border-radius:8px; padding:11px 12px; font-size:16px; margin-top:6px; margin-bottom:10px; }
    .row { display:flex; gap:8px; }
    button { flex:1; border:none; border-radius:8px; padding:12px 14px; font-size:15px; font-weight:600; color:#fff; background:#0284c7; cursor:pointer; }
    button.secondary { background:#334155; }
    button.danger { background:var(--danger); }
    .ask-card { display:none; background:#2e1065; border:2px solid #a855f7; border-radius:12px; padding:14px; }
    .ask-card h3 { margin:0 0 8px 0; color:#e9d5ff; font-size:16px; }
    .log { max-height:46vh; overflow:auto; font-family:ui-monospace, Consolas, monospace; font-size:12px; background:#060913; padding:10px; border-radius:8px; border:1px solid var(--border); }
    .log-item { padding:7px 0; border-bottom:1px solid #182238; word-break:break-word; }
    .log-item.q { color:#e9d5ff; font-weight:600; }
    .log-item.err { color:#fca5a5; }
    img.preview { width:100%; border-radius:8px; border:1px solid var(--border); margin-top:8px; display:none; }
  </style>
</head>
<body>
  <header>
    <h1>Desktop Agent Remote</h1>
    <div class="row" style="gap:6px;flex:0 0 auto;align-items:center;">
      <a href="/admin?token=__PAIR_TOKEN__" style="display:__ADMIN_DISPLAY__;color:#fbbf24;font-size:12px;font-weight:600;text-decoration:none;">Admin</a>
      <a href="/?tab=jobs" style="color:var(--accent);font-size:12px;text-decoration:none;">Job Hunter</a>
      <a href="/login" style="color:var(--muted);font-size:12px;text-decoration:none;">Account</a>
      <span id="statusBadge" class="badge">Connecting...</span>
    </div>
  </header>

  <div class="wrap">
    <section id="askCard" class="ask-card">
      <h3>Agent Needs Your Answer</h3>
      <div id="askQuestion" style="font-size:15px; line-height:1.4; margin-bottom:10px;"></div>
      <div id="mobBrowserActions" style="display:none;margin-bottom:10px;">
        <a id="mobOpenBrowserBtn" href="/browser" target="_blank" style="display:block;text-align:center;padding:12px;border-radius:8px;background:#0284c7;color:#fff;font-size:15px;font-weight:600;text-decoration:none;margin-bottom:8px;">Open Interactive Browser Window ↗</a>
        <button type="button" onclick="submitDoneVerification()" style="background:#16a34a;">Done Verification — Resume ✓</button>
      </div>
      <input id="askAnswerInput" placeholder="Type your reply..." onkeydown="if(event.key==='Enter') submitAnswer()" />
      <button onclick="submitAnswer()">Send Answer to Agent</button>
    </section>

    <section class="card">
      <label style="font-size:13px; color:var(--muted);">Send Prompt / New Task to PC</label>
      <textarea id="taskInput" rows="3" placeholder="e.g. Open Chrome and search weather, or organize Downloads"></textarea>
      <div class="row">
        <button onclick="startTask()">Run</button>
        <button id="pauseBtn" class="secondary" onclick="togglePause()">Pause</button>
        <button class="danger" onclick="stopTask()">STOP</button>
      </div>
    </section>

    <section class="card">
      <div class="row" style="justify-content:space-between; align-items:center; margin-bottom:8px;">
        <strong style="font-size:14px;">Live Logs</strong>
        <span id="connState" style="font-size:11px; color:var(--muted);">WS: connecting</span>
      </div>
      <div id="liveLog" class="log"></div>
      <img id="screenPreview" class="preview" alt="Live PC Screen" />
    </section>
  </div>

  <script>
    const params = new URLSearchParams(location.search);
    const TOKEN = params.get('token') || "__PAIR_TOKEN__";
    const logEl = document.getElementById('liveLog');
    const imgEl = document.getElementById('screenPreview');
    const badgeEl = document.getElementById('statusBadge');
    const connEl = document.getElementById('connState');

    function addLog(text, cls = '') {
      const div = document.createElement('div');
      div.className = 'log-item ' + cls;
      div.style.whiteSpace = 'pre-wrap';
      div.textContent = text;
      logEl.prepend(div);
    }

    function showQuestion(q) {
      document.getElementById('askQuestion').textContent = q || '';
      document.getElementById('askAnswerInput').value = '';
      const mobAct = document.getElementById('mobBrowserActions');
      const mobLink = document.getElementById('mobOpenBrowserBtn');
      if (mobAct) {
        const showBar = /(recaptcha|captcha|verification|verify|human|2fa|checkpoint|chrome|browser|sign in|log in)/i.test(String(q || ''));
        mobAct.style.display = showBar ? 'block' : 'none';
        if (mobLink) mobLink.href = `/browser?token=${encodeURIComponent(TOKEN)}`;
      }
      document.getElementById('askCard').style.display = 'block';
      badgeEl.textContent = 'Needs Answer';
      navigator.vibrate?.([150, 80, 150]);
      window.scrollTo({ top: 0, behavior: 'smooth' });
    }

    async function submitDoneVerification() {
      document.getElementById('askAnswerInput').value = 'done';
      await submitAnswer();
    }

    function applyEvent(msg) {
      if (msg.type === 'run_started') {
        badgeEl.textContent = 'Running';
        logEl.innerHTML = '';
        imgEl.style.display = 'none';
        document.getElementById('askCard').style.display = 'none';
      } else if (msg.type === 'ask_user') {
        showQuestion(msg.question);
      } else if (msg.type === 'user_answered') {
        document.getElementById('askCard').style.display = 'none';
      } else if (msg.type === 'live_frame') {
        if (msg.screenshot && msg.run_id) {
          imgEl.style.display = 'block';
          imgEl.src = `/api/runs/${msg.run_id}/${msg.screenshot}?token=${encodeURIComponent(TOKEN)}&t=${Date.now()}`;
        }
      } else if (msg.type === 'observation') {
        badgeEl.textContent = `Step ${msg.step}`;
        if (msg.screenshot && msg.run_id) {
          imgEl.style.display = 'block';
          imgEl.src = `/api/runs/${msg.run_id}/${msg.screenshot}?token=${encodeURIComponent(TOKEN)}&t=${Date.now()}`;
        }
      } else if (msg.type === 'stopped') {
        badgeEl.textContent = 'Stopped';
        document.getElementById('askCard').style.display = 'none';
      } else if (msg.type === 'run_finished') {
        badgeEl.textContent = msg.status || 'Done';
        document.getElementById('askCard').style.display = 'none';
      }

      if (msg.human) {
        const isErr = msg.type === 'stopped' || msg.capture_error || (msg.type === 'tool_result' && msg.result?.ok === false);
        const isQ = msg.type === 'ask_user' || msg.type === 'user_answered';
        addLog(msg.human, isErr ? 'err' : (isQ ? 'q' : ''));
      }
    }

    function connectWS() {
      const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';
      const ws = new WebSocket(`${wsProto}//${location.host}/ws?token=${encodeURIComponent(TOKEN)}`);
      ws.onopen = () => { connEl.textContent = 'WS: live'; };
      ws.onmessage = (ev) => {
        const msg = JSON.parse(ev.data);
        if (msg.type === 'sync') {
          badgeEl.textContent = msg.status || 'Idle';
          logEl.innerHTML = '';
          for (const e of (msg.events || [])) applyEvent(e);
          if (msg.pending_question) showQuestion(msg.pending_question);
          if (msg.latest_screenshot) {
            imgEl.style.display = 'block';
            imgEl.src = `${msg.latest_screenshot}?token=${encodeURIComponent(TOKEN)}&t=${Date.now()}`;
          }
        } else {
          applyEvent(msg);
        }
      };
      ws.onclose = () => {
        connEl.textContent = 'WS: reconnecting...';
        setTimeout(connectWS, 2000);
      };
    }

    async function submitAnswer() {
      const inp = document.getElementById('askAnswerInput');
      const answer = inp.value;
      const res = await fetch(`/api/answer?token=${encodeURIComponent(TOKEN)}`, {
        method:'POST',
        headers:{'Content-Type':'application/json', 'X-Agent-Token': TOKEN},
        body:JSON.stringify({ answer })
      });
      if (!res.ok) alert(await res.text());
      document.getElementById('askCard').style.display = 'none';
    }

    async function startTask() {
      const inp = document.getElementById('taskInput');
      const task = inp.value.trim();
      if (!task) return;
      const res = await fetch(`/api/run?token=${encodeURIComponent(TOKEN)}`, {
        method:'POST',
        headers:{'Content-Type':'application/json', 'X-Agent-Token': TOKEN},
        body:JSON.stringify({ task })
      });
      if (!res.ok) alert(await res.text());
      else inp.value = '';
    }

    async function stopTask() {
      await fetch(`/api/stop?token=${encodeURIComponent(TOKEN)}`, { method:'POST', headers:{'X-Agent-Token': TOKEN} });
    }
    async function togglePause() {
      const res = await fetch(`/api/pause?token=${encodeURIComponent(TOKEN)}`, { method:'POST', headers:{'X-Agent-Token': TOKEN} });
      const data = await res.json();
      document.getElementById('pauseBtn').textContent = data.paused ? 'Resume' : 'Pause';
    }

    connectWS();
  </script>
</body>
</html>
"""


_BROWSER_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>LinkedIn &amp; Naukri Browser</title>
  <style>
    :root { --bg:#0b1020; --card:#131a2e; --border:#24304d; --text:#e2e8f0; --muted:#94a3b8; --accent:#38bdf8; --danger:#ef4444; }
    * { box-sizing:border-box; font-family:-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
    html, body { margin:0; height:100%; background:#050814; color:var(--text); display:flex; flex-direction:column; overflow:hidden; }
    .topbar { display:flex; justify-content:space-between; align-items:center; gap:8px; padding:8px 14px; background:var(--card); border-bottom:1px solid var(--border); flex-wrap:wrap; }
    .row { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
    button { border:none; border-radius:6px; padding:7px 12px; font-size:12px; font-weight:600; cursor:pointer; color:#fff; background:#0284c7; }
    button.secondary { background:#334155; }
    button.danger { background:var(--danger); }
    button.tab-active { background:#0284c7; outline:1px solid var(--accent); }
    .badge { font-size:11px; padding:3px 9px; border-radius:999px; background:#0f172a; color:var(--accent); border:1px solid var(--border); }
    .stage { flex:1; position:relative; display:flex; align-items:center; justify-content:center; overflow:auto; background:#000; }
    #vncScreen { width:100%; height:100%; }
    #fallbackWrap { display:none; width:100%; height:100%; flex-direction:column; align-items:center; justify-content:center; padding:12px; }
    #fallbackImg { max-width:100%; max-height:100%; border:1px solid var(--border); border-radius:6px; cursor:pointer; outline:none; }
    .notice { font-size:13px; color:var(--muted); margin-bottom:8px; text-align:center; }
  </style>
</head>
<body>
  <div class="topbar">
    <div class="row">
      <strong id="browserTitle" style="color:var(--accent);font-size:14px;">LinkedIn &amp; Naukri Browser</strong>
      <span id="statusBadge" class="badge">Launching Chrome...</span>
    </div>
    <div class="row">
      <button id="tabLinkedin" class="secondary tab-active" onclick="switchBrowserTab('linkedin')">LinkedIn Login</button>
      <button id="tabNaukri" class="secondary" onclick="switchBrowserTab('naukri')">Naukri Login</button>
      <button class="secondary" onclick="focusMobileKb()">Keyboard</button>
      <button id="closeBrowserBtn" class="danger" onclick="saveAndClose()">Save Session &amp; Close</button>
    </div>
  </div>
  <div class="stage">
    <div id="vncScreen"></div>
    <div id="fallbackWrap">
      <div id="fallbackNotice" class="notice">Opening LinkedIn &amp; Naukri login pages...</div>
      <img id="fallbackImg" tabindex="0" alt="LinkedIn and Naukri Login Browser" onclick="clickFallback(event)" />
    </div>
  </div>
  <input id="mobKbInput" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false"
         style="position:fixed;left:-9999px;top:-9999px;width:1px;height:1px;opacity:0;" />

  <script type="module">
    const statusEl = document.getElementById('statusBadge');
    const titleEl = document.getElementById('browserTitle');
    const closeBtnEl = document.getElementById('closeBrowserBtn');
    const vncEl = document.getElementById('vncScreen');
    const fbWrap = document.getElementById('fallbackWrap');
    const fbNotice = document.getElementById('fallbackNotice');
    const fbImg = document.getElementById('fallbackImg');
    const mobInput = document.getElementById('mobKbInput');
    const _qp = new URLSearchParams(location.search);
    const BROWSER_TOKEN = _qp.get('token') || '';
    const withTok = (url) => !BROWSER_TOKEN ? url : (url + (url.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(BROWSER_TOKEN));
    let rfb = null;
    let mode = 'starting';
    let fbTimer = null;
    let isAutomationLive = false;

    window.switchBrowserTab = async (platform) => {
      document.getElementById('tabLinkedin').classList.toggle('tab-active', platform === 'linkedin');
      document.getElementById('tabNaukri').classList.toggle('tab-active', platform === 'naukri');
      await fetch(withTok('/api/jobs/browser/tab'), {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({ platform })
      });
      if (mode !== 'vnc') setTimeout(refreshFallback, 400);
    };

    window.focusMobileKb = () => {
      if (rfb && rfb.focus) { rfb.focus(); }
      mobInput.focus();
    };

    window.saveAndClose = async () => {
      if (isAutomationLive) {
        await fetch(withTok('/api/answer'), {
          method:'POST',
          headers:{'Content-Type':'application/json'},
          body:JSON.stringify({ answer: 'done' })
        });
        try { window.close(); } catch {}
        if (window.self === window.top) {
          location.href = withTok('/?tab=jobs');
        }
        return;
      }
      await fetch(withTok('/api/jobs/browser/stop'), { method:'POST' });
      try { window.close(); } catch {}
      location.href = withTok('/?tab=jobs');
    };

    window.clickFallback = async (ev) => {
      const r = fbImg.getBoundingClientRect();
      if (!r.width || !r.height) return;
      const x = Math.round(((ev.clientX - r.left) / r.width) * 1366);
      const y = Math.round(((ev.clientY - r.top) / r.height) * 820);
      fbImg.focus();
      await fetch(withTok('/api/jobs/browser/click'), {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({ x, y })
      });
      setTimeout(refreshFallback, 450);
    };

    async function refreshFallback() {
      const res = await fetch(withTok('/api/jobs/browser/frame?t=' + Date.now()));
      if (res.status === 200) {
        const blob = await res.blob();
        if (fbImg.dataset.objUrl) URL.revokeObjectURL(fbImg.dataset.objUrl);
        const u = URL.createObjectURL(blob);
        fbImg.dataset.objUrl = u;
        fbImg.src = u;
      }
    }

    async function startVnc() {
      const { default: RFB } = await import('/novnc/core/rfb.js');
      const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';
      rfb = new RFB(vncEl, withTok(`${wsProto}//${location.host}/ws/browser`));
      rfb.scaleViewport = true;
      rfb.resizeSession = false;
      rfb.focusOnClick = true;
      rfb.addEventListener('connect', () => {
        statusEl.textContent = isAutomationLive
          ? 'Live Automation Browser — Complete Verification & Click Done'
          : 'Live Browser Ready — Click & Sign In';
      });
      rfb.addEventListener('disconnect', () => {
        statusEl.textContent = 'Browser Closed';
      });
    }

    // Direct keyboard forwarding when fallback preview mode is active
    window.addEventListener('keydown', async (ev) => {
      if (mode === 'vnc' || !mode || mode === 'starting') return;
      if (ev.metaKey || ev.ctrlKey) return;
      if (ev.key.length === 1) {
        ev.preventDefault();
        await fetch(withTok('/api/jobs/browser/type'), {
          method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ text: ev.key })
        });
      } else if (['Enter', 'Backspace', 'Tab', 'Escape', 'ArrowDown', 'ArrowUp'].includes(ev.key)) {
        ev.preventDefault();
        await fetch(withTok('/api/jobs/browser/key'), {
          method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ key: ev.key })
        });
      }
      setTimeout(refreshFallback, 300);
    });

    mobInput.addEventListener('input', async () => {
      const v = mobInput.value;
      if (!v) return;
      mobInput.value = '';
      if (rfb && rfb.sendKey) {
        for (const ch of v) {
          rfb.sendKey(ch.charCodeAt(0), null, true);
          rfb.sendKey(ch.charCodeAt(0), null, false);
        }
      } else {
        await fetch(withTok('/api/jobs/browser/type'), {
          method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ text: v })
        });
        setTimeout(refreshFallback, 300);
      }
    });

    async function boot() {
      for (let i = 0; i < 40; i++) {
        const res = await fetch(withTok('/api/jobs/browser/status'));
        if (res.ok) {
          const st = await res.json();
          if (st.automation_live) {
            isAutomationLive = true;
            if (titleEl) titleEl.textContent = 'Live Automation Browser';
            if (closeBtnEl) closeBtnEl.textContent = 'Done Verification & Resume ✓';
            document.getElementById('tabLinkedin').style.display = 'none';
            document.getElementById('tabNaukri').style.display = 'none';
          }
          if (st.last_error) {
            statusEl.textContent = 'Error: ' + st.last_error.slice(0, 80);
            fbWrap.style.display = 'flex';
            fbNotice.textContent = st.last_error;
            return;
          }
          if (st.mode === 'vnc' && st.vnc_ready) {
            mode = 'vnc';
            vncEl.style.display = 'block';
            fbWrap.style.display = 'none';
            await startVnc();
            return;
          }
          if (st.mode === 'local_gui' || st.mode === 'screenshot') {
            mode = st.mode;
            vncEl.style.display = 'none';
            fbWrap.style.display = 'flex';
            statusEl.textContent = st.mode === 'local_gui' ? 'Desktop Chrome Opened' : 'Interactive Browser Ready';
            fbNotice.textContent = st.mode === 'local_gui'
              ? 'Chrome opened on your desktop with LinkedIn & Naukri tabs (you can also click/type directly here).'
              : 'Click any field below and type directly with your keyboard.';
            refreshFallback();
            if (!fbTimer) fbTimer = setInterval(refreshFallback, 1100);
            return;
          }
        }
        await new Promise(r => setTimeout(r, 400));
      }
      statusEl.textContent = 'Timed out waiting for browser';
    }
    boot();
  </script>
</body>
</html>
"""


_LOGIN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Sign In — Autonomous Job & Desktop Agent</title>
  <style>
    :root { --bg:#0b1020; --card:#131a2e; --border:#24304d; --text:#e2e8f0; --muted:#94a3b8; --accent:#38bdf8; --danger:#ef4444; }
    * { box-sizing:border-box; font-family:-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
    body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center; padding:16px; background:var(--bg); color:var(--text); }
    .box { width:100%; max-width:410px; background:var(--card); border:1px solid var(--border); border-radius:14px; padding:24px; }
    h1 { margin:0 0 6px 0; font-size:20px; color:var(--accent); }
    p { margin:0 0 18px 0; font-size:13px; color:var(--muted); }
    .tabs { display:flex; gap:8px; margin-bottom:16px; }
    .tabs button { flex:1; border:1px solid var(--border); background:#0b1020; color:var(--muted); padding:9px; border-radius:8px; cursor:pointer; font-weight:600; }
    .tabs button.active { background:#0284c7; color:#fff; border-color:#0284c7; }
    label { display:block; font-size:12px; color:var(--muted); margin-top:8px; }
    input { width:100%; background:#0b1020; color:var(--text); border:1px solid var(--border); border-radius:8px; padding:11px 12px; font-size:15px; margin-top:4px; }
    .submit-btn { width:100%; margin-top:16px; padding:12px; border:none; border-radius:8px; background:#0284c7; color:#fff; font-size:15px; font-weight:600; cursor:pointer; }
    .err { display:none; margin-top:10px; padding:9px 11px; border-radius:8px; background:#450a0a; border:1px solid var(--danger); color:#fecaca; font-size:13px; }
  </style>
</head>
<body>
  <div class="box">
    <h1>Autonomous Agent Cloud</h1>
    <p>Sign in or create an account to manage your resume, Job Hunter, and referrals from desktop or mobile.</p>
    <div class="tabs">
      <button id="btnModeLogin" class="active" onclick="setMode('login')">Sign In</button>
      <button id="btnModeReg" onclick="setMode('register')">Create Account</button>
    </div>
    <div id="nameWrap" style="display:none;">
      <label>Full Name</label>
      <input id="authName" placeholder="e.g. Alex Taylor" />
    </div>
    <label>Email</label>
    <input id="authEmail" type="email" placeholder="you@example.com" />
    <label>Password (min 6 chars)</label>
    <input id="authPassword" type="password" placeholder="••••••" onkeydown="if(event.key==='Enter') submitAuth()" />
    <button id="authSubmitBtn" class="submit-btn" onclick="submitAuth()">Sign In</button>
    <div id="authErr" class="err"></div>
  </div>
  <script>
    let mode = 'login';
    function setMode(m) {
      mode = m;
      document.getElementById('btnModeLogin').classList.toggle('active', m === 'login');
      document.getElementById('btnModeReg').classList.toggle('active', m === 'register');
      document.getElementById('nameWrap').style.display = m === 'register' ? 'block' : 'none';
      document.getElementById('authSubmitBtn').textContent = m === 'register' ? 'Create Account' : 'Sign In';
      document.getElementById('authErr').style.display = 'none';
    }
    async function submitAuth() {
      const errEl = document.getElementById('authErr');
      errEl.style.display = 'none';
      const body = {
        email: document.getElementById('authEmail').value.trim(),
        password: document.getElementById('authPassword').value,
        name: document.getElementById('authName').value.trim()
      };
      const endpoint = mode === 'register' ? '/api/auth/register' : '/api/auth/login';
      const res = await fetch(endpoint, {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify(body)
      });
      if (!res.ok) {
        let msg = await res.text();
        try { msg = JSON.parse(msg).detail || msg; } catch {}
        errEl.textContent = msg;
        errEl.style.display = 'block';
        return;
      }
      const nextParam = new URLSearchParams(location.search).get('next');
      const nextTab = (nextParam && nextParam.startsWith('/')) ? nextParam : (window.innerWidth <= 900 ? '/?tab=jobs' : '/');
      location.href = nextTab;
    }
  </script>
</body>
</html>
"""


_ADMIN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0" />
  <title>Admin Panel — Autonomous Job Agent</title>
  <style>
    :root { --bg:#090e1c; --card:#131a2e; --card2:#0e1528; --border:#24304d; --text:#e2e8f0; --muted:#94a3b8; --accent:#38bdf8; --ok:#22c55e; --warn:#fbbf24; --danger:#ef4444; }
    * { box-sizing:border-box; font-family:-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
    body { margin:0; background:var(--bg); color:var(--text); padding-bottom:40px; }
    header { position:sticky; top:0; z-index:20; background:rgba(15,23,42,0.95); backdrop-filter:blur(8px); border-bottom:1px solid var(--border); padding:10px 14px; display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; }
    header h1 { margin:0; font-size:16px; color:var(--warn); display:flex; align-items:center; gap:8px; }
    .pill { display:inline-block; padding:3px 9px; border-radius:999px; font-size:11px; font-weight:700; background:#1e293b; color:var(--accent); }
    .pill.ok { background:rgba(34,197,94,0.16); color:#4ade80; }
    .pill.warn { background:rgba(251,191,36,0.16); color:#fcd34d; }
    .pill.li { background:rgba(14,165,233,0.16); color:#38bdf8; }
    .pill.nk { background:rgba(168,85,247,0.18); color:#d8b4fe; }
    .wrap { max-width:1360px; margin:0 auto; padding:12px 14px; }
    .toolbar { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-bottom:12px; }
    select, input { background:#0b1020; color:var(--text); border:1px solid var(--border); border-radius:8px; padding:9px 11px; font-size:15px; min-height:40px; }
    button, .btn-link { border:none; border-radius:8px; padding:9px 13px; font-size:13px; font-weight:600; color:#fff; background:#0284c7; cursor:pointer; text-decoration:none; display:inline-flex; align-items:center; justify-content:center; min-height:40px; }
    button.secondary, .btn-link.secondary { background:#334155; color:#e2e8f0; }
    .kpis { display:grid; grid-template-columns:repeat(6, minmax(0, 1fr)); gap:8px; margin-bottom:12px; }
    .kpi { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:10px 12px; }
    .kpi .num { font-size:20px; font-weight:700; color:var(--accent); }
    .kpi .lbl { font-size:11px; color:var(--muted); margin-top:2px; }
    .tabs { display:flex; gap:8px; overflow-x:auto; padding-bottom:6px; margin-bottom:12px; -webkit-overflow-scrolling:touch; }
    .tab-btn { flex:0 0 auto; background:#131a2e; color:var(--muted); border:1px solid var(--border); border-radius:999px; padding:8px 14px; font-size:13px; font-weight:600; cursor:pointer; }
    .tab-btn.active { background:#0284c7; color:#fff; border-color:#0284c7; }
    .grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(320px, 1fr)); gap:10px; }
    .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:13px; }
    .card-hd { display:flex; justify-content:space-between; align-items:flex-start; gap:8px; margin-bottom:8px; }
    .muted { color:var(--muted); font-size:12px; }
    .mini-stats { display:grid; grid-template-columns:repeat(4, minmax(0, 1fr)); gap:6px; margin:8px 0; }
    .mini { background:var(--card2); border:1px solid #1e293b; border-radius:8px; padding:6px; text-align:center; }
    .mini strong { display:block; font-size:14px; color:#f8fafc; }
    .mini span { font-size:10px; color:var(--muted); }
    .row-card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:11px 12px; margin-bottom:8px; display:flex; flex-direction:column; gap:5px; }
    .row-top { display:flex; justify-content:space-between; align-items:flex-start; gap:8px; flex-wrap:wrap; }
    .modal-bg { display:none; position:fixed; inset:0; z-index:50; background:rgba(2,6,23,0.88); padding:14px; overflow:auto; }
    .modal-bg.open { display:block; }
    .modal-box { max-width:900px; margin:10px auto; background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px; }
    .log-box { max-height:65vh; overflow:auto; font-family:ui-monospace, Consolas, monospace; font-size:12px; background:#060913; border:1px solid var(--border); border-radius:8px; padding:10px; }
    .log-line { padding:6px 0; border-bottom:1px solid #182238; word-break:break-word; white-space:pre-wrap; }
    @media (max-width: 820px) {
      .kpis { grid-template-columns:repeat(3, minmax(0, 1fr)); }
      .grid { grid-template-columns:1fr; }
    }
  </style>
</head>
<body>
  <header>
    <h1>Admin Console <span id="adminBadge" class="pill warn">__ADMIN_EMAIL__</span></h1>
    <div style="display:flex;gap:8px;align-items:center;">
      <button onclick="loadOverview()">Refresh</button>
      <a class="btn-link secondary" href="/?tab=jobs">← App</a>
    </div>
  </header>

  <div class="wrap">
    <div class="toolbar">
      <select id="userFilter" style="flex:1;min-width:190px;" onchange="loadOverview()">
        <option value="">All Users</option>
      </select>
      <input id="searchBox" type="search" placeholder="Search company, title, email, person..." style="flex:2;min-width:200px;" oninput="renderActiveTab()" />
      <button class="secondary" onclick="downloadCsv()">Export CSV</button>
    </div>

    <div class="kpis" id="kpiStrip"></div>

    <div class="tabs">
      <button class="tab-btn active" data-tab="users" onclick="setTab('users')">Users &amp; Activity</button>
      <button class="tab-btn" data-tab="applications" onclick="setTab('applications')">Applications</button>
      <button class="tab-btn" data-tab="referrals" onclick="setTab('referrals')">Referrals</button>
      <button class="tab-btn" data-tab="hr_contacts" onclick="setTab('hr_contacts')">HR Contacts</button>
      <button class="tab-btn" data-tab="outreach" onclick="setTab('outreach')">Startup Outreach</button>
      <button class="tab-btn" data-tab="runs" onclick="setTab('runs')">Recent Runs</button>
    </div>

    <div id="tabContent">Loading database overview...</div>
  </div>

  <div id="logModal" class="modal-bg" onclick="if(event.target===this) closeLogModal()">
    <div class="modal-box">
      <div class="row-top" style="margin-bottom:10px;">
        <strong id="logModalTitle" style="color:var(--accent);font-size:14px;">Run Logs</strong>
        <button class="secondary" onclick="closeLogModal()">Close ✕</button>
      </div>
      <div id="logModalBody" class="log-box"></div>
    </div>
  </div>

  <script>
    const TOKEN = new URLSearchParams(location.search).get('token') || '';
    const withTok = (u) => !TOKEN ? u : (u + (u.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(TOKEN));
    let DATA = null;
    let ACTIVE_TAB = 'users';

    function esc(s) {
      return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    }

    function fmtTime(iso) {
      if (!iso) return 'Never';
      const d = new Date(iso);
      if (isNaN(d.getTime())) return iso;
      const diffSec = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
      let rel = '';
      if (diffSec < 60) rel = diffSec + 's ago';
      else if (diffSec < 3600) rel = Math.floor(diffSec / 60) + 'm ago';
      else if (diffSec < 86400) rel = Math.floor(diffSec / 3600) + 'h ago';
      else rel = Math.floor(diffSec / 86400) + 'd ago';
      return `${rel} • ${d.toLocaleString()}`;
    }

    function setTab(t) {
      ACTIVE_TAB = t;
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === t));
      renderActiveTab();
    }

    function filterUser(uid) {
      const sel = document.getElementById('userFilter');
      sel.value = uid || '';
      loadOverview();
    }

    function downloadCsv() {
      const tblMap = { applications:'applications', referrals:'referrals', hr_contacts:'hr_contacts', outreach:'fresher_outreach_logs' };
      const tbl = tblMap[ACTIVE_TAB] || 'applications';
      const uid = document.getElementById('userFilter').value;
      let url = `/api/admin/export.csv?table=${encodeURIComponent(tbl)}`;
      if (uid) url += `&user_id=${encodeURIComponent(uid)}`;
      location.href = withTok(url);
    }

    function matchesSearch(obj, q) {
      if (!q) return true;
      return JSON.stringify(obj || {}).toLowerCase().includes(q);
    }

    function renderActiveTab() {
      if (!DATA) return;
      const el = document.getElementById('tabContent');
      const q = (document.getElementById('searchBox').value || '').trim().toLowerCase();

      if (ACTIVE_TAB === 'users') {
        const users = (DATA.users || []).filter(u => matchesSearch(u, q));
        if (!users.length) { el.innerHTML = '<div class="card muted">No users found.</div>'; return; }
        el.innerHTML = '<div class="grid">' + users.map(u => {
          const p = u.profile || {};
          const c = u.counts || {};
          const liveBadge = u.live_running ? `<span class="pill ok">LIVE: ${esc(u.live_status || 'Running')}</span>` : `<span class="pill">${esc(u.live_status || 'Idle')}</span>`;
          return `<div class="card">
            <div class="card-hd">
              <div style="min-width:0;">
                <strong style="font-size:15px;">${esc(u.name || 'User')}</strong>
                <div class="muted" style="word-break:break-all;">${esc(u.email)}</div>
                <div class="muted" style="font-size:11px;">ID: ${esc(u.id)}</div>
              </div>
              ${liveBadge}
            </div>
            <div style="background:var(--card2);border:1px solid #1e293b;border-radius:8px;padding:8px 10px;margin:6px 0;">
              <div style="font-size:12px;color:#fcd34d;font-weight:600;">Last Active: ${esc(fmtTime(u.last_active_at))}</div>
              <div class="muted" style="margin-top:3px;word-break:break-word;">[${esc(u.last_source || '-')}] ${esc(u.last_detail || 'No activity yet')}</div>
            </div>
            <div class="mini-stats">
              <div class="mini"><strong>${c.applications || 0}</strong><span>Applied (${c.linkedin_applied || 0} LI / ${c.naukri_applied || 0} NK)</span></div>
              <div class="mini"><strong>${c.referrals || 0}</strong><span>Referrals</span></div>
              <div class="mini"><strong>${c.hr_contacts || 0}</strong><span>HR Emails</span></div>
              <div class="mini"><strong>${c.sessions || 0}</strong><span>Logins</span></div>
            </div>
            <div class="muted" style="line-height:1.45;margin-top:6px;">
              <div><strong>Keywords:</strong> ${esc(p.keywords || '-')}</div>
              <div><strong>Exp / CTC:</strong> ${esc(p.experience_years || '-')} yrs | Expected ${esc(p.expected_ctc || '-')} | Loc: ${esc(p.locations || '-')}</div>
              <div><strong>Resume:</strong> ${p.has_resume ? ('Uploaded (' + (p.resume_chars || 0) + ' chars)') : 'None'} | <strong>Min Match:</strong> ${esc(p.min_match_score ?? '-')}%</div>
            </div>
            <div style="margin-top:10px;display:flex;gap:8px;">
              <button class="secondary" style="flex:1;" onclick="filterUser('${esc(u.id)}')">Filter Data for User</button>
            </div>
          </div>`;
        }).join('') + '</div>';
        return;
      }

      if (ACTIVE_TAB === 'applications') {
        const rows = (DATA.applications || []).filter(r => matchesSearch(r, q));
        if (!rows.length) { el.innerHTML = '<div class="card muted">No applications found.</div>'; return; }
        el.innerHTML = rows.map(r => `<div class="row-card">
          <div class="row-top">
            <div>
              <strong>${esc(r.company || 'Unknown')}</strong> — <span>${esc(r.job_title)}</span>
            </div>
            <div style="display:flex;gap:6px;align-items:center;">
              <span class="pill ${r.platform === 'linkedin' ? 'li' : 'nk'}">${esc(r.platform)}</span>
              <span class="pill ok">${esc(r.match_score || 0)}%</span>
            </div>
          </div>
          <div class="muted">${esc(fmtTime(r.created_at))} • User: ${esc(r.user_name || r.user_id)}</div>
          <div style="display:flex;gap:10px;flex-wrap:wrap;font-size:12px;">
            ${r.job_url ? `<a href="${esc(r.job_url)}" target="_blank" style="color:var(--accent);">Open Job ↗</a>` : ''}
            ${r.hr_email ? `<a href="mailto:${esc(r.hr_email)}" style="color:#4ade80;">${esc(r.hr_email)}</a>` : ''}
          </div>
        </div>`).join('');
        return;
      }

      if (ACTIVE_TAB === 'referrals') {
        const rows = (DATA.referrals || []).filter(r => matchesSearch(r, q));
        if (!rows.length) { el.innerHTML = '<div class="card muted">No referrals found.</div>'; return; }
        el.innerHTML = rows.map(r => `<div class="row-card">
          <div class="row-top">
            <div><strong>${esc(r.person_name)}</strong> @ <strong>${esc(r.company)}</strong></div>
            <span class="pill">${esc(r.role_category || 'Employee')}</span>
          </div>
          <div class="muted">Role: ${esc(r.job_title || '-')} • ${esc(fmtTime(r.created_at))} • User: ${esc(r.user_name || r.user_id)}</div>
          ${r.profile_url ? `<a href="${esc(r.profile_url)}" target="_blank" style="color:var(--accent);font-size:12px;">Profile ↗</a>` : ''}
        </div>`).join('');
        return;
      }

      if (ACTIVE_TAB === 'hr_contacts') {
        const rows = (DATA.hr_contacts || []).filter(r => matchesSearch(r, q));
        if (!rows.length) { el.innerHTML = '<div class="card muted">No HR contacts found.</div>'; return; }
        el.innerHTML = rows.map(r => `<div class="row-card">
          <div class="row-top">
            <div><strong>${esc(r.company)}</strong></div>
            <a href="mailto:${esc(r.hr_email)}" style="color:#4ade80;font-weight:600;font-size:13px;">${esc(r.hr_email)}</a>
          </div>
          <div class="muted">${esc(r.job_title || '-')} • ${esc(fmtTime(r.created_at))} • User: ${esc(r.user_name || r.user_id)}</div>
          ${r.job_url ? `<a href="${esc(r.job_url)}" target="_blank" style="color:var(--accent);font-size:12px;">Job Link ↗</a>` : ''}
        </div>`).join('');
        return;
      }

      if (ACTIVE_TAB === 'outreach') {
        const comps = (DATA.funded_companies || []).filter(r => matchesSearch(r, q));
        const logs = (DATA.fresher_outreach_logs || []).filter(r => matchesSearch(r, q));
        el.innerHTML = `<h3 style="margin:6px 0 10px 0;font-size:15px;">Discovered Startups (${comps.length})</h3>` +
          (comps.length ? comps.map(c => `<div class="row-card">
            <div class="row-top">
              <strong>${esc(c.company_name)}</strong>
              <div><span class="pill">${esc(c.funding_round || 'Startup')} ${esc(c.amount || '')}</span> <span class="pill ok">${esc(c.fit_score || 0)}%</span> <span class="pill warn">${esc(c.status)}</span></div>
            </div>
            <div class="muted">${esc(c.location || '-')} • User: ${esc(c.user_name || c.user_id)} • ${esc(fmtTime(c.created_at))}</div>
          </div>`).join('') : '<div class="card muted">No startups found.</div>') +
          `<h3 style="margin:14px 0 10px 0;font-size:15px;">Startup Outreach Invites (${logs.length})</h3>` +
          (logs.length ? logs.map(l => `<div class="row-card">
            <div class="row-top">
              <div><strong>${esc(l.person_name)}</strong> @ <strong>${esc(l.company_name)}</strong></div>
              <span class="pill">${esc(l.role_tier || '-')}</span>
            </div>
            <div class="muted">${esc(fmtTime(l.created_at))} • User: ${esc(l.user_name || l.user_id)}</div>
            ${l.note_used ? `<div style="font-size:12px;color:#cbd5e1;">${esc(l.note_used)}</div>` : ''}
          </div>`).join('') : '<div class="card muted">No outreach invites found.</div>');
        return;
      }

      if (ACTIVE_TAB === 'runs') {
        const runs = (DATA.runs || []).filter(r => matchesSearch(r, q));
        if (!runs.length) { el.innerHTML = '<div class="card muted">No runs recorded.</div>'; return; }
        el.innerHTML = runs.map(r => `<div class="row-card">
          <div class="row-top">
            <strong style="font-size:13px;">${esc(r.run_id)}</strong>
            <div><span class="pill ${r.status === 'success' ? 'ok' : (r.status === 'error' ? 'warn' : '')}">${esc(r.status || 'unknown')}</span></div>
          </div>
          <div style="font-size:13px;">${esc(r.task || '')}</div>
          <div class="row-top">
            <span class="muted">User: ${esc(r.user_id || 'default')} • ${esc(r.summary || '')}</span>
            <button class="secondary" style="padding:6px 10px;min-height:32px;font-size:12px;" onclick="viewRunLogs('${esc(r.run_id)}')">Inspect Logs</button>
          </div>
        </div>`).join('');
      }
    }

    async function viewRunLogs(runId) {
      document.getElementById('logModalTitle').textContent = 'Run Logs: ' + runId;
      document.getElementById('logModalBody').innerHTML = '<div class="muted">Loading...</div>';
      document.getElementById('logModal').classList.add('open');
      const res = await fetch(withTok(`/api/admin/runs/${encodeURIComponent(runId)}/events`));
      if (!res.ok) {
        document.getElementById('logModalBody').innerHTML = `<div class="muted">Failed to load logs (${res.status})</div>`;
        return;
      }
      const evs = await res.json();
      document.getElementById('logModalBody').innerHTML = evs.map(e => `<div class="log-line">${esc(e.human || JSON.stringify(e))}</div>`).join('') || '<div class="muted">No events.</div>';
    }

    function closeLogModal() {
      document.getElementById('logModal').classList.remove('open');
    }

    async function loadOverview() {
      const sel = document.getElementById('userFilter');
      const curUid = sel.value;
      const url = withTok('/api/admin/overview?limit=250' + (curUid ? '&user_id=' + encodeURIComponent(curUid) : ''));
      const res = await fetch(url);
      if (res.status === 401) { location.href = '/login?next=' + encodeURIComponent(location.pathname); return; }
      if (!res.ok) {
        document.getElementById('tabContent').innerHTML = `<div class="card" style="color:#fca5a5;">Access error (${res.status}): ${esc(await res.text())}</div>`;
        return;
      }
      DATA = await res.json();
      const prev = sel.value;
      sel.innerHTML = '<option value="">All Users (' + (DATA.users || []).length + ')</option>' +
        (DATA.users || []).map(u => `<option value="${esc(u.id)}">${esc(u.name)} (${esc(u.email)})</option>`).join('');
      sel.value = prev;

      const t = DATA.totals || {};
      document.getElementById('kpiStrip').innerHTML = [
        ['Users', t.users || 0],
        ['Applied', t.applications || 0],
        ['Referrals', t.referrals || 0],
        ['HR Emails', t.hr_contacts || 0],
        ['Startups', t.funded_companies || 0],
        ['Invites', t.fresher_outreach_logs || 0]
      ].map(([lbl, num]) => `<div class="kpi"><div class="num">${num}</div><div class="lbl">${lbl}</div></div>`).join('');
      renderActiveTab();
    }

    loadOverview();
  </script>
</body>
</html>
"""


class RunRequest(BaseModel):
    task: str
    provider: Optional[str] = None
    model: Optional[str] = None
    mode: Optional[str] = None


class AnswerRequest(BaseModel):
    answer: str


class JobStartRequest(BaseModel):
    full_day: bool = True


class AuthRequest(BaseModel):
    email: str
    password: str
    name: str = ""


class BrowserStartRequest(BaseModel):
    platform: str = "both"


class BrowserTabRequest(BaseModel):
    platform: str = "linkedin"


class BrowserClickRequest(BaseModel):
    x: int
    y: int


class BrowserTypeRequest(BaseModel):
    text: str


class BrowserKeyRequest(BaseModel):
    key: str = "Enter"


class UserWorkspace:
    """Isolated per-user live agent/job-hunter state, browser session, and WebSocket room."""

    def __init__(self, user_id: str, parent: "DashboardState"):
        self.user_id = user_id
        self.parent = parent
        self.active_safety: Optional[SafetyController] = None
        self.active_thread: Optional[threading.Thread] = None
        self.active_run_id: Optional[str] = None
        self.clients: set[WebSocket] = set()
        self.pending_question: Optional[str] = None
        self.answer_event = threading.Event()
        self.answer_value: str = ""
        self.recent_events: list[dict[str, Any]] = []
        self.status_label: str = "Idle"
        self.latest_screenshot: Optional[str] = None
        self.latest_browser_url: Optional[str] = None
        self.active_vnc_port: Optional[int] = None
        self.profile_dir = (
            Path("data/browser_profile")
            if user_id == "default"
            else (Path("data/browser_profiles") / user_id)
        )
        self.job_hunter = FullDayJobHunter(
            base_config=parent.base_config,
            tracker=parent.job_tracker,
            on_event=self.broadcast,
            ask_user_callback=self.ask_user,
            user_id=user_id,
            profile_dir=self.profile_dir,
        )
        self.fresher_runner = FresherOutreachRunner(
            base_config=parent.base_config,
            tracker=parent.job_tracker,
            on_event=self.broadcast,
            ask_user_callback=self.ask_user,
            user_id=user_id,
            profile_dir=self.profile_dir,
        )
        self.remote_login = RemoteBrowserLoginSession(self.profile_dir)

    def ask_user(self, question: str) -> str:
        self.pending_question = question
        self.answer_value = ""
        self.answer_event.clear()
        self.broadcast({"type": "ask_user", "step": 0, "question": question})
        while not self.answer_event.wait(timeout=0.25):
            if self.active_safety and self.active_safety.stop_event.is_set():
                self.pending_question = None
                return "[User stopped the run]"
            if self.job_hunter._stop_event.is_set() or self.fresher_runner._stop_event.is_set():
                self.pending_question = None
                return "[User stopped the run]"
        self.pending_question = None
        return self.answer_value

    def broadcast(self, event: dict[str, Any]) -> None:
        if self.active_run_id and "run_id" not in event:
            event["run_id"] = self.active_run_id
        if "human" not in event:
            event["human"] = format_event_human(event)

        etype = event.get("type")
        if etype == "live_vnc":
            vp = event.get("vnc_port")
            self.active_vnc_port = int(vp) if vp else None
            return
        if etype == "live_frame":
            if event.get("screenshot") and event.get("run_id"):
                self.latest_screenshot = f"/api/runs/{event['run_id']}/{event['screenshot']}"
            if event.get("url"):
                self.latest_browser_url = str(event["url"])
        elif etype == "run_started":
            self.recent_events = [event]
            self.status_label = f"Running ({event.get('model', '')})"
            self.latest_screenshot = None
            self.latest_browser_url = None
            self.active_vnc_port = None
        elif etype == "hunter_cycle_started":
            if event.get("run_id"):
                self.active_run_id = str(event["run_id"])
            self.latest_screenshot = None
            self.latest_browser_url = None
            self.status_label = f"Job Hunter Cycle #{event.get('cycle', 1)}"
            self.recent_events.append(event)
            if len(self.recent_events) > 250:
                self.recent_events = self.recent_events[-250:]
        else:
            self.recent_events.append(event)
            if len(self.recent_events) > 250:
                self.recent_events = self.recent_events[-250:]
            if etype == "observation":
                self.status_label = f"Step {event.get('step', 0)}"
                if event.get("screenshot") and event.get("run_id"):
                    self.latest_screenshot = f"/api/runs/{event['run_id']}/{event['screenshot']}"
                if event.get("url"):
                    self.latest_browser_url = str(event["url"])
            elif etype == "ask_user":
                self.status_label = "Waiting for input"
            elif etype == "stopped":
                self.status_label = "Stopped"
                self.active_vnc_port = None
            elif etype == "run_finished":
                self.status_label = str(event.get("status") or "Done")
                self.active_vnc_port = None

        loop = self.parent.loop
        if loop is None:
            return
        payload = json.dumps(event, default=str)
        for ws in list(self.clients):
            asyncio.run_coroutine_threadsafe(ws.send_text(payload), loop)


class DashboardState:
    def __init__(self, base_config: AppConfig, pairing_token: Optional[str] = None):
        self.base_config = base_config
        self.pairing_token = pairing_token or secrets.token_urlsafe(16)
        self.lan_ip = get_lan_ip()
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.job_tracker = JobTrackerDB()
        self._lock = threading.Lock()
        self.workspaces: dict[str, UserWorkspace] = {}
        self.default_workspace = self.for_user("default")

    def for_user(self, user_id: str = "default") -> UserWorkspace:
        uid = (user_id or "default").strip() or "default"
        with self._lock:
            ws = self.workspaces.get(uid)
            if ws is None:
                ws = UserWorkspace(uid, self)
                self.workspaces[uid] = ws
            return ws

    # Compatibility delegates for existing single-user tests / callers
    @property
    def job_hunter(self) -> FullDayJobHunter:
        return self.default_workspace.job_hunter

    @property
    def clients(self) -> set[WebSocket]:
        return self.default_workspace.clients

    @property
    def pending_question(self) -> Optional[str]:
        return self.default_workspace.pending_question

    @pending_question.setter
    def pending_question(self, value: Optional[str]) -> None:
        self.default_workspace.pending_question = value

    @property
    def answer_event(self) -> threading.Event:
        return self.default_workspace.answer_event

    @property
    def answer_value(self) -> str:
        return self.default_workspace.answer_value

    @answer_value.setter
    def answer_value(self, value: str) -> None:
        self.default_workspace.answer_value = value

    @property
    def recent_events(self) -> list[dict[str, Any]]:
        return self.default_workspace.recent_events

    @property
    def status_label(self) -> str:
        return self.default_workspace.status_label

    @property
    def active_run_id(self) -> Optional[str]:
        return self.default_workspace.active_run_id

    @active_run_id.setter
    def active_run_id(self, value: Optional[str]) -> None:
        self.default_workspace.active_run_id = value

    @property
    def latest_screenshot(self) -> Optional[str]:
        return self.default_workspace.latest_screenshot

    def ask_user(self, question: str) -> str:
        return self.default_workspace.ask_user(question)

    def broadcast(self, event: dict[str, Any]) -> None:
        self.default_workspace.broadcast(event)

    @property
    def mobile_url(self) -> str:
        pub = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
        if pub:
            return f"{pub}/mobile?token={self.pairing_token}"
        return f"http://{self.lan_ip}:{self.base_config.ui.web_port}/mobile?token={self.pairing_token}"


def _is_loopback_host(host: Optional[str]) -> bool:
    return host in {"127.0.0.1", "::1", "localhost", "testclient"}


def _multi_user_required() -> bool:
    return os.getenv("MULTI_USER_REQUIRED", "").strip().lower() in {"1", "true", "yes"}


def _is_admin_user(uid: str, user: Optional[dict[str, Any]]) -> bool:
    raw_admins = os.getenv("ADMIN_EMAILS", "").strip()
    allowed = (
        {e.strip().lower() for e in raw_admins.split(",") if e.strip()}
        if raw_admins
        else {"annamalaideveloper@gmail.com", "annamalaieswarancse@gmail.com"}
    )
    if user is not None:
        return (user.get("email") or "").strip().lower() in allowed
    return uid == "default" and not _multi_user_required()


def _require_admin(request: Request, state: DashboardState) -> tuple[str, Optional[dict[str, Any]]]:
    uid, user = _resolve_user_context(request, state)
    if not _is_admin_user(uid, user):
        raise HTTPException(status_code=403, detail="Admin access required")
    return uid, user


def _verify_http_auth(request: Request, state: DashboardState) -> None:
    session_tok = (
        request.cookies.get("agent_session")
        or (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
    )
    if session_tok and state.job_tracker.get_user_by_session(session_tok):
        return

    client_host = request.client.host if request.client else None
    if _is_loopback_host(client_host) and not _multi_user_required():
        return
    token = (
        request.query_params.get("token")
        or request.headers.get("x-agent-token")
        or request.cookies.get("agent_token")
        or ""
    )
    if token and secrets.compare_digest(token, state.pairing_token):
        return
    raise HTTPException(status_code=401, detail="Authentication required. Sign in or scan the QR code.")


def _resolve_user_context(request: Request, state: DashboardState) -> tuple[str, Optional[dict[str, Any]]]:
    """Authenticate request and return `(user_id, user_dict_or_None)`."""
    session_tok = (
        request.cookies.get("agent_session")
        or (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
    )
    if session_tok:
        user = state.job_tracker.get_user_by_session(session_tok)
        if user:
            return str(user["id"]), user

    _verify_http_auth(request, state)
    return "default", None


def _resolve_ws_user_id(ws_conn: WebSocket, state: DashboardState) -> Optional[str]:
    """Authenticate a WebSocket connection via session cookie or pairing token."""
    session_tok = ws_conn.cookies.get("agent_session") or ""
    user = state.job_tracker.get_user_by_session(session_tok) if session_tok else None
    if user:
        return str(user["id"])
    client_host = ws_conn.client.host if ws_conn.client else None
    if not _is_loopback_host(client_host) or _multi_user_required():
        token = ws_conn.query_params.get("token") or ws_conn.cookies.get("agent_token") or ""
        if not token or not secrets.compare_digest(token, state.pairing_token):
            return None
    return "default"


def create_app(config: Optional[AppConfig] = None) -> FastAPI:
    cfg = config or load_config()
    state = DashboardState(cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        state.loop = asyncio.get_running_loop()
        yield

    app = FastAPI(title="Autonomous Desktop Agent", lifespan=lifespan)
    app.state.dashboard = state

    @app.get("/login", response_class=HTMLResponse)
    async def login_page() -> str:
        return _LOGIN_HTML

    @app.post("/api/auth/register")
    async def api_auth_register(req: AuthRequest) -> JSONResponse:
        try:
            user = state.job_tracker.create_user(req.email, req.password, req.name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        token = state.job_tracker.create_session(user["id"])
        resp = JSONResponse({"ok": True, "user": user, "token": token})
        resp.set_cookie("agent_session", token, httponly=True, samesite="lax", max_age=30 * 86400)
        return resp

    @app.post("/api/auth/login")
    async def api_auth_login(req: AuthRequest) -> JSONResponse:
        user = state.job_tracker.authenticate_user(req.email, req.password)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid email or password.")
        token = state.job_tracker.create_session(user["id"])
        resp = JSONResponse({"ok": True, "user": user, "token": token})
        resp.set_cookie("agent_session", token, httponly=True, samesite="lax", max_age=30 * 86400)
        return resp

    @app.post("/api/auth/logout")
    async def api_auth_logout(request: Request) -> JSONResponse:
        session_tok = request.cookies.get("agent_session") or ""
        state.job_tracker.delete_session(session_tok)
        resp = JSONResponse({"ok": True})
        resp.delete_cookie("agent_session")
        return resp

    @app.get("/api/auth/me")
    async def api_auth_me(request: Request) -> dict[str, Any]:
        uid, user = _resolve_user_context(request, state)
        return {
            "user_id": uid,
            "user": user,
            "multi_user_required": _multi_user_required(),
            "is_admin": _is_admin_user(uid, user),
        }

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> Response:
        try:
            uid, user = _resolve_user_context(request, state)
        except HTTPException:
            return RedirectResponse(url="/login", status_code=302)
        mobile_url = state.mobile_url
        qr_svg = build_qr_svg(mobile_url)
        is_admin = _is_admin_user(uid, user)
        page = _DESKTOP_HTML.replace("__DEFAULT_MODEL__", cfg.llm.model)
        page = page.replace("__PAIR_TOKEN__", state.pairing_token)
        page = page.replace("__MOBILE_URL__", mobile_url)
        page = page.replace("__QR_SVG__", qr_svg)
        page = page.replace("__USER_BADGE__", user["email"] if user else "Local Mode")
        page = page.replace("__AUTH_LINK_TEXT__", "Switch User" if user else "Sign In / Sign Up")
        page = page.replace("__LOGOUT_DISPLAY__", "inline-block" if user else "none")
        page = page.replace("__ADMIN_DISPLAY__", "inline-block" if is_admin else "none")
        page = page.replace(f'<option value="{cfg.llm.provider}">', f'<option value="{cfg.llm.provider}" selected>')
        return HTMLResponse(content=page)

    @app.get("/mobile", response_class=HTMLResponse)
    async def mobile_index(request: Request) -> Response:
        try:
            uid, user = _resolve_user_context(request, state)
        except HTTPException:
            return RedirectResponse(url="/login", status_code=302)
        is_admin = _is_admin_user(uid, user)
        page = _MOBILE_HTML.replace("__PAIR_TOKEN__", state.pairing_token)
        page = page.replace("__ADMIN_DISPLAY__", "inline-block" if is_admin else "none")
        resp = HTMLResponse(content=page)
        resp.set_cookie("agent_token", state.pairing_token, httponly=False, samesite="lax")
        return resp

    @app.get("/admin", response_class=HTMLResponse)
    async def admin_page(request: Request) -> Response:
        try:
            uid, user = _resolve_user_context(request, state)
        except HTTPException:
            return RedirectResponse(url="/login?next=/admin", status_code=302)
        if not _is_admin_user(uid, user):
            raise HTTPException(status_code=403, detail="Admin access required")
        admin_label = str(user.get("email")) if user else "Local Admin"
        return HTMLResponse(content=_ADMIN_HTML.replace("__ADMIN_EMAIL__", admin_label))

    @app.get("/api/admin/overview")
    async def api_admin_overview(
        request: Request,
        user_id: Optional[str] = None,
        limit: int = 250,
    ) -> dict[str, Any]:
        _require_admin(request, state)
        overview = state.job_tracker.get_admin_overview(user_id=user_id, limit=limit)
        for u in overview.get("users", []):
            ws_u = state.workspaces.get(str(u["id"]))
            u["live_status"] = ws_u.status_label if ws_u else "Idle"
            u["live_running"] = bool(
                ws_u
                and (
                    ws_u.job_hunter.is_running
                    or ws_u.fresher_runner.running
                    or (ws_u.active_thread and ws_u.active_thread.is_alive())
                )
            )
        overview["runs"] = list_runs(cfg.logging.runs_dir, user_id=(user_id or "").strip() or None)[:limit]
        return overview

    def _load_formatted_run_events(runs_dir: str | Path, run_id: str, owner_uid: Optional[str] = None) -> list[dict[str, Any]]:
        root = Path(runs_dir).resolve()
        run_dir = (root / run_id).resolve()
        if run_dir == root or run_dir.parent != root or not run_dir.is_dir():
            raise HTTPException(status_code=404, detail="Run not found")
        if owner_uid is not None and get_run_owner(run_dir) != owner_uid:
            raise HTTPException(status_code=404, detail="Run not found")
        events = load_run_events(run_dir)
        for ev in events:
            if not ev.get("human"):
                ev["human"] = format_event_human(ev)
        return events


    @app.get("/api/admin/runs/{run_id}/events")
    async def api_admin_run_events(run_id: str, request: Request) -> list[dict[str, Any]]:
        _require_admin(request, state)
        return _load_formatted_run_events(cfg.logging.runs_dir, run_id)

    @app.get("/api/admin/export.csv")
    async def api_admin_export_csv(
        request: Request,
        table: str = "applications",
        user_id: Optional[str] = None,
    ) -> PlainTextResponse:
        _require_admin(request, state)
        csv_body = state.job_tracker.export_admin_csv(table=table, user_id=user_id)
        safe_tbl = re.sub(r"[^a-z0-9_]", "", (table or "applications").lower()) or "applications"
        return PlainTextResponse(
            content=csv_body,
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename=admin_{safe_tbl}.csv"},
        )

    @app.get("/browser", response_class=HTMLResponse)
    async def browser_page(request: Request) -> Response:
        try:
            _resolve_user_context(request, state)
        except HTTPException:
            return RedirectResponse(url="/login", status_code=302)
        return HTMLResponse(content=_BROWSER_HTML)

    @app.get("/novnc/{asset_path:path}")
    async def novnc_asset(asset_path: str) -> FileResponse:
        root = Path("/usr/share/novnc").resolve()
        target = (root / asset_path).resolve()
        if not root.exists() or not str(target).startswith(str(root)) or not target.is_file():
            raise HTTPException(status_code=404, detail="noVNC asset not found")
        suffix = target.suffix.lower()
        media_type = {
            ".js": "application/javascript",
            ".mjs": "application/javascript",
            ".css": "text/css",
            ".html": "text/html",
            ".svg": "image/svg+xml",
            ".png": "image/png",
        }.get(suffix)
        return FileResponse(target, media_type=media_type)

    @app.get("/api/qr")
    async def api_qr(request: Request) -> dict[str, Any]:
        _resolve_user_context(request, state)
        return {
            "url": state.mobile_url,
            "lan_ip": state.lan_ip,
            "port": cfg.ui.web_port,
            "svg": build_qr_svg(state.mobile_url),
        }

    @app.get("/api/runs")
    async def api_list_runs(request: Request) -> list[dict[str, Any]]:
        uid, _ = _resolve_user_context(request, state)
        return list_runs(cfg.logging.runs_dir, user_id=uid)

    @app.get("/api/runs/{run_id}/events")
    async def api_run_events(run_id: str, request: Request) -> list[dict[str, Any]]:
        uid, _ = _resolve_user_context(request, state)
        return _load_formatted_run_events(cfg.logging.runs_dir, run_id, owner_uid=uid)

    @app.get("/api/runs/{run_id}/screenshots/{filename}")
    async def api_screenshot(run_id: str, filename: str, request: Request) -> FileResponse:
        uid, _ = _resolve_user_context(request, state)
        run_dir = Path(cfg.logging.runs_dir) / run_id
        if not run_dir.exists() or get_run_owner(run_dir) != uid:
            raise HTTPException(status_code=404, detail="Run not found")
        file_path = (run_dir / "screenshots" / filename).resolve()
        root_path = (run_dir / "screenshots").resolve()
        if not str(file_path).startswith(str(root_path)) or not file_path.exists():
            raise HTTPException(status_code=404, detail="Screenshot not found")
        return FileResponse(file_path, headers={"Cache-Control": "no-store"})

    @app.post("/api/run")
    async def api_start_run(req: RunRequest, request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        if ws.active_thread and ws.active_thread.is_alive():
            raise HTTPException(status_code=409, detail="An agent task is already running.")

        run_cfg = cfg.model_copy(deep=True)
        if req.provider:
            run_cfg.llm.provider = req.provider  # type: ignore[assignment]
        if req.model:
            run_cfg.llm.model = req.model
        if req.mode:
            run_cfg.agent.mode = req.mode  # type: ignore[assignment]

        safety = SafetyController(agent_cfg=run_cfg.agent, safety_cfg=run_cfg.safety)
        ws.active_safety = safety

        def _worker() -> None:
            def _on_event(ev: dict[str, Any]) -> None:
                if ev.get("type") == "run_finished" and ev.get("run_dir"):
                    ws.active_run_id = Path(ev["run_dir"]).name
                ws.broadcast(ev)

            try:
                from desktop_agent.core.loop import DesktopAgentRunner
                from desktop_agent.llm.factory import create_llm_client
                from desktop_agent.logging_utils import RunRecorder

                llm = create_llm_client(run_cfg)
                planner_llm = llm
                if getattr(run_cfg.agent, "planner_model", None):
                    p_cfg = run_cfg.model_copy(deep=True)
                    p_cfg.llm.model = str(run_cfg.agent.planner_model)
                    planner_llm = create_llm_client(p_cfg)
                recorder = RunRecorder.create(
                    runs_root=run_cfg.logging.runs_dir,
                    task=req.task,
                    save_screenshots=run_cfg.logging.save_screenshots,
                    user_id=uid,
                )
                ws.active_run_id = recorder.run_dir.name
                runner = DesktopAgentRunner(
                    config=run_cfg,
                    llm=llm,
                    planner_llm=planner_llm if getattr(run_cfg.agent, "deep_reasoning", True) else None,
                    safety=safety,
                    recorder=recorder,
                    on_event=_on_event,
                    ask_user_callback=ws.ask_user,
                    job_tracker=state.job_tracker,
                )
                runner.run(req.task)
            except Exception as exc:
                ws.broadcast({"type": "stopped", "step": 0, "reason": str(exc)})

        t = threading.Thread(target=_worker, daemon=True, name=f"web-agent-{uid}")
        ws.active_thread = t
        t.start()
        return {"ok": True, "status": "started"}

    @app.post("/api/stop")
    async def api_stop(request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        if ws.active_safety:
            ws.active_safety.trigger_stop("Stopped from dashboard")
        if ws.job_hunter.is_running:
            ws.job_hunter.stop()
        ws.answer_event.set()
        return {"ok": True}

    @app.get("/api/jobs/profile")
    async def api_get_job_profile(request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        return state.job_tracker.get_user_profile(user_id=uid).model_dump()

    @app.post("/api/jobs/profile")
    async def api_save_job_profile(profile: JobProfile, request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        existing = state.job_tracker.get_user_profile(user_id=uid)
        if profile.resume_path:
            from desktop_agent.jobs.resume import clean_resume_path

            profile.resume_path = str(clean_resume_path(profile.resume_path))
        if profile.resume_path and (profile.resume_path != existing.resume_path or not profile.resume_text):
            extracted = extract_resume_text(profile.resume_path)
            if extracted:
                profile.resume_text = extracted
        elif not profile.resume_text and existing.resume_text:
            profile.resume_text = existing.resume_text
        if not profile.current_company and profile.resume_text:
            detected_co = extract_current_company_from_resume(profile.resume_text)
            if detected_co:
                profile.current_company = detected_co
        state.job_tracker.save_user_profile(profile, user_id=uid)
        return {"ok": True, "profile": profile.model_dump()}

    @app.post("/api/jobs/resume")
    async def api_upload_resume(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        resumes_dir = Path("data/resumes") if uid == "default" else (Path("data/resumes") / uid)
        resumes_dir.mkdir(parents=True, exist_ok=True)
        safe_name = Path(file.filename or "resume.pdf").name
        dest = (resumes_dir / safe_name).resolve()
        dest.write_bytes(await file.read())
        profile = state.job_tracker.get_user_profile(user_id=uid)
        profile.resume_path = str(dest)
        profile.resume_text = extract_resume_text(dest)
        if not profile.current_company and profile.resume_text:
            detected_co = extract_current_company_from_resume(profile.resume_text)
            if detected_co:
                profile.current_company = detected_co
        state.job_tracker.save_user_profile(profile, user_id=uid)
        return {"ok": True, "resume_path": profile.resume_path, "chars": len(profile.resume_text), "current_company": profile.current_company}

    @app.get("/api/jobs/tracker")
    async def api_job_tracker(request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        return {
            "stats": state.job_tracker.get_summary_stats(user_id=uid),
            "applications": state.job_tracker.list_applications(user_id=uid),
            "referrals": state.job_tracker.list_referrals(user_id=uid),
            "hr_contacts": state.job_tracker.list_hr_contacts(user_id=uid),
            "hunter": ws.job_hunter.status_dict(),
        }

    @app.get("/api/jobs/export.csv")
    async def api_jobs_csv(request: Request) -> PlainTextResponse:
        uid, _ = _resolve_user_context(request, state)
        return PlainTextResponse(
            content=state.job_tracker.export_csv(user_id=uid),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=applied_jobs_referrals.csv"},
        )

    @app.post("/api/jobs/start")
    async def api_jobs_start(req: JobStartRequest, request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        if ws.active_thread and ws.active_thread.is_alive():
            raise HTTPException(status_code=409, detail="Another desktop task is currently running.")
        if ws.job_hunter.is_running:
            raise HTTPException(status_code=409, detail="Job Hunter is already running.")
        if ws.fresher_runner.running:
            raise HTTPException(status_code=409, detail="Fresher Startup Outreach is already running.")
        if ws.remote_login.active:
            ws.remote_login.stop()
        profile = state.job_tracker.get_user_profile(user_id=uid)
        if profile.resume_path and not profile.resume_text:
            profile.resume_text = extract_resume_text(profile.resume_path)
            state.job_tracker.save_user_profile(profile, user_id=uid)
        ws.job_hunter.start(profile, full_day=req.full_day)
        return {"ok": True, "hunter": ws.job_hunter.status_dict()}

    @app.post("/api/jobs/stop")
    async def api_jobs_stop(request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        ws.job_hunter.stop()
        ws.answer_event.set()
        return {"ok": True}

    @app.post("/api/jobs/browser/start")
    async def api_remote_browser_start(req: BrowserStartRequest, request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        if ws.job_hunter.is_running:
            raise HTTPException(
                status_code=409,
                detail="Job Hunter is currently running in this browser profile. Stop Job Hunter first.",
            )
        if ws.fresher_runner.running:
            raise HTTPException(
                status_code=409,
                detail="Fresher Startup Outreach is currently running in this browser profile. Stop it first.",
            )
        ws.remote_login.start(req.platform)
        return {"ok": True, "platform": req.platform}

    @app.get("/api/jobs/browser/status")
    async def api_remote_browser_status(request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        st = ws.remote_login.status_dict()
        if not st.get("vnc_ready") and ws.active_vnc_port:
            st["active"] = True
            st["mode"] = "vnc"
            st["vnc_ready"] = True
            st["automation_live"] = True
            st["current_url"] = ws.latest_browser_url or st.get("current_url", "")
        else:
            st["automation_live"] = False
        return st

    @app.post("/api/jobs/browser/tab")
    async def api_remote_browser_tab(req: BrowserTabRequest, request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        state.for_user(uid).remote_login.switch_tab(req.platform)
        return {"ok": True, "platform": req.platform}

    @app.get("/api/jobs/browser/frame")
    async def api_remote_browser_frame(request: Request) -> Response:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        headers: dict[str, str] = {"Cache-Control": "no-store"}
        if ws.remote_login.current_url:
            headers["X-Browser-URL"] = ws.remote_login.current_url
        if ws.remote_login.last_error:
            headers["X-Browser-Error"] = ws.remote_login.last_error[:240]
        frame = ws.remote_login.latest_frame
        if not frame:
            return Response(status_code=204, headers=headers)
        return Response(
            content=frame,
            media_type="image/jpeg",
            headers=headers,
        )

    @app.post("/api/jobs/browser/click")
    async def api_remote_browser_click(req: BrowserClickRequest, request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        state.for_user(uid).remote_login.send_click(req.x, req.y)
        return {"ok": True}

    @app.post("/api/jobs/browser/type")
    async def api_remote_browser_type(req: BrowserTypeRequest, request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        state.for_user(uid).remote_login.send_text(req.text)
        return {"ok": True}

    @app.post("/api/jobs/browser/key")
    async def api_remote_browser_key(req: BrowserKeyRequest, request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        state.for_user(uid).remote_login.send_key(req.key)
        return {"ok": True}

    @app.post("/api/jobs/browser/stop")
    async def api_remote_browser_stop(request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        state.for_user(uid).remote_login.stop()
        return {"ok": True}

    @app.get("/api/fresher/config")
    async def api_fresher_get_config(request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        return state.job_tracker.get_fresher_config(uid).model_dump()

    @app.post("/api/fresher/config")
    async def api_fresher_save_config(fcfg: FresherOutreachConfig, request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        state.job_tracker.save_fresher_config(uid, fcfg)
        return {"ok": True, "config": fcfg.model_dump()}

    @app.post("/api/fresher/discover")
    async def api_fresher_discover(request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        body: dict[str, Any] = {}
        try:
            body = await request.json()
        except Exception:
            body = {}
        companies = await asyncio.to_thread(
            ws.fresher_runner.discover_only,
            body.get("provider"),
            body.get("model"),
        )
        return {
            "ok": True,
            "stats": state.job_tracker.get_fresher_summary_stats(user_id=uid),
            "companies": companies,
            "outreach_logs": state.job_tracker.list_fresher_outreach_logs(limit=200, user_id=uid),
            "running": ws.fresher_runner.running,
        }

    @app.get("/api/fresher/tracker")
    async def api_fresher_tracker(request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        return {
            "stats": state.job_tracker.get_fresher_summary_stats(user_id=uid),
            "companies": state.job_tracker.list_funded_companies(limit=150, user_id=uid),
            "outreach_logs": state.job_tracker.list_fresher_outreach_logs(limit=200, user_id=uid),
            "running": ws.fresher_runner.running,
        }

    @app.post("/api/fresher/companies/{company_id}/approve")
    async def api_fresher_approve_company(company_id: int, request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        body = await request.json()
        ok = state.job_tracker.set_funded_company_approved(
            company_id=company_id,
            approved=bool(body.get("approved", True)),
            user_id=uid,
        )
        return {"ok": ok}

    @app.post("/api/fresher/companies/manual")
    async def api_fresher_add_manual(request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        body = await request.json()
        cname = str(body.get("company_name") or "").strip()
        if not cname:
            raise HTTPException(status_code=400, detail="company_name is required")
        cid = state.job_tracker.upsert_funded_company(
            company_name=cname,
            user_id=uid,
            linkedin_url=str(body.get("linkedin_url") or "").strip(),
            funding_round=str(body.get("funding_round") or "Manual Add").strip(),
            fit_score=100,
            approved=True,
            status="discovered",
        )
        return {"ok": True, "id": cid}

    @app.post("/api/fresher/start")
    async def api_fresher_start(request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        if ws.active_thread and ws.active_thread.is_alive():
            raise HTTPException(status_code=409, detail="Another desktop task is currently running.")
        if ws.job_hunter.is_running:
            raise HTTPException(status_code=409, detail="Job Hunter is currently running.")
        if ws.fresher_runner.running:
            raise HTTPException(status_code=409, detail="Fresher Startup Outreach is already running.")
        if ws.remote_login.active:
            ws.remote_login.stop()
        body: dict[str, Any] = {}
        try:
            body = await request.json()
        except Exception:
            body = {}
        run_id = ws.fresher_runner.start(provider=body.get("provider"), model=body.get("model"))
        return {"ok": True, "run_id": run_id}

    @app.post("/api/fresher/stop")
    async def api_fresher_stop(request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        ws.fresher_runner.stop()
        ws.answer_event.set()
        return {"ok": True}

    @app.get("/api/fresher/export.csv")
    async def api_fresher_csv(request: Request) -> PlainTextResponse:
        uid, _ = _resolve_user_context(request, state)
        return PlainTextResponse(
            content=state.job_tracker.export_fresher_csv(user_id=uid),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=fresher_funded_outreach.csv"},
        )

    @app.post("/api/answer")
    async def api_answer(req: AnswerRequest, request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        ws.answer_value = req.answer
        ws.answer_event.set()
        ws.broadcast({"type": "user_answered", "step": 0, "answer": req.answer})
        return {"ok": True}

    @app.post("/api/pause")
    async def api_pause(request: Request) -> dict[str, Any]:
        uid, _ = _resolve_user_context(request, state)
        ws = state.for_user(uid)
        paused = False
        if ws.active_safety:
            paused = ws.active_safety.toggle_pause()
        return {"ok": True, "paused": paused}

    @app.websocket("/ws/browser")
    async def websocket_browser_vnc(ws_conn: WebSocket) -> None:
        uid = _resolve_ws_user_id(ws_conn, state)
        if uid is None:
            await ws_conn.close(code=1008)
            return
        room = state.for_user(uid)

        port: Optional[int] = None
        for _ in range(40):
            port = room.remote_login.vnc_port or room.active_vnc_port
            if port:
                break
            await asyncio.sleep(0.25)
        if not port:
            await ws_conn.close(code=1011)
            return

        req_protos = [
            p.strip().lower()
            for p in (ws_conn.headers.get("sec-websocket-protocol") or "").split(",")
            if p.strip()
        ]
        await ws_conn.accept(subprotocol="binary" if "binary" in req_protos else None)

        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except Exception:
            await ws_conn.close(code=1011)
            return

        async def ws_to_tcp() -> None:
            try:
                while True:
                    data = await ws_conn.receive_bytes()
                    writer.write(data)
                    await writer.drain()
            except Exception:
                pass

        async def tcp_to_ws() -> None:
            try:
                while True:
                    chunk = await reader.read(65536)
                    if not chunk:
                        break
                    await ws_conn.send_bytes(chunk)
            except Exception:
                pass

        t1 = asyncio.create_task(ws_to_tcp())
        t2 = asyncio.create_task(tcp_to_ws())
        try:
            await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            t1.cancel()
            t2.cancel()
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            try:
                await ws_conn.close()
            except Exception:
                pass

    @app.websocket("/ws")
    async def websocket_endpoint(ws_conn: WebSocket) -> None:
        uid = _resolve_ws_user_id(ws_conn, state)
        if uid is None:
            await ws_conn.close(code=1008)
            return

        room = state.for_user(uid)
        await ws_conn.accept()
        room.clients.add(ws_conn)
        try:
            await ws_conn.send_text(
                json.dumps(
                    {
                        "type": "sync",
                        "status": room.status_label,
                        "run_id": room.active_run_id,
                        "pending_question": room.pending_question,
                        "latest_screenshot": room.latest_screenshot,
                        "latest_browser_url": room.latest_browser_url,
                        "events": room.recent_events[-100:],
                    },
                    default=str,
                )
            )
            while True:
                await ws_conn.receive_text()
        except WebSocketDisconnect:
            room.clients.discard(ws_conn)

    return app
