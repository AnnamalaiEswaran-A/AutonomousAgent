"""Anthropic Claude multimodal tool-calling adapter."""

from __future__ import annotations

import base64
import json
import uuid
from typing import Any

from anthropic import Anthropic

from desktop_agent.actions.registry import ToolDefinition
from desktop_agent.llm.base import BaseLLMClient, ChatTurn, LLMResponse, ToolCall


class AnthropicClient(BaseLLMClient):
    def __init__(
        self,
        api_key: str,
        model: str = "claude-sonnet-4-20250514",
        temperature: float = 0.1,
        max_tokens: int = 4096,
    ):
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY is not set.")
        self.client = Anthropic(api_key=api_key)
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens

    def generate(
        self,
        system_prompt: str,
        messages: list[ChatTurn],
        tools: list[ToolDefinition],
    ) -> LLMResponse:
        claude_tools = [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.parameters,
            }
            for t in tools
        ]

        claude_msgs: list[dict[str, Any]] = []
        for turn in messages:
            if turn.role == "user":
                blocks: list[dict[str, Any]] = []
                if turn.text:
                    blocks.append({"type": "text", "text": turn.text})
                if turn.image_bytes:
                    b64 = base64.b64encode(turn.image_bytes).decode("ascii")
                    blocks.append(
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": "image/jpeg", "data": b64},
                        }
                    )
                claude_msgs.append({"role": "user", "content": blocks})
            elif turn.role == "assistant":
                blocks = []
                if turn.text:
                    blocks.append({"type": "text", "text": turn.text})
                for tc in turn.tool_calls:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": tc.id,
                            "name": tc.name,
                            "input": tc.arguments,
                        }
                    )
                if blocks:
                    claude_msgs.append({"role": "assistant", "content": blocks})
            elif turn.role == "tool":
                blocks = [
                    {
                        "type": "tool_result",
                        "tool_use_id": res.call_id,
                        "content": json.dumps(res.output, ensure_ascii=False),
                    }
                    for res in turn.tool_results
                ]
                if blocks:
                    claude_msgs.append({"role": "user", "content": blocks})

        resp = self.client.messages.create(
            model=self.model,
            system=system_prompt,
            messages=claude_msgs,
            tools=claude_tools,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
        )

        text_chunks: list[str] = []
        calls: list[ToolCall] = []
        for block in resp.content:
            if block.type == "text":
                text_chunks.append(block.text)
            elif block.type == "tool_use":
                calls.append(
                    ToolCall(
                        id=block.id or uuid.uuid4().hex[:10],
                        name=block.name,
                        arguments=dict(block.input or {}),
                    )
                )
        return LLMResponse(text="\n".join(text_chunks).strip(), tool_calls=calls)
