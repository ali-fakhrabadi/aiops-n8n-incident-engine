"""A ceiling on alert deliveries, so a runaway sender cannot occupy the database."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from typing import Annotated, cast

from fastapi import Depends, HTTPException, Request, status

from aiops.api.auth import require_ingest_token


class TokenBucket:
    """`per_minute` on average, with bursts up to as many at once; 0 is no limit.

    In this process's memory: with several API replicas, each allows its own share.
    """

    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._capacity = float(per_minute)
        self._per_second = per_minute / 60
        self._clock = clock
        self._tokens = self._capacity
        self._updated = clock()

    def take(self) -> float:
        """Take one token: 0.0, or the seconds until there is one."""
        if self._capacity == 0:
            return 0.0
        now = self._clock()
        earned = (now - self._updated) * self._per_second
        self._tokens = min(self._capacity, self._tokens + earned)
        self._updated = now
        if self._tokens >= 1:
            self._tokens -= 1
            return 0.0
        return (1 - self._tokens) / self._per_second


async def require_ingest_capacity(
    request: Request, _authenticated: Annotated[None, Depends(require_ingest_token)]
) -> None:
    """After the token check, so a stranger cannot use up Alertmanager's share."""
    wait = cast("TokenBucket", request.app.state.ingest_bucket).take()
    if wait > 0:
        # Not 429: Alertmanager gives a delivery up on any 4xx, and retries it on 5xx.
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Too many deliveries; retry.",
            headers={"Retry-After": str(math.ceil(wait))},
        )
