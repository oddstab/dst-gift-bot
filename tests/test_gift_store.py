"""GiftStore 的測試（tempfile 隔離，不碰網路與專案真正的 DB）。

跑法：python tests/test_gift_store.py
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from gift_store import GiftStore


class GiftStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # 順便驗證父目錄不存在時會自動建立
        self.path = os.path.join(tmp.name, "nested", "gift_test.db")
        self.store = GiftStore(self.path)

    def test_migrate_imports_once(self):
        old = [
            {"time": 1000, "source": "tick", "key": 123, "item": "HAND_A"},
            {"time": 1001, "source": "daily", "key": None, "item": "FEET_B", "label": "鞋子"},
        ]
        self.assertEqual(self.store.migrate_gifts(old), 2)
        self.assertEqual(self.store.migrate_gifts(old), 0)
        self.assertEqual(self.store.count_gifts(), 2)
        self.assertEqual(self.store.list_gifts(), [
            {"time": 1000, "source": "tick", "key": 123, "item": "HAND_A", "label": None},
            {"time": 1001, "source": "daily", "key": None, "item": "FEET_B", "label": "鞋子"},
        ])

    def test_migrate_merges_when_table_already_has_rows(self):
        # DB 先有一筆新禮物（例如上次啟動時 DB 打不開），state.json 的舊歷史仍要補進來
        self.store.add_gift({"time": 9, "source": "tick", "key": 3, "item": "NEW"})
        old = [{"time": 5, "source": "tick", "key": 1, "item": "X"},
               {"time": 5, "source": "tick", "key": 1, "item": "X"},   # 真的重複的兩筆都要留
               {"time": 9, "source": "tick", "key": 3, "item": "NEW"}]
        self.assertEqual(self.store.migrate_gifts(old), 2)
        self.assertEqual([g["item"] for g in self.store.list_gifts()], ["X", "X", "NEW"])
        self.assertEqual(self.store.migrate_gifts(old), 0)

    def test_relative_path_survives_chdir(self):
        cwd = os.getcwd()
        os.chdir(os.path.dirname(self.path))
        try:
            store = GiftStore("rel.db")
            os.chdir(cwd)
            store.add_gift({"time": 1, "source": "tick", "key": 1, "item": "A"})
            self.assertTrue(os.path.isfile(os.path.join(os.path.dirname(self.path), "rel.db")))
        finally:
            os.chdir(cwd)

    def test_migrate_rolls_back_on_bad_entry(self):
        bad = [
            {"time": 1, "source": "tick", "key": 1, "item": "A"},
            {"source": "tick", "key": 2, "item": "B"},     # 缺 time，整批應回滾
        ]
        with self.assertRaises(ValueError):
            self.store.migrate_gifts(bad)
        self.assertEqual(self.store.count_gifts(), 0)
        # 回滾後未標記，修正資料重跑應能成功匯入
        self.assertEqual(self.store.migrate_gifts(bad[:1]), 1)

    def test_add_gift_list_and_payload(self):
        gid = self.store.add_gift(
            {"time": 2000, "source": "tick", "key": 77, "item": "BODY_C", "label": "上衣"},
            raw={"Key": 77, "ItemType": "BODY_C"})
        self.assertIsInstance(gid, int)
        self.assertGreater(gid, 0)
        # received_at 較小但較晚插入，排序仍以 received_at 為主
        self.store.add_gift({"time": 1500, "source": "daily", "key": None, "item": None},
                            raw="原始文字")
        self.store.add_gift({"time": 1500, "source": "daily", "key": None, "item": None})
        self.assertEqual(self.store.list_gifts(), [
            {"time": 1500, "source": "daily", "key": None, "item": None, "label": None},
            {"time": 1500, "source": "daily", "key": None, "item": None, "label": None},
            {"time": 2000, "source": "tick", "key": 77, "item": "BODY_C", "label": "上衣"},
        ])
        # list_gifts 不 exposed payload，但 DB 裡要留著
        self.assertTrue(all("payload" not in g for g in self.store.list_gifts()))
        conn = sqlite3.connect(self.path)
        try:
            rows = conn.execute("SELECT payload FROM gifts ORDER BY id").fetchall()
        finally:
            conn.close()
        self.assertEqual(json.loads(rows[0][0]), {"Key": 77, "ItemType": "BODY_C"})
        self.assertEqual(rows[1][0], "原始文字")
        self.assertIsNone(rows[2][0])

    def test_file_id_crud_and_uppercase(self):
        self.assertIsNone(self.store.get_file_id("body_c"))
        self.store.set_file_id("body_c", "FILE-1")
        self.assertEqual(self.store.get_file_id("BODY_C"), "FILE-1")
        self.assertEqual(self.store.get_file_id("body_c"), "FILE-1")
        self.store.set_file_id("BODY_C", "FILE-2")
        self.assertEqual(self.store.get_file_id("Body_C"), "FILE-2")
        self.store.delete_file_id("body_c")
        self.assertIsNone(self.store.get_file_id("BODY_C"))
        # 刪除不存在的項目不應出錯
        self.store.delete_file_id("NOT_THERE")

    def test_persistence_across_reopen(self):
        self.store.migrate_gifts([{"time": 3000, "source": "tick", "key": 9, "item": "HAND_Z"}])
        self.store.add_gift({"time": 3001, "source": "daily", "key": None, "item": "FEET_Q"},
                            raw={"x": 1})
        self.store.set_file_id("hand_z", "FILE-Z")
        del self.store

        reopened = GiftStore(self.path)
        self.assertEqual(reopened.count_gifts(), 2)
        self.assertEqual(reopened.list_gifts()[1]["item"], "FEET_Q")
        self.assertEqual(reopened.get_file_id("HAND_Z"), "FILE-Z")
        # 重開後已標記 migrated，不會再匯入
        self.assertEqual(reopened.migrate_gifts(
            [{"time": 3000, "source": "tick", "key": 9, "item": "HAND_Z"}]), 0)
        self.assertEqual(reopened.count_gifts(), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
