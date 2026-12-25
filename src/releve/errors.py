"""The failure vocabulary.

Every error this package raises on purpose derives from `ReleveError`.
Anything else escaping a function is a bug and is allowed to crash loudly.
"""

from __future__ import annotations

from datetime import datetime


class ReleveError(Exception):
    """Base class for every error raised on purpose by this package."""


class ConfigError(ReleveError):
    """The configuration file or environment is invalid."""


class StoreError(ReleveError):
    """The local database cannot be used as it is."""


class SyncAlreadyRunningError(ReleveError):
    """Another process is already running a sync pass on the same database."""


class GatewayError(ReleveError):
    """The MyElectricalData gateway did not give a usable answer."""


class GatewayUnreachableError(GatewayError):
    """No answer came back (connection refused, timeout, TLS failure...)."""


class WindowRejectedError(GatewayError):
    """The date window itself is refused: by the gateway, or by Enedis for its period."""


class PeriodRefusedError(WindowRejectedError):
    """Enedis refuses the window for its period: it starts before what Enedis holds for
    the meter — its activation, the day a load curve started being collected, the history
    Enedis keeps. The days after that one are held, and refused along with the others."""


class NotFoundError(GatewayError):
    """Nothing is held for the request: not published yet, or never."""


class AuthError(GatewayError):
    """The token is refused, or the usage point is not the account's to read."""


class RetryLaterError(GatewayError):
    """No call may be sent before `retry_at`."""

    def __init__(self, message: str, retry_at: datetime) -> None:
        super().__init__(message)
        self.retry_at = retry_at


class QuotaExhaustedError(RetryLaterError):
    """Refused LOCALLY by the quota governor — nothing was sent upstream."""


class ThrottledError(RetryLaterError):
    """Refused UPSTREAM — the gateway or Enedis throttled the call."""


class GatewayQuotaSpentError(ThrottledError):
    """Refused UPSTREAM because the gateway's own daily quota is spent."""


class ExportError(ReleveError):
    """An exporter could not deliver."""


class ExportAuthError(ExportError):
    """The sink refused releve's credentials."""
