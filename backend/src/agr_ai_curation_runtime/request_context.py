"""Read-only access to authenticated request context for package tools."""

from src.lib.context import get_current_active_groups

__all__ = ["get_current_active_groups"]
