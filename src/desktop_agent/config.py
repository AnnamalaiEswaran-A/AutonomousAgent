"""Configuration management for the Autonomous Desktop Agent."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal, Optional

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field


class LLMConfig(BaseModel):
    provider: Literal["gemini", "openai", "ollama", "anthropic"] = "openai"
    model: str = "moonshotai.kimi-k2.5"
    base_url: Optional[str] = "https://bedrock-mantle.ap-southeast-2.api.aws/v1"
    vision: bool = True
    temperature: float = 0.1
    max_tokens: int = 4096


class AgentConfig(BaseModel):
    mode: Literal["autonomous", "supervised"] = "autonomous"
    max_try: int = 5
    max_steps: int = 0  # 0 = unlimited (run nonstop until done or stopped)
    action_delay_seconds: float = 0.35
    max_visual_history: int = 3
    stall_threshold: int = 3
    enable_planning: bool = True
    deep_reasoning: bool = True
    planner_model: Optional[str] = None


class PerceptionConfig(BaseModel):
    max_width: int = 1280
    jpeg_quality: int = 82
    draw_grid: bool = False
    draw_som_boxes: bool = True
    include_uia_tree: bool = True
    max_uia_elements: int = 60
    monitor_index: int = 1


class SafetyConfig(BaseModel):
    kill_hotkey: str = "Ctrl+Alt+Shift+X"
    corner_failsafe: bool = True
    confirm_patterns: list[str] = Field(
        default_factory=lambda: [
            "Remove-Item",
            "Format-Volume",
            "Clear-Disk",
            "Stop-Computer",
            "Restart-Computer",
            "reg delete",
            "del /",
            "rmdir /s",
        ]
    )


class UIConfig(BaseModel):
    enable_hud: bool = True
    web_host: str = "0.0.0.0"
    web_port: int = 8765


class LoggingConfig(BaseModel):
    runs_dir: str = "runs"
    save_screenshots: bool = True


class AppConfig(BaseModel):
    llm: LLMConfig = Field(default_factory=LLMConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    perception: PerceptionConfig = Field(default_factory=PerceptionConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    ui: UIConfig = Field(default_factory=UIConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    def resolve_api_key(self) -> Optional[str]:
        ai_key = os.getenv("AI_API_KEY") or None
        provider = self.llm.provider
        if provider == "gemini":
            return os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ai_key
        if provider == "openai":
            return ai_key or os.getenv("OPENAI_API_KEY") or None
        if provider == "anthropic":
            return os.getenv("ANTHROPIC_API_KEY") or ai_key
        if provider == "ollama":
            return ai_key or os.getenv("OPENAI_API_KEY") or "ollama"
        return ai_key

    def resolve_base_url(self) -> Optional[str]:
        if self.llm.provider == "openai":
            return os.getenv("AI_BASE_URL") or self.llm.base_url or os.getenv("OPENAI_BASE_URL") or None
        if self.llm.provider == "ollama":
            return os.getenv("OLLAMA_BASE_URL") or self.llm.base_url or "http://localhost:11434/v1"
        return self.llm.base_url


def load_config(config_path: str | Path = "config.yaml", env_path: str | Path = ".env") -> AppConfig:
    """Load environment variables and YAML config into a validated AppConfig."""
    env_file = Path(env_path)
    if env_file.exists():
        load_dotenv(env_file, override=False)
    else:
        load_dotenv(override=False)

    cfg_file = Path(config_path)
    raw = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {} if cfg_file.exists() else {}
    cfg = AppConfig.model_validate(raw)

    # Apply generic AI_* environment overrides when non-empty
    env_provider = (os.getenv("AI_PROVIDER") or "").strip().lower()
    if env_provider in {"gemini", "openai", "ollama", "anthropic"}:
        cfg.llm.provider = env_provider  # type: ignore[assignment]

    env_base_url = (os.getenv("AI_BASE_URL") or "").strip()
    if env_base_url:
        cfg.llm.base_url = env_base_url

    env_model = (os.getenv("AI_MODEL") or "").strip()
    if env_model:
        cfg.llm.model = env_model

    return cfg
