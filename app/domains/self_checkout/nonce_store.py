"""Replay-prevention nonce store backed by Redis, or memory when Redis is disabled."""

import asyncio
import logging
import time

from app.core import redis as _cache
from app.core.config import settings
from app.domains.self_checkout.errors import SelfCheckoutError

logger = logging.getLogger(__name__)


def _nonce_key(reader_id: str, nonce: str) -> str:
    return f"self_checkout:nonce:{reader_id}:{nonce}"


async def _try_consume_in_redis(reader_id: str, nonce: str, ttl: int) -> bool | None:
    """Atomically claim the nonce in Redis.

    Returns True when this call claimed it, False when it was already used, and
    None only when Redis is disabled so the caller can use single-process memory.
    
    If Redis is enabled but unreachable, fail closed instead of falling back:
    mixing stores would let a nonce claimed in Redis be replayed in memory.
    """
    client = _cache.get_client()
    if client is None:
        if settings.CACHE_ENABLED:
            raise SelfCheckoutError(
                503,
                "replay_protection_unavailable",
                "QR replay protection is unavailable",
            )
        return None

    try:
        acquired = await client.set(_nonce_key(reader_id, nonce), "1", ex=ttl, nx=True)
    except Exception as exc:
        logger.error("Redis nonce check failed: %s", exc)
        raise SelfCheckoutError(
            503,
            "replay_protection_unavailable",
            "QR replay protection is unavailable",
        ) from exc

    return bool(acquired)


class NonceStore:
    """Atomic single-use QR nonce store; memory mode is used only when Redis is disabled."""

    def __init__(self) -> None:
        self._memory: dict[tuple[str, str], float] = {}
        self._lock = asyncio.Lock()

    async def consume(self, reader_id: str, nonce: str) -> None:
        # the QR is only valid for maximum 8 seconds seconds (after considering positive skew)
        ttl = settings.SELF_CHECKOUT_QR_TTL_SECONDS + settings.SELF_CHECKOUT_QR_CLOCK_SKEW_SECONDS

        redis_result = await _try_consume_in_redis(reader_id, nonce, ttl)
        if redis_result is True:
            return
        if redis_result is False:
            raise SelfCheckoutError(
                409,
                "replayed_qr_payload",
                "QR payload has already been consumed",
            )

        # Only reached when Redis is explicitly disabled; see _try_consume_in_redis.
        await self._consume_in_memory(reader_id, nonce, ttl)

    async def _consume_in_memory(self, reader_id: str, nonce: str, ttl: int) -> None:
        """Memory-only path used when Redis is disabled.

        This only protects a single process: separate workers do not share
        ``_memory``, and entries are lost on restart.

        **Note: If future use necessitates multiple workers, dropping this function altogether with
        fail-closed on Redis is the best way.**
        """
        now = time.monotonic()
        async with self._lock:
            self._purge_expired(now) # Drop the old keys every time program memory is accessed. Redis takes care automatically
            key = (reader_id, nonce)
            if key in self._memory:
                raise SelfCheckoutError(
                    409,
                    "replayed_qr_payload",
                    "QR payload has already been consumed",
                )
            
            self._memory[key] = now + ttl

    def _purge_expired(self, now: float) -> None:
        """Drop expired entries lazily so the in-memory map does not grow forever."""
        expired = [key for key, expires_at in self._memory.items() if expires_at <= now]
        for key in expired:
            del self._memory[key]

    def clear(self) -> None:
        self._memory.clear()


nonce_store = NonceStore()
