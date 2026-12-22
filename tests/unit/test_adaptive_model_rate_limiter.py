"""Unit tests for AdaptiveModelRateLimiter, KeyCooldownPool, and ModelRouter integration."""

from __future__ import annotations

import threading
import unittest

from agent_core.errors import (
    ProviderAuthenticationError,
    ProviderInvalidRequestError,
    ProviderRateLimitError,
    ProviderUnavailableError,
)
from agent_core.providers import (
    AdaptiveModelRateLimiter,
    KeyCooldownPool,
    MockProvider,
    MockScriptEntry,
    ModelMessage,
    ModelRequest,
    ModelRouter,
    ProviderConfig,
    ProviderRegistry,
    RateLimitPolicy,
    RetryPolicy,
)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self._lock = threading.Lock()
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            self.now += seconds

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.now += seconds


class TestAdaptiveModelRateLimiter(unittest.TestCase):
    def test_disabled_by_default_never_sleeps(self) -> None:
        clock = _FakeClock()
        limiter = AdaptiveModelRateLimiter(clock=clock, sleeper=clock.sleep)
        self.assertFalse(limiter.policy.enabled)
        self.assertEqual(limiter.acquire("gemini", "gemini-4-hydrogen"), 0.0)
        self.assertEqual(
            limiter.record_error("gemini", "gemini-4-hydrogen", ProviderRateLimitError("429")),
            0.0,
        )
        limiter.record_success("gemini", "gemini-4-hydrogen")
        self.assertEqual(clock.sleeps, [])

    def test_policy_validation(self) -> None:
        with self.assertRaises(ValueError):
            RateLimitPolicy(min_interval_seconds=-1.0).validate()
        with self.assertRaises(ValueError):
            RateLimitPolicy(min_interval_seconds=2.0, max_interval_seconds=1.0).validate()
        with self.assertRaises(ValueError):
            RateLimitPolicy(backoff_multiplier=0.5).validate()
        with self.assertRaises(ValueError):
            RateLimitPolicy(recovery_factor=0.0).validate()
        with self.assertRaises(ValueError):
            RateLimitPolicy(success_streak_to_recover=0).validate()

    def test_baseline_pacing_and_per_model_isolation(self) -> None:
        clock = _FakeClock()
        limiter = AdaptiveModelRateLimiter(
            RateLimitPolicy(enabled=True, min_interval_seconds=1.0, max_interval_seconds=10.0),
            clock=clock,
            sleeper=clock.sleep,
        )
        self.assertEqual(limiter.acquire("gemini", "model-a"), 0.0)
        self.assertEqual(limiter.acquire("gemini", "model-a"), 1.0)
        # model-b is completely independent of model-a
        self.assertEqual(limiter.acquire("gemini", "model-b"), 0.0)
        self.assertEqual(clock.sleeps, [1.0])

    def test_aimd_backoff_on_429_and_503(self) -> None:
        clock = _FakeClock()
        limiter = AdaptiveModelRateLimiter(
            RateLimitPolicy(
                enabled=True,
                min_interval_seconds=0.5,
                max_interval_seconds=4.0,
                backoff_multiplier=2.0,
            ),
            clock=clock,
            sleeper=clock.sleep,
        )
        cd1 = limiter.record_error("gemini", "m1", ProviderRateLimitError("rate limited"))
        self.assertEqual(cd1, 1.0)
        cd2 = limiter.record_error("gemini", "m1", ProviderUnavailableError("overloaded 503"))
        self.assertEqual(cd2, 2.0)
        cd3 = limiter.record_error("gemini", "m1", ProviderRateLimitError("still limited"))
        self.assertEqual(cd3, 4.0)
        # Clamped at max_interval_seconds
        cd4 = limiter.record_error("gemini", "m1", ProviderRateLimitError("still limited"))
        self.assertEqual(cd4, 4.0)

        snap = limiter.snapshot()["gemini/m1"]
        self.assertEqual(snap["current_interval_seconds"], 4.0)
        self.assertEqual(snap["throttled_count"], 4)
        self.assertEqual(snap["success_streak"], 0)
        self.assertEqual(snap["cooldown_remaining_seconds"], 4.0)

    def test_retry_after_precedence_and_cap(self) -> None:
        clock = _FakeClock()
        limiter = AdaptiveModelRateLimiter(
            RateLimitPolicy(
                enabled=True,
                min_interval_seconds=0.0,
                initial_backoff_seconds=1.0,
                max_interval_seconds=10.0,
                max_retry_after_seconds=15.0,
            ),
            clock=clock,
            sleeper=clock.sleep,
        )
        err = ProviderRateLimitError("429")
        err.retry_after_seconds = 7.5
        cd = limiter.record_error("gemini", "m1", err)
        self.assertEqual(cd, 7.5)
        self.assertEqual(limiter.acquire("gemini", "m1"), 7.5)

        # Details dict fallback + max_retry_after_seconds cap
        err2 = ProviderRateLimitError("429", details={"retry_after_seconds": 120.0})
        cd2 = limiter.record_error("gemini", "m1", err2)
        self.assertEqual(cd2, 15.0)

    def test_non_throttle_errors_ignored(self) -> None:
        clock = _FakeClock()
        limiter = AdaptiveModelRateLimiter(
            RateLimitPolicy(enabled=True, min_interval_seconds=0.5),
            clock=clock,
            sleeper=clock.sleep,
        )
        self.assertEqual(
            limiter.record_error("gemini", "m1", ProviderInvalidRequestError("bad req")),
            0.0,
        )
        self.assertEqual(
            limiter.record_error("gemini", "m1", ProviderAuthenticationError("bad key")),
            0.0,
        )
        self.assertEqual(limiter.snapshot(), {})

    def test_gradual_recovery_on_success_streak(self) -> None:
        clock = _FakeClock()
        limiter = AdaptiveModelRateLimiter(
            RateLimitPolicy(
                enabled=True,
                min_interval_seconds=1.0,
                max_interval_seconds=10.0,
                backoff_multiplier=4.0,
                recovery_factor=0.5,
                success_streak_to_recover=3,
            ),
            clock=clock,
            sleeper=clock.sleep,
        )
        limiter.record_throttle("gemini", "m1")  # interval -> 4.0
        self.assertEqual(limiter.snapshot()["gemini/m1"]["current_interval_seconds"], 4.0)

        limiter.record_success("gemini", "m1")
        limiter.record_success("gemini", "m1")
        self.assertEqual(limiter.snapshot()["gemini/m1"]["current_interval_seconds"], 4.0)

        limiter.record_success("gemini", "m1")  # streak hit 3 -> 2.0
        self.assertEqual(limiter.snapshot()["gemini/m1"]["current_interval_seconds"], 2.0)

        for _ in range(3):
            limiter.record_success("gemini", "m1")
        self.assertEqual(limiter.snapshot()["gemini/m1"]["current_interval_seconds"], 1.0)

        # Clamped at min_interval_seconds
        for _ in range(3):
            limiter.record_success("gemini", "m1")
        self.assertEqual(limiter.snapshot()["gemini/m1"]["current_interval_seconds"], 1.0)

    def test_thread_safety_serializes_slots(self) -> None:
        clock = _FakeClock(start=0.0)
        recorded_waits: list[float] = []
        wait_lock = threading.Lock()

        def record_sleep(sec: float) -> None:
            with wait_lock:
                recorded_waits.append(sec)

        limiter = AdaptiveModelRateLimiter(
            RateLimitPolicy(enabled=True, min_interval_seconds=0.25),
            clock=clock,
            sleeper=record_sleep,
        )
        results: list[float] = []
        res_lock = threading.Lock()

        def worker() -> None:
            w = limiter.acquire("gemini", "shared")
            with res_lock:
                results.append(w)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        self.assertEqual(sorted(results), [0.0, 0.25, 0.5, 0.75, 1.0, 1.25])
        snap = limiter.snapshot()["gemini/shared"]
        self.assertEqual(snap["requests_acquired"], 6)
        self.assertAlmostEqual(snap["total_wait_seconds"], 3.75)


class TestKeyCooldownPool(unittest.TestCase):
    def test_rotation_cooldown_and_redaction(self) -> None:
        clock = _FakeClock()
        k1 = "AIzaSySecretKeyOne1111"
        k2 = "AIzaSySecretKeyTwo2222"
        k3 = "AIzaSySecretKeyThr3333"
        pool = KeyCooldownPool([k1, k2, k2, "  ", k3], clock=clock, default_cooldown_seconds=10.0)
        self.assertEqual(len(pool), 3)

        # Redaction invariant
        text_repr = repr(pool) + str(pool) + str(pool.snapshot())
        for secret in (k1, k2, k3):
            self.assertNotIn(secret, text_repr)

        idx0, val0 = pool.acquire()
        self.assertEqual((idx0, val0), (0, k1))
        pool.mark_cooldown(idx0, retry_after_seconds=20.0)

        idx1, val1 = pool.acquire()
        self.assertEqual((idx1, val1), (1, k2))
        pool.mark_success(idx1)
        pool.mark_cooldown(k2, seconds=5.0)
        pool.mark_cooldown(2, seconds=5.0)

        # All cooling down
        self.assertIsNone(pool.acquire())
        self.assertEqual(pool.soonest_available_in(), 5.0)

        clock.advance(5.0)
        got = pool.acquire()
        self.assertIsNotNone(got)
        self.assertIn(got[1], (k2, k3))


class TestModelRouterIntegration(unittest.TestCase):
    def test_router_invokes_rate_limiter_on_generate(self) -> None:
        clock = _FakeClock()
        limiter = AdaptiveModelRateLimiter(
            RateLimitPolicy(
                enabled=True,
                min_interval_seconds=0.5,
                max_interval_seconds=5.0,
                backoff_multiplier=2.0,
            ),
            clock=clock,
            sleeper=clock.sleep,
        )
        err = ProviderRateLimitError("rate limit")
        err.retry_after_seconds = 3.0
        provider = MockProvider(
            name="mock",
            script=[
                MockScriptEntry(error=err),
                MockScriptEntry(content="ok-1"),
                MockScriptEntry(content="ok-2"),
            ],
        )
        registry = ProviderRegistry()
        registry.register(
            provider, ProviderConfig(name="mock", kind="mock", default_model="mock-fast")
        )
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            retry_policy=RetryPolicy(max_attempts=2, base_delay_seconds=0.1, max_delay_seconds=5.0),
            sleep=clock.sleep,
            rate_limiter=limiter,
        )
        self.assertIs(router.rate_limiter, limiter)

        req1 = ModelRequest(
            request_id="req-rl-1", messages=(ModelMessage(role="user", content="hi"),)
        )
        res1 = router.generate(req1)
        self.assertEqual(res1.response.content, "ok-1")
        req2 = ModelRequest(
            request_id="req-rl-2", messages=(ModelMessage(role="user", content="hi again"),)
        )
        res2 = router.generate(req2)
        self.assertEqual(res2.response.content, "ok-2")

        snap = limiter.snapshot()["mock/mock-fast"]
        self.assertEqual(snap["requests_acquired"], 3)
        self.assertEqual(snap["success_streak"], 2)

    def _generate_with_script(
        self, script: list[MockScriptEntry]
    ) -> tuple[dict[str, object], Exception | None]:
        """Run one routed call and return the limiter snapshot and any error raised."""
        clock = _FakeClock()
        limiter = AdaptiveModelRateLimiter(
            RateLimitPolicy(enabled=True, min_interval_seconds=0.5, max_interval_seconds=60.0),
            clock=clock,
            sleeper=clock.sleep,
        )
        registry = ProviderRegistry()
        registry.register(
            MockProvider(name="mock", script=script),
            ProviderConfig(name="mock", kind="mock", default_model="mock-fast"),
        )
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            sleep=clock.sleep,
            rate_limiter=limiter,
        )
        raised: Exception | None = None
        try:
            router.generate(
                ModelRequest(request_id="req", messages=(ModelMessage(role="user", content="hi"),))
            )
        except ProviderRateLimitError as exc:
            raised = exc
        return limiter.snapshot()["mock/mock-fast"], raised

    def test_throttle_followed_by_successful_retry_still_backs_off(self) -> None:
        for error in (ProviderRateLimitError("429"), ProviderUnavailableError("503")):
            with self.subTest(error=type(error).__name__):
                snap, raised = self._generate_with_script(
                    [MockScriptEntry(error=error), MockScriptEntry(content="ok")]
                )
                self.assertIsNone(raised)
                self.assertEqual(snap["requests_acquired"], 2)
                self.assertEqual(snap["throttled_count"], 1)
                self.assertEqual(snap["current_interval_seconds"], 1.0)  # doubled from 0.5
                self.assertEqual(snap["success_streak"], 1)

    def test_exhausted_retries_record_each_failure_once(self) -> None:
        snap, raised = self._generate_with_script(
            [MockScriptEntry(error=ProviderRateLimitError("429")) for _ in range(10)]
        )
        self.assertIsNotNone(raised)
        self.assertGreater(snap["requests_acquired"], 1)
        self.assertEqual(snap["throttled_count"], snap["requests_acquired"])


if __name__ == "__main__":
    unittest.main()
