class DomainError(Exception):
    """Base class for business-level errors that can be mapped at the edge."""


class NotFoundError(DomainError):
    pass


class ConflictError(DomainError):
    pass


class ValidationError(DomainError):
    """A request payload is well-formed but violates a domain rule."""


DomainValidationError = ValidationError


class IntegrationUnavailableError(DomainError):
    pass


class CheckoutInProgressError(ConflictError):
    """A checkout under the same idempotency key is still being prepared; retry shortly."""


class IdempotencyKeyReusedError(ConflictError):
    """An idempotency key was replayed with a different request body."""


class DuplicateIdempotencyKeyError(ConflictError):
    """A concurrent request already inserted a payment intent with this key."""


class CheckoutKeyExpiredError(ConflictError):
    """The checkout under this idempotency key already failed or was cancelled; use a new key."""


class ProductNotFreeError(ConflictError):
    """Free enrollment was requested for a product whose checkout price is not zero."""


class WaitlistedConflictError(ConflictError):
    """A live-diploma cohort was closed or full; the customer was added to its waitlist."""


class IncentiveRejectedError(ConflictError):
    """A coupon or voucher can no longer be applied as quoted (`code`: e.g. coupon_expired)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class OrderNotCancellableError(ConflictError):
    """A paid or otherwise finalized order cannot be cancelled without a refund."""

    def __init__(self, current_status: str) -> None:
        super().__init__(f"Order in status '{current_status}' cannot be cancelled")
        self.current_status = current_status
