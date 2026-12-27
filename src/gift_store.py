"""禮物紀錄與 Telegram 造型卡 file_id 的 SQLite 儲存（只用內建 sqlite3）。

每個方法自己開關連線，不共用 connection 跨 thread；SQLite 的 with 只負責
commit/rollback，不會關連線，所以關閉一律放在 _connect() 的 finally。
"""
import collections
import contextlib
import json
import os
import sqlite3
import time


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
CREATE TABLE IF NOT EXISTS inventory (
    prefab TEXT PRIMARY KEY,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL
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


def _meta_set(conn, key, value):
    conn.execute(
        'INSERT INTO meta ("key", value) VALUES (?, ?)'
        ' ON CONFLICT("key") DO UPDATE SET value = excluded.value',
        (str(key), str(value)))


class GiftStore:
    def __init__(self, path):
        self.path = os.fspath(path)
        if self.path != ":memory:" and not self.path.startswith("file:"):
            # 轉絕對路徑：Steam 初始化會 os.chdir 到 steamctx/，相對路徑之後會指到別的檔
            self.path = os.path.abspath(self.path)
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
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
        """把 state.json 的 gifts 補進 DB，回傳實際插入筆數；可重複呼叫。

        以 (time, source, key, item) 逐筆比對，DB 缺的才補。不能用「表裡有資料就跳過」：
        只要曾有一筆先寫進 DB（啟動時 DB 打不開、add_gift 失敗後重啟），舊歷史就會被
        list_gifts() 蓋掉。任何一筆格式錯誤就整批 rollback 並拋 ValueError。
        """
        gifts = list(gifts or [])
        now = int(time.time())
        with self._connect() as conn:
            with conn:
                # 先拿寫入鎖再比對，避免 --once 與 daemon 同時啟動時重複匯入
                conn.execute("BEGIN IMMEDIATE")
                have = collections.Counter(tuple(r) for r in conn.execute(
                    "SELECT received_at, source, gift_key, item FROM gifts"))
                inserted = 0
                for gift in gifts:
                    row = _gift_row(gift, None, now)
                    if have[row[:4]]:
                        have[row[:4]] -= 1
                        continue
                    conn.execute(INSERT_GIFT_SQL, row)
                    inserted += 1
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

    def prune_file_ids(self, keep_prefix):
        """刪掉 key 不是 keep_prefix 開頭的 file_id（舊版卡片樣式），回傳刪除筆數。"""
        prefix = str(keep_prefix).upper()
        with self._connect() as conn:
            with conn:
                # 用 substr 比對：LIKE 會把 prefix 裡的 _ 當萬用字元
                return conn.execute(
                    "DELETE FROM telegram_media WHERE substr(prefab, 1, ?) != ?",
                    (len(prefix), prefix)).rowcount

    def get_meta(self, key):
        with self._connect() as conn:
            row = conn.execute('SELECT value FROM meta WHERE "key" = ?',
                               (str(key),)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key, value):
        with self._connect() as conn:
            with conn:
                _meta_set(conn, key, value)

    def sync_inventory(self, prefabs, now=None):
        """把一次 GetAllItems 看到的造型寫進衣櫃快照，回傳新發現的造型數。

        prefab 轉小寫去重；first_seen 只寫第一次，last_seen 每次都更新。
        不刪除沒看到的造型：週間休息時衣櫃不會被清空，收藏只會累積。
        """
        now = int(time.time() if now is None else now)
        rows = sorted({str(p).lower() for p in (prefabs or []) if p})
        with self._connect() as conn:
            with conn:
                before = conn.execute("SELECT COUNT(*) FROM inventory").fetchone()[0]
                conn.executemany(
                    "INSERT INTO inventory (prefab, first_seen, last_seen) VALUES (?, ?, ?)"
                    " ON CONFLICT(prefab) DO UPDATE SET last_seen = excluded.last_seen",
                    [(p, now, now) for p in rows])
                _meta_set(conn, "inventory_synced_at", now)
                after = conn.execute("SELECT COUNT(*) FROM inventory").fetchone()[0]
        return after - before

    def list_inventory(self):
        """回傳 {prefab: first_seen}；給 /collection 算收藏率用。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT prefab, first_seen FROM inventory ORDER BY prefab").fetchall()
        return {r["prefab"]: r["first_seen"] for r in rows}

    def inventory_synced_at(self):
        try:
            return int(self.get_meta("inventory_synced_at"))
        except (TypeError, ValueError):
            return None
