"""Fixed-window rate limiting for credential endpoints.

Backed by the shared Redis client when available, so the limit holds across
workers; falls back to an in-process counter when Redis is disabled or
unreachable. Fails open on store errors -- a Redis outage must never lock
everyone out of login.
"""

import logging
import time

from app.core import redis as cache

logger = logging.getLogger(__name__)

# key -> (window_start, attempts); used only when Redis is unavailable.
_memory: dict[str, tuple[int, int]] = {}
_MEMORY_MAX_KEYS = 10_000


async def hit(key: str, limit: int, window: int) -> tuple[bool, int]:
    """Record one attempt against ``key``.

    Returns ``(allowed, retry_after_seconds)``. ``retry_after_seconds`` is
    only meaningful when ``allowed`` is False; it is 0 otherwise.
    """
    client = cache.get_client()
    if client is not None:
        try:
            # INCR + EXPIRE NX in one transaction: the TTL is set only when
            # the counter is created, giving a fixed window of ``window``s.
            async with client.pipeline() as pipe:
                pipe.incr(key)
                pipe.expire(key, window, nx=True)
                pipe.ttl(key)
                count, _, ttl = await pipe.execute()

            if count <= limit:
                return True, 0
            return False, ttl if ttl and ttl > 0 else window
        except Exception as exc:
            logger.warning("Rate limiter store failed key=%s: %s", key, exc)

    return _memory_hit(key, limit, window)


def _memory_hit(key: str, limit: int, window: int) -> tuple[bool, int]:
    """In-process fixed window; also the Redis-unavailable fallback."""
    now = int(time.time())
    window_start = now - (now % window)

    start, count = _memory.get(key, (window_start, 0))
    if start != window_start:
        start, count = window_start, 0
    count += 1

    if len(_memory) > _MEMORY_MAX_KEYS:
        for stale_key, (stale_start, _) in list(_memory.items()):
            if stale_start != window_start:
                del _memory[stale_key]

    _memory[key] = (start, count)

    if count <= limit:
        return True, 0
    return False, start + window - now
