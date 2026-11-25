from chargeresolve_gateway.resilience import CircuitBreaker, RetryPolicy


def test_backoff_grows_exponentially_with_full_jitter_and_a_cap() -> None:
    policy = RetryPolicy(base_delay_s=0.5, max_delay_s=8.0)

    assert [policy.delay(n, None, rand=lambda: 1.0) for n in (1, 2, 3, 6)] == [0.5, 1.0, 2.0, 8.0]
    assert policy.delay(3, None, rand=lambda: 0.0) == 0.0


def test_retry_after_is_used_unless_too_long() -> None:
    policy = RetryPolicy(max_retry_after_s=10)

    assert policy.delay(1, 4.0) == 4.0
    assert policy.delay(1, 11.0) is None


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_circuit_opens_after_consecutive_failures_and_recovers_after_probe() -> None:
    clock = Clock()
    breaker = CircuitBreaker(failure_threshold=3, cooldown_s=30, clock=clock)

    for _ in range(3):
        assert breaker.allow()
        breaker.record_failure()
    assert breaker.state == "open"
    assert not breaker.allow()

    clock.now = 30
    assert breaker.state == "half_open"
    assert breaker.allow()  # the single probe
    assert not breaker.allow()
    breaker.record_success()
    assert breaker.state == "closed"
    assert breaker.allow()


def test_failed_probe_reopens_the_circuit() -> None:
    clock = Clock()
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=30, clock=clock)
    breaker.record_failure()

    clock.now = 30
    assert breaker.allow()
    breaker.record_failure()

    assert breaker.state == "open"
    clock.now = 59
    assert not breaker.allow()


def test_success_resets_the_failure_count() -> None:
    breaker = CircuitBreaker(failure_threshold=3)
    breaker.record_failure()
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()

    assert breaker.state == "closed"
