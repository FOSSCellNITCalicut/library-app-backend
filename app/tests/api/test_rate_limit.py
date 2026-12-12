import time

from app.api.middleware import rate_limit as ratelimit


def test_allows_up_to_limit() -> None:
    for _ in range(3):
        allowed, retry_after = ratelimit._memory_hit(
            "ratelimit:test:allows", limit=3, window=60
        )
        assert allowed is True
        assert retry_after == 0


def test_blocks_over_limit_with_retry_after() -> None:
    key = "ratelimit:test:blocked"
    for _ in range(3):
        ratelimit._memory_hit(key, limit=3, window=60)

    allowed, retry_after = ratelimit._memory_hit(key, limit=3, window=60)
    assert allowed is False
    assert 0 < retry_after <= 60


def test_window_rollover_resets_counter() -> None:
    key = "ratelimit:test:rollover"
    # Simulate a counter from a previous window: it must be discarded.
    ratelimit._memory[key] = (int(time.time()) - 120, 5)

    allowed, retry_after = ratelimit._memory_hit(key, limit=3, window=60)
    assert allowed is True
    assert retry_after == 0


def test_stale_keys_are_pruned() -> None:
    now = int(time.time())
    window_start = now - (now % 60)
    # Fill past the cap with entries from an old window.
    for i in range(ratelimit._MEMORY_MAX_KEYS + 1):
        ratelimit._memory[f"ratelimit:test:prune:{i}"] = (window_start - 60, 1)

    ratelimit._memory_hit("ratelimit:test:prune:fresh", limit=3, window=60)

    assert all(
        start == window_start for start, _ in ratelimit._memory.values()
    )
    # Drop test residue so other tests start from a clean slate.
    ratelimit._memory.clear()
