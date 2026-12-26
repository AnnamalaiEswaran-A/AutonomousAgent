"""Sliding-window conversation memory plus structured persistent working memory."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from desktop_agent.llm.base import ChatTurn


@dataclass
class WorkingMemory:
    """Persistent scratchpad retained even when older screenshots are pruned."""

    findings: list[str] = field(default_factory=list)
    failed_attempts: list[str] = field(default_factory=list)
    last_action_delta: str = ""
    meta_reflections: list[str] = field(default_factory=list)

    def add_finding(self, note: str, category: str = "") -> str:
        clean = (note or "").strip()
        if not clean:
            return ""
        entry = f"[{category.strip()}] {clean}" if category.strip() else clean
        if entry not in self.findings:
            self.findings.append(entry)
        return entry

    def record_failure(self, detail: str) -> None:
        clean = (detail or "").strip()[:160]
        if clean and (not self.failed_attempts or self.failed_attempts[-1] != clean):
            self.failed_attempts.append(clean)
            if len(self.failed_attempts) > 8:
                self.failed_attempts = self.failed_attempts[-8:]

    def format_summary(self) -> str:
        lines: list[str] = []
        if self.last_action_delta:
            lines.append(f"Last action outcome: {self.last_action_delta}")
        if self.findings:
            lines.append(f"Recorded findings ({len(self.findings)}):")
            for item in self.findings[-10:]:
                lines.append(f"  - {item[:220]}")
        if self.failed_attempts:
            lines.append("Recent failed / unproductive attempts (do NOT repeat):")
            for item in self.failed_attempts[-4:]:
                lines.append(f"  - {item}")
        return "\n".join(lines)


class ConversationMemory:
    def __init__(self, max_visual_history: int = 3, max_text_turns: int = 60):
        self.max_visual_history = max(1, max_visual_history)
        self.max_text_turns = max(12, max_text_turns)
        self.turns: list[ChatTurn] = []
        self.working = WorkingMemory()

    def append(self, turn: ChatTurn) -> None:
        self.turns.append(turn)

    def build_context_messages(self) -> list[ChatTurn]:
        """Return turns with old screenshots pruned and very long runs trimmed cleanly on user-turn boundaries."""
        windowed = self.turns
        if len(self.turns) > self.max_text_turns:
            cut = len(self.turns) - self.max_text_turns
            while cut < len(self.turns) and self.turns[cut].role != "user":
                cut += 1
            if 1 <= cut < len(self.turns):
                windowed = [
                    ChatTurn(
                        role="user",
                        text=f"{self.turns[0].text}\n[Middle {cut - 1} turns archived; rely on recorded findings above]".strip(),
                    ),
                    *self.turns[cut:],
                ]

        image_indices = [idx for idx, t in enumerate(windowed) if t.image_bytes is not None]
        keep_indices = set(image_indices[-self.max_visual_history :])

        pruned: list[ChatTurn] = []
        for idx, turn in enumerate(windowed):
            if turn.image_bytes is not None and idx not in keep_indices:
                pruned.append(
                    ChatTurn(
                        role=turn.role,
                        text=f"{turn.text}\n[Earlier screenshot omitted to save context]".strip(),
                        image_bytes=None,
                        tool_calls=turn.tool_calls,
                        tool_results=turn.tool_results,
                    )
                )
            else:
                pruned.append(turn)
        return pruned
