"""Error taxonomy for the signage proofreading service."""


class SignageError(Exception):
    """Base class for all service errors."""


class InvalidInput(SignageError):
    """Caller supplied malformed or semantically invalid input."""


class NotFound(SignageError):
    """The requested record does not exist."""


class AmbiguousLookup(SignageError):
    """A locator matched more than one item; refusing to guess."""


class Unauthorized(SignageError):
    """The actor is not allowed to perform this operation."""


class InvalidState(SignageError):
    """The record exists but the operation is not valid in its current state."""


class CryptoError(SignageError):
    """Authenticated decryption failed (tampering or wrong key/AAD)."""


class KeyUnavailable(SignageError):
    """The KMS key was destroyed or never existed.  This is the expected
    failure mode after a redaction: sealed data may still exist in immutable
    backups, but no key material can ever be recovered."""


class AnnotationUnavailable(SignageError):
    """The annotation for this manuscript is redacted, absent, or unreadable."""


class IntegrityError(SignageError):
    """A stored record failed an integrity or binding check."""
