"""Domain errors for PearContrib.

Errors are intentionally typed so callers (CLI, engine, future adapters) can
distinguish invalid user input, blocked policy gates, and integrity failures.
"""

from __future__ import annotations


class PearContribError(Exception):
    """Base class for all PearContrib errors."""


class ConfigError(PearContribError):
    """Invalid application configuration."""


class NotFoundError(PearContribError):
    """A requested entity does not exist."""


class ConflictError(PearContribError):
    """The requested change conflicts with durable state."""


class ValidationError(PearContribError):
    """Input or domain state failed validation."""


class TransitionError(ValidationError):
    """A stage or execution status transition is not legitimate."""


class SchemaVersionError(PearContribError):
    """The database schema is newer than this code supports."""


class MigrationError(PearContribError):
    """A migration could not be applied safely."""


class ArtifactError(PearContribError):
    """An artifact operation failed."""


class ArtifactPathError(ArtifactError):
    """An artifact path would escape the artifact store."""


class ArtifactCorruptionError(ArtifactError):
    """Artifact bytes do not match their recorded integrity hash."""


class AuthorizationError(PearContribError):
    """No valid authorization covers the requested action."""


class LeaseError(PearContribError):
    """A resource lease is missing, expired, or fenced out."""


class LeaseConflict(LeaseError):
    """Another owner currently holds the resource lease."""


class LeaseExpired(LeaseError):
    """The lease has expired and must be recovered before it is reused."""


class StaleLease(LeaseError):
    """The caller presented a stale generation or lease id."""


class ReconciliationRequired(LeaseError):
    """Expired-owner reconciliation is unresolved; work admission is blocked."""


class BudgetExceeded(PearContribError):
    """A bounded attempt or spend budget has been exhausted."""


class OperationError(PearContribError):
    """A durable external operation failed a state or policy check."""


class UnknownOperationError(OperationError):
    """An operation has unknown remote effect and must be reconciled."""


class IdempotencyConflict(OperationError):
    """An idempotency key was reused with a different action or payload."""


class BackupError(PearContribError):
    """Backup or restore failed."""


class PublicationBlocked(PearContribError):
    """A publication gate or remote-state check blocked the effect."""


class UnsupportedAction(PearContribError):
    """The requested privileged or optional action is intentionally unsupported."""
