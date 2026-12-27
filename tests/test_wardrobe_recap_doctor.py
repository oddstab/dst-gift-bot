"""衣櫃快照、開獎徽章、收藏護照、每週抽卡戰報與 --doctor 的離線測試。

跑法：python tests/test_wardrobe_recap_doctor.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import dst_gift_bot as bot
import dst_skinart
from gift_store import GiftStore


class TempStoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old_store = bot.STORE
        bot.STORE = GiftStore(os.path.join(self.tmp.name, "gift.db"))
        patcher = mock.patch.object(bot, "log", lambda *a, **k: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        bot.STORE = self._old_store


class InventoryStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = GiftStore(os.path.join(tmp.name, "gift.db"))

    def test_sync_inventory_tracks_first_and_last_seen(self):
        self.assertEqual(self.store.sync_inventory(["BODY_A", "body_a", "HAND_B"], now=100), 2)
        self.assertEqual(self.store.inventory_synced_at(), 100)
        self.assertEqual(self.store.list_inventory(), {"body_a": 100, "hand_b": 100})
        self.assertEqual(self.store.sync_inventory(["BODY_A", "Head_C"], now=200), 1)
        self.assertEqual(self.store.list_inventory(),
                         {"body_a": 100, "hand_b": 100, "head_c": 200})
        self.assertEqual(self.store.inventory_synced_at(), 200)
        # 空清單不清掉既有收藏，只更新同步時間
        self.assertEqual(self.store.sync_inventory([], now=300), 0)
        self.assertEqual(len(self.store.list_inventory()), 3)
        self.assertEqual(self.store.inventory_synced_at(), 300)
        self.assertIsNone(self.store.get_meta("missing_key"))

    def test_meta_roundtrip_and_persist(self):
        self.assertIsNone(self.store.get_meta("last_recap_week"))
        self.store.set_meta("last_recap_week", "1767303600")
        self.assertEqual(self.store.get_meta("last_recap_week"), "1767303600")
        self.store.set_meta("last_recap_week", "1767908400")
        reopened = GiftStore(self.store.path)
        self.assertEqual(reopened.get_meta("last_recap_week"), "1767908400")

    def test_sync_inventory_items_baseline_then_new(self):
        self.assertEqual(
            self.store.sync_inventory_items([(1, "HAND_X"), (2, "body_y")], now=100),
            (True, [(1, "hand_x"), (2, "body_y")]))
        self.assertEqual(
            self.store.sync_inventory_items([(1, "HAND_X"), (3, "HEAD_Z")], now=200),
            (False, [(3, "head_z")]))
        self.assertEqual(
            self.store.sync_inventory_items([(1, "HAND_X"), (3, "HEAD_Z")], now=300),
            (False, []))
        self.assertEqual(self.store.sync_inventory_items([], now=400), (False, []))
        self.assertEqual(self.store.sync_inventory_items([("bad", "x"), (None, "y")], now=500),
                         (False, []))
        self.assertEqual(self.store.sync_inventory_items([(5, "FEET_Q")], now=600),
                         (False, [(5, "feet_q")]))
        # 重開後仍記得舊 ItemID，不會把整批當成新的
        reopened = GiftStore(self.store.path)
        self.assertEqual(reopened.sync_inventory_items([(5, "FEET_Q")], now=700), (False, []))

    def test_gift_keys_only_returns_non_null_keys(self):
        self.assertEqual(self.store.gift_keys(), set())
        self.store.add_gift({"time": 1, "source": "tick", "key": 77, "item": "HAND_X"})
        self.store.add_gift({"time": 2, "source": "daily", "key": None, "item": None})
        self.store.add_gift({"time": 3, "source": "daily", "key": 4242, "item": "BODY_Y"})
        self.assertEqual(self.store.gift_keys(), {77, 4242})


class BadgeTest(TempStoreCase):
    def test_gift_badge_new_and_duplicate(self):
        self.assertEqual(bot.gift_badge({"item": "HAND_X"}, []), "✨ 新造型")
        prior = [{"item": "HAND_X"}, {"item": "BODY_Y"}]
        self.assertEqual(bot.gift_badge({"item": "HAND_X"}, prior), "🔁 同款第 2 件")
        self.assertEqual(bot.gift_badge({"item": "BODY_Y"}, prior), "🔁 同款第 2 件")
        self.assertEqual(bot.gift_badge({"item": "MYSTERYBOX_ICE_4"}, prior), "")
        self.assertEqual(bot.gift_badge({"item": None}, prior), "")

    def test_record_gifts_puts_badge_in_caption(self):
        state = {"ticks": 10, "gifts": [], "last_tick": 0, "item_count": 0}
        sent = []
        with mock.patch.object(bot, "SKIN_NAMES", {"hand_x": "X Wristbands"}), \
                mock.patch.object(bot, "SKIN_ZH", {}), \
                mock.patch.object(bot, "notify", lambda *a, **k: sent.append(a)), \
                mock.patch.object(bot, "resolve_icon", lambda p: None):
            flake = {"GiftReceived": True, "Key": 1, "ItemType": "HAND_X"}
            bot.record_gifts(state, dict(flake, Key=1), "tick")
            bot.record_gifts(state, dict(flake, Key=2), "tick")
            bot.record_gifts(state, dict(flake, Key=3), "tick")
        self.assertIn("✨ 新造型", sent[0][1])
        self.assertIn("🔁 同款第 2 件", sent[1][1])
        self.assertIn("🔁 同款第 3 件", sent[2][1])
        self.assertEqual(len(state["gifts"]), 3)


class WardrobeTest(TempStoreCase):
    SKINS = {"hand_x": "X Wristbands", "body_y": "Y Shirt", "head_z": "Z Hat"}
    RARITY = {"hand_x": "Spiffy", "body_y": "Common", "head_z": "Elegant"}
    RARITY_NAMES = {"Spiffy": ("Spiffy", "炫酷"), "Common": ("Common", "普通"),
                    "Elegant": ("Elegant", "優雅")}

    def test_sync_wardrobe_filters_and_keeps_history(self):
        items = [{"ItemType": "HAND_X"}, {"ItemType": "hand_x"},
                 {"ItemType": "NOT_A_SKIN"}, {"ItemType": None}, {"ItemType": "BODY_Y"}]
        with mock.patch.object(bot, "SKIN_NAMES", self.SKINS):
            self.assertEqual(bot.sync_wardrobe(items), (2, 2))
            self.assertEqual(sorted(bot.get_store().list_inventory()), ["body_y", "hand_x"])
            # 只看到一件時，另一件不會被刪掉
            self.assertEqual(bot.sync_wardrobe([{"ItemType": "HAND_X"}]), (1, 0))
            self.assertEqual(sorted(bot.get_store().list_inventory()), ["body_y", "hand_x"])
        with mock.patch.object(bot, "SKIN_NAMES", {}):
            self.assertEqual(bot.sync_wardrobe(items), (0, 0))
        self.assertEqual(sorted(bot.get_store().list_inventory()), ["body_y", "hand_x"])

    def test_check_inventory_syncs_wardrobe(self):
        class FakeKlei:
            def inventory(self):
                return [{"ItemType": "HAND_X"}, {"ItemType": "BODY_Y"}, {"ItemType": "BOGUS"}]
        state = {"item_count": 0}
        with mock.patch.object(bot, "SKIN_NAMES", self.SKINS):
            bot.check_inventory(FakeKlei(), state, auto_open=False)
        self.assertEqual(state["item_count"], 3)
        self.assertEqual(sorted(bot.get_store().list_inventory()), ["body_y", "hand_x"])

    def test_render_collection_lists_rarity_slots_and_sync_time(self):
        with mock.patch.object(bot, "SKIN_NAMES", self.SKINS), \
                mock.patch.object(bot, "SKIN_RARITY", self.RARITY), \
                mock.patch.object(bot, "RARITY_NAMES", self.RARITY_NAMES), \
                mock.patch.object(bot, "SKIN_ZH", {}), \
                mock.patch.object(bot, "SLOT_EMOJI", {"BODY": "👕", "HAND": "🧤", "HEAD": "🎩"}), \
                mock.patch.object(bot, "local_time", lambda *a: "2026-12-27 10:00"):
            bot.get_store().sync_inventory(["hand_x", "body_y"], now=1234)
            text = bot.render_collection()
        self.assertIn("<b>2</b> / 3 種造型（66.7%）", text)
        self.assertIn("普通 1/1", text)
        self.assertIn("炫酷 1/1", text)
        self.assertIn("優雅 0/1", text)
        self.assertIn("👕 Body 1/1", text)
        self.assertIn("🧤 Hand 1/1", text)
        self.assertIn("🎩 Head 0/1", text)
        self.assertIn("上次同步：2026-12-27 10:00", text)

    def test_render_collection_before_first_sync(self):
        with mock.patch.object(bot, "SKIN_NAMES", self.SKINS):
            self.assertIn("還沒有快照", bot.render_collection())


class ReconcileTest(TempStoreCase):
    SKINS = {"hand_x": "X Wristbands", "body_y": "Y Shirt", "head_z": "Z Hat"}

    def _items(self, *pairs):
        return [{"ItemID": i, "ItemType": t} for i, t in pairs]

    def test_first_snapshot_is_baseline_then_unmatched_alert_once(self):
        sent = []
        with mock.patch.object(bot, "SKIN_NAMES", self.SKINS), \
                mock.patch.object(bot, "SKIN_ZH", {}), \
                mock.patch.object(bot, "SKIN_RARITY", {}), \
                mock.patch.object(bot, "SLOT_EMOJI", {}), \
                mock.patch.object(bot, "notify", lambda *a, **k: sent.append(a)):
            items = self._items((1, "HAND_X"))
            self.assertEqual(bot.reconcile_items(items), [])        # 第一次：只建基準
            self.assertEqual(sent, [])
            # 2 號有禮物紀錄（Tick Key = ItemID）；3 號沒有 → 未入帳；0 號不是有效 ItemID
            bot.get_store().add_gift({"time": 10, "source": "tick", "key": 2, "item": "BODY_Y"})
            items = self._items((1, "HAND_X"), (2, "BODY_Y"), (3, "HAND_X"), (0, "BODY_Y"))
            self.assertEqual(bot.reconcile_items(items), [(3, "hand_x")])
            self.assertEqual(len(sent), 1)
            self.assertIn("對帳發現 1 件未入帳物品", sent[0][0])
            self.assertIn("庫存對帳", sent[0][1])
            self.assertIn("X Wristbands", sent[0][1])
            # 同一批物品再看一次不會重複通知
            self.assertEqual(bot.reconcile_items(items), [])
            self.assertEqual(len(sent), 1)
            # 只通知，不把未入帳物品補進 gifts
            self.assertEqual(bot.get_store().count_gifts(), 1)

    def test_sync_wardrobe_reconciles_new_item_ids(self):
        sent = []
        with mock.patch.object(bot, "SKIN_NAMES", self.SKINS), \
                mock.patch.object(bot, "SKIN_ZH", {}), \
                mock.patch.object(bot, "SKIN_RARITY", {}), \
                mock.patch.object(bot, "SLOT_EMOJI", {}), \
                mock.patch.object(bot, "notify", lambda *a, **k: sent.append(a)):
            self.assertEqual(bot.sync_wardrobe(self._items((1, "HAND_X"))), (1, 1))
            self.assertEqual(sent, [])
            self.assertEqual(
                bot.sync_wardrobe(self._items((1, "HAND_X"), (2, "BODY_Y"))), (2, 1))
        self.assertEqual(len(sent), 1)
        self.assertIn("Y Shirt", sent[0][1])


class RecapTest(TempStoreCase):
    SKINS = {"hand_x": "X Wristbands", "body_y": "Y Shirt"}
    RARITY = {"hand_x": "Spiffy", "body_y": "Common"}
    RARITY_NAMES = {"Spiffy": ("Spiffy", "炫酷"), "Common": ("Common", "普通")}
    WS = 1767303600

    def test_decode_and_compose_collage(self):
        d = tempfile.mkdtemp(dir=self.tmp.name)
        paths = []
        for name, (w, h, pixel) in {"r.png": (4, 4, (255, 0, 0, 255)),
                                    "b.png": (4, 4, (0, 0, 255, 255)),
                                    "g.png": (2, 2, (0, 255, 0, 255))}.items():
            p = os.path.join(d, name)
            with open(p, "wb") as f:
                f.write(dst_skinart.encode_png(w, h, bytes(pixel) * (w * h)))
            paths.append(p)
        png = dst_skinart.compose_collage(paths, cols=2, gap=2)
        w, h, rgba = dst_skinart.decode_png(png)
        self.assertEqual((w, h), (14, 14))      # 2*4 + 3*2；2 列

        def px(x, y):
            i = (y * w + x) * 4
            return tuple(rgba[i:i + 4])

        self.assertEqual(px(0, 0), (27, 27, 27, 255))       # 背景
        self.assertEqual(px(2, 2), (255, 0, 0, 255))        # 第一格
        self.assertEqual(px(8, 2), (0, 0, 255, 255))        # 第二格
        self.assertEqual(px(3, 9), (0, 255, 0, 255))        # 第三格（置中）
        self.assertEqual(px(6, 6), (27, 27, 27, 255))       # 格間間距
        self.assertIsNone(dst_skinart.compose_collage([]))
        with self.assertRaises(ValueError):
            dst_skinart.decode_png(b"not a png")

    def test_recap_caption_counts_new_vs_duplicate_and_truncates(self):
        ws = self.WS
        state = {"gifts": [
            {"time": ws - 10, "source": "tick", "item": "HAND_X"},      # 上週：已擁有
            {"time": ws + 10, "source": "tick", "item": "HAND_X"},      # 重複
            {"time": ws + 20, "source": "tick", "item": "BODY_Y"},      # 新造型
            {"time": ws + 30, "source": "daily", "item": None},
        ]}
        with mock.patch.object(bot, "SKIN_NAMES", self.SKINS), \
                mock.patch.object(bot, "SKIN_RARITY", self.RARITY), \
                mock.patch.object(bot, "RARITY_NAMES", self.RARITY_NAMES), \
                mock.patch.object(bot, "SKIN_ZH", {}), \
                mock.patch.object(bot, "SLOT_EMOJI", {"HAND": "🧤", "BODY": "👕"}):
            text = bot.render_recap_caption(state, ws)
            short = bot.render_recap_caption(state, ws, max_chars=150)
        self.assertIn("計時掉落 <b>2</b>/8", text)
        self.assertIn("每日禮物 <b>1</b> 件", text)
        self.assertIn("新造型 <b>1</b> 種", text)
        self.assertIn("炫酷×1", text)
        self.assertIn("普通×1", text)
        self.assertIn("🧤 X Wristbands", text)
        self.assertIn("🎁 每日禮物", text)
        self.assertIn("…還有", short)
        self.assertLessEqual(len(short), 150)

    def test_recap_gifts_prioritizes_timed_and_limits_to_eight(self):
        ws = self.WS
        state = {"gifts": (
            [{"time": ws + 100 + i, "source": "tick", "item": "HAND_X"} for i in range(9)]
            + [{"time": ws + 50, "source": "daily", "item": "BODY_Y"},
               {"time": ws + 30, "source": "tick", "item": None},
               {"time": ws - 1, "source": "tick", "item": "HAND_X"}])}
        picked = bot.recap_gifts(state, ws)
        self.assertEqual(len(picked), 8)
        self.assertTrue(all(g["source"] == "tick" and g["time"] >= ws for g in picked))
        self.assertEqual([g["time"] for g in picked], sorted(g["time"] for g in picked))
        few = {"gifts": [{"time": ws + 20, "source": "daily", "item": "BODY_Y"},
                         {"time": ws + 10, "source": "tick", "item": "HAND_X"},
                         {"time": ws + 30, "source": "daily", "item": "BODY_Y"}]}
        self.assertEqual([g["source"] for g in bot.recap_gifts(few, ws)],
                         ["tick", "daily", "daily"])

    def test_build_recap_image_writes_png(self):
        ws = self.WS
        icon = os.path.join(self.tmp.name, "hand_x.png")
        with open(icon, "wb") as f:
            f.write(dst_skinart.encode_png(3, 3, bytes([10, 20, 30, 255]) * 9))
        state = {"gifts": [{"time": ws + 5, "source": "tick", "item": "HAND_X"}]}
        recaps = os.path.join(self.tmp.name, "recaps")
        with mock.patch.object(bot, "resolve_icon", lambda p: icon), \
                mock.patch.object(bot, "RECAP_DIR", recaps):
            path = bot.build_recap_image(state, ws)
            self.assertTrue(path and os.path.isfile(path))
            with open(path, "rb") as f:
                self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
            self.assertEqual(bot.build_recap_image(state, ws), path)
        with mock.patch.object(bot, "resolve_icon", lambda p: None):
            self.assertIsNone(bot.build_recap_image(state, ws))

    def test_maybe_push_recap_is_idempotent_per_week(self):
        prev = self.WS
        now = prev + 7 * 86400 + 3600       # 下一週的開窗時間
        state = {"gifts": [{"time": prev + 100, "source": "tick", "item": "HAND_X"}]}
        sent = []
        with mock.patch.object(bot, "notify_configured", lambda: True), \
                mock.patch.object(bot, "send_recap",
                                  lambda s, w: sent.append(w) or True):
            self.assertTrue(bot.maybe_push_recap(state, now=now))
            self.assertFalse(bot.maybe_push_recap(state, now=now + 3600))
        self.assertEqual(sent, [prev])
        self.assertEqual(bot.get_store().get_meta("last_recap_week"), str(prev))
        # 再下一週完全沒有禮物：只標記已處理，不推播
        with mock.patch.object(bot, "notify_configured", lambda: True), \
                mock.patch.object(bot, "send_recap",
                                  lambda s, w: sent.append(w) or True):
            self.assertFalse(bot.maybe_push_recap(state, now=now + 7 * 86400))
        self.assertEqual(sent, [prev])
        self.assertEqual(bot.get_store().get_meta("last_recap_week"), str(prev + 7 * 86400))

    def test_maybe_push_recap_retries_after_send_failure(self):
        prev = self.WS
        now = prev + 7 * 86400 + 3600
        state = {"gifts": [{"time": prev + 100, "source": "tick", "item": "HAND_X"}]}
        results = iter([False, True])
        sent = []
        with mock.patch.object(bot, "notify_configured", lambda: True), \
                mock.patch.object(bot, "send_recap",
                                  lambda s, w: sent.append(w) or next(results)):
            self.assertFalse(bot.maybe_push_recap(state, now=now))
            self.assertIsNone(bot.get_store().get_meta("last_recap_week"))
            self.assertTrue(bot.maybe_push_recap(state, now=now))
        self.assertEqual(len(sent), 2)

    def test_maybe_push_recap_skipped_without_channels(self):
        prev = self.WS
        now = prev + 7 * 86400 + 3600
        state = {"gifts": [{"time": prev + 100, "source": "tick", "item": "HAND_X"}]}
        with mock.patch.object(bot, "notify_configured", lambda: False):
            self.assertFalse(bot.maybe_push_recap(state, now=now))
        self.assertIsNone(bot.get_store().get_meta("last_recap_week"))


class DoctorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.tmp.name
        self.paths = {
            "CONFIG_PATH": os.path.join(d, "config.json"),
            "STATE_PATH": os.path.join(d, "state.json"),
            "LOG_PATH": os.path.join(d, "bot.log"),
            "LOCK_PATH": os.path.join(d, "bot.lock"),
            "GIFT_DB_PATH": os.path.join(d, "gift.db"),
        }
        for key, value in self.paths.items():
            p = mock.patch.object(bot, key, value)
            p.start()
            self.addCleanup(p.stop)

    def test_redact_masks_secrets(self):
        raw = (
            "POST https://api.telegram.org/bot123456789:AAFakeTokenValueWithEnoughLength12345/sendPhoto\n"
            "https://discord.com/api/webhooks/987654321012345678/AbCdEfGhIjKlMnOpQrStUvWxYz\n"
            '{"Token": "pcl-sing^KU_AAA^DontStarveTogether^payload", "SteamTicket": "DEADBEEF"} '
            "login ok KU_1a2b-3c4d normal line 中文\n"
        )
        out = bot.redact(raw)
        for secret in ("AAFakeTokenValueWithEnoughLength12345", "AbCdEfGhIjKlMnOpQrStUvWxYz",
                       "pcl-sing^", "DEADBEEF", "KU_1a2b-3c4d", "987654321012345678"):
            self.assertNotIn(secret, out)
        self.assertIn("normal line 中文", out)
        self.assertIn("/bot***:***", out)

    def test_log_rotates_when_over_limit(self):
        with mock.patch.object(bot, "LOG_MAX_BYTES", 80), \
                contextlib.redirect_stdout(io.StringIO()):
            bot.log("first-entry " + "a" * 40)
            bot.log("second-entry " + "b" * 40)
            bot.log("third-entry")
        with open(self.paths["LOG_PATH"], encoding="utf-8") as f:
            current = f.read()
        with open(self.paths["LOG_PATH"] + ".1", encoding="utf-8") as f:
            backup = f.read()
        self.assertIn("third-entry", current)
        self.assertNotIn("first-entry", current)
        self.assertNotIn("second-entry", current)
        # 只留一份 .1：輪替當下的整份舊檔都在裡面（所以同時有 first 與 second）
        self.assertIn("first-entry", backup)
        self.assertIn("second-entry", backup)

    def test_doctor_reports_problems_and_bundle_masks_log(self):
        with open(self.paths["CONFIG_PATH"], "w", encoding="utf-8") as f:
            f.write("{not valid json")
        with open(self.paths["STATE_PATH"], "w", encoding="utf-8") as f:
            json.dump({"ticks": 7, "gifts": [], "item_count": 2619}, f)
        GiftStore(self.paths["GIFT_DB_PATH"]).add_gift(
            {"time": 1, "source": "tick", "key": 1, "item": "HAND_X"})
        token = "123456789:AAFakeTokenValueWithEnoughLength12345"
        with open(self.paths["LOG_PATH"], "w", encoding="utf-8") as f:
            f.write(f"[x] telegram url https://api.telegram.org/bot{token}/sendPhoto ok\n")
            f.write("[x] logged in as KU_ABCD-1234\n")
        bundle = os.path.join(self.tmp.name, "bundle.txt")
        with mock.patch.object(bot, "find_game", lambda explicit=None: None), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            lines = bot.doctor_lines()
            bot.run_doctor(bundle=bundle)
        joined = "\n".join(lines)
        self.assertIn("[FAIL] config.json", joined)
        self.assertIn("無法解析", joined)
        self.assertIn("庫存 2619 件", joined)
        self.assertIn("integrity ok · 禮物 1 筆", joined)
        self.assertIn("[FAIL] 遊戲目錄", joined)
        self.assertIn("結果：", joined)
        self.assertNotIn(token, out.getvalue())
        with open(bundle, encoding="utf-8") as f:
            body = f.read()
        self.assertNotIn(token, body)
        self.assertNotIn("KU_ABCD-1234", body)
        self.assertIn("/bot***:***", body)
        self.assertIn("KU_***", body)
        self.assertIn("日誌尾", body)

    def test_doctor_warns_on_half_configured_telegram(self):
        with open(self.paths["CONFIG_PATH"], "w", encoding="utf-8") as f:
            json.dump({"telegram": {"token": "t"}}, f)
        with mock.patch.object(bot, "find_game", lambda explicit=None: None):
            joined = "\n".join(bot.doctor_lines())
        self.assertIn("[WARN] Telegram 推播", joined)
        self.assertIn("兩個要一起設定", joined)


if __name__ == "__main__":
    unittest.main(verbosity=2)
