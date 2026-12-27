"""從本機 DST 安裝產生造型圖，完全不連網。

格式逆向結論（2026-11，build 762172）：

`.dyn`（`data/anim/dynamic/<prefab>.dyn`）
    不是壓縮檔，而是把一個 ZIP 以 8 bytes 為單位做「重排 + XOR」混淆。
    解鎖公式（來自 dontstarve_steam_x64.exe 的 LoadDynamicTextures）：

        out[i] = block[src[i]] ^ key[i]
        src = [5, 3, 6, 7, 4, 2, 0, 1]
        key = [0x8d, 0x8e, 0x8f, 0x90, 0x91, 0x92, 0x93, 0x94]

    解出來是含 `atlas-0.tex` 的 ZIP，裡面就是該造型的貼圖。

KTEX
    `KTEX` magic (4B) + flags u32 (4B，bit 13..17 為 mipmap 層數 N) +
    N 個 10-byte mipmap entry (`<HHHI`：width, height, pitch, size) +
    BC3(DXT5) 區塊。檔頭總長 = `8 + 10 * N`（512×512 為 108B，1024×1024 為 118B）。

裁切
    優先從 `data/databundles/anim_dynamic.zip` 內對應的 `build.bin` 讀取
    `SWAP_ICON`（SDBM hash `0xf6aadf05`）的頂點 UV 範圍，直接定位官方商品圖示；
    若無 `build.bin` 則退回取最大連通區塊。
"""
import io
import os
import struct
import zipfile
import zlib

DYN_SRC = (5, 3, 6, 7, 4, 2, 0, 1)
DYN_KEY = (0x8D, 0x8E, 0x8F, 0x90, 0x91, 0x92, 0x93, 0x94)
KTEX_MAGIC = b"KTEX"
KTEX_HEADER = 108          # 512x512 (10 mips) 的預設檔頭長度；實際由 ktex_header_size(tex) 動態計算
SWAP_ICON_HASH = 0xF6AADF05
ALPHA_THRESHOLD = 24


def decrypt_dyn(raw):
    """把 .dyn 的混淆還原成 ZIP bytes。

    遊戲的迴圈是 `edi = 8; do { 處理一個區塊; edi += 8 } while (edi < size)`，
    所以**最後一個 8 bytes 區塊永遠不動**，不管檔案長度是不是 8 的倍數。
    用 (len-1)//8 才符合：長度 8n 時只處理 n-1 塊，8n+r 時處理 n 塊。
    """
    if raw[:2] == b"PK":            # 有些 .dyn 本來就是明文 ZIP，引擎也會跳過轉換
        return bytes(raw)
    out = bytearray(raw)
    for base in range(0, (len(raw) - 1) // 8 * 8, 8):
        block = raw[base:base + 8]
        for i in range(8):
            out[base + i] = block[DYN_SRC[i]] ^ DYN_KEY[i]
    return bytes(out)


def read_atlas(dyn_bytes):
    """從解開的 ZIP 取出 atlas-0.tex。"""
    with zipfile.ZipFile(io.BytesIO(dyn_bytes)) as z:
        return z.read("atlas-0.tex")


def ktex_header_size(tex):
    """回傳 KTEX 檔頭長度：8 + 10 * mip_count。"""
    if tex[:4] != KTEX_MAGIC:
        raise ValueError("not a KTEX file")
    flags = struct.unpack_from("<I", tex, 4)[0]
    mips = (flags >> 13) & 0x1F
    return 8 + mips * 10


def ktex_size(tex):
    if tex[:4] != KTEX_MAGIC:
        raise ValueError("not a KTEX file")
    return struct.unpack_from("<HH", tex, 8)


def _bc3_block(block, out, w, bx, by):
    a0, a1 = block[0], block[1]
    abits = int.from_bytes(block[2:8], "little")
    c0, c1 = struct.unpack_from("<HH", block, 8)
    cbits = int.from_bytes(block[12:16], "little")

    alphas = [a0, a1]
    if a0 > a1:
        alphas += [((7 - i) * a0 + i * a1) // 7 for i in range(1, 7)]
    else:
        alphas += [((5 - i) * a0 + i * a1) // 5 for i in range(1, 5)] + [0, 255]

    ca = (((c0 >> 11) & 0x1F) * 255 // 31, ((c0 >> 5) & 0x3F) * 255 // 63,
          (c0 & 0x1F) * 255 // 31)
    cb = (((c1 >> 11) & 0x1F) * 255 // 31, ((c1 >> 5) & 0x3F) * 255 // 63,
          (c1 & 0x1F) * 255 // 31)
    cols = (ca, cb,
            tuple((2 * a + b) // 3 for a, b in zip(ca, cb)),
            tuple((a + 2 * b) // 3 for a, b in zip(ca, cb)))

    for i in range(16):
        r, g, b = cols[(cbits >> (2 * i)) & 3]
        x, y = bx * 4 + (i % 4), by * 4 + (i // 4)
        o = (y * w + x) * 4
        out[o:o + 4] = bytes((r, g, b, alphas[(abits >> (3 * i)) & 7]))


def ktex_to_rgba(tex):
    """解出 (寬, 高, RGBA bytes)。只取第一級 mip。"""
    w, h = ktex_size(tex)
    hdr = ktex_header_size(tex)
    need = hdr + ((w + 3) // 4) * ((h + 3) // 4) * 16
    if len(tex) < need:
        raise ValueError(f"KTEX truncated: {len(tex)} < {need}")
    rgba = bytearray(w * h * 4)
    pos = hdr
    for by in range(h // 4):
        for bx in range(w // 4):
            _bc3_block(tex[pos:pos + 16], rgba, w, bx, by)
            pos += 16
    # KTEX 的列是 OpenGL 慣例的 bottom-up，直接照順序輸出會上下顛倒
    stride = w * 4
    flipped = bytearray()
    for y in range(h - 1, -1, -1):
        flipped += rgba[y * stride:(y + 1) * stride]
    return w, h, bytes(flipped)


def swap_icon_uv_box(build_bytes):
    """從 build.bin 找出 SWAP_ICON 的頂點 UV 範圍 (u0, v0, u1, v1)；找不到回 None。"""
    if build_bytes[:4] != b"BILD":
        return None
    _, _, nsyms, _, blen = struct.unpack_from("<4sIIII", build_bytes, 0)
    pos = 20 + blen
    natlas = struct.unpack_from("<I", build_bytes, pos)[0]
    pos += 4
    for _ in range(natlas):
        alen = struct.unpack_from("<I", build_bytes, pos)[0]
        pos += 4 + alen
    target = None
    for _ in range(nsyms):
        shash, nimg = struct.unpack_from("<II", build_bytes, pos)
        pos += 8
        for _ in range(nimg):
            fr = struct.unpack_from("<IIffffII", build_bytes, pos)
            pos += 32
            if shash == SWAP_ICON_HASH and target is None:
                target = fr
    if target is None:
        return None
    nverts = struct.unpack_from("<I", build_bytes, pos)[0]
    pos += 4
    v0, vcnt = target[6], target[7]
    if vcnt <= 0 or v0 + vcnt > nverts:
        return None
    us, vs = [], []
    for vi in range(v0, v0 + vcnt):
        _, _, _, u, v, _ = struct.unpack_from("<ffffff", build_bytes, pos + vi * 24)
        us.append(u)
        vs.append(v)
    return min(us), min(vs), max(us), max(vs)


def load_swap_icon_box(game_dir, prefab, w, h):
    """讀取 anim_dynamic.zip 內該造型的 SWAP_ICON 像素範圍 (x0, y0, x1, y1)。"""
    bundle = os.path.join(game_dir, "data", "databundles", "anim_dynamic.zip")
    if not os.path.isfile(bundle):
        return None
    entry = f"anim/dynamic/{prefab.lower()}.zip"
    try:
        with zipfile.ZipFile(bundle) as zf:
            inner = zf.read(entry)
        with zipfile.ZipFile(io.BytesIO(inner)) as iz:
            build = iz.read("build.bin")
    except Exception:
        return None
    uv = swap_icon_uv_box(build)
    if not uv:
        return None
    u0, v0, u1, v1 = uv
    x0 = max(0, min(w - 1, int(u0 * w)))
    x1 = max(x0, min(w - 1, int(round(u1 * w)) - 1))
    # 翻轉後的列座標：v=1 在頂部 (y=0)，v=0 在底部 (y=h-1)
    y0 = max(0, min(h - 1, int((1.0 - v1) * h)))
    y1 = max(y0, min(h - 1, int(round((1.0 - v0) * h)) - 1))
    return x0, y0, x1, y1


def trim_alpha(rgba, w, h, box, threshold=ALPHA_THRESHOLD):
    """在給定的 box 內收緊到實際有非透明像素的範圍。"""
    bx0, by0, bx1, by1 = box
    x0, y0, x1, y1 = bx1, by1, bx0, by0
    found = False
    for y in range(by0, by1 + 1):
        row = y * w
        for x in range(bx0, bx1 + 1):
            if rgba[(row + x) * 4 + 3] > threshold:
                if x < x0:
                    x0 = x
                if x > x1:
                    x1 = x
                if y < y0:
                    y0 = y
                if y > y1:
                    y1 = y
                found = True
    return (x0, y0, x1, y1) if found else box


def dominant_color(rgba, step=16):
    """取樣找出最常見的顏色，當成背景色。"""
    counts = {}
    for i in range(0, len(rgba) - 3, 4 * step):
        key = rgba[i:i + 4]
        counts[key] = counts.get(key, 0) + 1
    return max(counts, key=counts.get) if counts else b"\x00\x00\x00\x00"


def subject_mask(rgba, w, h, bg, threshold=ALPHA_THRESHOLD, tol=40):
    """不是背景、也不是透明的像素。"""
    br, bgc, bb, ba = bg[0], bg[1], bg[2], bg[3]
    mask = bytearray(w * h)
    for i in range(w * h):
        o = i * 4
        if rgba[o + 3] <= threshold:
            continue
        if (abs(rgba[o] - br) <= tol and abs(rgba[o + 1] - bgc) <= tol
                and abs(rgba[o + 2] - bb) <= tol and abs(rgba[o + 3] - ba) <= tol):
            continue
        mask[i] = 1
    return mask


def largest_region(mask, w, h):
    """在遮罩上找最大連通區塊，回傳 bbox (x0, y0, x1, y1)；找不到回 None。"""
    seen = bytearray(w * h)
    best = None
    for sy in range(h):
        for sx in range(w):
            idx = sy * w + sx
            if seen[idx] or not mask[idx]:
                continue
            stack = [(sx, sy)]
            seen[idx] = 1
            area = 0
            x0, y0, x1, y1 = sx, sy, sx, sy
            while stack:
                x, y = stack.pop()
                area += 1
                if x < x0:
                    x0 = x
                elif x > x1:
                    x1 = x
                if y < y0:
                    y0 = y
                elif y > y1:
                    y1 = y
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx, ny = x + dx, y + dy
                    if 0 <= nx < w and 0 <= ny < h:
                        n = ny * w + nx
                        if not seen[n] and mask[n]:
                            seen[n] = 1
                            stack.append((nx, ny))
            if best is None or area > best[0]:
                best = (area, x0, y0, x1, y1)
    if best is None:
        return None
    return best[1:]


def crop(rgba, w, h, box, pad=4):
    """裁出 bbox 並留一圈透明邊，方便辨識。"""
    x0, y0, x1, y1 = box
    cw, ch = x1 - x0 + 1, y1 - y0 + 1
    ow, oh = cw + pad * 2, ch + pad * 2
    out = bytearray(ow * oh * 4)
    for y in range(ch):
        src = ((y0 + y) * w + x0) * 4
        dst = ((y + pad) * ow + pad) * 4
        out[dst:dst + cw * 4] = rgba[src:src + cw * 4]
    return ow, oh, bytes(out)


def encode_png(w, h, rgba):
    raw = b"".join(b"\x00" + rgba[y * w * 4:(y + 1) * w * 4] for y in range(h))

    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def decode_png(data):
    """把本程式 encode_png 產生的 8-bit RGBA PNG 解回 (w, h, rgba)。

    只支援非交錯、filter 0（encode_png 的輸出）；其他 PNG 丟 ValueError。
    """
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos, idat, w, h = 8, bytearray(), None, None
    while pos + 8 <= len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        tag = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if tag == b"IHDR":
            w, h, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body)
            if depth != 8 or ctype != 6 or interlace != 0:
                raise ValueError("unsupported PNG format")
        elif tag == b"IDAT":
            idat += body
        elif tag == b"IEND":
            break
    if not w or not h:
        raise ValueError("PNG has no IHDR")
    raw = zlib.decompress(bytes(idat))
    stride = w * 4
    if len(raw) != h * (stride + 1):
        raise ValueError("unexpected PNG data size")
    if any(raw[y * (stride + 1)] for y in range(h)):
        raise ValueError("unsupported PNG filter")
    return w, h, b"".join(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)] for y in range(h))


RECAP_COLS = 4
RECAP_GAP = 8
RECAP_BG = bytes((27, 27, 27, 255))


def compose_collage(png_paths, cols=RECAP_COLS, gap=RECAP_GAP):
    """把造型卡 PNG 排成拼圖 PNG（深色底、置中）；沒有任何圖回 None。"""
    cells = []
    for path in png_paths or []:
        with open(path, "rb") as f:
            cells.append(decode_png(f.read()))
    if not cells:
        return None
    cols = max(1, min(cols, len(cells)))
    rows = (len(cells) + cols - 1) // cols
    cw, ch = max(c[0] for c in cells), max(c[1] for c in cells)
    out_w = cols * cw + (cols + 1) * gap
    out_h = rows * ch + (rows + 1) * gap
    canvas = bytearray(RECAP_BG * (out_w * out_h))
    for n, (w, h, rgba) in enumerate(cells):
        r, c = divmod(n, cols)
        ox = gap + c * (cw + gap) + (cw - w) // 2
        oy = gap + r * (ch + gap) + (ch - h) // 2
        if rgba[3::4] == b"\xff" * (w * h):      # 造型卡不透明：直接貼，比逐像素混色快很多
            for y in range(h):
                dst = ((oy + y) * out_w + ox) * 4
                canvas[dst:dst + w * 4] = rgba[y * w * 4:(y + 1) * w * 4]
        else:
            _blend_premul(canvas, out_w, out_h, _premultiply(rgba), w, h, ox, oy)
    return encode_png(out_w, out_h, bytes(canvas))


def opaque_ratio(rgba):
    if not rgba:
        return 0.0
    return sum(1 for i in range(3, len(rgba), 4) if rgba[i] > ALPHA_THRESHOLD) / (len(rgba) // 4)


def render_icon_rgba(game_dir, prefab):
    """prefab -> (寬, 高, RGBA)；本機沒有這個造型的 .dyn 就回 None。"""
    path = os.path.join(game_dir, "data", "anim", "dynamic", prefab.lower() + ".dyn")
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        raw = f.read()
    tex = read_atlas(decrypt_dyn(raw))
    w, h, rgba = ktex_to_rgba(tex)

    box = load_swap_icon_box(game_dir, prefab, w, h)
    if box is not None:
        box = trim_alpha(rgba, w, h, box)
    else:
        bg = dominant_color(rgba)
        mask = subject_mask(rgba, w, h, bg)
        box = largest_region(mask, w, h)
    if box is None:
        return None
    return crop(rgba, w, h, box)


def render_prefab(game_dir, prefab):
    """prefab -> 透明底 PNG bytes；本機沒有這個造型的 .dyn 就回 None。"""
    icon = render_icon_rgba(game_dir, prefab)
    return encode_png(*icon) if icon else None


# ---------------------------------------------------------------------------
# Telegram 造型卡：遊戲收藏畫面上那塊黑框 + 稀有度底圖（frames_comp / frame_BG）
#
# frames_comp 的 idle_on 把三個東西疊在一起：frame 第 0 幀（137x124 黑框）在底、
# SWAP_frameBG（115x111 稀有度底圖，距黑框上緣 7.6px）蓋上去、SWAP_ICON 以 0.5 倍
# 置中畫在最上面。這裡直接用遊戲自帶貼圖合成，輸出不透明 PNG，Telegram 就不會變白底。
# ---------------------------------------------------------------------------
# 舊版單張造型圖大約 186x185 px；卡片原生 137x124，乘 1.5 約 206x186 跟以前一致
CARD_SCALE = 1.5
FRAME_BG_OFFSET_Y = 7.6

_FRAME_ASSETS = {}          # game_dir -> (frame_sprite, {symbol: bg_sprite})
_CARD_BASES = {}            # (game_dir, symbol, scale) -> (w, h, opaque RGBA)


def frame_symbol(rarity):
    """稀有度 -> frame_BG 的 symbol 名稱（對應 skinsutils.GetFrameSymbolForRarity）。"""
    name = (rarity or "Common").strip()
    if name.lower().startswith("heirloom"):
        return "heirloom"
    return {"complimentary": "common", "resurrected": "proofofpurchase"}.get(
        name.lower(), name.lower())


def parse_build(build_bytes):
    """解析 build.bin：回傳 ([(symbol_hash, [frame...])], vertices, {hash: name})。"""
    if build_bytes[:4] != b"BILD":
        raise ValueError("not a BILD file")
    _, _, nsyms, _, blen = struct.unpack_from("<4sIIII", build_bytes, 0)
    pos = 20 + blen
    natlas = struct.unpack_from("<I", build_bytes, pos)[0]
    pos += 4
    for _ in range(natlas):
        alen = struct.unpack_from("<I", build_bytes, pos)[0]
        pos += 4 + alen
    syms = []
    for _ in range(nsyms):
        shash, nimg = struct.unpack_from("<II", build_bytes, pos)
        pos += 8
        frames = [struct.unpack_from("<IIffffII", build_bytes, pos + i * 32)
                  for i in range(nimg)]
        pos += 32 * nimg
        syms.append((shash, frames))
    nverts = struct.unpack_from("<I", build_bytes, pos)[0]
    pos += 4
    verts = [struct.unpack_from("<ffffff", build_bytes, pos + i * 24)
             for i in range(nverts)]
    pos += nverts * 24
    names = {}
    if pos + 4 <= len(build_bytes):
        ntab = struct.unpack_from("<I", build_bytes, pos)[0]
        pos += 4
        for _ in range(ntab):
            h, ln = struct.unpack_from("<II", build_bytes, pos)
            pos += 8
            names[h] = build_bytes[pos:pos + ln].decode("utf-8", "replace")
            pos += ln
    return syms, verts, names


def _atlas_sprite(tex_rgba, tw, th, verts, frame):
    """把 build frame 的 UV 範圍從 atlas 裁成一張 sprite (w, h, RGBA)。"""
    vs = verts[frame[6]:frame[6] + frame[7]]
    us = [v[3] for v in vs]
    vv = [v[4] for v in vs]
    x0 = max(0, int(round(min(us) * tw)))
    x1 = min(tw, int(round(max(us) * tw)))
    y0 = max(0, int(round((1.0 - max(vv)) * th)))
    y1 = min(th, int(round((1.0 - min(vv)) * th)))
    cw, ch = x1 - x0, y1 - y0
    out = bytearray(cw * ch * 4)
    for y in range(ch):
        src = ((y0 + y) * tw + x0) * 4
        out[y * cw * 4:(y + 1) * cw * 4] = tex_rgba[src:src + cw * 4]
    return cw, ch, bytes(out)


def load_frame_assets(game_dir):
    """讀遊戲內的黑框與各稀有度底圖；結果依 game_dir 快取。"""
    if game_dir in _FRAME_ASSETS:
        return _FRAME_ASSETS[game_dir]
    with zipfile.ZipFile(os.path.join(game_dir, "data", "anim", "frames_comp.zip")) as z:
        syms, verts, names = parse_build(z.read("build.bin"))
        tw, th, trgba = ktex_to_rgba(z.read("atlas-0.tex"))
    frame_hash = next((h for h, n in names.items() if n == "frame"), None)
    frame = None
    for shash, frames in syms:
        if shash == frame_hash and frames:
            frame = _atlas_sprite(trgba, tw, th, verts, frames[0])
            break
    with zipfile.ZipFile(os.path.join(game_dir, "data", "anim", "frame_bg.zip")) as z:
        bsyms, bverts, bnames = parse_build(z.read("build.bin"))
        btw, bth, brgba = ktex_to_rgba(z.read("atlas-0.tex"))
    bgs = {}
    for shash, frames in bsyms:
        if frames and shash in bnames:
            bgs[bnames[shash]] = _atlas_sprite(brgba, btw, bth, bverts, frames[0])
    if frame is None or not bgs:
        raise ValueError("frame assets are empty")
    _FRAME_ASSETS[game_dir] = (frame, bgs)
    return _FRAME_ASSETS[game_dir]


def _premultiply(rgba):
    out = bytearray(len(rgba))
    for i in range(0, len(rgba), 4):
        a = rgba[i + 3]
        if a == 255:
            out[i:i + 4] = rgba[i:i + 4]
        elif a:
            out[i] = rgba[i] * a // 255
            out[i + 1] = rgba[i + 1] * a // 255
            out[i + 2] = rgba[i + 2] * a // 255
            out[i + 3] = a
    return out


def _resize_premul(w, h, pm, nw, nh):
    """雙線性縮放（輸入已是預乘 alpha 的 RGBA bytes）。"""
    out = bytearray(nw * nh * 4)
    stride = w * 4
    xs = []
    for dx in range(nw):
        fx = max(0.0, min(w - 1.0, (dx + 0.5) * w / nw - 0.5))
        x0 = int(fx)
        xs.append((x0 * 4, min(x0 + 1, w - 1) * 4, fx - x0, 1.0 - (fx - x0)))
    for dy in range(nh):
        fy = max(0.0, min(h - 1.0, (dy + 0.5) * h / nh - 0.5))
        y0 = int(fy)
        wy = fy - y0
        ky = 1.0 - wy
        r0 = y0 * stride
        r1 = min(y0 + 1, h - 1) * stride
        o = dy * nw * 4
        for x0, x1, wx, kx in xs:
            a00, a01 = r0 + x0, r0 + x1
            b00, b01 = r1 + x0, r1 + x1
            for c in range(4):
                top = pm[a00 + c] * kx + pm[a01 + c] * wx
                bot = pm[b00 + c] * kx + pm[b01 + c] * wx
                out[o + c] = int(top * ky + bot * wy + 0.5)
            o += 4
    return out


def _blend_premul(dst, dw, dh, src, sw, sh, ox, oy):
    """把預乘 alpha 的 src 疊到不透明 dst 上（超出畫布自動裁掉）。"""
    for sy in range(sh):
        dy = oy + sy
        if dy < 0 or dy >= dh:
            continue
        for sx in range(sw):
            dx = ox + sx
            if dx < 0 or dx >= dw:
                continue
            si = (sy * sw + sx) * 4
            a = src[si + 3]
            if not a:
                continue
            di = (dy * dw + dx) * 4
            inv = 255 - a
            dst[di] = min(255, src[si] + (dst[di] * inv + 127) // 255)
            dst[di + 1] = min(255, src[si + 1] + (dst[di + 1] * inv + 127) // 255)
            dst[di + 2] = min(255, src[si + 2] + (dst[di + 2] * inv + 127) // 255)
            dst[di + 3] = 255


def _card_base(game_dir, symbol, scale):
    """黑框 + 指定稀有度底圖的放大底卡，快取起來給同稀有度的造型重用。"""
    key = (game_dir, symbol, scale)
    cached = _CARD_BASES.get(key)
    if cached:
        return cached
    frame, bgs = load_frame_assets(game_dir)
    fw, fh, frgba = frame
    cw, ch = int(round(fw * scale)), int(round(fh * scale))
    canvas = bytearray(b"\x00\x00\x00\xff" * (cw * ch))
    fpm = _resize_premul(fw, fh, _premultiply(frgba), cw, ch)
    _blend_premul(canvas, cw, ch, fpm, cw, ch, 0, 0)
    bg = bgs.get(symbol) or bgs.get("common")
    if bg:
        bw, bh, brgba = bg
        nw, nh = int(round(bw * scale)), int(round(bh * scale))
        bpm = _resize_premul(bw, bh, _premultiply(brgba), nw, nh)
        _blend_premul(canvas, cw, ch, bpm, nw, nh,
                      int(round((cw - nw) * 0.5)),
                      int(round(ch * FRAME_BG_OFFSET_Y / fh)))
    result = (cw, ch, bytes(canvas))
    _CARD_BASES[key] = result
    return result


def render_card(game_dir, prefab, rarity="Common", scale=CARD_SCALE):
    """prefab -> 黑框 + 稀有度底圖的造型卡 PNG；沒有 .dyn 回 None。

    遊戲的框素材讀不到時直接拋例外，不退回透明底圖：呼叫端會把結果當 v7 卡片
    永久快取（含 Telegram file_id），退回的白底圖一旦被快取就修不回來。
    """
    icon = render_icon_rgba(game_dir, prefab)
    if icon is None:
        return None
    cw, ch, base = _card_base(game_dir, frame_symbol(rarity), scale)
    iw, ih, irgba = icon
    nw = max(1, int(round(iw * scale * 0.5)))
    nh = max(1, int(round(ih * scale * 0.5)))
    ipm = _resize_premul(iw, ih, _premultiply(irgba), nw, nh)
    canvas = bytearray(base)
    _blend_premul(canvas, cw, ch, ipm, nw, nh, (cw - nw) // 2, (ch - nh) // 2)
    return encode_png(cw, ch, bytes(canvas))
