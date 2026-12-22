"""Persistent SQLite job application & referral outreach tracker plus saved profile."""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import secrets
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    """Hash a password with salted scrypt (no external binary dependency)."""
    raw_salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=raw_salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${raw_salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Constant-time verification of a stored scrypt password hash."""
    try:
        scheme, salt_hex, dk_hex = stored_hash.split("$", 2)
        if scheme != "scrypt":
            return False
        raw_salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=raw_salt, n=16384, r=8, p=1, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


class JobProfile(BaseModel):
    resume_path: str = ""
    resume_text: str = ""
    keywords: str = ".NET, C#, SQL, React, Vue.js"
    experience_years: str = "2"
    current_company: str = ""
    expected_ctc: str = "12"
    current_ctc: str = ""
    notice_period_days: str = "30"
    locations: str = "India"
    platforms: list[str] = Field(default_factory=lambda: ["linkedin", "naukri"])
    posted_within_hours: int = 24
    max_jobs_per_cycle: int = 10
    min_match_score: int = 50
    poll_interval_minutes: int = 15
    enable_referrals: bool = True
    refer_external_jobs: bool = True
    referrals_per_company: int = 4
    auto_fill_all: bool = True
    extra_facts: str = ""
    referral_targets: list[str] = Field(
        default_factory=lambda: ["HR / Recruiter", "Managers / Lead", "Founder / CEO", "Same Role Employee"]
    )
    referral_keywords: str = ""
    referral_message_template: str = (
        "Hi {name}, I noticed the {job_title} opening at {company} and applied. "
        "I have {experience} years of experience in {keywords}. "
        "Would greatly appreciate a referral or quick chat if my profile fits!"
    )
    external_referral_message_template: str = (
        "Hi {name}, I noticed the {job_title} opening at {company} and found my {experience} yrs experience "
        "in {keywords} closely aligned. Before applying on your external portal, I'd love to request a referral or quick chat!"
    )

    @classmethod
    def load(cls, path: str | Path = "data/job_profile.json") -> "JobProfile":
        p = Path(path)
        if p.exists():
            try:
                return cls.model_validate_json(p.read_text(encoding="utf-8"))
            except Exception:
                pass
        return cls()

    def save(self, path: str | Path = "data/job_profile.json") -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(self.model_dump_json(indent=2), encoding="utf-8")


class FresherOutreachConfig(BaseModel):
    """Per-user settings for discovering recently funded/founded startups and requesting internships."""

    locations: str = "India, Remote"
    preferred_industries: str = "Software, AI, SaaS, FinTech, Cloud"
    job_preference: str = ""
    funding_window_days: int = 30
    funding_stages: list[str] = Field(
        default_factory=lambda: ["Pre-Seed", "Seed", "Series A", "Newly Founded"]
    )
    target_roles: list[str] = Field(
        default_factory=lambda: ["Founder / CEO / CTO", "Managers / Lead", "HR / Recruiter", "Same Role / Normal Employee"]
    )
    extra_keywords: str = ""
    outreach_mode: Literal["auto", "review"] = "auto"
    send_without_note_on_quota: bool = True
    ai_personalize_note: bool = True
    max_companies_per_run: int = 5
    requests_per_company: int = 10
    min_fit_score: int = 40
    note_template: str = (
        "Hi {name}, congrats on {company}'s {funding_info}! I specialize in {skills} "
        "and would love to connect about engineering opportunities on your team. Open to a quick chat?"
    )


class JobTrackerDB:
    """Thread-safe SQLite store tracking applied jobs and per-company referral outreach."""

    def __init__(self, db_path: str | Path = "data/job_tracker.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_profiles (
                    user_id TEXT PRIMARY KEY,
                    profile_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS applications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL DEFAULT 'default',
                    created_at TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    company TEXT NOT NULL,
                    job_title TEXT NOT NULL,
                    job_url TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'applied',
                    notes TEXT DEFAULT '',
                    hr_email TEXT DEFAULT '',
                    match_score INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS referrals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL DEFAULT 'default',
                    created_at TEXT NOT NULL,
                    application_id INTEGER,
                    company TEXT NOT NULL,
                    person_name TEXT NOT NULL,
                    role_category TEXT NOT NULL,
                    job_title TEXT DEFAULT '',
                    profile_url TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'sent'
                );

                CREATE TABLE IF NOT EXISTS hr_contacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL DEFAULT 'default',
                    created_at TEXT NOT NULL,
                    platform TEXT NOT NULL DEFAULT '',
                    company TEXT NOT NULL,
                    job_title TEXT DEFAULT '',
                    hr_email TEXT NOT NULL,
                    job_url TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS fresher_configs (
                    user_id TEXT PRIMARY KEY,
                    config_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS funded_companies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL DEFAULT 'default',
                    created_at TEXT NOT NULL,
                    company_name TEXT NOT NULL,
                    linkedin_url TEXT DEFAULT '',
                    domain TEXT DEFAULT '',
                    funding_round TEXT DEFAULT '',
                    amount TEXT DEFAULT '',
                    funded_date TEXT DEFAULT '',
                    location TEXT DEFAULT '',
                    sector TEXT DEFAULT '',
                    founders TEXT DEFAULT '',
                    source_url TEXT DEFAULT '',
                    fit_score INTEGER DEFAULT 0,
                    fit_reason TEXT DEFAULT '',
                    hr_email TEXT DEFAULT '',
                    approved INTEGER DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'discovered',
                    UNIQUE(user_id, company_name)
                );

                CREATE TABLE IF NOT EXISTS fresher_outreach_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL DEFAULT 'default',
                    created_at TEXT NOT NULL,
                    company_name TEXT NOT NULL,
                    person_name TEXT NOT NULL,
                    role_tier TEXT NOT NULL,
                    profile_url TEXT DEFAULT '',
                    note_used TEXT DEFAULT '',
                    sent_with_note INTEGER DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'sent'
                );
                """
            )
            for tbl in ("applications", "referrals", "hr_contacts"):
                cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if "user_id" not in cols:
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN user_id TEXT NOT NULL DEFAULT 'default'")
            app_cols = {r["name"] for r in conn.execute("PRAGMA table_info(applications)").fetchall()}
            if "hr_email" not in app_cols:
                conn.execute("ALTER TABLE applications ADD COLUMN hr_email TEXT DEFAULT ''")
            if "match_score" not in app_cols:
                conn.execute("ALTER TABLE applications ADD COLUMN match_score INTEGER DEFAULT 0")

    def count_users(self) -> int:
        with self._lock, self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def create_user(self, email: str, password: str, name: str = "") -> dict[str, Any]:
        email_clean = email.strip().lower()
        if "@" not in email_clean or len(email_clean) < 4:
            raise ValueError("Valid email address is required.")
        if len(password or "") < 6:
            raise ValueError("Password must be at least 6 characters.")
        user_id = f"usr_{uuid.uuid4().hex[:12]}"
        display = (name or "").strip() or email_clean.split("@", 1)[0]
        now = _utc_now()
        pw_hash = hash_password(password)
        with self._lock, self._connect() as conn:
            existing = conn.execute("SELECT id FROM users WHERE LOWER(email) = ?", (email_clean,)).fetchone()
            if existing:
                raise ValueError("An account with this email already exists.")
            conn.execute(
                "INSERT INTO users (id, email, name, password_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                (user_id, email_clean, display, pw_hash, now),
            )
        return {"id": user_id, "email": email_clean, "name": display, "created_at": now}

    def authenticate_user(self, email: str, password: str) -> Optional[dict[str, Any]]:
        email_clean = (email or "").strip().lower()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, email, name, password_hash, created_at FROM users WHERE LOWER(email) = ? LIMIT 1",
                (email_clean,),
            ).fetchone()
        if not row or not verify_password(password or "", row["password_hash"]):
            return None
        return {"id": row["id"], "email": row["email"], "name": row["name"], "created_at": row["created_at"]}

    def create_session(self, user_id: str, ttl_days: int = 30) -> str:
        token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        expires = (now + timedelta(days=ttl_days)).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, user_id, now.isoformat(), expires),
            )
        return token

    def get_user_by_session(self, token: str) -> Optional[dict[str, Any]]:
        if not token:
            return None
        now = _utc_now()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT u.id, u.email, u.name, u.created_at, s.expires_at
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token = ?
                LIMIT 1
                """,
                (token,),
            ).fetchone()
            if not row:
                return None
            if row["expires_at"] < now:
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                return None
        return {"id": row["id"], "email": row["email"], "name": row["name"], "created_at": row["created_at"]}

    def delete_session(self, token: str) -> None:
        if not token:
            return
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))

    def get_user_profile(self, user_id: str = "default") -> JobProfile:
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT profile_json FROM user_profiles WHERE user_id = ? LIMIT 1",
                (uid,),
            ).fetchone()
        if row:
            try:
                return JobProfile.model_validate_json(row["profile_json"])
            except Exception:
                pass
        if uid == "default":
            return JobProfile.load()
        return JobProfile()

    def save_user_profile(self, profile: JobProfile, user_id: str = "default") -> None:
        uid = (user_id or "default").strip() or "default"
        payload = profile.model_dump_json(indent=2)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_profiles (user_id, profile_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET profile_json = excluded.profile_json, updated_at = excluded.updated_at
                """,
                (uid, payload, _utc_now()),
            )
        if uid == "default":
            profile.save()

    def has_applied(
        self,
        company: str = "",
        job_title: str = "",
        job_url: str = "",
        user_id: str = "default",
        include_external: bool = False,
    ) -> bool:
        company_clean = company.strip().lower()
        title_clean = job_title.strip().lower()
        url_clean = job_url.strip().lower()
        uid = (user_id or "default").strip() or "default"
        statuses = ("applied", "external_referral") if include_external else ("applied",)
        placeholders = ", ".join("?" for _ in statuses)
        with self._lock, self._connect() as conn:
            if url_clean:
                row = conn.execute(
                    f"SELECT id FROM applications WHERE user_id = ? AND LOWER(job_url) = ? AND status IN ({placeholders}) LIMIT 1",
                    (uid, url_clean, *statuses),
                ).fetchone()
                if row:
                    return True
            if company_clean and title_clean:
                row = conn.execute(
                    f"SELECT id FROM applications WHERE user_id = ? AND LOWER(company) = ? AND LOWER(job_title) = ? AND status IN ({placeholders}) LIMIT 1",
                    (uid, company_clean, title_clean, *statuses),
                ).fetchone()
                if row:
                    return True
        return False

    def record_application(
        self,
        platform: str,
        company: str,
        job_title: str,
        job_url: str = "",
        status: str = "applied",
        notes: str = "",
        hr_email: str = "",
        match_score: int = 0,
        user_id: str = "default",
    ) -> int:
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO applications (user_id, created_at, platform, company, job_title, job_url, status, notes, hr_email, match_score)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    _utc_now(),
                    platform.strip().lower(),
                    company.strip(),
                    job_title.strip(),
                    job_url.strip(),
                    status.strip(),
                    notes.strip(),
                    hr_email.strip(),
                    int(match_score or 0),
                ),
            )
            return int(cur.lastrowid or 0)

    def record_hr_contact(
        self,
        company: str,
        hr_email: str,
        job_title: str = "",
        job_url: str = "",
        platform: str = "",
        user_id: str = "default",
    ) -> int:
        email_clean = hr_email.strip()
        if not email_clean:
            return 0
        comp_clean = company.strip()
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM hr_contacts WHERE user_id = ? AND LOWER(hr_email) = ? AND LOWER(company) = ? LIMIT 1",
                (uid, email_clean.lower(), comp_clean.lower()),
            ).fetchone()
            if existing:
                return int(existing["id"])
            cur = conn.execute(
                """
                INSERT INTO hr_contacts (user_id, created_at, platform, company, job_title, hr_email, job_url)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, _utc_now(), platform.strip().lower(), comp_clean, job_title.strip(), email_clean, job_url.strip()),
            )
            return int(cur.lastrowid or 0)

    def list_hr_contacts(self, limit: int = 200, user_id: str = "default") -> list[dict[str, Any]]:
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM hr_contacts WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (uid, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def record_referral(
        self,
        company: str,
        person_name: str,
        role_category: str,
        job_title: str = "",
        profile_url: str = "",
        application_id: Optional[int] = None,
        status: str = "sent",
        user_id: str = "default",
    ) -> int:
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO referrals (user_id, created_at, application_id, company, person_name, role_category, job_title, profile_url, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    _utc_now(),
                    application_id,
                    company.strip(),
                    person_name.strip(),
                    role_category.strip(),
                    job_title.strip(),
                    profile_url.strip(),
                    status.strip(),
                ),
            )
            return int(cur.lastrowid or 0)

    def list_applications(self, limit: int = 200, user_id: str = "default") -> list[dict[str, Any]]:
        """Return applied jobs joined with per-company referral counts and role breakdown."""
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            apps = conn.execute(
                "SELECT * FROM applications WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (uid, limit),
            ).fetchall()
            ref_rows = conn.execute(
                """
                SELECT LOWER(company) AS comp_key, role_category, COUNT(*) AS cnt
                FROM referrals
                WHERE user_id = ? AND status = 'sent'
                GROUP BY LOWER(company), role_category
                """,
                (uid,),
            ).fetchall()

        by_company: dict[str, dict[str, int]] = {}
        for r in ref_rows:
            comp = r["comp_key"]
            by_company.setdefault(comp, {})[r["role_category"]] = int(r["cnt"])

        result: list[dict[str, Any]] = []
        for row in apps:
            item = dict(row)
            comp_key = item["company"].strip().lower()
            breakdown = by_company.get(comp_key, {})
            item["referral_count"] = sum(breakdown.values())
            item["referral_breakdown"] = breakdown
            result.append(item)
        return result

    def list_referrals(self, company: Optional[str] = None, limit: int = 200, user_id: str = "default") -> list[dict[str, Any]]:
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            if company:
                rows = conn.execute(
                    "SELECT * FROM referrals WHERE user_id = ? AND LOWER(company) = ? ORDER BY id DESC LIMIT ?",
                    (uid, company.strip().lower(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM referrals WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                    (uid, limit),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_summary_stats(self, user_id: str = "default") -> dict[str, Any]:
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            total_applied = conn.execute(
                "SELECT COUNT(*) FROM applications WHERE user_id = ? AND status = 'applied'",
                (uid,),
            ).fetchone()[0]
            applied_today = conn.execute(
                "SELECT COUNT(*) FROM applications WHERE user_id = ? AND status = 'applied' AND created_at LIKE ?",
                (uid, f"{today_prefix}%"),
            ).fetchone()[0]
            total_referrals = conn.execute(
                "SELECT COUNT(*) FROM referrals WHERE user_id = ? AND status = 'sent'",
                (uid,),
            ).fetchone()[0]
            companies_count = conn.execute(
                "SELECT COUNT(DISTINCT LOWER(company)) FROM applications WHERE user_id = ? AND status = 'applied'",
                (uid,),
            ).fetchone()[0]
            hr_emails_count = conn.execute(
                "SELECT COUNT(*) FROM hr_contacts WHERE user_id = ?",
                (uid,),
            ).fetchone()[0]
        return {
            "total_applied": int(total_applied),
            "applied_today": int(applied_today),
            "total_referrals": int(total_referrals),
            "companies_count": int(companies_count),
            "hr_emails_count": int(hr_emails_count),
        }

    def export_csv(self, user_id: str = "default") -> str:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            ["ID", "Timestamp", "Platform", "Company", "Job Title", "Status", "Match Score", "HR Email", "Referrals Sent", "Referral Breakdown", "Job URL", "Notes"]
        )
        for item in self.list_applications(limit=5000, user_id=user_id):
            writer.writerow(
                [
                    item["id"],
                    item["created_at"],
                    item["platform"],
                    item["company"],
                    item["job_title"],
                    item["status"],
                    item.get("match_score", 0),
                    item.get("hr_email", ""),
                    item["referral_count"],
                    json.dumps(item["referral_breakdown"]),
                    item["job_url"],
                    item["notes"],
                ]
            )
        return buf.getvalue()

    def save_fresher_config(self, user_id: str, cfg: FresherOutreachConfig) -> None:
        uid = (user_id or "default").strip() or "default"
        now = _utc_now()
        payload = cfg.model_dump_json(indent=2)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO fresher_configs (user_id, config_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET config_json=excluded.config_json, updated_at=excluded.updated_at
                """,
                (uid, payload, now),
            )

    def get_fresher_config(self, user_id: str) -> FresherOutreachConfig:
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT config_json FROM fresher_configs WHERE user_id = ? LIMIT 1",
                (uid,),
            ).fetchone()
        if row and row["config_json"]:
            try:
                return FresherOutreachConfig.model_validate_json(row["config_json"])
            except Exception:
                pass
        return FresherOutreachConfig()

    def upsert_funded_company(
        self,
        *,
        company_name: str,
        user_id: str = "default",
        linkedin_url: str = "",
        domain: str = "",
        funding_round: str = "",
        amount: str = "",
        funded_date: str = "",
        location: str = "",
        sector: str = "",
        founders: str = "",
        source_url: str = "",
        fit_score: int = 0,
        fit_reason: str = "",
        hr_email: str = "",
        approved: bool = True,
        status: str = "discovered",
    ) -> int:
        uid = (user_id or "default").strip() or "default"
        name_clean = company_name.strip()
        if not name_clean:
            return 0
        now = _utc_now()
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id, status, approved, linkedin_url, hr_email FROM funded_companies WHERE user_id = ? AND LOWER(company_name) = ? LIMIT 1",
                (uid, name_clean.lower()),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE funded_companies
                    SET linkedin_url = COALESCE(NULLIF(?, ''), linkedin_url),
                        domain = COALESCE(NULLIF(?, ''), domain),
                        funding_round = COALESCE(NULLIF(?, ''), funding_round),
                        amount = COALESCE(NULLIF(?, ''), amount),
                        funded_date = COALESCE(NULLIF(?, ''), funded_date),
                        location = COALESCE(NULLIF(?, ''), location),
                        sector = COALESCE(NULLIF(?, ''), sector),
                        founders = COALESCE(NULLIF(?, ''), founders),
                        source_url = COALESCE(NULLIF(?, ''), source_url),
                        fit_score = CASE WHEN ? > fit_score THEN ? ELSE fit_score END,
                        fit_reason = COALESCE(NULLIF(?, ''), fit_reason),
                        hr_email = COALESCE(NULLIF(?, ''), hr_email),
                        approved = CASE WHEN ? = 1 AND status = 'discovered' THEN 1 ELSE approved END
                    WHERE id = ?
                    """,
                    (
                        linkedin_url,
                        domain,
                        funding_round,
                        amount,
                        funded_date,
                        location,
                        sector,
                        founders,
                        source_url,
                        int(fit_score),
                        int(fit_score),
                        fit_reason,
                        hr_email,
                        1 if approved else 0,
                        int(existing["id"]),
                    ),
                )
                return int(existing["id"])
            cur = conn.execute(
                """
                INSERT INTO funded_companies (
                    user_id, created_at, company_name, linkedin_url, domain, funding_round,
                    amount, funded_date, location, sector, founders, source_url,
                    fit_score, fit_reason, hr_email, approved, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    now,
                    name_clean,
                    linkedin_url,
                    domain,
                    funding_round,
                    amount,
                    funded_date,
                    location,
                    sector,
                    founders,
                    source_url,
                    int(fit_score),
                    fit_reason,
                    hr_email,
                    1 if approved else 0,
                    status,
                ),
            )
            return int(cur.lastrowid)

    def list_funded_companies(
        self,
        limit: int = 200,
        status: Optional[str] = None,
        user_id: str = "default",
    ) -> list[dict[str, Any]]:
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM funded_companies WHERE user_id = ? AND status = ? ORDER BY fit_score DESC, id DESC LIMIT ?",
                    (uid, status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM funded_companies WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                    (uid, limit),
                ).fetchall()
            out_rows = conn.execute(
                """
                SELECT LOWER(company_name) AS ckey, COUNT(*) AS cnt
                FROM fresher_outreach_logs
                WHERE user_id = ? AND status = 'sent'
                GROUP BY LOWER(company_name)
                """,
                (uid,),
            ).fetchall()
        counts = {r["ckey"]: int(r["cnt"]) for r in out_rows}
        result: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["approved"] = bool(d.get("approved", 1))
            d["outreach_sent_count"] = counts.get(d["company_name"].strip().lower(), 0)
            result.append(d)
        return result

    def set_funded_company_approved(self, company_id: int, approved: bool, user_id: str = "default") -> bool:
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE funded_companies SET approved = ? WHERE id = ? AND user_id = ?",
                (1 if approved else 0, int(company_id), uid),
            )
            return cur.rowcount > 0

    def update_funded_company_status(
        self,
        company_name: str,
        status: str,
        linkedin_url: str = "",
        hr_email: str = "",
        user_id: str = "default",
    ) -> None:
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE funded_companies
                SET status = ?,
                    linkedin_url = COALESCE(NULLIF(?, ''), linkedin_url),
                    hr_email = COALESCE(NULLIF(?, ''), hr_email)
                WHERE user_id = ? AND LOWER(company_name) = ?
                """,
                (status, linkedin_url, hr_email, uid, company_name.strip().lower()),
            )

    def has_contacted_outreach(
        self,
        company_name: str,
        profile_url: str = "",
        person_name: str = "",
        user_id: str = "default",
    ) -> bool:
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            if profile_url.strip():
                row = conn.execute(
                    "SELECT 1 FROM fresher_outreach_logs WHERE user_id = ? AND LOWER(profile_url) = ? AND status = 'sent' LIMIT 1",
                    (uid, profile_url.strip().lower()),
                ).fetchone()
                if row:
                    return True
            if person_name.strip() and company_name.strip():
                row = conn.execute(
                    "SELECT 1 FROM fresher_outreach_logs WHERE user_id = ? AND LOWER(company_name) = ? AND LOWER(person_name) = ? AND status = 'sent' LIMIT 1",
                    (uid, company_name.strip().lower(), person_name.strip().lower()),
                ).fetchone()
                if row:
                    return True
        return False

    def record_fresher_outreach(
        self,
        *,
        company_name: str,
        person_name: str,
        role_tier: str,
        profile_url: str = "",
        note_used: str = "",
        sent_with_note: bool = True,
        status: str = "sent",
        user_id: str = "default",
    ) -> int:
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO fresher_outreach_logs (
                    user_id, created_at, company_name, person_name, role_tier,
                    profile_url, note_used, sent_with_note, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    _utc_now(),
                    company_name.strip(),
                    person_name.strip() or "Colleague",
                    role_tier.strip(),
                    profile_url.strip(),
                    note_used.strip(),
                    1 if sent_with_note else 0,
                    status.strip(),
                ),
            )
            return int(cur.lastrowid)

    def list_fresher_outreach_logs(
        self,
        company_name: Optional[str] = None,
        limit: int = 300,
        user_id: str = "default",
    ) -> list[dict[str, Any]]:
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            if company_name:
                rows = conn.execute(
                    "SELECT * FROM fresher_outreach_logs WHERE user_id = ? AND LOWER(company_name) = ? ORDER BY id DESC LIMIT ?",
                    (uid, company_name.strip().lower(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM fresher_outreach_logs WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                    (uid, limit),
                ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["sent_with_note"] = bool(d.get("sent_with_note", 1))
            result.append(d)
        return result

    def get_fresher_summary_stats(self, user_id: str = "default") -> dict[str, Any]:
        uid = (user_id or "default").strip() or "default"
        with self._lock, self._connect() as conn:
            companies_found = conn.execute(
                "SELECT COUNT(*) FROM funded_companies WHERE user_id = ?",
                (uid,),
            ).fetchone()[0]
            companies_contacted = conn.execute(
                "SELECT COUNT(DISTINCT LOWER(company_name)) FROM fresher_outreach_logs WHERE user_id = ? AND status = 'sent'",
                (uid,),
            ).fetchone()[0]
            invites_sent = conn.execute(
                "SELECT COUNT(*) FROM fresher_outreach_logs WHERE user_id = ? AND status = 'sent'",
                (uid,),
            ).fetchone()[0]
            notes_sent = conn.execute(
                "SELECT COUNT(*) FROM fresher_outreach_logs WHERE user_id = ? AND status = 'sent' AND sent_with_note = 1",
                (uid,),
            ).fetchone()[0]
        return {
            "companies_found": int(companies_found),
            "companies_contacted": int(companies_contacted),
            "invites_sent": int(invites_sent),
            "notes_sent": int(notes_sent),
        }

    def export_fresher_csv(self, user_id: str = "default") -> str:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "Timestamp",
                "Company",
                "Funding Round",
                "Amount",
                "Funded Date",
                "Location",
                "Fit Score",
                "Status",
                "Outreach Sent",
                "Domain",
                "Source URL",
                "LinkedIn URL",
            ]
        )
        for item in self.list_funded_companies(limit=5000, user_id=user_id):
            writer.writerow(
                [
                    item["created_at"],
                    item["company_name"],
                    item["funding_round"],
                    item["amount"],
                    item["funded_date"],
                    item["location"],
                    item["fit_score"],
                    item["status"],
                    item.get("outreach_sent_count", 0),
                    item["domain"],
                    item["source_url"],
                    item["linkedin_url"],
                ]
            )
        return buf.getvalue()

    def get_admin_overview(
        self,
        user_id: Optional[str] = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Return cross-user activity, profiles, and latest tracked rows for the Admin Panel (no secrets)."""
        filter_uid = (user_id or "").strip() or None
        cap = max(1, min(int(limit or 200), 1000))

        with self._lock, self._connect() as conn:
            user_rows = [
                {
                    "id": str(r["id"]),
                    "email": str(r["email"]),
                    "name": str(r["name"]),
                    "created_at": str(r["created_at"]),
                }
                for r in conn.execute(
                    "SELECT id, email, name, created_at FROM users ORDER BY created_at ASC"
                ).fetchall()
            ]
            known_ids = {u["id"] for u in user_rows}
            # Include local 'default' workspace if it has any persisted data
            default_has_data = any(
                conn.execute(f'SELECT 1 FROM "{t}" WHERE user_id = ? LIMIT 1', ("default",)).fetchone()
                for t in (
                    "applications",
                    "referrals",
                    "hr_contacts",
                    "funded_companies",
                    "fresher_outreach_logs",
                    "user_profiles",
                    "fresher_configs",
                )
            )
            if default_has_data and "default" not in known_ids:
                user_rows.append(
                    {"id": "default", "email": "local@workspace", "name": "Local Default", "created_at": ""}
                )

            user_lookup = {u["id"]: u for u in user_rows}
            profiles_by_uid: dict[str, tuple[dict[str, Any], str]] = {}
            for r in conn.execute("SELECT user_id, profile_json, updated_at FROM user_profiles").fetchall():
                try:
                    raw = json.loads(r["profile_json"] or "{}")
                except Exception:
                    raw = {}
                resume_txt = str(raw.pop("resume_text", "") or "")
                raw["resume_chars"] = len(resume_txt)
                raw["has_resume"] = bool(resume_txt.strip() or (raw.get("resume_path") or "").strip())
                profiles_by_uid[str(r["user_id"])] = (raw, str(r["updated_at"] or ""))

            fresher_by_uid: dict[str, tuple[dict[str, Any], str]] = {}
            for r in conn.execute("SELECT user_id, config_json, updated_at FROM fresher_configs").fetchall():
                try:
                    raw = json.loads(r["config_json"] or "{}")
                except Exception:
                    raw = {}
                fresher_by_uid[str(r["user_id"])] = (raw, str(r["updated_at"] or ""))

            enriched_users: list[dict[str, Any]] = []
            for u in user_rows:
                uid = u["id"]
                events: list[tuple[str, str, str]] = []
                if u["created_at"]:
                    events.append(("account_created", u["created_at"], f"Registered ({u['email']})"))

                checks = [
                    ("sessions", "created_at", "'Signed in'"),
                    ("user_profiles", "updated_at", "'Updated job profile'"),
                    ("fresher_configs", "updated_at", "'Updated Startup Outreach config'"),
                    ("applications", "created_at", "platform || ' apply: ' || job_title || ' @ ' || company"),
                    ("referrals", "created_at", "'Referral sent: ' || person_name || ' @ ' || company"),
                    ("hr_contacts", "created_at", "'HR email: ' || hr_email || ' @ ' || company"),
                    ("funded_companies", "created_at", "'Startup queued: ' || company_name"),
                    ("fresher_outreach_logs", "created_at", "'Startup invite: ' || person_name || ' @ ' || company_name"),
                ]
                for tbl, col, detail_sql in checks:
                    row = conn.execute(
                        f'SELECT "{col}" AS ts, ({detail_sql}) AS detail FROM "{tbl}" WHERE user_id = ? ORDER BY "{col}" DESC LIMIT 1',
                        (uid,),
                    ).fetchone()
                    if row and row["ts"]:
                        events.append((tbl, str(row["ts"]), str(row["detail"] or "")))
                events.sort(key=lambda x: x[1], reverse=True)
                last_source, last_ts, last_detail = events[0] if events else ("", "", "")

                app_cnt = conn.execute("SELECT COUNT(*) FROM applications WHERE user_id = ?", (uid,)).fetchone()[0]
                li_cnt = conn.execute(
                    "SELECT COUNT(*) FROM applications WHERE user_id = ? AND platform = 'linkedin'", (uid,)
                ).fetchone()[0]
                nk_cnt = conn.execute(
                    "SELECT COUNT(*) FROM applications WHERE user_id = ? AND platform = 'naukri'", (uid,)
                ).fetchone()[0]
                ref_cnt = conn.execute("SELECT COUNT(*) FROM referrals WHERE user_id = ?", (uid,)).fetchone()[0]
                hr_cnt = conn.execute("SELECT COUNT(*) FROM hr_contacts WHERE user_id = ?", (uid,)).fetchone()[0]
                fc_cnt = conn.execute("SELECT COUNT(*) FROM funded_companies WHERE user_id = ?", (uid,)).fetchone()[0]
                fo_cnt = conn.execute("SELECT COUNT(*) FROM fresher_outreach_logs WHERE user_id = ?", (uid,)).fetchone()[0]
                sess_cnt = conn.execute("SELECT COUNT(*) FROM sessions WHERE user_id = ?", (uid,)).fetchone()[0]

                prof_data, prof_updated = profiles_by_uid.get(uid, ({}, ""))
                fc_data, fc_updated = fresher_by_uid.get(uid, ({}, ""))
                enriched_users.append(
                    {
                        **u,
                        "last_active_at": last_ts,
                        "last_source": last_source,
                        "last_detail": last_detail,
                        "profile": prof_data,
                        "profile_updated_at": prof_updated,
                        "fresher_config": fc_data,
                        "fresher_updated_at": fc_updated,
                        "counts": {
                            "applications": int(app_cnt),
                            "linkedin_applied": int(li_cnt),
                            "naukri_applied": int(nk_cnt),
                            "referrals": int(ref_cnt),
                            "hr_contacts": int(hr_cnt),
                            "funded_companies": int(fc_cnt),
                            "fresher_outreach_logs": int(fo_cnt),
                            "sessions": int(sess_cnt),
                        },
                    }
                )
            enriched_users.sort(key=lambda item: item["last_active_at"] or "", reverse=True)

            totals = {
                "users": len(user_rows),
                "applications": int(conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0]),
                "referrals": int(conn.execute("SELECT COUNT(*) FROM referrals").fetchone()[0]),
                "hr_contacts": int(conn.execute("SELECT COUNT(*) FROM hr_contacts").fetchone()[0]),
                "funded_companies": int(conn.execute("SELECT COUNT(*) FROM funded_companies").fetchone()[0]),
                "fresher_outreach_logs": int(conn.execute("SELECT COUNT(*) FROM fresher_outreach_logs").fetchone()[0]),
                "sessions": int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]),
            }

            def _fetch_rows(table: str) -> list[dict[str, Any]]:
                if filter_uid:
                    q = f'SELECT * FROM "{table}" WHERE user_id = ? ORDER BY id DESC LIMIT ?'
                    raw_rows = conn.execute(q, (filter_uid, cap)).fetchall()
                else:
                    q = f'SELECT * FROM "{table}" ORDER BY id DESC LIMIT ?'
                    raw_rows = conn.execute(q, (cap,)).fetchall()
                out_list: list[dict[str, Any]] = []
                for rr in raw_rows:
                    d = dict(rr)
                    u_info = user_lookup.get(str(d.get("user_id") or ""), {})
                    d["user_name"] = u_info.get("name") or str(d.get("user_id") or "")
                    d["user_email"] = u_info.get("email") or ""
                    out_list.append(d)
                return out_list

            return {
                "totals": totals,
                "users": enriched_users,
                "applications": _fetch_rows("applications"),
                "referrals": _fetch_rows("referrals"),
                "hr_contacts": _fetch_rows("hr_contacts"),
                "funded_companies": _fetch_rows("funded_companies"),
                "fresher_outreach_logs": _fetch_rows("fresher_outreach_logs"),
            }

    def export_admin_csv(self, table: str, user_id: Optional[str] = None) -> str:
        """Export one of the main admin tables as CSV."""
        allowed = {
            "applications",
            "referrals",
            "hr_contacts",
            "funded_companies",
            "fresher_outreach_logs",
        }
        tbl = table if table in allowed else "applications"
        overview = self.get_admin_overview(user_id=user_id, limit=1000)
        rows = overview.get(tbl, [])
        buf = io.StringIO()
        writer = csv.writer(buf)
        if not rows:
            return ""
        cols = list(rows[0].keys())
        writer.writerow(cols)
        for r in rows:
            writer.writerow([r.get(c, "") for c in cols])
        return buf.getvalue()
