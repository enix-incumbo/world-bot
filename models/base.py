"""Rows that several commands may change at the same time."""
from core.database import open_db
from core.paths import DB_FILE


class TrackedRow:
    """
    Save only the columns changed since the object was loaded, so an older copy cannot undo changes
    made elsewhere in the meantime. Rows deleted in the meantime are not recreated.
    """
    _table: str
    _key: str
    _saved: dict | None = None  # Column values as last loaded or saved; None for a new row

    def _columns(self) -> dict:
        """Return {column: database value} for every column except the primary key."""
        raise NotImplementedError

    def _mark_saved(self):
        self._saved = self._columns()

    async def _write(self, db):
        key = getattr(self, self._key)
        columns = self._columns()
        if self._saved is None:
            names = [self._key, *columns]
            await db.execute(
                f"INSERT OR REPLACE INTO {self._table} ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
                (key, *columns.values()),
            )
        else:
            changed = {name: value for name, value in columns.items() if value != self._saved[name]}
            if changed:
                await db.execute(
                    f"UPDATE {self._table} SET {', '.join(f'{name} = ?' for name in changed)} WHERE {self._key} = ?",
                    (*changed.values(), key),
                )
        self._saved = columns

    async def save(self, db=None):
        """Save the changes; pass the connection of an open transaction() to make them part of it."""
        if db is not None:
            await self._write(db)
            return
        async with open_db(DB_FILE) as own_db:
            await self._write(own_db)
            await own_db.commit()
