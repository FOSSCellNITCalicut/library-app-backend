"""Redis-backed (with in-memory fallback) replay-prevention nonce store."""

import asyncio
import logging
import time

from app.core import redis as _cache
from app.core.config import settings
from app.domains.self_checkout.errors import SelfCheckoutError

logger = logging.getLogger(__name__)


def _nonce_key(reader_id: str, nonce: str) -> str:
    return f"self_checkout:nonce:{reader_id}:{nonce}"


class NonceStore:
    """Atomic single-use QR nonce store backed by Redis with an in-memory fallback."""

    def __init__(self) -> None:
        self._memory: dict[tuple[str, str], float] = {}
        self._lock = asyncio.Lock()

    async def consume(self, reader_id: str, nonce: str, *, ttl_seconds: int | None = None) -> None:
        ttl = ttl_seconds or (
            settings.SELF_CHECKOUT_QR_TTL_SECONDS + settings.SELF_CHECKOUT_QR_CLOCK_SKEW_SECONDS
        )
        client = _cache.get_client()
        if client is not None:
            try:
                acquired = await client.set(_nonce_key(reader_id, nonce), "1", ex=ttl, nx=True)
                if not acquired:
                    raise SelfCheckoutError(
                        409,
                        "replayed_qr_payload",
                        "QR payload has already been consumed",
                    )
                return
            except SelfCheckoutError:
                raise
            except Exception as exc:
                logger.warning("Redis nonce check failed, falling back to memory: %s", exc)

        now = time.monotonic()
        async with self._lock:
            expired = [k for k, exp in self._memory.items() if exp <= now]
            for k in expired:
                del self._memory[k]

            key = (reader_id, nonce)
            if key in self._memory:
                raise SelfCheckoutError(
                    409,
                    "replayed_qr_payload",
                    "QR payload has already been consumed",
                )
            self._memory[key] = now + ttl

    def clear(self) -> None:
        self._memory.clear()


nonce_store = NonceStore()
