class UpstreamError(Exception):
    """A customer system failed to answer (timeout, 5xx, rate limit, malformed response)."""


class ActionRejected(Exception):
    """A customer system answered and refused an action, for example cancelling an order
    that has shipped. `code` is the system's reason, for the agent and the audit record."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message
