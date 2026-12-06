"""Shared errors for the execution-only benchmark API."""


class BenchmarkCatalogError(ValueError):
    """A suite, catalog, or resolved plan is invalid."""


class StaleBenchmarkRouteError(BenchmarkCatalogError):
    """A frozen cell route no longer matches the current model catalog."""

    def __init__(
        self,
        message: str,
        *,
        slot: str,
        provider: str,
        model: str,
        replacement_model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        super().__init__(message)
        self.slot = slot
        self.provider = provider
        self.model = model
        self.replacement_model = replacement_model
        self.reasoning_effort = reasoning_effort

    @staticmethod
    def _truncate(value: str, limit: int) -> str:
        if len(value) <= limit:
            return value
        if limit > 3:
            return f"{value[: limit - 3]}..."
        return value[:limit]

    def bounded_slot_and_detail(self, max_chars: int) -> tuple[str, str]:
        """Return ``(slot, detail)`` bounded to ``max_chars`` while keeping model IDs."""
        prefix = "Frozen route slot '"
        if self.replacement_model is not None:
            suffix = (
                f"' asks for model '{self.model}', which the model catalog "
                f"replaced with '{self.replacement_model}'; "
                "prepare a new benchmark plan."
            )
        elif self.reasoning_effort is not None:
            suffix = (
                f"' requests unsupported reasoning effort '{self.reasoning_effort}' "
                f"for model '{self.model}'; prepare a new benchmark plan."
            )
        else:
            suffix = (
                f"' uses unavailable provider/model route '{self.provider}/{self.model}'; "
                "prepare a new benchmark plan."
            )
        bounded_slot = self._truncate(self.slot, max_chars)
        detail_slot = self._truncate(
            self.slot, max(0, max_chars - len(prefix) - len(suffix))
        )
        detail = f"{prefix}{detail_slot}{suffix}"
        if len(detail) > max_chars:
            detail = detail[:max_chars]
        return bounded_slot, detail
