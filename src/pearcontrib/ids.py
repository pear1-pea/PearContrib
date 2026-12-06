"""Identifiers, clocks, JSON encoding, and time helpers."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

Clock = Callable[[], datetime]


def utcnow() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


def normalize_time(value: datetime) -> datetime:
    """Normalize a datetime to UTC with microsecond precision."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_time(value: datetime) -> str:
    """Format a timestamp in a sortable, UTC ISO-8601 representation."""
    return normalize_time(value).isoformat(timespec="microseconds")


def file_stamp(value: datetime) -> str:
    """Format a compact UTC timestamp safe for file names."""
    return normalize_time(value).strftime("%Y%m%dT%H%M%S%fZ")


def parse_time(value: str) -> datetime:
    """Parse an ISO-8601 timestamp produced by :func:`format_time`."""
    parsed = datetime.fromisoformat(value)
    return normalize_time(parsed)


def new_id(prefix: str) -> str:
    """Create an opaque, prefixed identifier."""
    return f"{prefix}_{uuid4().hex}"


def canonical_json(value: Any) -> str:
    """Encode JSON deterministically for hashing and comparison."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def payload_hash(payload: Any) -> str:
    return sha256_text(canonical_json(payload))


def checkpoint_fingerprint(payload: Any) -> str:
    """Hash a structured checkpoint; domain-specific helpers build the payload."""
    return payload_hash(payload)
