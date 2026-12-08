"""Runtime failure reporting available to package adapters."""

from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error

__all__ = ["report_runtime_exception", "sanitized_runtime_error"]
