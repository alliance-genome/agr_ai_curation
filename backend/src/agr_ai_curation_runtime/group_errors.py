"""Terminal curator-group refusals already reported by the owning package."""

from __future__ import annotations

class ReportedGroupRefusal(RuntimeError):
    """A package has refused this run based on authenticated membership."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self._ai_curation_sentry_captured = False


class NoEligibleActiveGroup(ReportedGroupRefusal):
    """The curator has no eligible active group."""


class MultipleEligibleActiveGroups(ReportedGroupRefusal):
    """The curator has multiple eligible active groups."""


REPORTED_GROUP_REFUSAL_CODES = (NoEligibleActiveGroup.__name__, MultipleEligibleActiveGroups.__name__)


def reported_group_refusal(error: BaseException) -> ReportedGroupRefusal | None:
    """Find the package refusal even when a nested SDK tool wrapped it."""
    from agents.exceptions import UserError

    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        if isinstance(current, ReportedGroupRefusal):
            return current
        # An independent failure during cleanup still belongs to its own reporter.
        if not isinstance(current, UserError):
            return None
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None
