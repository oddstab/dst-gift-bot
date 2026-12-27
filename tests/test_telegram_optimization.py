"""Telegram 翻頁快取、背景合併、SQLite 禮物儲存與 keep-alive 的離線測試。

跑法：python tests/test_telegram_optimization.py
"""
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import dst_gift_bot as bot
from gift_store import GiftStore


class TempStoreMixin:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old_store = bot.STORE
        self._old_file_ids = dict(bot._FILE_IDS)
        bot.STORE = GiftStore(os.path.join(self.tmp.name, "gift.db"))
        bot._FILE_IDS.clear()
        patcher = mock.patch.object(bot, "log", lambda *a, **k: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        bot.STORE = self._old_store
        bot._FILE_IDS.clear()
        bot._FILE_IDS.update(self._old_file_ids)


class GiftStateTest(TempStoreMixin, unittest.TestCase):
    def test_load_state_migrates_once_and_record_writes_payload(self):
        state_path = os.path.join(self.tmp.name, "state.json")
        old_gifts = [
            {"time": 100, "source": "tick", "key": 1, "item": "ITEM_A"},
            {"time": 200, "source": "daily", "key": None, "item": "ITEM_B"},
        ]
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump({"ticks": 5, "gifts": old_gifts, "item_count": 2}, f)
        with mock.patch.object(bot, "STATE_PATH", state_path):
            state = bot.load_state()
            self.assertEqual(len(state["gifts"]), 2)
            self.assertEqual(bot.get_store().count_gifts(), 2)
            state2 = bot.load_state()
            self.assertEqual(len(state2["gifts"]), 2)

            notified = []
            with mock.patch.object(bot, "notify",
                                   lambda *a, **k: notified.append((a, k))), \
                    mock.patch.object(bot, "resolve_icon", lambda p: None):
                ok = bot.record_gifts(
                    state2, {"GiftReceived": True, "Key": 77,
                             "ItemType": "ITEM_C", "Extra": "kept"}, "tick")
            self.assertTrue(ok)
            self.assertEqual(bot.get_store().count_gifts(), 3)
            self.assertEqual(notified[0][1]["prefab"], "ITEM_C")
            conn = sqlite3.connect(bot.get_store().path)
            try:
                raw = conn.execute(
                    "SELECT payload FROM gifts WHERE item = 'ITEM_C'").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(json.loads(raw)["Extra"], "kept")

    def test_load_state_keeps_history_when_db_got_rows_first(self):
        # 上次啟動 DB 打不開、新禮物卻寫進了 DB：重啟後 state.json 的舊歷史不能消失
        state_path = os.path.join(self.tmp.name, "state.json")
        old = [{"time": 100 + i, "source": "tick", "key": i, "item": "OLD"} for i in range(3)]
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump({"ticks": 1, "gifts": old, "item_count": 0}, f)
        bot.get_store().add_gift({"time": 500, "source": "tick", "key": 9, "item": "NEW"})
        with mock.patch.object(bot, "STATE_PATH", state_path):
            state = bot.load_state()
            bot.save_state(state)
            self.assertEqual(len(state["gifts"]), 4)
            self.assertEqual(len(bot.read_state_json()["gifts"]), 4)


class NotifyTest(TempStoreMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.icon = os.path.join(self.tmp.name, "x.png")
        with open(self.icon, "wb") as f:
            f.write(b"png")
        patcher = mock.patch.object(bot, "CONFIG", {"telegram": {"token": "t", "chat_id": "c"}})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_cached_file_id_skips_upload(self):
        bot.remember_media_file_id("ITEM_A", {"result": {"photo": [{"file_id": "FID"}]}})
        uploads, sent = [], []
        with mock.patch.object(bot, "_post_multipart", lambda *a, **k: uploads.append(a)), \
                mock.patch.object(bot, "_post_json", lambda url, p, **k: sent.append((url, p))):
            bot.notify("x", "<b>x</b>", photo=self.icon, prefab="ITEM_A")
        self.assertEqual(uploads, [])
        self.assertTrue(sent[0][0].endswith("/sendPhoto"))
        self.assertEqual(sent[0][1]["photo"], "FID")

    def test_stale_file_id_is_reuploaded(self):
        bot.remember_media_file_id("ITEM_A", {"result": {"photo": [{"file_id": "OLD"}]}})

        def stale(url, payload, **k):
            raise urllib.error.HTTPError(url, 400, "Bad Request", {},
                                         io.BytesIO(b"wrong file identifier"))

        new = {"ok": True, "result": {"photo": [{"file_id": "NEW"}]}}
        with mock.patch.object(bot, "_post_multipart", lambda *a, **k: new), \
                mock.patch.object(bot, "_post_json", stale):
            bot.notify("x", "<b>x</b>", photo=self.icon, prefab="ITEM_A")
        self.assertEqual(bot.media_file_id("ITEM_A"), "NEW")

    def test_daily_gift_key_falls_back_to_item_id(self):
        state = {"ticks": 0, "gifts": [], "last_tick": 0, "item_count": 0}
        with mock.patch.object(bot, "notify", lambda *a, **k: None), \
                mock.patch.object(bot, "resolve_icon", lambda p: None):
            bot.record_gifts(state, {"GiftReceived": True, "ItemID": 4242,
                                     "ItemType": "ITEM_D"}, "daily")
            bot.record_gifts(state, {"GiftReceived": True, "Key": 0, "ItemID": 1,
                                     "ItemType": "ITEM_E"}, "tick")
        self.assertEqual([g["key"] for g in state["gifts"]], [4242, 0])
        self.assertEqual([g["key"] for g in bot.get_store().list_gifts()], [4242, 0])

    def test_get_store_prunes_old_style_file_ids(self):
        bot.STORE.set_file_id("CARD_V6:ITEM_A", "OLD")
        bot.STORE.set_file_id("ITEM_A", "OLDER")
        bot.STORE.set_file_id("CARDXV7:ITEM_A", "LOOKALIKE")    # _ 不能被當萬用字元
        bot.STORE.set_file_id(bot._media_key("ITEM_A"), "KEEP")
        path, bot.STORE = bot.STORE.path, None
        with mock.patch.object(bot, "GIFT_DB_PATH", path):
            store = bot.get_store()
        self.assertEqual(store.get_file_id(bot._media_key("ITEM_A")), "KEEP")
        for k in ("CARD_V6:ITEM_A", "ITEM_A", "CARDXV7:ITEM_A"):
            self.assertIsNone(store.get_file_id(k))


class RenderGuardTest(unittest.TestCase):
    def test_no_card_is_cached_without_rarity_table(self):
        with mock.patch.object(bot, "SKIN_RARITY", {}), \
                mock.patch.object(bot, "ICON_CACHE", {}), \
                mock.patch.object(bot, "log", lambda *a, **k: None), \
                mock.patch.object(bot.dst_skinart, "render_card",
                                  side_effect=AssertionError("should not render")):
            self.assertIsNone(bot.resolve_icon("ITEM_A"))
            self.assertEqual(bot.ICON_CACHE, {})

    def test_last_list_stays_under_telegram_limit(self):
        gifts = [{"time": 1000 + i, "source": "tick", "key": i,
                  "item": "BODY_SOMETHING_VERY_LONG_NAME"} for i in range(500)]
        body = bot.render_last([], gifts)
        self.assertLess(len(body), 4096)
        self.assertIn("本週還沒有掉落", body)
        self.assertIn(f"還有 {500 - bot.LAST_LIMIT} 件", body)


class _FakeResp:
    def __init__(self, status=200, body=b'{"ok": true}'):
        self.status, self.reason, self.body = status, "X", body

    def read(self):
        return self.body

    def getheaders(self):
        return []


class _FakeConn:
    """request() 依序丟出 errors 裡的例外，用完就依序回 responses（預設 200）。"""
    instances = []

    def __init__(self, *a, errors=(), responses=(), **k):
        self.errors = list(errors)
        self.responses = list(responses)
        self.calls = 0
        self.sock = None
        self.timeout = None
        _FakeConn.instances.append(self)

    def request(self, *a, **k):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)

    def getresponse(self):
        return self.responses.pop(0) if self.responses else _FakeResp()

    def close(self):
        pass


class HttpRetryTest(unittest.TestCase):
    URL = "http://fake.invalid/bottok/sendPhoto"

    def setUp(self):
        _FakeConn.instances = []
        self.conns = bot._HTTP_TLS.conns = {}
        for target, name, value in ((bot.http.client, "HTTPConnection", _FakeConn),
                                    (bot, "_proxy_for", lambda *a: None),
                                    (bot, "log", lambda *a, **k: None)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_429_waits_retry_after_then_resends(self):
        limited = _FakeResp(429, b'{"ok":false,"parameters":{"retry_after":3}}')
        self.conns[("http", "fake.invalid")] = _FakeConn(responses=[limited])
        with mock.patch.object(bot.time, "sleep") as sleep:
            self.assertEqual(bot._http_post(self.URL, b"{}", "application/json"),
                             b'{"ok": true}')
        sleep.assert_called_once_with(3)

    def test_429_with_long_wait_is_raised(self):
        limited = _FakeResp(429, b'{"ok":false,"parameters":{"retry_after":600}}')
        self.conns[("http", "fake.invalid")] = _FakeConn(responses=[limited])
        with mock.patch.object(bot.time, "sleep") as sleep, \
                self.assertRaises(urllib.error.HTTPError) as ctx:
            bot._http_post(self.URL, b"{}", "application/json")
        self.assertEqual(ctx.exception.code, 429)
        self.assertIn("retry_after", bot.http_error_text(ctx.exception))
        sleep.assert_not_called()

    def test_proxy_goes_through_urllib(self):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = b"via proxy"
        with mock.patch.object(bot, "_proxy_for", lambda *a: "http://proxy:8080"), \
                mock.patch.object(bot.urllib.request, "urlopen", return_value=resp) as op:
            self.assertEqual(bot._http_post(self.URL, b"{}", "application/json"), b"via proxy")
        self.assertEqual(op.call_args[0][0].full_url, self.URL)
        self.assertEqual(_FakeConn.instances, [])

    def test_stale_reused_connection_is_retried_once(self):
        import http.client
        self.conns[("http", "fake.invalid")] = _FakeConn(
            errors=[http.client.RemoteDisconnected("closed")])
        self.assertEqual(bot._http_post(self.URL, b"{}", "application/json"), b'{"ok": true}')
        self.assertEqual(len(_FakeConn.instances), 2)

    def test_timeout_is_not_resent(self):
        import socket
        self.conns[("http", "fake.invalid")] = _FakeConn(errors=[socket.timeout("slow")])
        with self.assertRaises(OSError):
            bot._http_post(self.URL, b"{}", "application/json")
        self.assertEqual(len(_FakeConn.instances), 1)

    def test_fresh_connection_failure_is_not_resent(self):
        with mock.patch.object(bot.http.client, "HTTPConnection",
                               lambda *a, **k: _FakeConn(errors=[ConnectionResetError()])):
            with self.assertRaises(OSError):
                bot._http_post(self.URL, b"{}", "application/json")
        self.assertEqual(len(_FakeConn.instances), 1)


class PagerTest(TempStoreMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.icon = os.path.join(self.tmp.name, "x.png")
        with open(self.icon, "wb") as f:
            f.write(b"png")
        self.state = {"ticks": 0, "gifts": [
            {"time": 200, "source": "tick", "key": 1, "item": "ITEM_A"},
            {"time": 300, "source": "tick", "key": 2, "item": "ITEM_B"},
        ], "last_tick": 0, "item_count": 0}

    def test_file_id_cached_and_reused_for_edit(self):
        uploads, json_calls = [], []

        def fake_upload(url, field, path, extra=None, timeout=30):
            uploads.append(url)
            return {"ok": True, "result": {"photo": [{"file_id": "FID_A"}]}}

        def fake_json(url, payload, timeout=10):
            json_calls.append((url, payload))
            return {"ok": True, "result": {"photo": [{"file_id": "FID_A"}]}}

        with mock.patch.object(bot, "resolve_icon", lambda p: self.icon), \
                mock.patch.object(bot, "telegram_action", lambda *a, **k: None), \
                mock.patch.object(bot, "_post_multipart", fake_upload), \
                mock.patch.object(bot, "_post_json", fake_json):
            # 第一次看 ITEM_B：上傳圖片，記下 file_id
            bot.send_card("tok", "chat", self.state, 0)
            self.assertEqual(len(uploads), 1)
            self.assertEqual(bot.media_file_id("ITEM_B"), "FID_A")
            # 再按回同一張：改用 editMessageMedia + file_id，不再上傳
            bot.send_card("tok", "chat", self.state, 0, message_id=99)
            self.assertEqual(len(uploads), 1)
            url, payload = json_calls[-1]
            self.assertTrue(url.endswith("/editMessageMedia"))
            self.assertEqual(payload["message_id"], 99)
            self.assertEqual(payload["media"]["media"], "FID_A")
            self.assertEqual(payload["reply_markup"]["inline_keyboard"][0][-1]["callback_data"],
                             "last:1")

    def test_unversioned_old_file_id_is_ignored(self):
        # 舊版白底圖存在無前綴的 key；換版後不能再拿來顯示
        bot.get_store().set_file_id("ITEM_A", "OLD_WHITE_ICON")
        uploads, json_calls = [], []

        def fake_upload(url, field, path, extra=None, timeout=30):
            uploads.append(url)
            return {"ok": True, "result": {"photo": [{"file_id": "NEW_CARD"}]}}

        def fake_json(url, payload, timeout=10):
            json_calls.append((url, payload))
            return {"ok": True, "result": {"photo": [{"file_id": "NEW_CARD"}]}}

        with mock.patch.object(bot, "resolve_icon", lambda p: self.icon), \
                mock.patch.object(bot, "telegram_action", lambda *a, **k: None), \
                mock.patch.object(bot, "_post_multipart", fake_upload), \
                mock.patch.object(bot, "_post_json", fake_json):
            bot.send_card("tok", "chat", self.state, 1, message_id=5)
        self.assertEqual(json_calls, [])
        self.assertEqual(len(uploads), 1)
        self.assertEqual(bot.media_file_id("ITEM_A"), "NEW_CARD")

    def test_stale_file_id_falls_back_to_upload(self):
        key = bot._media_key("ITEM_A")
        bot.get_store().set_file_id(key, "OLD_FID")
        bot._FILE_IDS[key] = "OLD_FID"
        uploads, json_calls = [], []

        def fake_upload(url, field, path, extra=None, timeout=30):
            uploads.append(url)
            return {"ok": True, "result": {"photo": [{"file_id": "NEW_FID"}]}}

        def fake_json(url, payload, timeout=10):
            json_calls.append((url, payload))
            raise urllib.error.HTTPError(url, 400, "Bad Request", {},
                                         io.BytesIO(b"wrong file identifier"))

        with mock.patch.object(bot, "resolve_icon", lambda p: self.icon), \
                mock.patch.object(bot, "telegram_action", lambda *a, **k: None), \
                mock.patch.object(bot, "_post_multipart", fake_upload), \
                mock.patch.object(bot, "_post_json", fake_json):
            bot.send_card("tok", "chat", self.state, 1, message_id=5)
        self.assertEqual(json_calls[-1][0].rsplit("/", 1)[-1], "editMessageMedia")
        self.assertEqual(len(uploads), 1)
        self.assertEqual(bot.media_file_id("ITEM_A"), "NEW_FID")

    def test_cards_without_art_are_left_out_of_paging(self):
        # 第 2 張沒有 .dyn：頁數只算有圖的，從第 3 張按上一張要到第 1 張，不能卡在原地
        state = {"ticks": 0, "gifts": [
            {"time": 100, "source": "tick", "key": 1, "item": "ITEM_OLD"},
            {"time": 200, "source": "tick", "key": 2, "item": "NO_ART"},
            {"time": 300, "source": "tick", "key": 3, "item": "ITEM_NEW"},
        ], "last_tick": 0, "item_count": 0}
        sent = []

        def fake_upload(url, field, path, extra=None, timeout=30):
            sent.append(extra)
            return {"ok": True, "result": {"photo": [{"file_id": "F"}]}}

        with mock.patch.object(bot, "resolve_icon",
                               lambda p: None if p == "NO_ART" else self.icon), \
                mock.patch.object(bot, "telegram_action", lambda *a, **k: None), \
                mock.patch.object(bot, "media_file_id", lambda p: None), \
                mock.patch.object(bot, "_post_multipart", fake_upload):
            bot.send_card("tok", "chat", state, 1, message_id=7)
        markup = json.loads(sent[0]["reply_markup"])["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in markup][-1], "2 / 2")
        self.assertEqual(markup[0]["callback_data"], "last:0")
        self.assertIn("ITEM_OLD".replace("_", " ").title(), json.loads(sent[0]["media"])["caption"])

    def test_duplicate_cards_show_time_and_copy_number(self):
        cards = [{"time": 1767000000 + t, "source": "tick", "item": "BOX"} for t in (0, 60, 120)]
        cards.append({"time": 1767000300, "source": "daily", "item": "OTHER"})
        self.assertTrue(bot.card_detail(cards[1], cards).endswith("· 計時掉落 · 同款第 2/3 件"))
        self.assertNotIn("同款", bot.card_detail(cards[3], cards))
        self.assertIn("每日禮物", bot.card_detail(cards[3], cards))

    def test_caption_has_english_name_and_rarity(self):
        with mock.patch.object(bot, "SKIN_NAMES", {"hand_x": "Grove Sentinel Wristbands"}), \
                mock.patch.object(bot, "SKIN_ZH", {"Grove Sentinel Wristbands": "小樹林哨兵腕帶"}), \
                mock.patch.object(bot, "SKIN_RARITY", {"hand_x": "Spiffy"}), \
                mock.patch.object(bot, "RARITY_NAMES", {"Spiffy": ("Spiffy", "炫酷")}):
            cap = bot.card_caption({"time": 1, "source": "tick", "item": "HAND_X"})
        self.assertEqual(cap.splitlines(), [
            "<b>🧤 小樹林哨兵腕帶</b>", "Grove Sentinel Wristbands", "稀有度：炫酷（Spiffy）"])

    def test_rapid_page_requests_coalesce_to_latest(self):
        started, release = threading.Event(), threading.Event()
        seen = []

        threads = []

        def fake_send(token, chat, state, index, message_id=None):
            seen.append(index)
            threads.append(threading.current_thread())
            started.set()
            release.wait(2)

        with mock.patch.object(bot, "send_card", fake_send):
            bot.request_card("tok", "chat", self.state, 1, 55)
            self.assertTrue(started.wait(1))
            bot.request_card("tok", "chat", self.state, 2, 55)
            bot.request_card("tok", "chat", self.state, 3, 55)
            release.set()
            deadline = time.time() + 2
            while time.time() < deadline and seen[-1] != 3:
                time.sleep(0.01)
            # 之後的翻頁（即使是另一則訊息）也由同一條常駐執行緒處理，才能重用連線
            bot.request_card("tok", "chat", self.state, 4, 66)
            deadline = time.time() + 2
            while time.time() < deadline and seen[-1] != 4:
                time.sleep(0.01)
        self.assertEqual(seen, [1, 3, 4])
        self.assertEqual(len(set(threads)), 1)


class RarityTest(unittest.TestCase):
    def test_read_skin_rarities_and_default_common(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr(
                "scripts/prefabs/skinprefabs.lua",
                'table.insert(prefs, CreatePrefabSkin("warly_candyman",\n'
                '{\n\trarity = "Elegant",\n}))\n'
                'table.insert(prefs, CreatePrefabSkin("walter_none",\n'
                '{\n\tbuild_name_override = "walter",\n\trarity = "Character",\n}))\n')
            z.writestr(
                "scripts/clothing.lua",
                '\thand_wathgrithr_nature =\n\t{\n\t\trarity = "Spiffy",\n\t},\n'
                '\tbody_buttons_blue_sky =\n\t{\n\t\ttype = "body",\n\t},\n'
                '\tbody_wx78_survivorp =\n\t{\n\t\tbuild_name_override = "body_wx78_survivor",\n'
                '\t\trarity = "Distinguished",\n\t\trarity_modifier = "Woven",\n\t},\n')
        buf.seek(0)
        with zipfile.ZipFile(buf) as z:
            rarities = bot.read_skin_rarities(z)
            builds = bot.read_skin_builds(z)
            mods = bot._skin_field(z, "rarity_modifier")
        # 衣服的 build_name_override 也要讀到，否則 Woven 版沒有圖、翻頁會少一張
        self.assertEqual(builds["body_wx78_survivorp"], "body_wx78_survivor")
        self.assertEqual(rarities["body_wx78_survivorp"], "Distinguished")
        self.assertEqual(mods, {"body_wx78_survivorp": "Woven"})
        with mock.patch.object(bot, "RARITY_NAMES", {"Distinguished": ("Distinguished", "傑出"),
                                                     "Woven": ("Woven - ", "織造-")}):
            self.assertEqual(bot.rarity_text("Distinguished", "Woven"),
                             "織造-傑出（Woven - Distinguished）")
        self.assertEqual(rarities["warly_candyman"], "Elegant")
        self.assertEqual(rarities["hand_wathgrithr_nature"], "Spiffy")
        self.assertEqual(builds["walter_none"], "walter")
        self.assertNotIn("body_buttons_blue_sky", rarities)
        old = bot.SKIN_RARITY
        bot.SKIN_RARITY = rarities
        try:
            self.assertEqual(bot.skin_rarity("HAND_WATHGRITHR_NATURE"), "Spiffy")
            self.assertEqual(bot.skin_rarity("BODY_BUTTONS_BLUE_SKY"), "Common")
            self.assertEqual(bot.skin_rarity("SOMETHING_UNKNOWN"), "Common")
            self.assertEqual(bot.skin_rarity(None), "Common")
        finally:
            bot.SKIN_RARITY = old


class IconCacheTest(unittest.TestCase):
    def test_load_icons_drops_old_icon_dir_entries(self):
        with tempfile.TemporaryDirectory() as d:
            cur = os.path.join(d, "icons_v7")
            old = os.path.join(d, "icons_v6")
            os.makedirs(cur)
            os.makedirs(old)
            p_cur = os.path.join(cur, "a.png")
            p_old = os.path.join(old, "b.png")
            for p in (p_cur, p_old):
                with open(p, "wb") as f:
                    f.write(b"x")
            cache = os.path.join(d, "icons.json")
            with open(cache, "w", encoding="utf-8") as f:
                json.dump({"A": p_cur, "B": p_old}, f)
            old_cache, old_dir, old_path = bot.ICON_CACHE, bot.ICON_DIR, bot.ICON_CACHE_PATH
            try:
                bot.ICON_DIR = cur
                bot.ICON_CACHE_PATH = cache
                bot.load_icons()
                self.assertEqual(set(bot.ICON_CACHE), {"A"})
            finally:
                bot.ICON_CACHE = old_cache
                bot.ICON_DIR = old_dir
                bot.ICON_CACHE_PATH = old_path


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        Handler.seen.append((self.client_address, self.path, body))
        if self.headers.get("Content-Type", "").startswith("multipart/form-data"):
            data = json.dumps({"ok": True, "result": {
                "photo": [{"file_id": "E2E_FID"}]}}).encode()
            self.send_response(200)
        elif self.path == "/bad":
            data = b'{"ok":false,"description":"bad thing"}'
            self.send_response(400)
        else:
            data = json.dumps({"ok": True, "echo": json.loads(body),
                               "path": self.path}).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@mock.patch.object(bot, "_proxy_for", lambda *a: None)     # 本機測試伺服器不能被系統 proxy 攔走
class SendCardEndToEndTest(TempStoreMixin, unittest.TestCase):
    def test_real_http_send_then_edit_with_file_id(self):
        icon = os.path.join(self.tmp.name, "icon.png")
        with open(icon, "wb") as f:
            f.write(b"png")
        state = {"ticks": 0, "gifts": [
            {"time": 200, "source": "tick", "key": 1, "item": "ITEM_A"}],
            "last_tick": 0, "item_count": 0}
        Handler.seen = []
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        old_api = bot.TG_API
        try:
            bot.TG_API = f"http://127.0.0.1:{srv.server_address[1]}"
            with mock.patch.object(bot, "resolve_icon", lambda p: icon), \
                    mock.patch.object(bot, "telegram_action", lambda *a, **k: None):
                res1 = bot.send_card("tok", "chat", state, 0)
                self.assertTrue(res1["ok"])
                self.assertEqual(bot.media_file_id("ITEM_A"), "E2E_FID")
                res2 = bot.send_card("tok", "chat", state, 0, message_id=42)
                self.assertTrue(res2["ok"])
            self.assertEqual(len(Handler.seen), 2)
            self.assertEqual(Handler.seen[0][1], "/bottok/sendPhoto")
            self.assertEqual(Handler.seen[1][1], "/bottok/editMessageMedia")
            self.assertEqual(Handler.seen[0][0], Handler.seen[1][0])
            self.assertIn(b"E2E_FID", Handler.seen[1][2])
        finally:
            bot.TG_API = old_api
            conns = getattr(bot._HTTP_TLS, "conns", {})
            for conn in conns.values():
                try:
                    conn.close()
                except Exception:
                    pass
            conns.clear()
            srv.shutdown()
            srv.server_close()
            thread.join(2)


@mock.patch.object(bot, "_proxy_for", lambda *a: None)
class HttpKeepAliveTest(unittest.TestCase):
    def test_keeps_connection_and_exposes_http_error_body(self):
        Handler.seen = []
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            r1 = bot._post_json(base + "/one", {"n": 1})
            r2 = bot._post_json(base + "/two", {"n": 2})
            self.assertEqual(r1["path"], "/one")
            self.assertEqual(r2["echo"], {"n": 2})
            self.assertEqual(Handler.seen[0][0], Handler.seen[1][0])
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                bot._post_json(base + "/bad", {})
            self.assertEqual(ctx.exception.code, 400)
            self.assertIn("bad thing", ctx.exception.read().decode())
        finally:
            conns = getattr(bot._HTTP_TLS, "conns", {})
            for conn in conns.values():
                try:
                    conn.close()
                except Exception:
                    pass
            conns.clear()
            srv.shutdown()
            srv.server_close()
            thread.join(2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
