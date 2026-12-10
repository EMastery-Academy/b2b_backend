"""Provider-neutral integration errors. Vendor errors subclass these, so business code catches
only these types (e.g. ``BitrixError`` is a ``CrmError``)."""

from __future__ import annotations


class CrmError(RuntimeError):
    """The CRM refused or failed a call. ``code`` is the provider's error code, for logs only."""

    code: str = "CRM_ERROR"
    retryable: bool = False


class CrmRecordNotFound(CrmError):
    """The record is gone from the CRM (deleted, merged). Never retried."""

    code = "NOT_FOUND"


class CrmNotConfigured(RuntimeError):
    """The selected CRM provider has no credentials / endpoint."""


class CrmCapabilityUnavailable(CrmError):
    """The reachable endpoint cannot do this (missing scope or plan feature); degrade instead."""

    def __init__(self, message: str, *, code: str = "CAPABILITY_UNAVAILABLE") -> None:
        super().__init__(message)
        self.code = code
