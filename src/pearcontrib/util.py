"""Shared low-level utilities."""

from __future__ import annotations

from .errors import ValidationError


class _Unset:
    def __repr__(self) -> str:
        return "UNSET"


UNSET = _Unset()


def require_text(value: str | None, field: str) -> str:
    if value is None or not value.strip():
        raise ValidationError(f"{field} must be non-empty")
    return value.strip()


def require_text_sequence(values, field: str) -> list[str]:
    if isinstance(values, str):
        raise ValidationError(f"{field} must be a sequence, not a single string")
    return [require_text(value, field) for value in values]
