"""Factory to construct the configured LLM adapter."""

from __future__ import annotations

from desktop_agent.config import AppConfig
from desktop_agent.llm.anthropic import AnthropicClient
from desktop_agent.llm.base import BaseLLMClient
from desktop_agent.llm.gemini import GeminiClient
from desktop_agent.llm.openai_compat import OpenAICompatClient


def create_llm_client(config: AppConfig) -> BaseLLMClient:
    provider = config.llm.provider.lower()
    api_key = config.resolve_api_key() or ""
    base_url = config.resolve_base_url()

    if provider == "gemini":
        return GeminiClient(
            api_key=api_key,
            model=config.llm.model,
            temperature=config.llm.temperature,
            max_tokens=config.llm.max_tokens,
        )
    if provider in {"openai", "ollama"}:
        return OpenAICompatClient(
            api_key=api_key,
            model=config.llm.model,
            base_url=base_url,
            temperature=config.llm.temperature,
            max_tokens=config.llm.max_tokens,
            vision=config.llm.vision,
        )
    if provider == "anthropic":
        return AnthropicClient(
            api_key=api_key,
            model=config.llm.model,
            temperature=config.llm.temperature,
            max_tokens=config.llm.max_tokens,
        )
    raise ValueError(f"Unsupported LLM provider: {config.llm.provider}")
