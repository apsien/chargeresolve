class UpstreamError(Exception):
    """A customer system failed to answer (timeout, 5xx, rate limit, malformed response)."""


class ActionRejected(Exception):
    """A customer system answered and refused an action, for example cancelling an order
    that has shipped. `code` is the system's reason, for the agent and the audit record."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class ModelRefused(Exception):
    """The model gateway refused the call: over budget or rate, an unknown route or tenant,
    or an invalid request. `kind` is the gateway's error type. Not worth retrying at once."""

    def __init__(self, kind: str, message: str):
        super().__init__(f"{kind}: {message}")
        self.kind, self.message = kind, message


class ModelUnavailable(UpstreamError):
    """The model gateway couldn't get an answer: every model on the route failed."""
