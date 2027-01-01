"""Frozen, environment-backed review limits. These never judge scientific content."""

from dataclasses import asdict, dataclass
from src.lib.openai_agents.config import get_validation_review_limits


TOKEN_USAGE_BUCKETS = frozenset({"initial_tokens", "reconsideration_tokens", "reviewer_tokens"})


@dataclass(frozen=True)
class ReviewLimits:
    attempts_per_target: int
    extraction_attempts_per_entry: int
    reviewer_turns: int | None
    reviewer_tools: int | None
    deadline_seconds: int | None
    warning_percent: int
    critical_percent: int
    instruction_chars: int
    packet_bytes: int
    lease_seconds: int
    followup_max_turns: int = 16
    max_followup_rounds: int = 3
    max_repeated_tool_calls: int = 3

    @classmethod
    def configured(cls):
        return cls(**get_validation_review_limits())

    @classmethod
    def from_policy(cls, policy):
        """Hydrate a persisted episode policy, filling legacy missing keys with frozen defaults."""
        return cls(**policy)

    def snapshot(self):
        return asdict(self)

    def allowances(self, *, targets: int, episodes: int):
        if min(targets, episodes) < 0:
            raise ValueError("Budget cardinalities must be nonnegative")
        return {
            "extra_attempts": None,
            "reviewer_turns": None if self.reviewer_turns is None else episodes * self.reviewer_turns,
            "reviewer_tools": None if self.reviewer_tools is None else episodes * self.reviewer_tools,
        }
