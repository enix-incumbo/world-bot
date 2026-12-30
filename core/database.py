"""SQLite connections and transactions."""
from contextlib import asynccontextmanager

import aiosqlite

from core.paths import DB_FILE

# ==============================================================================
# ASYNC SQLITE CONNECTION HELPER (STANDARDIZED TIMEOUT & ROW FACTORY)
# ==============================================================================

# Opening a connection costs ten times more than a query, so the finished ones are kept for the next open_db()
MAX_IDLE_CONNECTIONS = 10
_IDLE_CONNECTIONS: list[aiosqlite.Connection] = []


@asynccontextmanager
async def open_db(db_file: str = DB_FILE):
    """
    Give exclusive use of a connection with WAL-safe timeout, busy_timeout pragma, and Row factory.
    Changes not committed inside the block are undone.
    """
    reusable = db_file == DB_FILE
    if reusable and _IDLE_CONNECTIONS:
        db = _IDLE_CONNECTIONS.pop()
    else:
        db = await aiosqlite.connect(db_file, timeout=15.0)
    try:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA busy_timeout = 10000;")
        yield db
        if db.in_transaction:
            await db.rollback()
    except BaseException:
        await db.close()  # Its state is unknown: never give it to somebody else
        raise
    if reusable and len(_IDLE_CONNECTIONS) < MAX_IDLE_CONNECTIONS:
        _IDLE_CONNECTIONS.append(db)
    else:
        await db.close()


async def close_idle_connections():
    """Close the connections kept for reuse. The process cannot end while one is open."""
    while _IDLE_CONNECTIONS:
        await _IDLE_CONNECTIONS.pop().close()


@asynccontextmanager
async def transaction(db_file: str = DB_FILE):
    """
    Open a connection for changes that must be saved together: commit at the end, undo everything on error.
    Other writers wait until it closes, so keep it short: take entity locks before opening it, pass `db` to
    `save(db)`, and never open another writing connection or call Discord inside it.
    """
    async with open_db(db_file) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            yield db
        except BaseException:
            await db.rollback()
            raise
        await db.commit()
