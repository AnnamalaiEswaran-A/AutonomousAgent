"""Base types and interface for multimodal tool-calling LLM providers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from desktop_agent.actions.registry import ToolDefinition


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class ToolResultMessage:
    call_id: str
    name: str
    output: dict[str, Any]


@dataclass
class ChatTurn:
    role: Literal["user", "assistant", "tool"]
    text: str = ""
    image_bytes: Optional[bytes] = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_results: list[ToolResultMessage] = field(default_factory=list)


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)


class BaseLLMClient(ABC):
    """Abstract multimodal tool-calling client."""

    @abstractmethod
    def generate(
        self,
        system_prompt: str,
        messages: list[ChatTurn],
        tools: list[ToolDefinition],
    ) -> LLMResponse:
        """Run one model inference step and return text and/or tool calls."""
