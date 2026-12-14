"""Prompt builder for autonomous LinkedIn & Naukri job applications + referral outreach."""

from __future__ import annotations

from urllib.parse import quote_plus

from desktop_agent.jobs.tracker import JobProfile


def build_job_hunt_task(profile: JobProfile, already_applied_companies: list[str] | None = None) -> str:
    """Build a detailed, resume-grounded task prompt for one Job Hunter cycle."""
    kw_encoded = quote_plus(profile.keywords)
    loc_encoded = quote_plus(profile.locations or "India")
    tpr_seconds = max(3600, int(profile.posted_within_hours) * 3600)
    linkedin_url = (
        f"https://www.linkedin.com/jobs/search/?keywords={kw_encoded}"
        f"&location={loc_encoded}&f_AL=true&f_TPR=r{tpr_seconds}&sortBy=DD"
    )
    naukri_slug = "-".join(w.strip().lower().replace("#", "sharp").replace(".", "") for w in profile.keywords.split(",") if w.strip())[:60] or "software-developer"
    naukri_url = f"https://www.naukri.com/{naukri_slug}-jobs?jobAge=1"

    platforms_str = ", ".join(p.upper() for p in profile.platforms) or "LINKEDIN"
    resume_excerpt = (profile.resume_text or "").strip()[:3500]
    targets_str = ", ".join(profile.referral_targets) or "HR / Recruiter, Founder / CEO, Same Role Employee"
    skip_note = (
        "Recently applied companies/titles already in tracker (still verify via `check_already_applied`): "
        + ", ".join(already_applied_companies[:25])
        if already_applied_companies
        else "No previous applications recorded yet."
    )

    referral_section = ""
    if profile.enable_referrals:
        referral_section = f"""
REFERRAL OUTREACH AFTER EACH APPLICATION:
- Right after submitting a job application at a company, open that company's LinkedIn page -> `People` tab.
- Search and send up to {profile.referrals_per_company} personalized referral/connection requests targeting: {targets_str}.
- Use this message template (customize {{name}}, {{company}}, {{job_title}}):
  "{profile.referral_message_template}"
- For EACH referral/connection request actually sent, immediately call `record_referral_sent(company, person_name, role_category, job_title, profile_url, status="sent")`.
"""

    return f"""AUTONOMOUS JOB HUNTER CYCLE ({platforms_str})

CANDIDATE PROFILE:
- Experience: {profile.experience_years} years
- Skills / Target Keywords: {profile.keywords}
- Expected CTC: {profile.expected_ctc}
- Current CTC: {profile.current_ctc or 'Ask user if required'}
- Notice Period: {profile.notice_period_days} days
- Preferred Location(s): {profile.locations}
- Resume file path for uploads: {profile.resume_path or 'Not uploaded — ask user via ask_user if file upload is needed'}

RESUME CONTENT (use this to answer screening questions accurately — NEVER invent experience you don't have):
\"\"\"
{resume_excerpt or '(No resume text extracted yet — use candidate profile above and ask_user if details are missing.)'}
\"\"\"

{skip_note}

TARGET PLATFORMS & SEARCH URLS:
{"- LinkedIn (Easy Apply ONLY, posted within " + str(profile.posted_within_hours) + "h): " + linkedin_url if "linkedin" in [p.lower() for p in profile.platforms] else ""}
{"- Naukri (Posted within 1 day, direct apply only): " + naukri_url if "naukri" in [p.lower() for p in profile.platforms] else ""}

STRICT EXECUTION RULES:
1. Open the target platform URL in Chrome (`Start-Process` or `Ctrl+L` -> URL -> Enter).
2. If LinkedIn or Naukri asks for login, OTP, or CAPTCHA, immediately call `ask_user` and wait for the user.
3. For each newly posted matching job (up to {profile.max_jobs_per_cycle} jobs this cycle):
   - First call `check_already_applied(company, job_title, job_url)`. If `already_applied` is true, skip it.
   - **ONLY apply to Easy Apply / direct-apply jobs.** If the button says "Apply" with an external company site redirect (not Easy Apply), skip it and move to the next job.
   - Inside multi-step modals, if the Next / Review / Submit button is not visible, scroll down inside the modal (`scroll(dy=-5, x=500, y=500)`).
   - If the form asks for your resume file, use `{profile.resume_path}` (if empty, call `ask_user`).
   - If the form asks ANY question whose answer is not in the Candidate Profile or Resume Content above, call `ask_user(question)` — NEVER guess or hallucinate.
   - Immediately after submitting an application, call `record_job_application(platform, company, job_title, job_url, status="applied")`.
{referral_section}
4. When you have applied to {profile.max_jobs_per_cycle} jobs (or checked all newly posted matching jobs on the selected platforms), call `finish_task` with a clear summary of applied jobs and referral requests sent.
"""
