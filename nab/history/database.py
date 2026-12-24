import logging
import json
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from nab.history.model import HistoryEntry
from nab.paths import data_home, make_private
from nab.resolver.source import TORRENT_SOURCE_TYPES

log = logging.getLogger(__name__)

# Fraction of the runtime past which a play counts as "completed".
_COMPLETION_RATIO = 0.9

_TORRENT_KINDS = frozenset(t.value for t in TORRENT_SOURCE_TYPES)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS history (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT,
    input           TEXT NOT NULL,
    source_type     TEXT NOT NULL,
    duration        REAL,
    last_position   REAL DEFAULT 0,
    completed       INTEGER DEFAULT 0,
    nabbed_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_played_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    play_count      INTEGER DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_history_last_played
    ON history(last_played_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_history_input
    ON history(input);

CREATE TABLE IF NOT EXISTS history_media (
    entry_id INTEGER PRIMARY KEY REFERENCES history(id) ON DELETE CASCADE,
    details TEXT NOT NULL
);
"""


def default_db_path() -> Path:
    p = data_home() / "history.db"
    p.parent.mkdir(parents=True, exist_ok=True)
    # Created here rather than by SQLite, which would leave it world-readable.
    p.touch(mode=0o600)
    make_private(p)
    return p


_COLUMNS = """
    id, title, input, source_type, duration, last_position,
    completed, nabbed_at, last_played_at, play_count,
    (SELECT details FROM history_media WHERE entry_id = history.id) AS media_info
"""


def _row_to_entry(row: sqlite3.Row) -> HistoryEntry:
    return HistoryEntry(
        id=row["id"],
        title=row["title"],
        input=row["input"],
        source_type=row["source_type"],
        duration=row["duration"],
        last_position=row["last_position"] or 0.0,
        completed=bool(row["completed"]),
        nabbed_at=row["nabbed_at"],
        last_played_at=row["last_played_at"],
        play_count=row["play_count"],
        media_info=json.loads(row["media_info"]) if row["media_info"] else None,
    )


class HistoryDatabase:
    """SQLite-backed watch history. All access is on the GTK main thread."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_db_path()
        self._conn = sqlite3.connect(self.path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        log.info("history db at %s", self.path)

    def upsert_play(
        self,
        *,
        input: str,
        source_type: str,
        title: str | None,
        duration: float | None,
    ) -> int:
        """Record that we just started playing this input. Returns row id."""
        cur = self._conn.execute(
            """
            INSERT INTO history (input, source_type, title, duration)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(input) DO UPDATE SET
                play_count = play_count + 1,
                last_played_at = CURRENT_TIMESTAMP,
                title = COALESCE(excluded.title, history.title),
                duration = COALESCE(excluded.duration, history.duration),
                source_type = excluded.source_type
            RETURNING id
            """,
            (input, source_type, title, duration),
        )
        row = cur.fetchone()
        return int(row["id"])

    def update_position(self, entry_id: int, position: float, duration: float | None) -> None:
        completed = 0
        if duration and duration > 0 and position / duration > _COMPLETION_RATIO:
            completed = 1
        self._conn.execute(
            """
            UPDATE history
            SET last_position = ?,
                duration = COALESCE(?, duration),
                completed = MAX(completed, ?)
            WHERE id = ?
            """,
            (position, duration, completed, entry_id),
        )

    def get(self, entry_id: int) -> HistoryEntry | None:
        """Fetch a single history entry by id, or None if it's gone."""
        row = self._conn.execute(
            f"SELECT {_COLUMNS} FROM history WHERE id = ?",
            (entry_id,),
        ).fetchone()
        return _row_to_entry(row) if row is not None else None

    def find(self, input: str) -> HistoryEntry | None:
        """The entry recorded for `input`, if it was ever played or marked."""
        row = self._conn.execute(
            f"SELECT {_COLUMNS} FROM history WHERE input = ?",
            (input,),
        ).fetchone()
        return _row_to_entry(row) if row is not None else None

    def remove(self, entry: HistoryEntry) -> None:
        """Take `entry` out of the history list.

        A torrent's row is also its episode's progress in the library, so it
        only stops counting as played (zero plays keep a row off the list, see
        ``set_watched``) until it's played again. Anything else is forgotten
        outright, along with what was measured about its file.
        """
        if entry.source_type in _TORRENT_KINDS:
            self._conn.execute("UPDATE history SET play_count = 0 WHERE id = ?", (entry.id,))
            return
        # Spelled out rather than left to the cascade: SQLite only enforces
        # foreign keys on connections that ask for it, and this one doesn't.
        with self._conn:
            self._conn.execute("BEGIN")
            self._conn.execute("DELETE FROM history_media WHERE entry_id = ?", (entry.id,))
            self._conn.execute("DELETE FROM history WHERE id = ?", (entry.id,))

    def restore(self, entry: HistoryEntry) -> None:
        """Put back an entry taken out by ``remove``, exactly as it was.

        A no-op when its input has been played again in the meantime: that
        newer row is the one to keep.
        """
        with self._conn:
            self._conn.execute("BEGIN")
            # Whichever way it went: a row still here gets its plays back, a
            # deleted one is written out again.
            self._conn.execute(
                "UPDATE history SET play_count = ? WHERE id = ? AND play_count = 0",
                (entry.play_count, entry.id),
            )
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO history (
                    id, title, input, source_type, duration, last_position,
                    completed, nabbed_at, last_played_at, play_count
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.id, entry.title, entry.input, entry.source_type,
                    entry.duration, entry.last_position, int(entry.completed),
                    entry.nabbed_at, entry.last_played_at, entry.play_count,
                ),
            )
            if cur.rowcount and entry.media_info:
                self._conn.execute(
                    "INSERT INTO history_media (entry_id, details) VALUES (?, ?)",
                    (entry.id, json.dumps(entry.media_info, ensure_ascii=False, sort_keys=True)),
                )

    def update_media_info(self, entry_id: int, details: dict) -> bool:
        """Remember measured file properties without changing watch activity."""
        serialized = json.dumps(details, ensure_ascii=False, sort_keys=True)
        previous = self._conn.execute(
            "SELECT details FROM history_media WHERE entry_id = ?", (entry_id,)
        ).fetchone()
        if previous is not None and previous["details"] == serialized:
            return False
        self._conn.execute(
            "INSERT INTO history_media (entry_id, details) VALUES (?, ?) "
            "ON CONFLICT(entry_id) DO UPDATE SET details = excluded.details",
            (entry_id, serialized),
        )
        return True

    def set_watched(
        self, input: str, *, source_type: str, title: str | None, watched: bool
    ) -> None:
        """Mark `input` watched or unwatched by hand.

        Either way the resume position is dropped: a watched episode plays
        from the start, and "unwatched" means "start over". Marking watched
        records an input never played (as zero plays, which keeps it out of
        the history list) and bumps ``last_played_at``, so the library's "up
        next" moves past it.
        """
        if watched:
            self._conn.execute(
                """
                INSERT INTO history (input, source_type, title, completed, play_count)
                VALUES (?, ?, ?, 1, 0)
                ON CONFLICT(input) DO UPDATE SET
                    completed = 1,
                    last_position = 0,
                    last_played_at = CURRENT_TIMESTAMP
                """,
                (input, source_type, title),
            )
        else:
            self._conn.execute(
                "UPDATE history SET completed = 0, last_position = 0 WHERE input = ?",
                (input,),
            )

    def entries_of(self, source_types: Iterable[str]) -> list[HistoryEntry]:
        """Every entry of the given source types, in no particular order."""
        kinds = sorted(source_types)
        rows = self._conn.execute(
            f"""
            SELECT {_COLUMNS} FROM history
            WHERE source_type IN ({",".join("?" * len(kinds))})
            """,
            kinds,
        ).fetchall()
        return [_row_to_entry(r) for r in rows]

    def torrent_inputs(self) -> list[str]:
        """Every magnet / .torrent input, most-recently-played first.

        Used to recover a deleted torrent-cache file: the orphaned cache path
        maps back to the source that re-downloads it (see
        torrent_for_cache_path).
        """
        kinds = sorted(t.value for t in TORRENT_SOURCE_TYPES)
        rows = self._conn.execute(
            f"""
            SELECT input FROM history
            WHERE source_type IN ({",".join("?" * len(kinds))})
            ORDER BY last_played_at DESC
            """,
            kinds,
        ).fetchall()
        return [r["input"] for r in rows]

    def list_recent(self, limit: int | None = 50) -> list[HistoryEntry]:
        """Played entries, newest first; None includes the entire history."""
        rows = self._conn.execute(
            f"""
            SELECT {_COLUMNS}
            FROM history
            WHERE play_count > 0
            ORDER BY last_played_at DESC
            LIMIT ?
            """,
            (limit if limit is not None else -1,),
        ).fetchall()
        return [_row_to_entry(r) for r in rows]
