"""禮物紀錄與 Telegram 造型卡 file_id 的 SQLite 儲存（只用內建 sqlite3）。

每個方法自己開關連線，不共用 connection 跨 thread；SQLite 的 with 只負責
commit/rollback，不會關連線，所以關閉一律放在 _connect() 的 finally。
"""
import contextlib
import json
import os
import sqlite3
import time

MIGRATED_KEY = "state_gifts_migrated"

SCHEMA = """
CREATE TABLE IF NOT EXISTS gifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at INTEGER NOT NULL,
    source TEXT NOT NULL,
    gift_key INTEGER,
    item TEXT,
    label TEXT,
    payload TEXT,
    inserted_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gifts_received_at ON gifts (received_at);
CREATE TABLE IF NOT EXISTS telegram_media (
    prefab TEXT PRIMARY KEY,
    file_id TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    "key" TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

INSERT_GIFT_SQL = (
    "INSERT INTO gifts (received_at, source, gift_key, item, label, payload, inserted_at)"
    " VALUES (?, ?, ?, ?, ?, ?, ?)"
)


def _gift_row(gift, payload, now):
    """把舊格式的 gift dict 轉成 INSERT 的參數順序。"""
    received_at = gift.get("time")
    source = gift.get("source")
    if received_at is None or source is None:
        raise ValueError(f"禮物缺少 time 或 source: {gift!r}")
    return (int(received_at), str(source), gift.get("key"), gift.get("item"),
            gift.get("label"), payload, now)


def _prefab_key(prefab):
    if prefab is None or not str(prefab):
        raise ValueError("prefab 不可為空")
    return str(prefab).upper()


class GiftStore:
    def __init__(self, path):
        self.path = os.fspath(path)
        if self.path != ":memory:" and not self.path.startswith("file:"):
            parent = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(parent, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    @contextlib.contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def migrate_gifts(self, gifts):
        """把舊 state.json 的 gifts 整批匯入一次，回傳實際插入筆數。"""
        gifts = list(gifts or [])
        now = int(time.time())
        with self._connect() as conn:
            with conn:
                flagged = conn.execute(
                    'SELECT 1 FROM meta WHERE "key" = ?', (MIGRATED_KEY,)).fetchone()
                if flagged:
                    return 0
                if conn.execute("SELECT 1 FROM gifts LIMIT 1").fetchone():
                    return 0
                inserted = 0
                for gift in gifts:
                    conn.execute(INSERT_GIFT_SQL, _gift_row(gift, None, now))
                    inserted += 1
                conn.execute('INSERT INTO meta ("key", value) VALUES (?, ?)',
                             (MIGRATED_KEY, "1"))
                return inserted

    def add_gift(self, gift, raw=None):
        if raw is None or isinstance(raw, str):
            payload = raw
        else:
            payload = json.dumps(raw, ensure_ascii=False)
        row = _gift_row(gift, payload, int(time.time()))
        with self._connect() as conn:
            with conn:
                cur = conn.execute(INSERT_GIFT_SQL, row)
                return cur.lastrowid

    def list_gifts(self):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT received_at, source, gift_key, item, label"
                " FROM gifts ORDER BY received_at, id").fetchall()
        return [{"time": r["received_at"], "source": r["source"], "key": r["gift_key"],
                 "item": r["item"], "label": r["label"]} for r in rows]

    def count_gifts(self):
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM gifts").fetchone()[0])

    def set_file_id(self, prefab, file_id):
        key = _prefab_key(prefab)
        if file_id is None:
            raise ValueError("file_id 不可為空")
        with self._connect() as conn:
            with conn:
                conn.execute(
                    "INSERT INTO telegram_media (prefab, file_id, updated_at)"
                    " VALUES (?, ?, ?)"
                    " ON CONFLICT(prefab) DO UPDATE SET"
                    " file_id = excluded.file_id, updated_at = excluded.updated_at",
                    (key, str(file_id), int(time.time())))

    def get_file_id(self, prefab):
        key = _prefab_key(prefab)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT file_id FROM telegram_media WHERE prefab = ?", (key,)).fetchone()
        return row["file_id"] if row else None

    def delete_file_id(self, prefab):
        key = _prefab_key(prefab)
        with self._connect() as conn:
            with conn:
                conn.execute("DELETE FROM telegram_media WHERE prefab = ?", (key,))
