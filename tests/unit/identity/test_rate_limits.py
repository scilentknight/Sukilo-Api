"""Test authentication rate-limit behavior."""

from datetime import UTC, datetime, timedelta

import pytest
from redis.exceptions import ConnectionError

from app.modules.identity.rate_limits import (
    InMemoryRateLimiter,
    RateLimitExceeded,
    RateLimitPolicy,
    RateLimitUnavailable,
    RedisRateLimiter,
)


def test_in_memory_rate_limit_returns_retry_after() -> None:
    """Reject requests beyond a fixed-window policy."""
    now = datetime(2026, 10, 12, tzinfo=UTC)
    limiter = InMemoryRateLimiter(clock=lambda: now)
    policy = RateLimitPolicy(limit=2, window=timedelta(seconds=60))
    limiter.check("otp:destination:value", policy)
    limiter.check("otp:destination:value", policy)
    with pytest.raises(RateLimitExceeded) as error:
        limiter.check("otp:destination:value", policy)
    assert error.value.retry_after_seconds == 60


class UnavailableRedis:
    """Simulate a configured Redis instance that cannot be reached."""

    def eval(self, *args: object) -> list[int]:
        """Raise the client's transport failure."""
        del args
        raise ConnectionError("Refused")


def test_redis_rate_limit_fails_closed_when_unavailable() -> None:
    """Translate a Redis connection failure without allowing the request."""
    limiter = RedisRateLimiter(UnavailableRedis())
    with pytest.raises(RateLimitUnavailable, match="temporarily unavailable"):
        limiter.check("otp:destination:value", RateLimitPolicy(5, timedelta(minutes=5)))
