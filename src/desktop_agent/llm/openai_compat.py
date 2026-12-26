"""OpenAI and OpenAI-compatible (Bedrock Mantle / Ollama / LM Studio) adapter."""

from __future__ import annotations

import base64
import json
import uuid
from typing import Any, Optional

from openai import BadRequestError, OpenAI

from desktop_agent.actions.registry import ToolDefinition
from desktop_agent.llm.base import BaseLLMClient, ChatTurn, LLMResponse, ToolCall


class OpenAICompatClient(BaseLLMClient):
    def __init__(
        self,
        api_key: str,
        model: str = "gpt-4o",
        base_url: Optional[str] = None,
        temperature: float = 0.1,
        max_tokens: int = 4096,
        vision: bool = True,
    ):
        if not api_key and not (base_url and "localhost" in base_url):
            raise ValueError("AI_API_KEY (or OPENAI_API_KEY) is not set. Add it to .env.")
        self.client = OpenAI(api_key=api_key or "ollama", base_url=base_url)
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.vision = vision

    def _build_messages(
        self, system_prompt: str, messages: list[ChatTurn], include_images: bool
    ) -> list[dict[str, Any]]:
        oai_messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for turn in messages:
            if turn.role == "user":
                if turn.image_bytes and include_images:
                    b64 = base64.b64encode(turn.image_bytes).decode("ascii")
                    content: list[dict[str, Any]] = []
                    if turn.text:
                        content.append({"type": "text", "text": turn.text})
                    content.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                        }
                    )
                    oai_messages.append({"role": "user", "content": content})
                else:
                    oai_messages.append({"role": "user", "content": turn.text})
            elif turn.role == "assistant":
                msg: dict[str, Any] = {"role": "assistant", "content": turn.text or None}
                if turn.tool_calls:
                    msg["tool_calls"] = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments),
                            },
                        }
                        for tc in turn.tool_calls
                    ]
                oai_messages.append(msg)
            elif turn.role == "tool":
                for res in turn.tool_results:
                    oai_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": res.call_id,
                            "content": json.dumps(res.output, ensure_ascii=False),
                        }
                    )
        return oai_messages

    def generate(
        self,
        system_prompt: str,
        messages: list[ChatTurn],
        tools: list[ToolDefinition],
    ) -> LLMResponse:
        oai_tools = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in tools
        ]

        oai_messages = self._build_messages(system_prompt, messages, include_images=self.vision)
        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=oai_messages,
                tools=oai_tools,
                temperature=self.temperature,
                max_tokens=self.max_tokens,
            )
        except BadRequestError as exc:
            err_msg = str(exc).lower()
            if self.vision and ("image" in err_msg or "vision" in err_msg or "multimodal" in err_msg):
                # Automatically downgrade to text + UIA mode for text-only tool models
                self.vision = False
                oai_messages = self._build_messages(system_prompt, messages, include_images=False)
                resp = self.client.chat.completions.create(
                    model=self.model,
                    messages=oai_messages,
                    tools=oai_tools,
                    temperature=self.temperature,
                    max_tokens=self.max_tokens,
                )
            else:
                raise

        choice = resp.choices[0].message
        calls: list[ToolCall] = []
        for tc in choice.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append(
                ToolCall(
                    id=tc.id or uuid.uuid4().hex[:10],
                    name=tc.function.name,
                    arguments=args,
                )
            )
        text_out = (choice.content or "").strip()
        if not text_out:
            rc = getattr(choice, "reasoning_content", None)
            if isinstance(rc, str) and rc.strip():
                text_out = rc.strip()
        return LLMResponse(text=text_out, tool_calls=calls)
