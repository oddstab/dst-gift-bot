"""離線造型圖解碼器的測試。需要本機安裝 DST；找不到遊戲就跳過。

跑法：python tests/test_skinart.py
"""
import os
import struct
import sys
import unittest
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import dst_skinart as skinart


def find_game():
    here = os.path.dirname(os.path.abspath(__file__))
    # 專案資料夾若直接放在遊戲資料夾裡（dst-gift-bot/ 的上一層就是遊戲）
    for cand in (os.environ.get("DST_DIR"), os.path.dirname(os.path.dirname(here)),
                 r"C:\Program Files (x86)\Steam\steamapps\common\Don't Starve Together"):
        if cand and os.path.isdir(os.path.join(cand, "data", "anim", "dynamic")):
            return cand
    try:                                   # 交給機器人自己的安裝路徑探索
        import dst_gift_bot
        found = dst_gift_bot.find_game()
        if found and os.path.isdir(os.path.join(found, "data", "anim", "dynamic")):
            return found
    except Exception:
        pass
    return None


GAME = find_game()
# 三個不同部位，外加一個檔案長度剛好是 8 的倍數的樣本，以及一個 1024x1024 (11-mip, header=118B) 的樣本
SAMPLES = ("BODY_BUTTONS_BLUE_SKY", "DECOR_LAMP_FANTASY", "LEGS_WORTOX_SURVIVOR",
           "HAND_WARLY_CANDYMAN", "HAND_WAXWELL_GLADIATOR")


def decode_png(data):
    """只支援本專案寫出的 PNG（8-bit RGBA、filter 0）。回傳 (w, h, rgba)。"""
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "PNG magic 不對"
    pos = 8
    w = h = None
    idat = b""
    while pos < len(data):
        length = struct.unpack_from(">I", data, pos)[0]
        tag = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        if tag == b"IHDR":
            w, h, depth, color = struct.unpack_from(">IIBB", body, 0)
            assert depth == 8 and color == 6, f"預期 8-bit RGBA，得到 {depth}/{color}"
        elif tag == b"IDAT":
            idat += body
        pos += 12 + length
    raw = zlib.decompress(idat)
    stride = w * 4
    rgba = bytearray()
    prev = bytearray(stride)
    for y in range(h):
        f = raw[y * (stride + 1)]
        assert f == 0, f"本解碼器只支援 filter 0，遇到 {f}"
        line = raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)]
        rgba += line
        prev = line
    return w, h, bytes(rgba)


@unittest.skipUnless(GAME, "找不到 DST 安裝，跳過造型圖測試")
class SkinArtTest(unittest.TestCase):
    def test_dyn_decrypts_to_zip(self):
        for prefab in ("body_buttons_blue_sky", "hand_warly_candyman"):
            with self.subTest(prefab=prefab):
                path = os.path.join(GAME, "data", "anim", "dynamic", prefab + ".dyn")
                with open(path, "rb") as f:
                    raw = f.read()
                plain = skinart.decrypt_dyn(raw)
                self.assertEqual(plain[:4], b"PK\x03\x04")
                tex = skinart.read_atlas(plain)
                self.assertEqual(tex[:4], b"KTEX")

    def test_tail_is_never_transformed(self):
        # 遊戲迴圈是 do/while(edi < size)：最後一個完整區塊（或不足 8 bytes 的尾巴）不動。
        # size%8==0 時整塊 8 bytes 不動；否則只有最後 size%8 bytes 不動。
        for prefab in ("hand_warly_candyman", "body_buttons_blue_sky"):
            with self.subTest(prefab=prefab):
                path = os.path.join(GAME, "data", "anim", "dynamic", prefab + ".dyn")
                with open(path, "rb") as f:
                    raw = f.read()
                plain = skinart.decrypt_dyn(raw)
                tail = len(raw) % 8 or 8
                self.assertEqual(plain[-tail:], raw[-tail:])

    def test_plaintext_zip_dyn_is_passed_through(self):
        path = os.path.join(GAME, "data", "anim", "dynamic", "box_bolt.dyn")
        with open(path, "rb") as f:
            raw = f.read()
        self.assertEqual(raw[:2], b"PK", "這個樣本預期本來就是明文 ZIP")
        self.assertEqual(skinart.decrypt_dyn(raw), raw)
        self.assertEqual(skinart.read_atlas(raw)[:4], b"KTEX")

    def test_ktex_size_matches_header(self):
        for prefab, expected_hdr in (("body_buttons_blue_sky", 108),
                                     ("hand_waxwell_gladiator", 118)):
            with self.subTest(prefab=prefab):
                path = os.path.join(GAME, "data", "anim", "dynamic", prefab + ".dyn")
                with open(path, "rb") as f:
                    tex = skinart.read_atlas(skinart.decrypt_dyn(f.read()))
                w, h = skinart.ktex_size(tex)
                hdr = skinart.ktex_header_size(tex)
                self.assertEqual(hdr, expected_hdr)
                self.assertGreater(w, 0)
                self.assertGreater(h, 0)
                need = hdr + ((w + 3) // 4) * ((h + 3) // 4) * 16
                self.assertGreaterEqual(len(tex), need)

    def test_three_slots_render_non_blank_png(self):
        for prefab in SAMPLES:
            with self.subTest(prefab=prefab):
                data = skinart.render_prefab(GAME, prefab)
                self.assertIsNotNone(data, f"{prefab} 沒有產圖")
                w, h, rgba = decode_png(data)
                self.assertGreater(w, 0)
                self.assertGreater(h, 0)
                opaque = sum(1 for i in range(3, len(rgba), 4) if rgba[i] > 24)
                ratio = opaque / (w * h)
                self.assertGreater(ratio, 0.05, f"{prefab} 幾乎全透明 ({ratio:.3f})")
                colors = {(rgba[i], rgba[i + 1], rgba[i + 2])
                          for i in range(0, len(rgba), 4) if rgba[i + 3] > 24}
                self.assertGreater(len(colors), 8, f"{prefab} 顏色種類過少")

    def test_swap_icon_box_matches_build_bin(self):
        box = skinart.load_swap_icon_box(GAME, "HAND_WAXWELL_GLADIATOR", 1024, 1024)
        self.assertEqual(box, (0, 0, 176, 180))

    def test_unknown_prefab_returns_none(self):
        self.assertIsNone(skinart.render_prefab(GAME, "NOT_A_REAL_SKIN_PREFAB"))
        self.assertIsNone(skinart.render_card(GAME, "NOT_A_REAL_SKIN_PREFAB", "Elegant"))

    def test_decrypt_is_bytewise_reversible_permutation(self):
        # 8 bytes 的區塊在解密後必須是原區塊的排列再 XOR，長度不變
        raw = bytes(range(64))
        out = skinart.decrypt_dyn(raw)
        self.assertEqual(len(out), len(raw))
        self.assertEqual(out[:8], bytes(
            raw[skinart.DYN_SRC[i]] ^ skinart.DYN_KEY[i] for i in range(8)))

    def test_card_is_opaque_with_black_frame_and_rarity_background(self):
        cases = (("hand_waxwell_gladiator", "Spiffy"),
                 ("tent_leaf", "Elegant"),
                 ("body_buttons_blue_sky", "Common"))
        means = {}
        for prefab, rarity in cases:
            with self.subTest(prefab=prefab):
                data = skinart.render_card(GAME, prefab, rarity)
                self.assertIsNotNone(data)
                w, h, rgba = decode_png(data)
                self.assertEqual((w, h), (round(137 * skinart.CARD_SCALE),
                                          round(124 * skinart.CARD_SCALE)))
                # 整張卡都必須不透明，Telegram 才不會把透明處變成白底
                self.assertEqual(rgba[3::4].count(255), w * h)
                # 黑框：外緣像素是黑的
                for x, y in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
                    o = (y * w + x) * 4
                    self.assertLess(max(rgba[o:o + 3]), 16)
                # 稀有度底圖：背景左側一小塊（避開置中的造型）平均色
                totals = [0, 0, 0]
                count = 0
                for y in range(78, 112):
                    for x in range(27, 33):
                        o = (y * w + x) * 4
                        totals[0] += rgba[o]
                        totals[1] += rgba[o + 1]
                        totals[2] += rgba[o + 2]
                        count += 1
                means[rarity] = tuple(v / count for v in totals)
                self.assertGreater(max(means[rarity]), 60, f"{rarity} 底圖太暗")
        # 不同稀有度的底圖顏色要明顯不同
        for a, b in (("Spiffy", "Elegant"), ("Spiffy", "Common"),
                     ("Elegant", "Common")):
            diff = max(abs(x - y) for x, y in zip(means[a], means[b]))
            self.assertGreater(diff, 20, (a, b, means))


class FrameSymbolTest(unittest.TestCase):
    def test_symbols_follow_game_rules(self):
        self.assertEqual(skinart.frame_symbol("Elegant"), "elegant")
        self.assertEqual(skinart.frame_symbol("HeirloomDistinguished"), "heirloom")
        self.assertEqual(skinart.frame_symbol("Complimentary"), "common")
        self.assertEqual(skinart.frame_symbol("Resurrected"), "proofofpurchase")
        self.assertEqual(skinart.frame_symbol(None), "common")


if __name__ == "__main__":
    print("game:", GAME)
    unittest.main(verbosity=2)
