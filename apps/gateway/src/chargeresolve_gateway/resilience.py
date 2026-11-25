"""Retry backoff and circuit breaking."""

import random
import time
import weakref
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from opentelemetry.metrics import CallbackOptions, Observation

from chargeresolve_telemetry import METER

CircuitState = Literal["closed", "open", "half_open"]
_STATE_VALUES: dict[CircuitState, int] = {"closed": 0, "half_open": 1, "open": 2}


@dataclass(frozen=True)
class RetryPolicy:
    base_delay_s: float = 0.5
    max_delay_s: float = 8.0
    # A longer retry-after means waiting is worse than falling back.
    max_retry_after_s: float = 10.0

    def delay(
        self,
        retry: int,
        retry_after_s: float | None,
        rand: Callable[[], float] = random.random,
    ) -> float | None:
        """Seconds to wait before retry number `retry` (1-based), or None to stop retrying.

        Honours the platform's retry-after when given; otherwise exponential backoff with
        full jitter, so many callers retrying at once spread out.
        """
        if retry_after_s is not None:
            return retry_after_s if retry_after_s <= self.max_retry_after_s else None
        return rand() * min(self.max_delay_s, self.base_delay_s * 2.0 ** (retry - 1))


class CircuitBreaker:
    """Stops calling a failing platform and model for a cooldown, then probes once.

    closed: calls flow; `failure_threshold` consecutive failures open the circuit.
    open: calls are skipped (the executor falls back) until `cooldown_s` has passed.
    half_open: one probe call is allowed; success closes the circuit, failure reopens it.
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        cooldown_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._failure_threshold = failure_threshold
        self._cooldown_s = cooldown_s
        self._clock = clock
        self._state: CircuitState = "closed"
        self._failures = 0
        self._opened_at = 0.0
        self._probe_in_flight = False

    @property
    def state(self) -> CircuitState:
        if self._state == "open" and self._clock() - self._opened_at >= self._cooldown_s:
            self._state = "half_open"
            self._probe_in_flight = False
        return self._state

    def allow(self) -> bool:
        state = self.state
        if state == "closed":
            return True
        if state == "half_open" and not self._probe_in_flight:
            self._probe_in_flight = True
            return True
        return False

    def record_success(self) -> None:
        self._state = "closed"
        self._failures = 0
        self._probe_in_flight = False

    def record_failure(self) -> None:
        self._failures += 1
        if self._state == "half_open" or self._failures >= self._failure_threshold:
            self._state = "open"
            self._opened_at = self._clock()
            self._probe_in_flight = False


class CircuitBreakers:
    """One breaker per platform and model, created on first use. Per gateway process."""

    def __init__(self, factory: Callable[[], CircuitBreaker] = CircuitBreaker):
        self._factory = factory
        self._breakers: dict[tuple[str, str], CircuitBreaker] = {}
        _all.add(self)

    def get(self, platform: str, model: str) -> CircuitBreaker:
        key = (platform, model)
        if key not in self._breakers:
            self._breakers[key] = self._factory()
        return self._breakers[key]


_all: "weakref.WeakSet[CircuitBreakers]" = weakref.WeakSet()


def _states(options: CallbackOptions) -> Iterable[Observation]:
    for breakers in list(_all):
        for (platform, model), breaker in list(breakers._breakers.items()):
            attributes = {"platform": platform, "model": model}
            yield Observation(_STATE_VALUES[breaker.state], attributes)


METER.create_observable_gauge(
    "llm.circuit_state",
    [_states],
    description="Each platform and model's circuit: 0 closed, 1 half open, 2 open",
)
