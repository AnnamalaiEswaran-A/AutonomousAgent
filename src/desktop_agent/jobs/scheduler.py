"""Full-day continuous Job Hunter scheduler running Playwright DOM cycles."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from desktop_agent.config import AppConfig
from desktop_agent.jobs.playwright_hunter import PlaywrightJobHunter
from desktop_agent.jobs.tracker import JobProfile, JobTrackerDB
from desktop_agent.llm.factory import create_llm_client
from desktop_agent.logging_utils import RunRecorder


class FullDayJobHunter:
    """Runs active Playwright job-hunting cycles continuously until stopped."""

    def __init__(
        self,
        base_config: AppConfig,
        tracker: JobTrackerDB,
        on_event: Callable[[dict[str, Any]], None],
        ask_user_callback: Callable[[str], str],
        user_id: str = "default",
        profile_dir: Optional[str | Path] = None,
    ):
        self.base_config = base_config
        self.tracker = tracker
        self.on_event = on_event
        self.ask_user_callback = ask_user_callback
        self.user_id = (user_id or "default").strip() or "default"
        self.profile_dir = profile_dir

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.active_safety: Any = None
        self.active_run_id: Optional[str] = None
        self.is_running: bool = False
        self.mode: str = "idle"
        self.cycle_count: int = 0
        self.last_status: str = "Idle"
        self.next_cycle_at: Optional[str] = None

    def start(self, profile: JobProfile, full_day: bool = True) -> bool:
        if self._thread and self._thread.is_alive():
            return False
        self._stop_event.clear()
        self.is_running = True
        self.mode = "full_day" if full_day else "single_cycle"
        self.cycle_count = 0
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(profile, full_day),
            daemon=True,
            name="job-hunter-daemon",
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        self.last_status = "Stopping..."

    def status_dict(self) -> dict[str, Any]:
        return {
            "running": self.is_running,
            "mode": self.mode,
            "cycle_count": self.cycle_count,
            "status": self.last_status,
            "next_cycle_at": self.next_cycle_at,
            "active_run_id": self.active_run_id,
        }

    def _run_loop(self, profile: JobProfile, full_day: bool) -> None:
        try:
            while not self._stop_event.is_set():
                self.cycle_count += 1
                self.next_cycle_at = None
                self.last_status = f"Running cycle #{self.cycle_count}"

                recorder = None
                try:
                    llm = create_llm_client(self.base_config)
                    recorder = RunRecorder.create(
                        runs_root=self.base_config.logging.runs_dir,
                        task=f"[Job Hunter Cycle #{self.cycle_count}] {profile.keywords}",
                        save_screenshots=self.base_config.logging.save_screenshots,
                        user_id=self.user_id,
                    )
                    self.active_run_id = recorder.run_dir.name
                    self.on_event(
                        {
                            "type": "hunter_cycle_started",
                            "step": 0,
                            "cycle": self.cycle_count,
                            "run_id": self.active_run_id,
                            "human": f"Started Playwright Job Hunter cycle #{self.cycle_count} ({', '.join(profile.platforms)})",
                        }
                    )

                    def _forward(ev: dict[str, Any]) -> None:
                        ev.setdefault("run_id", self.active_run_id)
                        self.on_event(ev)

                    hunter = PlaywrightJobHunter(
                        profile=profile,
                        tracker=self.tracker,
                        llm=llm,
                        recorder=recorder,
                        stop_event=self._stop_event,
                        on_event=_forward,
                        ask_user_callback=self.ask_user_callback,
                        profile_dir=self.profile_dir,
                        user_id=self.user_id,
                    )
                    result = hunter.run_cycle()
                    self.last_status = f"Cycle #{self.cycle_count}: {result.get('summary')}"
                except Exception as exc:
                    self.last_status = f"Cycle #{self.cycle_count} error: {exc}"
                    if recorder is not None:
                        try:
                            recorder.log_event("stopped", 0, {"reason": str(exc), "human": f"Job Hunter error: {exc}"})
                            recorder.finish(status="error", summary=str(exc), steps_taken=0)
                        except Exception:
                            pass
                    self.on_event({"type": "stopped", "step": 0, "reason": str(exc), "human": f"Job Hunter error: {exc}"})

                if not full_day or self._stop_event.is_set():
                    break

                wait_secs = max(60, int(profile.poll_interval_minutes) * 60)
                wake_ts = datetime.now(timezone.utc).timestamp() + wait_secs
                self.next_cycle_at = datetime.fromtimestamp(wake_ts, timezone.utc).isoformat()
                self.last_status = f"Waiting {profile.poll_interval_minutes}m for newly posted jobs"
                self.on_event(
                    {
                        "type": "hunter_waiting",
                        "step": 0,
                        "minutes": profile.poll_interval_minutes,
                        "next_cycle_at": self.next_cycle_at,
                        "human": f"Cycle #{self.cycle_count} done. Waiting {profile.poll_interval_minutes} min before checking newly posted jobs...",
                    }
                )
                if self._stop_event.wait(timeout=wait_secs):
                    break
        finally:
            self.is_running = False
            self.mode = "idle"
            self.next_cycle_at = None
            if self._stop_event.is_set():
                self.last_status = "Stopped"
            self.on_event({"type": "hunter_stopped", "step": 0, "status": self.last_status, "human": f"Job Hunter stopped ({self.last_status})."})
