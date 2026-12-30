"""Background work: one-off tasks and loops that survive errors."""
import asyncio
import functools
import logging

logger = logging.getLogger(__name__)

# ==============================================================================
# BACKGROUND WORK
# ==============================================================================

_BACKGROUND_TASKS: set[asyncio.Task] = set()

# How many Worlds, raids or runs a background loop handles together: a slow answer from Discord must not hold back the others
PARALLEL_TASKS = 10


def run_in_background(coro, name: str) -> asyncio.Task:
    """Start a one-off task, keeping a reference until it ends (asyncio does not) and logging its errors."""

    async def runner():
        try:
            await coro
        except Exception:
            logger.exception("Background task failed: %s", name)

    task = asyncio.create_task(runner(), name=name)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


async def for_each(items, handler, *args, limit: int = 1):
    """
    Await `handler(item, *args)` for every item, at most `limit` at a time; an error on one item is logged and the
    others still run. Use a limit above 1 only if the items share no data outside their entity locks.
    """
    slots = asyncio.Semaphore(limit)

    async def run(item):
        async with slots:
            try:
                await handler(item, *args)
            except Exception:
                logger.exception("Error in %s", handler.__qualname__)

    await asyncio.gather(*(run(item) for item in items))


def keep_running(func):
    """
    Decorator for the body of a `tasks.loop`: log any error and let the next iteration run.
    Without it, discord.py stops the loop until the bot restarts.
    """

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except Exception:
            logger.exception("Error in background loop %s", func.__qualname__)

    return wrapper
