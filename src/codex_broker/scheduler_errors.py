from __future__ import annotations


class ActiveTurnError(RuntimeError):
    pass


class NotFoundError(RuntimeError):
    pass


class ConflictError(RuntimeError):
    pass


class DigestMismatch(ConflictError):
    def __init__(self, bundle_id: str | None, expected: str, actual: str | None) -> None:
        super().__init__("bundle_digest_mismatch")
        self.details = {"bundleId": bundle_id, "expectedDigest": expected, "actualDigest": actual}
