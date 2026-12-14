"""Sliding-window conversation memory that prunes old screenshots to keep token cost low."""

from __future__ import annotations

from desktop_agent.llm.base import ChatTurn


class ConversationMemory:
    def __init__(self, max_visual_history: int = 3):
        self.max_visual_history = max(1, max_visual_history)
        self.turns: list[ChatTurn] = []

    def append(self, turn: ChatTurn) -> None:
        self.turns.append(turn)

    def build_context_messages(self) -> list[ChatTurn]:
        """Return turns with screenshots stripped from all but the latest N image turns."""
        image_indices = [idx for idx, t in enumerate(self.turns) if t.image_bytes is not None]
        keep_indices = set(image_indices[-self.max_visual_history :])

        pruned: list[ChatTurn] = []
        for idx, turn in enumerate(self.turns):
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
