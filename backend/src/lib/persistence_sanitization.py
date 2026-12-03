"""Project-agnostic sanitation for PostgreSQL text-backed persistence."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, overload


_NUL_CHARACTER = "\x00"


@overload
def sanitize_persisted_text(value: str) -> str: ...


@overload
def sanitize_persisted_text(value: None) -> None: ...


def sanitize_persisted_text(value: str | None) -> str | None:
    """Remove characters PostgreSQL cannot store in text values."""

    if value is None:
        return None
    return value.replace(_NUL_CHARACTER, "")


def sanitize_persisted_json_value(
    value: Any, *, reject_key_collisions: bool = False, jsonb_numbers: bool = False
) -> Any:
    """Remove NUL recursively. Optionally reject key collisions or normalize JSONB numbers."""

    if jsonb_numbers and isinstance(value, float):
        # JSONB expands a positive exponent to decimal digits and drops the sign
        # of zero. Match what the JSON decoder will actually read from PostgreSQL.
        token = repr(value)
        if "e+" in token:
            return int(Decimal(token))
        return 0.0 if value == 0 else value

    if isinstance(value, str):
        return sanitize_persisted_text(value)

    if isinstance(value, Mapping):
        sanitized = {
            sanitize_persisted_text(key) if isinstance(key, str) else key:
            sanitize_persisted_json_value(
                nested_value, reject_key_collisions=reject_key_collisions, jsonb_numbers=jsonb_numbers
            )
            for key, nested_value in value.items()
        }
        if reject_key_collisions and len(sanitized) != len(value):
            raise ValueError("removing NUL produced duplicate JSON object keys")
        return sanitized

    if isinstance(value, list):
        return [
            sanitize_persisted_json_value(item, reject_key_collisions=reject_key_collisions, jsonb_numbers=jsonb_numbers)
            for item in value
        ]

    if isinstance(value, tuple):
        return tuple(
            sanitize_persisted_json_value(item, reject_key_collisions=reject_key_collisions, jsonb_numbers=jsonb_numbers)
            for item in value
        )

    return value


__all__ = ["sanitize_persisted_json_value", "sanitize_persisted_text"]
