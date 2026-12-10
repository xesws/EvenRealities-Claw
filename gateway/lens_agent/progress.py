"""The optional per-conversation HUD snapshot on the Lens Agent protocol."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class HudProgress:
    turn: int
    model_round: int = 0
    context_tokens: int | None = None
    context_limit: int | None = None
    fresh: bool = False

    def to_wire(self) -> dict:
        return {
            "turn": self.turn, "modelRound": self.model_round,
            "contextTokens": self.context_tokens, "contextLimit": self.context_limit,
            "fresh": self.fresh,
        }

    @classmethod
    def from_wire(cls, value: object) -> HudProgress | None:
        if not isinstance(value, dict):
            return None
        turn = value.get("turn")
        model_round = value.get("modelRound")
        if type(turn) is not int or turn < 0 or type(model_round) is not int or model_round < 0:
            return None
        used = value.get("contextTokens")
        limit = value.get("contextLimit")
        used = used if type(used) is int and used > 0 else None
        limit = limit if type(limit) is int and limit > 0 else None
        return cls(turn, model_round, used, limit, used is not None and value.get("fresh") is True)
