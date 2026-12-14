"""Google Gemini adapter using the official google-genai SDK."""

from __future__ import annotations

import uuid
from typing import Any

from google import genai
from google.genai import types

from desktop_agent.actions.registry import ToolDefinition
from desktop_agent.llm.base import BaseLLMClient, ChatTurn, LLMResponse, ToolCall


def _clean_schema_for_gemini(schema: dict[str, Any]) -> dict[str, Any]:
    """Strip unsupported JSON-schema keys recursively if needed."""
    cleaned: dict[str, Any] = {}
    for k, v in schema.items():
        if k in {"default", "minimum", "maximum"}:
            continue
        if isinstance(v, dict):
            cleaned[k] = _clean_schema_for_gemini(v)
        elif isinstance(v, list):
            cleaned[k] = [_clean_schema_for_gemini(i) if isinstance(i, dict) else i for i in v]
        else:
            cleaned[k] = v
    return cleaned


class GeminiClient(BaseLLMClient):
    def __init__(self, api_key: str, model: str = "gemini-2.5-flash", temperature: float = 0.1, max_tokens: int = 4096):
        if not api_key:
            raise ValueError("GEMINI_API_KEY is not set. Add it to .env or switch provider to 'ollama'.")
        self.client = genai.Client(api_key=api_key)
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens

    def generate(
        self,
        system_prompt: str,
        messages: list[ChatTurn],
        tools: list[ToolDefinition],
    ) -> LLMResponse:
        declarations = [
            types.FunctionDeclaration(
                name=t.name,
                description=t.description,
                parameters=_clean_schema_for_gemini(t.parameters),
            )
            for t in tools
        ]
        tool_config = types.Tool(function_declarations=declarations)

        contents: list[types.Content] = []
        for turn in messages:
            parts: list[types.Part] = []
            if turn.role == "user":
                if turn.text:
                    parts.append(types.Part.from_text(text=turn.text))
                if turn.image_bytes:
                    parts.append(types.Part.from_bytes(data=turn.image_bytes, mime_type="image/jpeg"))
                contents.append(types.Content(role="user", parts=parts))
            elif turn.role == "assistant":
                if turn.text:
                    parts.append(types.Part.from_text(text=turn.text))
                for tc in turn.tool_calls:
                    parts.append(types.Part.from_function_call(name=tc.name, args=tc.arguments))
                if parts:
                    contents.append(types.Content(role="model", parts=parts))
            elif turn.role == "tool":
                for res in turn.tool_results:
                    parts.append(types.Part.from_function_response(name=res.name, response=res.output))
                if parts:
                    contents.append(types.Content(role="user", parts=parts))

        response = self.client.models.generate_content(
            model=self.model,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                tools=[tool_config],
                temperature=self.temperature,
                max_output_tokens=self.max_tokens,
            ),
        )

        text_chunks: list[str] = []
        calls: list[ToolCall] = []
        if response.candidates:
            cand = response.candidates[0]
            if cand.content and cand.content.parts:
                for part in cand.content.parts:
                    if getattr(part, "text", None):
                        text_chunks.append(part.text)
                    fc = getattr(part, "function_call", None)
                    if fc is not None:
                        calls.append(
                            ToolCall(
                                id=getattr(fc, "id", None) or uuid.uuid4().hex[:10],
                                name=fc.name,
                                arguments=dict(fc.args or {}),
                            )
                        )
        return LLMResponse(text="\n".join(text_chunks).strip(), tool_calls=calls)
