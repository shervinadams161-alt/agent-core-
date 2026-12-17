"""Fixed-window rate limiter: decisions, headers, window rollover and eviction."""

from __future__ import annotations

import threading

import pytest

from agent_core.observability.ratelimit import FixedWindowRateLimiter


class _Clock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class TestDecisions:
    def test_requests_within_the_limit_are_allowed(self) -> None:
        limiter = FixedWindowRateLimiter(3, time_fn=_Clock())
        decisions = [limiter.check("1.2.3.4") for _ in range(3)]
        assert [d.allowed for d in decisions] == [True, True, True]
        assert [d.remaining for d in decisions] == [2, 1, 0]
        assert all(d.limit == 3 for d in decisions)

    def test_the_request_over_the_limit_is_refused_and_still_counted(self) -> None:
        limiter = FixedWindowRateLimiter(2, time_fn=_Clock())
        limiter.check("c")
        limiter.check("c")
        refused = limiter.check("c")
        assert refused.allowed is False
        assert refused.remaining == 0
        # Counting continues, so hammering does not shorten the window.
        assert limiter.check("c").allowed is False

    def test_clients_have_independent_windows(self) -> None:
        limiter = FixedWindowRateLimiter(1, time_fn=_Clock())
        assert limiter.check("a").allowed is True
        assert limiter.check("b").allowed is True
        assert limiter.check("a").allowed is False

    def test_reset_seconds_counts_down_to_the_window_end(self) -> None:
        clock = _Clock(100.0)
        limiter = FixedWindowRateLimiter(5, window_seconds=60.0, time_fn=clock)
        assert limiter.check("c").reset_seconds == 60
        clock.now = 159.2
        assert limiter.check("c").reset_seconds == 1

    @pytest.mark.parametrize(
        "start",
        [
            100.0,
            # A fresh window must report the full window, never window + 1:
            # on these monotonic timestamps ``(start + 60.0) - start`` rounds up
            # (e.g. to 60.000000000000114) and a naive ceil yields 61.
            1000.0869388326295,
            1000.4679077429008,
            2000.7135759691644,
        ],
    )
    def test_reset_seconds_on_a_fresh_window_is_exactly_the_window(self, start: float) -> None:
        limiter = FixedWindowRateLimiter(5, window_seconds=60.0, time_fn=_Clock(start))
        decision = limiter.check("c")
        assert decision.allowed is True
        assert decision.reset_seconds == 60
        assert decision.headers()["X-RateLimit-Reset"] == "60"

    def test_reset_seconds_stays_correct_across_a_window_rollover(self) -> None:
        # The same monotonic range where the old formula produced 61: after
        # the window rolls over, the new window must again report 60, and the
        # ceiling contract must hold as it counts down.
        clock = _Clock(1000.0869388326295)
        limiter = FixedWindowRateLimiter(5, window_seconds=60.0, time_fn=clock)
        assert limiter.check("c").reset_seconds == 60
        clock.now += 0.5
        assert limiter.check("c").reset_seconds == 60  # ceil(59.5)
        clock.now += 59.7  # 60.2 s after the window started -> rollover
        fresh = limiter.check("c")
        assert fresh.reset_seconds == 60
        assert fresh.headers()["X-RateLimit-Reset"] == "60"

    def test_headers(self) -> None:
        limiter = FixedWindowRateLimiter(2, time_fn=_Clock())
        headers = limiter.check("c").headers()
        assert headers == {
            "X-RateLimit-Limit": "2",
            "X-RateLimit-Remaining": "1",
            "X-RateLimit-Reset": "60",
        }

    def test_limit_must_be_positive(self) -> None:
        with pytest.raises(ValueError):
            FixedWindowRateLimiter(0)

    def test_properties(self) -> None:
        limiter = FixedWindowRateLimiter(7, window_seconds=30.0, time_fn=_Clock())
        assert limiter.limit == 7
        assert limiter.window_seconds == 30.0


class TestWindowRollover:
    def test_a_new_window_starts_after_the_old_one_expires(self) -> None:
        clock = _Clock(0.0)
        limiter = FixedWindowRateLimiter(1, window_seconds=60.0, time_fn=clock)
        assert limiter.check("c").allowed is True
        assert limiter.check("c").allowed is False
        clock.now = 59.999
        assert limiter.check("c").allowed is False
        clock.now = 60.0
        assert limiter.check("c").allowed is True

    def test_a_new_window_does_not_extend_the_old_one(self) -> None:
        # Classic fixed-window behaviour: the window is anchored at the first
        # request, not at the last refused one.
        clock = _Clock(0.0)
        limiter = FixedWindowRateLimiter(2, window_seconds=10.0, time_fn=clock)
        limiter.check("c")
        clock.now = 9.0
        limiter.check("c")
        clock.now = 10.0
        assert limiter.check("c").allowed is True


class TestMemoryBound:
    def test_expired_windows_are_dropped_before_live_ones(self) -> None:
        clock = _Clock(0.0)
        limiter = FixedWindowRateLimiter(10, window_seconds=60.0, time_fn=clock, max_clients=2)
        limiter.check("old-1")
        limiter.check("old-2")
        clock.now = 61.0
        limiter.check("new-1")
        limiter.check("new-2")
        assert limiter.tracked_clients() == 2
        # the newest client is still counted (its window is live)
        assert limiter.check("new-2").allowed is True

    def test_live_windows_are_evicted_least_recent_first(self) -> None:
        limiter = FixedWindowRateLimiter(10, time_fn=_Clock(), max_clients=3)
        for client in ("a", "b", "c", "d"):
            limiter.check(client)
        assert limiter.tracked_clients() == 3
        # "a" was evicted, so it is treated as a first-time client again
        assert limiter.check("a").remaining == 9

    def test_reset_forgets_every_window(self) -> None:
        limiter = FixedWindowRateLimiter(1, time_fn=_Clock())
        limiter.check("c")
        limiter.reset()
        assert limiter.tracked_clients() == 0
        assert limiter.check("c").allowed is True

    def test_concurrent_checks_never_exceed_the_limit(self) -> None:
        limiter = FixedWindowRateLimiter(50, time_fn=_Clock())
        allowed: list[bool] = []
        lock = threading.Lock()

        def worker() -> None:
            for _ in range(25):
                decision = limiter.check("shared")
                with lock:
                    allowed.append(decision.allowed)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sum(allowed) == 50
