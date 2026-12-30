"""Locks on single players, enemies, threads and Worlds. docs/ARCHITECTURE.md lists the keys and the order to take them."""
import asyncio
import time
import weakref
from contextlib import AsyncExitStack, asynccontextmanager

# ==============================================================================
# TRACKED ENTITY LOCKS (WITH WATCHDOG > 15s DETECTION)
#
# Rules that keep the bot free of deadlocks:
# 1) enemy first, then players; several players at once only through lock_players();
# 2) never wait for another player's lock while holding one;
# 3) no Discord calls while holding a lock that other players may be waiting for.
# ==============================================================================


class TrackedEntityLock:
    """Wrapper around asyncio.Lock tracking acquisition timestamp for Watchdog inspection."""
    def __init__(self, key: str):
        self.key = key
        self._lock = asyncio.Lock()
        self.acquired_at: float | None = None

    def locked(self) -> bool:
        return self._lock.locked()

    async def acquire(self):
        await self._lock.acquire()
        self.acquired_at = time.time()
        return True

    def release(self):
        self.acquired_at = None
        if self._lock.locked():
            self._lock.release()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.release()


# Whoever holds or awaits a lock keeps it alive; unused ones disappear by themselves
_ENTITY_LOCKS: weakref.WeakValueDictionary[str, TrackedEntityLock] = weakref.WeakValueDictionary()


def get_entity_lock(key: str) -> TrackedEntityLock:
    """Return a unique TrackedEntityLock for the given entity key (e.g. 'enemy_123', 'player_456')."""
    lock = _ENTITY_LOCKS.get(key)
    if lock is None:
        lock = _ENTITY_LOCKS[key] = TrackedEntityLock(key)
    return lock


def get_stuck_entity_locks(max_hold_sec: float = 15.0) -> list[tuple[str, float]]:
    """Return a list of (lock_key, held_seconds) for locks held longer than max_hold_sec."""
    now = time.time()
    stuck = []
    for key, lock_obj in list(_ENTITY_LOCKS.items()):
        if lock_obj.locked() and lock_obj.acquired_at is not None:
            held = now - lock_obj.acquired_at
            if held > max_hold_sec:
                stuck.append((key, round(held, 2)))
    return stuck


@asynccontextmanager
async def lock_players(*user_ids: str):
    """Hold the locks of several players at once, always acquired in the same order to prevent deadlocks."""
    async with AsyncExitStack() as stack:
        for uid in sorted({str(u) for u in user_ids}):
            await stack.enter_async_context(get_entity_lock(f"player_{uid}"))
        yield
