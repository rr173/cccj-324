"""Domain errors and their HTTP mapping."""

from __future__ import annotations


class DomainError(Exception):
    status_code = 400
    code = "bad_request"

    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class ValidationError(DomainError):
    status_code = 422
    code = "validation_error"


class NotFound(DomainError):
    status_code = 404
    code = "not_found"


class ConflictError(DomainError):
    status_code = 409
    code = "conflict"


class CoverageError(DomainError):
    """The order has minutes that are not covered by both roles."""

    status_code = 422
    code = "incomplete_coverage"


class OverlapConflict(DomainError):
    """A worker would be paid twice for the same minute."""

    status_code = 409
    code = "worker_time_overlap"

    def __init__(self, message: str, *, details: dict):
        super().__init__(message, details=details)


class UnpricedError(DomainError):
    status_code = 422
    code = "missing_price"
