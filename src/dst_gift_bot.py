"""Don't Starve Together gift bot — run in the background with no game window.

Mechanism (reverse-engineered and verified on build 762172, see REPORT.md):
  1. steam_api64.dll + steam_appid.txt(322330) -> Steam auth session ticket
  2. POST https://login.kleientertainment.com/login/LoginViaSteam -> Klei token
  3. every 360 s POST /clientitems/DST/Tick  {"Token": ...}
     <- this is the heartbeat the game itself sends; it is what accrues drop time
  4. POST /clientitems/DST/DailyGift {"ClientToken": ...}   <- daily gift
  5. POST /clientitems/DST/GetAllItems                      <- confirm items arrived

Usage:
  python src/dst_gift_bot.py --once        # single cycle, prints result
  python src/dst_gift_bot.py               # daemon, one heartbeat every 6 minutes
  python src/dst_gift_bot.py --selftest
  python src/dst_gift_bot.py --game "D:\\Steam\\steamapps\\common\\Don't Starve Together"
"""
import argparse
import binascii
import collections
import ctypes
import datetime
import functools
import http.client
import io
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import dst_skinart
from gift_store import GiftStore

# 執行期檔案（state.json、config.json、gift_bot.db、icons_v7…）留在專案根目錄，
# 原始碼集中在 src/。
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TICK_INTERVAL = 360                    # matches the float constant at 0x1404f3390 in the client
DAILY_CHECK_INTERVAL = 3600
INVENTORY_CHECK_EVERY = 6              # every 6 heartbeats (36 min)
STATE_PATH = os.path.join(BASE, "state.json")
GIFT_DB_PATH = os.environ.get("DST_GIFT_DB") or os.path.join(BASE, "gift_bot.db")
LOG_PATH = os.path.join(BASE, "dst_gift_bot.log")
LOG_MAX_BYTES = 5 * 1024 * 1024        # 單一日誌上限；超過就輪替成 .log.1（只留一份備份）
LOCK_PATH = os.path.join(BASE, "dst_gift_bot.lock")
CONFIG_PATH = os.path.join(BASE, "config.json")
TG_API = os.environ.get("DST_TELEGRAM_API_BASE", "https://api.telegram.org")
WEEK_ANCHOR = 1767303600        # 已知的週四 21:40 UTC，用來推算每週重置邊界
CONFIG = {}
SKIN_NAMES = {}                 # prefab -> 英文名（遊戲自己的 skin_strings.lua）
SKIN_ZH = {}                    # 英文名 -> 繁中名（chinese_t.po）
SKIN_RARITY = {}                # prefab -> 稀有度（clothing/misc_items/skinprefabs…）
SKIN_BUILD = {}                 # prefab -> .dyn 檔名（skinprefabs 的 build_name_override）
SKIN_RARITY_MOD = {}            # prefab -> rarity_modifier（Woven 等，顯示在稀有度前面）
RARITY_NAMES = {}               # 'Spiffy' -> ('Spiffy', '炫酷')（chinese_t.po 的 STRINGS.UI.RARITY）
ICON_CACHE_PATH = os.path.join(BASE, "icons.json")
# 產圖方式一改版就換目錄名，避免吃到舊的快取圖（v7 = 黑框 + 稀有度底圖造型卡，206x186）
ICON_DIR = os.path.join(BASE, "icons_v7")
RECAP_DIR = os.path.join(BASE, "icons_recap")   # 每週抽卡戰報拼圖（icons*/ 已被 gitignore）
ICON_CACHE = {}                 # PREFAB -> 本機產生的 PNG 路徑
_ICON_LOCK = threading.Lock()   # 保護 ICON_CACHE 與圖檔寫入
STORE = None                    # 延遲開啟的 SQLite 儲存
_FILE_IDS = {}                  # PREFAB -> Telegram photo file_id（記憶體快取）
# file_id 是綁定「已上傳的那張圖」的；卡片樣式一換，舊 file_id 就不能再拿來顯示
MEDIA_KEY_PREFIX = "card_v7:"
_MEDIA_LOCK = threading.Lock()
_PAGER_COND = threading.Condition()
_PAGER_PENDING = {}             # (chat, message_id) -> (token, state, 最新要顯示的 index)
_PAGER_THREAD = None            # 常駐翻頁 worker，重用同一條 keep-alive 連線

SLOT_EMOJI = {"BODY": "👕", "LEGS": "👖", "FEET": "👟", "HAND": "🧤", "HEAD": "🎩",
              "DECOR": "🪑", "PROFILEFLAIR": "✨", "PROFILEICON": "🖼", "EMOTE": "💃",
              "PORTRAIT": "🖼", "MODE": "🎭", "GRAVESTONE": "🪦"}


# 遊戲定義造型稀有度的資料檔（對應 skinsutils.lua 的 GetAllItemCategories）
RARITY_FILES = (
    "scripts/prefabs/skinprefabs.lua",
    "scripts/clothing.lua",
    "scripts/misc_items.lua",
    "scripts/beefalo_clothing.lua",
    "scripts/emote_items.lua",
    "scripts/emoji_items.lua",
    "scripts/idleanimations_items.lua",
)


def _skin_defs(z):
    """逐一產生 (prefab, 定義內文)，涵蓋 RARITY_FILES 的兩種寫法。"""
    for name in RARITY_FILES:
        try:
            text = z.read(name).decode("utf-8", "replace")
        except KeyError:
            continue
        # skinprefabs.lua：table.insert(prefs, CreatePrefabSkin("name", { ... rarity = "X" ... }))
        yield from re.findall(
            r'CreatePrefabSkin\(\s*"([^"]+)"\s*,\s*\{(.*?)\n\}\)', text, re.S)
        # clothing.lua / misc_items.lua 等：\tname =\n\t{ ... },
        yield from re.findall(
            r'(?m)^\t([A-Za-z0-9_]+)\s*=\s*\n\t\{(.*?)\n\t\},', text, re.S)


def _skin_field(z, field):
    """prefab -> 指定欄位的字串值；同一個 prefab 以先出現的檔案為準。"""
    out = {}
    pat = re.compile(r"\b" + field + r'\s*=\s*"([^"]+)"')
    for prefab, body in _skin_defs(z):
        m = pat.search(body)
        if m and prefab not in out:
            out[prefab] = m.group(1)
    return out


def read_skin_rarities(z):
    """從 scripts.zip 解析 prefab -> 稀有度；沒寫 rarity 的（基本款衣服）依遊戲規則算 Common。"""
    return _skin_field(z, "rarity")


def read_skin_builds(z):
    """build_name_override：ItemType 名稱和 .dyn 檔名不同時用。

    不只 skinprefabs.lua，衣服也有，例如 clothing.lua 的
    body_wx78_survivorp（Woven 版）共用 body_wx78_survivor 的圖。
    """
    return _skin_field(z, "build_name_override")


def load_skin_names():
    """從遊戲自己的字串表取造型名稱與稀有度，離線、確定、不用猜圖片網址。"""
    global SKIN_NAMES, SKIN_ZH, SKIN_RARITY, SKIN_RARITY_MOD, SKIN_BUILD
    try:
        import zipfile
        path = os.path.join(GAME_DIR, "data", "databundles", "scripts.zip")
        with zipfile.ZipFile(path) as z:
            lua = z.read("scripts/skin_strings.lua").decode("utf-8", "replace")
            block = re.search(r"STRINGS\.SKIN_NAMES\s*=\s*\{(.*?)\n\}", lua, re.S)
            SKIN_NAMES = dict(re.findall(r'(\w+)\s*=\s*"((?:[^"\\]|\\.)*)"', block.group(1)))
            SKIN_RARITY = read_skin_rarities(z)
            SKIN_RARITY_MOD = _skin_field(z, "rarity_modifier")
            SKIN_BUILD = read_skin_builds(z)
            for po_name in ("chinese_t.po", "chinese_s.po"):
                try:
                    po = z.read(f"scripts/languages/{po_name}").decode("utf-8", "replace")
                except KeyError:
                    continue
                SKIN_ZH = dict(re.findall(
                    r'msgid "((?:[^"\\]|\\.)*)"\s*\nmsgstr "((?:[^"\\]|\\.)*)"', po))
                RARITY_NAMES.update(
                    (k, (en, zh)) for k, en, zh in re.findall(
                        r'STRINGS\.UI\.RARITY\.(\w+)\s*\nmsgctxt "[^"]*"\s*\n'
                        r'msgid "([^"]*)"\s*\nmsgstr "([^"]*)"', po) if en)
                break
        log(f"skin names loaded: {len(SKIN_NAMES)} prefabs, {len(SKIN_ZH)} translations, "
            f"{len(SKIN_RARITY)} rarities, {len(SKIN_BUILD)} build overrides")
    except Exception as e:
        log(f"could not read skin names from the game: {e}")


def skin_rarity(prefab):
    """prefab -> 稀有度字串；查不到就跟遊戲的 GetRarityForItem 一樣當 Common。"""
    if not prefab:
        return "Common"
    return SKIN_RARITY.get(prefab.lower()) or "Common"


def rarity_text(rarity, modifier=None):
    """'Spiffy' -> '炫酷（Spiffy）'，用遊戲自己的 STRINGS.UI.RARITY 翻譯；沒翻譯就只給英文。

    有 rarity_modifier（例如 Woven）時照遊戲的寫法接在前面：'織造-傑出（Woven - Distinguished）'。
    """
    en, zh = RARITY_NAMES.get(rarity, (rarity, ""))
    if modifier:
        men, mzh = RARITY_NAMES.get(modifier, (f"{modifier} - ", ""))
        en = men + en
        zh = (mzh + zh) if mzh and zh else ""
    return f"{zh}（{en}）" if zh and zh != en else en


def skin_english(item_type):
    """遊戲裡的英文原名；顏色後綴已經在中文標籤上，這裡不重複。"""
    return SKIN_NAMES.get(item_type.lower()) or item_type.replace("_", " ").title()


def card_caption(gift, detail=None):
    """造型卡與推播的說明文字：中文名、英文原名、稀有度（HTML），detail 會接在最後一行。"""
    lines = [f"<b>{esc(gift_label(gift))}</b>"]
    item = gift.get("item")
    if item:
        lines.append(esc(skin_english(item)))
        lines.append(f"稀有度：{esc(rarity_text(skin_rarity(item), SKIN_RARITY_MOD.get(item.lower())))}")
    if detail:
        lines.append(esc(detail))
    return "\n".join(lines)


SOURCE_TEXT = {"tick": "計時掉落", "daily": "每日禮物"}


def card_detail(gift, cards):
    """翻頁卡片的最後一行：收到時間與來源；同款重複時加上「同款第 k/n 件」。

    同一個造型掉好幾次時圖和名稱都一樣，只靠這行才看得出翻到了不同筆。
    """
    text = f"🕒 {local_time(gift['time'])} · {SOURCE_TEXT.get(gift.get('source'), gift.get('source'))}"
    same = sorted((g for g in cards if g.get("item") == gift.get("item")),
                  key=lambda g: g["time"])
    if len(same) > 1:
        text += f" · 同款第 {next(i for i, g in enumerate(same, 1) if g is gift)}/{len(same)} 件"
    return text


def gift_badge(gift, gifts):
    """開獎徽章：第一次入手標「新造型」，之後標「同款第 n 件」。

    gifts 是「這件禮物加入之前」的清單。沒造型資訊或還沒開的盒子（MYSTERYBOX）
    不標：它們每件都長一樣，標了只會誤導。
    """
    item = gift.get("item")
    if not item or str(item).upper().startswith("MYSTERYBOX"):
        return ""
    same = sum(1 for g in (gifts or []) if g.get("item") == item)
    return f"🔁 同款第 {same + 1} 件" if same else "✨ 新造型"


def _stem(token):
    for suffix in ("ies", "es", "s", "ed", "ing"):
        if len(token) > len(suffix) + 2 and token.endswith(suffix):
            return token[:-len(suffix)]
    return token


COLOR_WORDS = {
    "red", "crimson", "orange", "amber", "yellow", "gold", "golden", "green", "lime",
    "olive", "teal", "cyan", "blue", "navy", "indigo", "purple", "violet", "magenta",
    "pink", "rose", "white", "ivory", "cream", "black", "grey", "gray", "silver",
    "brown", "tan", "beige", "ruby", "sapphire", "emerald", "jade", "amethyst",
    "topaz", "jet", "pearl", "pure", "dark", "light", "pale", "snow", "ash", "mint",
}
NOISE_WORDS = {"basic", "none", "default", "set"}


def variant_suffix(prefab):
    """把 prefab 裡「不是造型本名」的部分抓出來，當成顏色後綴。

    BODY_BUTTONS_BLUE_SKY + "Buttoned Shirt" -> "Blue Sky"
    同一個名稱常對應多種顏色，不接後綴在 Telegram 上會看起來一模一樣。
    只在能確定是顏色時才接，接錯比不接更糟。
    """
    name = SKIN_NAMES.get(prefab.lower())
    if not name:
        return ""
    parts = prefab.split("_")
    rest = [w for w in parts[1:] if w.lower() not in NOISE_WORDS] if len(parts) > 1 else []
    stems = {_stem(t) for t in re.split(r"[^a-z0-9]+", name.lower()) if t}

    leftover, matched = [], False
    for token in rest:
        s = _stem(token.lower())
        if any(s and st and (s in st or st in s) for st in stems):
            matched = True
            continue
        leftover.append(token)

    if matched and leftover:
        return " ".join(w.capitalize() for w in leftover)

    # 本名對不上（Swimming Costume vs SWIMSUIT）或名稱已含全部資訊，
    # 這時只取最後兩段，而且必須是顏色詞才算數
    tail = rest[-2:]
    if len(tail) == 2 and all(w.lower() in COLOR_WORDS for w in tail):
        return " ".join(w.capitalize() for w in tail)
    return ""


def skin_label(item_type):
    """回傳帶圖示的可讀名稱，例如 '👕 紐扣襯衫'。"""
    if not item_type:
        return "🎁 未知造型"
    key = item_type.lower()
    en = SKIN_NAMES.get(key) or item_type.replace("_", " ").title()
    name = SKIN_ZH.get(en, en)
    suffix = variant_suffix(item_type) if key in SKIN_NAMES else ""
    emoji = SLOT_EMOJI.get(item_type.split("_")[0], "🎁")
    return f"{emoji} {name} · {suffix}" if suffix else f"{emoji} {name}"


def esc(text):
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def load_icons():
    """讀 icons.json；只留下目前 ICON_DIR 的快取，舊版產圖目錄的項目一律當不存在。"""
    global ICON_CACHE
    try:
        with open(ICON_CACHE_PATH, encoding="utf-8") as f:
            loaded = json.load(f)
    except Exception:
        loaded = {}
    icon_dir = os.path.normcase(os.path.abspath(ICON_DIR))
    ICON_CACHE = {
        k: v for k, v in loaded.items()
        if isinstance(v, str)
        and os.path.normcase(os.path.dirname(os.path.abspath(v))) == icon_dir
    }


def save_icons():
    with open(ICON_CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(ICON_CACHE, f, ensure_ascii=False, indent=1)


def resolve_icon(prefab):
    """用本機遊戲的 .dyn 合成造型卡（黑框 + 稀有度底圖），回傳 PNG 檔路徑；沒有就回 None。

    格式細節見 src/dst_skinart.py 與 REPORT.md；全程不連任何外部網站。
    """
    if not prefab:
        return None
    key = prefab.upper()
    cached = ICON_CACHE.get(key)
    if cached and os.path.isfile(cached):
        return cached
    with _ICON_LOCK:
        cached = ICON_CACHE.get(key)
        if cached and os.path.isfile(cached):
            return cached
        if not SKIN_RARITY:
            # 稀有度表沒讀到時畫出來的全是 Common 底圖，快取後就修不回來，寧可不出圖
            log(f"skinart skipped for {prefab}: rarity table not loaded")
            return None
        try:
            build = SKIN_BUILD.get(prefab.lower(), prefab)
            data = dst_skinart.render_card(GAME_DIR, build, skin_rarity(prefab))
        except Exception as e:
            log(f"skinart failed for {prefab}: {e}")
            return None
        if not data:
            return None
        os.makedirs(ICON_DIR, exist_ok=True)
        path = os.path.join(ICON_DIR, prefab.lower() + ".png")
        with open(path, "wb") as f:
            f.write(data)
        ICON_CACHE[key] = path
        save_icons()
        return path

ITEMS_URL = "https://items.kleientertainment.com/clientitems/DST/"
LOGIN_URL = "https://login.kleientertainment.com/login/LoginViaSteam"

GAME_DIR = None


def log(msg):
    line = f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        # ponytail: 只留一份 .1 備份（最多約 10MB）；要更多輪替再擴充
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > LOG_MAX_BYTES:
            os.replace(LOG_PATH, LOG_PATH + ".1")
    except OSError:
        pass
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config():
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(CONFIG, f, ensure_ascii=False, indent=2)


def notify(plain, html=None, photo=None, prefab=None):
    """可選的推播。Discord 吃純文字、Telegram 吃 HTML（有圖就送圖）。

    有任何一個頻道送出就回 True；完全沒設定或全部失敗回 False。
    """
    sent = False
    try:
        url = CONFIG.get("discord_webhook") or os.environ.get("DST_DISCORD_WEBHOOK")
        if url:
            _post_json(url, {"content": plain})
            sent = True
        tg = CONFIG.get("telegram") or {}
        tok = tg.get("token") or os.environ.get("DST_TELEGRAM_TOKEN")
        chat = tg.get("chat_id") or os.environ.get("DST_TELEGRAM_CHAT_ID")
        if not (tok and chat):
            return sent
        if photo and html:
            try:
                fid = media_file_id(prefab) if prefab else None
                if fid:                         # 同一張卡上傳過就用 file_id，免重傳
                    try:
                        _post_json(f"{TG_API}/bot{tok}/sendPhoto",
                                   {"chat_id": chat, "photo": fid, "caption": html,
                                    "parse_mode": "HTML"})
                        return True
                    except urllib.error.HTTPError as e:
                        err = http_error_text(e)
                        if e.code != 400 or "file identifier" not in err.lower():
                            raise
                        log(f"file_id 失效，重新上傳 {prefab}: {err}")
                        forget_media_file_id(prefab)
                if os.path.isfile(photo):       # 本機合成的圖，走 multipart 上傳
                    res = _post_multipart(f"{TG_API}/bot{tok}/sendPhoto", "photo", photo,
                                          {"chat_id": chat, "caption": html,
                                           "parse_mode": "HTML"})
                else:
                    res = _post_json(f"{TG_API}/bot{tok}/sendPhoto",   # 遠端 URL（備用圖源）
                                     {"chat_id": chat, "photo": photo, "caption": html,
                                      "parse_mode": "HTML"})
                if prefab:
                    remember_media_file_id(prefab, res)
                return True
            except Exception as e:
                log(f"photo send failed, falling back to text: {e}")
        payload = {"chat_id": chat, "text": html or plain, "disable_web_page_preview": True}
        if html:
            payload["parse_mode"] = "HTML"
        _post_json(f"{TG_API}/bot{tok}/sendMessage", payload)
        return True
    except Exception as e:
        log(f"notify failed: {e}")
        return sent


_HTTP_TLS = threading.local()
RETRY_AFTER_MAX = 30            # 429 要等更久就不等了，直接當失敗


def _retry_after(exc):
    """從 429 回應取 Telegram 要求等待的秒數（body 的 parameters.retry_after 或 Retry-After 標頭）。"""
    try:
        body = json.loads(exc.fp.getvalue().decode("utf-8", "replace"))
        return int(body["parameters"]["retry_after"])
    except Exception:
        pass
    try:
        return int(exc.headers.get("Retry-After"))
    except Exception:
        return None


def _http_post(url, data, content_type, timeout=10):
    """POST；被 Telegram 限流（429）時照 retry_after 等一次再送。

    429 代表請求被拒、沒有被處理，所以重送不會造成重複訊息。
    """
    try:
        return _http_post_once(url, data, content_type, timeout)
    except urllib.error.HTTPError as e:
        wait = _retry_after(e) if e.code == 429 else None
        if wait is None or wait > RETRY_AFTER_MAX:
            raise
        log(f"rate limited, retrying in {wait}s")
        time.sleep(max(1, wait))
        return _http_post_once(url, data, content_type, timeout)


@functools.lru_cache(maxsize=None)
def _proxy_for(scheme, host):
    """跟 urllib 一樣讀 HTTP(S)_PROXY / Windows 系統 proxy；沒有或被排除就回 None。

    ponytail: 結果在程序內快取，執行中改 proxy 設定要重啟才生效。
    """
    proxy = urllib.request.getproxies().get(scheme)
    if not proxy or urllib.request.proxy_bypass(host):
        return None
    return proxy


def _http_post_via_urllib(url, data, content_type, timeout):
    """有 proxy 時走 urllib（它會處理 proxy 與 CONNECT），沒有 keep-alive。"""
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": content_type})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        # 換成 BytesIO body，讓 http_error_text 與 _retry_after 的讀法跟直連時一樣
        raise urllib.error.HTTPError(url, e.code, e.reason, e.headers,
                                     io.BytesIO(e.read())) from None


def _http_post_once(url, data, content_type, timeout=10):
    """用 thread-local keep-alive 連線送 POST，省掉每次重新 TLS 握手。"""
    u = urllib.parse.urlsplit(url)
    if _proxy_for(u.scheme, u.hostname or ""):
        return _http_post_via_urllib(url, data, content_type, timeout)
    path = u.path + (("?" + u.query) if u.query else "")
    conns = getattr(_HTTP_TLS, "conns", None)
    if conns is None:
        conns = _HTTP_TLS.conns = {}
    key = (u.scheme, u.netloc)
    for attempt in range(2):
        conn = conns.get(key)
        reused = conn is not None
        if conn is None:
            cls = (http.client.HTTPSConnection if u.scheme == "https"
                   else http.client.HTTPConnection)
            conn = cls(u.hostname, u.port, timeout=timeout)
            conns[key] = conn
        else:
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
        try:
            conn.request("POST", path, body=data,
                         headers={"Content-Type": content_type,
                                  "Connection": "keep-alive"})
            resp = conn.getresponse()
            body = resp.read()
            if resp.status >= 400:
                raise urllib.error.HTTPError(
                    url, resp.status, resp.reason, dict(resp.getheaders()),
                    io.BytesIO(body))
            return body
        except urllib.error.HTTPError:
            raise
        except (http.client.HTTPException, OSError) as e:
            try:
                conn.close()
            except Exception:
                pass
            conns.pop(key, None)
            # 只有「重用的閒置連線已被對方關掉」才重送。逾時或新連線出錯時，請求可能
            # 已被處理（sendPhoto 已送出），重送會變成重複訊息。
            if attempt or not reused or isinstance(e, socket.timeout):
                raise


def _post_json(url, payload, timeout=10):
    body = _http_post(url, json.dumps(payload).encode(), "application/json", timeout)
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return {}


def _post_multipart(url, field, file_path, extra=None, timeout=30):
    """把本機檔案用 multipart/form-data 上傳（標準函式庫，沒有額外依賴）。"""
    boundary = "----dstgift" + binascii.hexlify(os.urandom(8)).decode()
    body = io.BytesIO()
    for key, value in (extra or {}).items():
        body.write(f"--{boundary}\r\n".encode())
        body.write(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode())
        body.write(str(value).encode())
        body.write(b"\r\n")
    body.write(f"--{boundary}\r\n".encode())
    body.write((f'Content-Disposition: form-data; name="{field}"; '
                f'filename="{os.path.basename(file_path)}"\r\n').encode())
    body.write(b"Content-Type: image/png\r\n\r\n")
    with open(file_path, "rb") as f:
        body.write(f.read())
    body.write(f"\r\n--{boundary}--\r\n".encode())
    raw = _http_post(url, body.getvalue(),
                     f"multipart/form-data; boundary={boundary}", timeout)
    return json.loads(raw.decode("utf-8", "replace"))


IS_WIN = sys.platform.startswith("win")
GAME_NAME = "Don't Starve Together"


def lib_candidates(game):
    """Where the Steamworks client library lives inside the game folder.

    Windows ships bin64/steam_api64.dll; the native Linux build ships a libsteam_api.so
    somewhere under the game root, and the exact folder has changed between builds.
    """
    if IS_WIN:
        return [os.path.join(game, "bin64", "steam_api64.dll")]
    return [os.path.join(game, "lib64", "libsteam_api.so"),
            os.path.join(game, "bin", "libsteam_api.so"),
            os.path.join(game, "lib", "libsteam_api.so"),
            os.path.join(game, "libsteam_api.so")]


def find_lib(game, explicit=None):
    for c in ([explicit] if explicit else []) + lib_candidates(game):
        if c and os.path.isfile(c):
            return c
    return None


def _steam_roots():
    """Every Steam library root we can discover on this OS."""
    roots = []
    if IS_WIN:
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam")
            roots.append(winreg.QueryValueEx(key, "SteamPath")[0])
        except Exception:
            pass
        roots += [r"C:\Program Files (x86)\Steam", r"C:\Program Files\Steam"]
    else:
        home = os.path.expanduser("~")
        roots += [os.path.join(home, ".steam", "steam"),
                  os.path.join(home, ".local", "share", "Steam"),
                  os.path.join(home, "snap", "steam", "common", ".local", "share", "Steam")]
    for r in list(roots):
        vdf = os.path.join(r, "steamapps", "libraryfolders.vdf")
        if os.path.isfile(vdf):
            roots += re.findall(r'"path"\s+"([^"]+)"', _read(vdf))
    return roots


def find_game(explicit=None):
    """Locate the DST install. Works no matter where this script lives."""
    cands = []
    if explicit:
        cands.append(explicit)
    if os.environ.get("DST_DIR"):
        cands.append(os.environ["DST_DIR"])
    cands.append(os.path.dirname(BASE))                     # script dropped inside the game folder
    for r in _steam_roots():
        r = r.replace("\\\\", "\\") if IS_WIN else r
        cands.append(os.path.join(r, "steamapps", "common", GAME_NAME))
    for c in cands:
        if c and find_lib(c):
            return os.path.abspath(c)
    return None


def build_version():
    # The User-Agent must carry the real build number or every call returns E_INVALID_TOKEN
    return _read(os.path.join(GAME_DIR, "version.txt")).strip()


class Steam:
    """Mints an auth session ticket through the Steamworks library; the game is never started."""

    def __init__(self, lib=None):
        path = lib or find_lib(GAME_DIR)
        if not path:
            raise RuntimeError(
                f"Steamworks library not found under {GAME_DIR}. "
                "Install DST for this OS, or point --game at the right folder.")
        work = os.path.join(BASE, "steamctx")
        os.makedirs(work, exist_ok=True)
        with open(os.path.join(work, "steam_appid.txt"), "w", encoding="utf-8") as f:
            f.write("322330")
        os.chdir(work)                      # SteamAPI_Init reads steam_appid.txt from cwd
        self.api = ctypes.WinDLL(path) if IS_WIN else ctypes.CDLL(path)
        self.api.SteamAPI_Init.restype = ctypes.c_bool
        if not self.api.SteamAPI_Init():
            raise RuntimeError(
                "SteamAPI_Init failed. Start the Steam client, make sure this account owns "
                "Don't Starve Together, then try again.")
        self.api.SteamAPI_RunCallbacks.restype = None
        self.api.SteamAPI_SteamUser_v021.restype = ctypes.c_void_p
        self.user = self.api.SteamAPI_SteamUser_v021()
        self._get = self.api.SteamAPI_ISteamUser_GetAuthSessionTicket
        self._get.restype = ctypes.c_uint32
        self._get.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
                              ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        self._cancel = self.api.SteamAPI_ISteamUser_CancelAuthTicket
        self._cancel.restype = ctypes.c_int
        self._cancel.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self.handle = 0

    def steam_id(self):
        fn = self.api.SteamAPI_ISteamUser_GetSteamID
        fn.restype = ctypes.c_uint64
        fn.argtypes = [ctypes.c_void_p]
        return fn(self.user)

    def ticket_hex(self):
        # Release the previous handle, otherwise a long run eats Steam's ticket quota
        if self.handle:
            self._cancel(self.user, self.handle)
            self.handle = 0
        buf = ctypes.create_string_buffer(4096)
        size = ctypes.c_uint32(0)
        self.handle = self._get(self.user, buf, 4096, ctypes.byref(size), None)
        return binascii.hexlify(buf.raw[:size.value]).decode().upper()

    def keepalive(self):
        self.api.SteamAPI_RunCallbacks()

    def shutdown(self):
        """放掉 Steam 工作階段，Steam 就不會再顯示「正在遊玩 DST」。"""
        try:
            if self.handle:
                self._cancel(self.user, self.handle)
                self.handle = 0
            self.api.SteamAPI_Shutdown.restype = None
            self.api.SteamAPI_Shutdown()
        except Exception as e:
            log(f"steam shutdown failed: {e}")


class Klei:
    def __init__(self, steam):
        self.steam = steam
        self.build = build_version()
        self.headers = {
            "User-Agent": f"DontStarveTogether/{self.build}",
            "Accept-Encoding": "deflate, gzip",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "charsets": "utf-8",
        }
        self.token = None
        self.user_id = None

    def _post(self, url, payload, timeout=30):
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST")
        for k, v in self.headers.items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8", "replace"))
            except Exception:
                return e.code, {"Error": True, "ErrorCode": f"HTTP_{e.code}"}

    def login(self):
        status, res = self._post(LOGIN_URL, {
            "SteamTicket": self.steam.ticket_hex(),
            "appid": "322330",
            "Game": "DontStarveTogether",
        })
        if res.get("Error") or not res.get("Token"):
            raise RuntimeError(f"Klei login failed ({status}) {res.get('ErrorCode')}")
        self.token = res["Token"]
        self.user_id = res["UserID"]
        log(f"logged in as {self.user_id} (build {self.build})")

    def tick(self):
        # The field really is named Token here; DailyGift/GetAllItems use ClientToken
        return self._post(ITEMS_URL + "Tick", {"Token": self.token})[1]

    def daily_gift(self):
        return self._post(ITEMS_URL + "DailyGift", {"ClientToken": self.token})[1]

    def inventory(self):
        _, res = self._post(ITEMS_URL + "GetAllItems", {
            "ClientToken": self.token,
            "InventoryStateToken": "",
            "CheckTwitchEntitlements": True,
        })
        return res.get("Items", []) if not res.get("Error") else None

    def open_gift(self, item_id):
        # 欄位名是大寫 ItemID；送小寫 item_id 會被忽略並回 ItemID 0，看起來像成功但什麼都沒做
        return self._post(ITEMS_URL + "SetItemOpened",
                          {"ClientToken": self.token, "ItemID": item_id})[1]


def get_store():
    global STORE
    if STORE is None:
        store = GiftStore(GIFT_DB_PATH)
        try:
            # 舊版卡片樣式的 file_id 永遠不會再被讀到，開啟時順手清掉
            n = store.prune_file_ids(MEDIA_KEY_PREFIX)
            if n:
                log(f"pruned {n} stale telegram file_ids")
        except Exception as e:
            log(f"file_id prune failed: {e}")
        STORE = store
    return STORE


def read_state_json():
    """只讀 state.json，不碰 SQLite（--stats 用；state.json 的 gifts 是完整備份）。"""
    state = {"ticks": 0, "gifts": [], "last_tick": 0, "item_count": 0}
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, encoding="utf-8") as f:
            state = json.load(f)
    state.setdefault("gifts", [])
    return state


def load_state():
    state = read_state_json()
    try:
        st = get_store()
        st.migrate_gifts(state["gifts"])        # 冪等合併：DB 缺的才補，不會蓋掉歷史
        state["gifts"] = st.list_gifts()
    except Exception as e:
        log(f"gift sqlite load failed, using state.json: {e}")
    return state


def save_state(state):
    # 先寫暫存檔再 os.replace，寫到一半當機也不會留下壞掉的 state.json
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def record_gifts(state, result, source):
    if not result.get("GiftReceived"):
        return False
    # 計時掉落回 Key；每日禮物沒有 Key，只有 ItemID，拿它當識別才查得回是哪件
    key = result.get("Key")
    gift = {"time": int(time.time()), "source": source,
            "key": key if key is not None else result.get("ItemID"),
            "item": result.get("ItemType")}
    label = gift_label(gift)
    gift["label"] = label
    badge = gift_badge(gift, state["gifts"])       # 要在 append 之前算，才不會算到自己
    state["gifts"].append(gift)
    try:
        get_store().add_gift(gift, raw=result)
    except Exception as e:
        log(f"gift sqlite write failed: {e}")
    log(f"GIFT RECEIVED via {source}: {gift.get('item') or 'no item info'}"
        f"  ({label}, week {week_count(state)}/8)")
    notify(f"GIFT {label}",
           f"{card_caption(gift, badge or None)}\n本週 {week_count(state)}/8 · "
           f"累積 {human_duration(state['ticks'] * TICK_INTERVAL)}",
           photo=resolve_icon(gift.get("item")), prefab=gift.get("item"))
    return True


def human_duration(seconds):
    d, r = divmod(int(seconds), 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    if d:
        return f"{d}d {h:02d}h"
    if h:
        return f"{h}h {m:02d}m"
    return f"{m}m"


def local_time(epoch, with_weekday=False):
    fmt = "%a %Y-%m-%d %H:%M" if with_weekday else "%Y-%m-%d %H:%M"
    return datetime.datetime.fromtimestamp(epoch).strftime(fmt)


def week_counts(state):
    """(計時掉落, 每日禮物, 本週全部)。8 件上限只算計時掉落，每日禮物是額外的。"""
    start, _ = week_bounds()
    w = [g for g in state["gifts"] if g["time"] >= start]
    return (sum(1 for g in w if g["source"] == "tick"),
            sum(1 for g in w if g["source"] == "daily"), w)


def week_count(state):
    return week_counts(state)[0]


def week_bounds(now=None):
    """目前這一週的起訖時間（週四 21:40 UTC 重置）。"""
    now = int(now or time.time())
    start = now - ((now - WEEK_ANCHOR) % (7 * 86400))
    return start, start + 7 * 86400


def stats(state):
    start, end = week_bounds()
    now = int(time.time())
    timed, daily, weekly = week_counts(state)
    print(f"week      {local_time(start)} -> {local_time(end)}  (local)")
    print(f"drops     {timed}/8 timed + {daily} daily")
    print(f"reset in  {human_duration(end - now)}  ({local_time(end, True)} local)")
    print(f"total     {len(state['gifts'])} gifts, {state['ticks']} heartbeats "
          f"({human_duration(state['ticks'] * TICK_INTERVAL)}), {state['item_count']} items")
    if weekly:
        print("recent:")
        for g in weekly[-5:]:
            print(f"  {local_time(g['time'])}  {g.get('item') or g.get('key')}  [{g['source']}]")


def progress_bar(value, total=8):
    filled = max(0, min(total, value))
    return "█" * filled + "░" * (total - filled)


def gift_label(gift):
    """每日禮物也會帶造型名，所以要用來源標記才分得出來。"""
    if not gift.get("item"):
        return "🎁 每日禮物"
    label = skin_label(gift["item"])
    return f"{label}（每日禮物）" if gift.get("source") == "daily" else label


def rarity_short(rarity):
    """稀有度的短標籤：有繁中翻譯用繁中，否則用英文原名。"""
    en, zh = RARITY_NAMES.get(rarity, (rarity, ""))
    return zh or en


def wardrobe_summary(inventory=None):
    """衣櫃收藏統計；inventory 是 {prefab: first_seen}。沒有名字表回 None。"""
    if not SKIN_NAMES:
        return None
    known = {p.lower() for p in SKIN_NAMES}
    inv = {str(p).lower(): t for p, t in (inventory or {}).items()
           if str(p).lower() in known}
    rarity_total, rarity_owned = collections.Counter(), collections.Counter()
    slot_total, slot_owned = collections.Counter(), collections.Counter()
    for p in known:
        rarity_total[skin_rarity(p)] += 1
        slot_total[p.split("_", 1)[0].upper()] += 1
    for p in inv:
        rarity_owned[skin_rarity(p)] += 1
        slot_owned[p.split("_", 1)[0].upper()] += 1
    try:
        synced = get_store().inventory_synced_at()
    except Exception:
        synced = None
    return {"owned": len(inv), "total": len(known), "inventory": inv,
            "rarity_total": rarity_total, "rarity_owned": rarity_owned,
            "slot_total": slot_total, "slot_owned": slot_owned, "synced_at": synced}


def wardrobe_owned_count():
    try:
        summary = wardrobe_summary(get_store().list_inventory())
    except Exception:
        return 0
    return len(summary["inventory"]) if summary else 0


def render_collection():
    """ /collection 的衣櫃收藏護照：收集率、稀有度、部位與上次同步時間。"""
    try:
        inventory = get_store().list_inventory()
    except Exception as e:
        log(f"collection load failed: {e}")
        inventory = {}
    summary = wardrobe_summary(inventory)
    if not summary:
        return "造型名稱表還沒載入，暫時無法計算衣櫃收藏。"
    if not summary["inventory"]:
        return ("👕 <b>衣櫃收藏護照</b>\n\n還沒有快照。\n"
                "下一次庫存檢查（每 36 分鐘）會自動同步，先確認 bot 正在執行。")
    pct = summary["owned"] / summary["total"] * 100
    lines = [
        "👕 <b>衣櫃收藏護照</b>",
        f"<b>{summary['owned']}</b> / {summary['total']} 種造型（{pct:.1f}%）",
        "",
        "<b>稀有度</b>",
    ]
    for r in sorted(summary["rarity_total"],
                    key=lambda r: (-summary["rarity_total"][r], r)):
        lines.append(f"{esc(rarity_short(r))} {summary['rarity_owned'][r]}/{summary['rarity_total'][r]}")
    lines += ["", "<b>部位 / 分類</b>"]
    prefixes = sorted(summary["slot_total"],
                      key=lambda s: (-summary["slot_total"][s], s))
    for slot in prefixes[:12]:
        emoji = SLOT_EMOJI.get(slot, "🎁")
        lines.append(f"{emoji} {slot.title()} "
                     f"{summary['slot_owned'].get(slot, 0)}/{summary['slot_total'][slot]}")
    if len(prefixes) > 12:
        rest = prefixes[12:]
        lines.append(f"…其他 {len(rest)} 類 "
                     f"{sum(summary['slot_owned'].get(s, 0) for s in rest)}/"
                     f"{sum(summary['slot_total'][s] for s in rest)}")
    synced = summary["synced_at"]
    lines += ["", f"🕒 上次同步：{local_time(synced) if synced else '尚未同步'}"]
    return "\n".join(lines)


def render_progress(state):
    _, end = week_bounds()
    now = int(time.time())
    timed, daily, weekly = week_counts(state)
    lines = [
        "🎁 <b>DST 掉落進度</b>",
        f"<code>{progress_bar(timed)}</code> <b>{timed}</b>/8 計時掉落",
        "",
        f"每日禮物 <b>{daily}</b> 件 · 庫存 <b>{state['item_count']}</b> 件",
        f"累積 <b>{human_duration(state['ticks'] * TICK_INTERVAL)}</b>",
        f"⏳ 重置 <b>{local_time(end, True)}</b>（還有 {human_duration(end - now)}）",
    ]
    owned = wardrobe_owned_count() if SKIN_NAMES else 0
    if owned:
        lines.insert(4, f"衣櫃收藏 <b>{owned}</b> / {len(SKIN_NAMES)} 種造型（/collection 看細節）")
    if weekly:
        lines += ["", "<b>最近</b>"]
        for g in reversed(weekly[-3:]):
            lines.append(f"{esc(gift_label(g))} · {local_time(g['time'])}")
    return "\n".join(lines)


RECAP_LIMIT = 8


def recap_gifts(state, week_start, limit=RECAP_LIMIT):
    """指定週要放進拼圖的掉落：計時掉落優先，名額不夠才用每日禮物補；依時間排序。"""
    end = week_start + 7 * 86400
    week = [g for g in state["gifts"] if week_start <= g["time"] < end and g.get("item")]
    week.sort(key=lambda g: (g.get("source") != "tick", g["time"]))
    picked = week[:limit]
    picked.sort(key=lambda g: g["time"])
    return picked


def build_recap_image(state, week_start):
    """把指定週的掉落排成拼圖 PNG，回傳路徑；一張圖都生不出來回 None。"""
    paths = []
    for g in recap_gifts(state, week_start):
        path = resolve_icon(g.get("item"))
        if path:
            paths.append(path)
    if not paths:
        return None
    data = dst_skinart.compose_collage(paths)
    if not data:
        return None
    os.makedirs(RECAP_DIR, exist_ok=True)
    name = "recap_" + datetime.datetime.fromtimestamp(week_start).strftime("%Y%m%d") + ".png"
    path = os.path.join(RECAP_DIR, name)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return path


def render_recap_caption(state, week_start, max_chars=None):
    """抽卡戰報文字：統計、稀有度與本週清單；max_chars 給照片說明（上限 1024）用。"""
    end = week_start + 7 * 86400
    gifts = [g for g in state["gifts"] if week_start <= g["time"] < end]
    timed = sum(1 for g in gifts if g.get("source") == "tick")
    daily = sum(1 for g in gifts if g.get("source") == "daily")
    seen = {g.get("item") for g in state["gifts"]
            if g["time"] < week_start and g.get("item")}
    fresh = {g["item"] for g in gifts if g.get("item") and g["item"] not in seen}
    lines = [
        f"🎁 <b>抽卡戰報</b> {local_time(week_start)[:10]} → {local_time(end)[:10]}",
        f"計時掉落 <b>{timed}</b>/8 · 每日禮物 <b>{daily}</b> 件 · 新造型 <b>{len(fresh)}</b> 種",
    ]
    counts = collections.Counter(skin_rarity(g["item"]) for g in gifts if g.get("item"))
    if counts:
        lines.append("稀有度：" + " · ".join(
            f"{esc(rarity_short(r))}×{n}" for r, n in counts.most_common()))
    items = sorted(gifts, key=lambda g: g["time"])
    if items:
        lines.append("")
        for i, g in enumerate(items):
            row = f"{esc(gift_label(g))} · {local_time(g['time'])}"
            if max_chars and len("\n".join(lines + [row])) > max_chars - 30:
                lines.append(f"…還有 {len(items) - i} 件")
                break
            lines.append(row)
    return "\n".join(lines)


def notify_configured():
    url = CONFIG.get("discord_webhook") or os.environ.get("DST_DISCORD_WEBHOOK")
    tg = CONFIG.get("telegram") or {}
    tok = tg.get("token") or os.environ.get("DST_TELEGRAM_TOKEN")
    chat = tg.get("chat_id") or os.environ.get("DST_TELEGRAM_CHAT_ID")
    return bool(url or (tok and chat))


def send_recap(state, week_start):
    """把指定週的戰報推播到已設定的頻道（有圖附圖、沒圖純文字）；回傳是否有送出。"""
    photo = None
    try:
        photo = build_recap_image(state, week_start)
    except Exception as e:
        log(f"recap image failed: {e}")
    html = render_recap_caption(state, week_start, max_chars=900 if photo else 3900)
    plain = re.sub(r"<[^>]+>", "", html)
    return notify(plain, html, photo=photo)


def maybe_push_recap(state, now=None):
    """換週後第一次進到開窗流程時，推一次上一週的抽卡戰報；同一週只推一次。

    冪等鍵是「上一週的起始 epoch」，存在 meta.last_recap_week。不從 last_tick 推算：
    bot 休息時 last_tick 可能停在舊週，每次進窗直接看日曆上的上一週，漏推會在下次開窗補上。
    """
    if not notify_configured():
        return False
    now = int(now or time.time())
    prev = week_bounds(now)[0] - 7 * 86400
    try:
        store = get_store()
        if store.get_meta("last_recap_week") == str(prev):
            return False
        gifts = [g for g in state["gifts"] if prev <= g["time"] < prev + 7 * 86400]
        if not gifts:
            store.set_meta("last_recap_week", str(prev))
            return False
        ok = send_recap(state, prev)
        if ok:
            store.set_meta("last_recap_week", str(prev))
            log(f"weekly recap pushed for week {local_time(prev)[:10]}")
        return ok
    except Exception as e:
        log(f"weekly recap failed: {e}")
        return False


def send_recap_telegram(token, chat, state, week_start):
    """回應 /recap：把本週戰報送到這個 Telegram 對話（不推 Discord）。"""
    end = week_start + 7 * 86400
    if not any(week_start <= g["time"] < end for g in state["gifts"]):
        telegram_send(token, chat, "本週還沒有掉落，開獎後再來看看 🎁", markup=MAIN_KEYBOARD)
        return None
    photo = None
    try:
        photo = build_recap_image(state, week_start)
    except Exception as e:
        log(f"recap image failed: {e}")
    if photo:
        html = render_recap_caption(state, week_start, max_chars=900)
        return _send_card(token, chat, None, photo, html, MAIN_KEYBOARD, upload=True)
    return telegram_send(token, chat, render_recap_caption(state, week_start, max_chars=3900),
                         html=True, markup=MAIN_KEYBOARD)


TG_COMMANDS = [
    {"command": "stats", "description": "本週掉落進度與重置倒數"},
    {"command": "last", "description": "本週造型一覽（可翻頁）"},
    {"command": "collection", "description": "衣櫃收藏護照（收集率與稀有度）"},
    {"command": "recap", "description": "本週抽卡戰報（拼圖）"},
    {"command": "help", "description": "指令說明"},
]

HELP_TEXT = (
    "<b>DST 禮物機器人</b>\n\n"
    "/stats       本週進度、重置倒數、庫存與累積時數\n"
    "/last        本週造型一覽（可翻頁）\n"
    "/collection  衣櫃收藏護照：收集率、稀有度、部位\n"
    "/recap       本週抽卡戰報（拼圖）\n"
    "/help        這份說明\n\n"
    "背景每 6 分鐘送一次心跳，收到禮物會主動通知。"
)


def telegram_setup(token):
    """註冊指令清單與輸入框旁的選單按鈕，Telegram 的 / 按鈕就會列出來。"""
    try:
        _post_json(f"{TG_API}/bot{token}/setMyCommands", {"commands": TG_COMMANDS})
        _post_json(f"{TG_API}/bot{token}/setChatMenuButton",
                   {"menu_button": {"type": "commands"}})
        log("telegram command menu registered")
    except Exception as e:
        log(f"telegram menu setup failed: {e}")


MAIN_KEYBOARD = {
    "keyboard": [[{"text": "📊 本週進度"}, {"text": "🖼 最近掉落"}, {"text": "❓ 說明"}]],
    "resize_keyboard": True,
    "is_persistent": True,
}


def telegram_send(token, chat, text, html=False, markup=None):
    payload = {"chat_id": chat, "text": text, "disable_web_page_preview": True}
    if html:
        payload["parse_mode"] = "HTML"
    if markup:
        payload["reply_markup"] = markup
    _post_json(f"{TG_API}/bot{token}/sendMessage", payload)


def http_error_text(exc):
    """把 HTTPError 的 response body 抓出來，否則只看得到 'Bad Request'。

    body 只能讀一次，結果記在 exception 上，re-raise 後再呼叫也拿得到同樣內容。
    """
    cached = getattr(exc, "dst_text", None)
    if cached is not None:
        return cached
    try:
        text = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:160]}"
    except Exception:
        text = str(exc)
    try:
        exc.dst_text = text
    except Exception:
        pass
    return text


def telegram_answer(token, callback_id, text=None):
    payload = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text
    try:
        _post_json(f"{TG_API}/bot{token}/answerCallbackQuery", payload, timeout=5)
    except urllib.error.HTTPError as e:
        log(f"answerCallbackQuery failed: {http_error_text(e)}")
    except Exception as e:
        log(f"answerCallbackQuery failed: {e}")


def telegram_action(token, chat, action="upload_photo"):
    try:
        _post_json(f"{TG_API}/bot{token}/sendChatAction",
                   {"chat_id": chat, "action": action}, timeout=5)
    except Exception:
        pass


def _media_key(prefab):
    return MEDIA_KEY_PREFIX + prefab.upper()


def remember_media_file_id(prefab, response):
    """從 Telegram sendPhoto/editMessageMedia 回應記下 file_id，之後免上傳。"""
    if not prefab or not isinstance(response, dict):
        return
    photos = (response.get("result") or {}).get("photo")
    if not photos:
        return
    file_id = photos[-1].get("file_id")
    if not file_id:
        return
    key = _media_key(prefab)
    with _MEDIA_LOCK:
        _FILE_IDS[key] = file_id
    try:
        get_store().set_file_id(key, file_id)
    except Exception as e:
        log(f"file_id save failed for {prefab}: {e}")


def media_file_id(prefab):
    key = _media_key(prefab)
    with _MEDIA_LOCK:
        file_id = _FILE_IDS.get(key)
    if file_id:
        return file_id
    try:
        file_id = get_store().get_file_id(key)
    except Exception as e:
        log(f"file_id load failed for {prefab}: {e}")
        return None
    if file_id:
        with _MEDIA_LOCK:
            _FILE_IDS[key] = file_id
    return file_id


def forget_media_file_id(prefab):
    key = _media_key(prefab)
    with _MEDIA_LOCK:
        _FILE_IDS.pop(key, None)
    try:
        get_store().delete_file_id(key)
    except Exception as e:
        log(f"file_id delete failed for {prefab}: {e}")


def card_items(state):
    """可翻頁的造型卡：本週有 prefab 的掉落，新的在前。"""
    _, _, weekly = week_counts(state)
    return [g for g in reversed(weekly or state["gifts"]) if g.get("item")]


def pager_markup(index, total):
    row = []
    if index > 0:
        row.append({"text": "⬅️ 上一張", "callback_data": f"last:{index - 1}"})
    row.append({"text": f"{index + 1} / {total}", "callback_data": "noop"})
    if index < total - 1:
        row.append({"text": "下一張 ➡️", "callback_data": f"last:{index + 1}"})
    return {"inline_keyboard": [row]}


def _find_card(items, index):
    """只在「有圖的造型」裡翻頁，回傳 (index, total, gift, path)；一張都沒有就回 None。

    沒有 .dyn 的造型（例如 BODY_WX78_SURVIVORP）直接不列入：以前把它算進頁數再往後跳，
    從它後面那張按「上一張」會跳回原地，看起來就像按了沒反應。
    """
    cards = []
    for g in items:
        path = resolve_icon(g.get("item"))
        if path:
            cards.append((g, path))
    if not cards:
        return None
    index = max(0, min(index, len(cards) - 1))
    gift, path = cards[index]
    return index, len(cards), gift, path, card_detail(gift, [g for g, _ in cards])


def _send_card(token, chat, message_id, value, caption, markup,
               prefab=None, upload=False):
    if upload:
        extra = {"chat_id": chat, "caption": caption, "parse_mode": "HTML",
                 "reply_markup": json.dumps(markup, ensure_ascii=False)}
        if message_id:
            media = json.dumps({"type": "photo", "media": "attach://photo",
                                "caption": caption, "parse_mode": "HTML"},
                               ensure_ascii=False)
            extra = {"chat_id": chat, "message_id": message_id, "media": media,
                     "reply_markup": json.dumps(markup, ensure_ascii=False)}
            res = _post_multipart(f"{TG_API}/bot{token}/editMessageMedia", "photo",
                                  value, extra)
        else:
            telegram_action(token, chat)
            res = _post_multipart(f"{TG_API}/bot{token}/sendPhoto", "photo",
                                  value, extra)
    elif message_id:
        res = _post_json(f"{TG_API}/bot{token}/editMessageMedia", {
            "chat_id": chat, "message_id": message_id,
            "media": {"type": "photo", "media": value,
                      "caption": caption, "parse_mode": "HTML"},
            "reply_markup": markup})
    else:
        res = _post_json(f"{TG_API}/bot{token}/sendPhoto", {
            "chat_id": chat, "photo": value, "caption": caption,
            "parse_mode": "HTML", "reply_markup": markup})
    if prefab:
        remember_media_file_id(prefab, res)
    return res


def send_card(token, chat, state, index, message_id=None):
    """送出一張造型卡；有 message_id 就原地換圖，看過的圖用 file_id 免上傳。"""
    items = card_items(state)
    if not items:
        return None
    found = _find_card(items, index)
    if not found:
        return None
    index, total, gift, path, detail = found
    prefab = gift["item"]
    caption = card_caption(gift, detail)
    markup = pager_markup(index, total)
    file_id = media_file_id(prefab)
    try:
        if file_id:
            try:
                return _send_card(token, chat, message_id, file_id, caption, markup)
            except urllib.error.HTTPError as e:
                err = http_error_text(e)
                if "message is not modified" in err:
                    return None
                if e.code != 400 or "file identifier" not in err.lower():
                    raise
                log(f"file_id 失效，重新上傳 {prefab}: {err}")
                forget_media_file_id(prefab)
        return _send_card(token, chat, message_id, path, caption, markup,
                          prefab=prefab, upload=True)
    except urllib.error.HTTPError as e:
        err = http_error_text(e)
        if "message is not modified" not in err:
            log(f"send_card failed: {err}")
        return None
    except Exception as e:
        log(f"send_card failed: {e}")
        return None


def request_card(token, chat, state, num, message_id=None):
    """把翻頁丟給常駐的翻頁 worker，同一則訊息只保留最新目標，快速連點不排隊。"""
    global _PAGER_THREAD
    with _PAGER_COND:
        _PAGER_PENDING[(chat, message_id)] = (token, state, num)
        if _PAGER_THREAD is None or not _PAGER_THREAD.is_alive():
            _PAGER_THREAD = threading.Thread(target=_card_worker, daemon=True)
            _PAGER_THREAD.start()
        _PAGER_COND.notify()


def _card_worker():
    """單一常駐執行緒處理所有翻頁。

    keep-alive 連線是 thread-local 的；以前每次點擊開一條新執行緒，等於每次都重做
    TCP + TLS 握手（到 api.telegram.org 多一兩個來回）。常駐後同一條連線一直重用。
    ponytail: 所有翻頁依序處理，只有一個綁定的使用者，所以不會塞車。
    """
    while True:
        with _PAGER_COND:
            while not _PAGER_PENDING:
                _PAGER_COND.wait()
            key = next(iter(_PAGER_PENDING))
            token, state, num = _PAGER_PENDING.pop(key)
        started = time.monotonic()
        try:
            send_card(token, key[0], state, num, key[1])
        except Exception as e:
            log(f"card worker failed: {e}")
        ms = int((time.monotonic() - started) * 1000)
        if ms > 1500:
            log(f"card page {num + 1} took {ms} ms")


def warm_card_icons(state):
    """預先把本週掉落的造型圖快取好，翻頁時就不用現場解碼。"""
    for g in card_items(state):
        if g.get("item"):
            resolve_icon(g["item"])


LAST_LIMIT = 30     # Telegram 單則訊息上限 4096 字元；一行約 40 字，30 行很安全


def render_last(weekly, tail):
    """/last 的文字清單。本週沒掉落時列舊紀錄，但只列最新 LAST_LIMIT 筆。"""
    head = f"<b>本週 {len(tail)} 件</b>" if weekly else "<b>本週還沒有掉落</b>，以下是之前的紀錄"
    lines = [head] + [f"{esc(gift_label(g))} · {local_time(g['time'])}"
                      for g in tail[:LAST_LIMIT]]
    if len(tail) > LAST_LIMIT:
        lines.append(f"…還有 {len(tail) - LAST_LIMIT} 件")
    return "\n".join(lines)


def telegram_loop(state):
    """長輪詢 Telegram，讓 /stats 隨時可查。只有設定了 token 與 chat_id 才會啟動。"""
    tg = CONFIG.get("telegram") or {}
    token = tg.get("token") or os.environ.get("DST_TELEGRAM_TOKEN")
    chat = str(tg.get("chat_id") or os.environ.get("DST_TELEGRAM_CHAT_ID") or "")
    if not token:
        return
    log("telegram listener started" + ("" if chat else ", waiting for the first message to bind"))
    telegram_setup(token)
    threading.Thread(target=warm_card_icons, args=(state,), daemon=True).start()
    offset = 0
    while True:
        try:
            data = _post_json(f"{TG_API}/bot{token}/getUpdates",
                              {"offset": offset, "timeout": 30,
                               "allowed_updates": ["message", "callback_query"]},
                              timeout=40)
            for upd in data.get("result", []):
                offset = max(offset, int(upd.get("update_id", 0)) + 1)

                cq = upd.get("callback_query")      # 造型卡的翻頁按鈕
                if cq:
                    cchat = str(((cq.get("message") or {}).get("chat") or {}).get("id") or "")
                    if chat and cchat == chat:
                        payload = cq.get("data") or ""
                        if payload == "noop":
                            telegram_answer(token, cq.get("id"))
                        elif payload.startswith("last:"):
                            try:
                                num = int(payload.split(":", 1)[1])
                            except ValueError:
                                num = 0
                            # 先把換圖交給背景 worker，再回答回呼（回呼只有 10 秒壽命）：
                            # 兩個請求走不同執行緒的連線同時進行，換圖不用等回答的來回
                            request_card(token, chat, state, num,
                                         (cq.get("message") or {}).get("message_id"))
                            telegram_answer(token, cq.get("id"))
                    continue

                msg = upd.get("message") or {}
                this_chat = str((msg.get("chat") or {}).get("id") or "")
                if not this_chat:
                    continue
                if not chat:                    # 還沒綁定：第一則訊息決定擁有者
                    chat = this_chat
                    CONFIG.setdefault("telegram", {})["chat_id"] = chat
                    save_config()
                    log(f"telegram bound to chat {chat}")
                    telegram_send(token, chat,
                                  "已綁定這個對話，之後只回應這裡。\n輸入 /help 看指令。")
                if this_chat != chat:
                    continue                    # 只理會綁定的那個對話
                text = (msg.get("text") or "").strip().lower()
                if text.startswith(("/start", "/help")) or "說明" in text:
                    telegram_send(token, chat, HELP_TEXT, html=True, markup=MAIN_KEYBOARD)
                elif text.startswith(("/stats", "/status")) or "進度" in text:
                    telegram_send(token, chat, render_progress(state), html=True,
                                  markup=MAIN_KEYBOARD)
                elif text.startswith("/last") or "最近" in text:
                    _, _, weekly = week_counts(state)
                    tail = list(reversed(weekly or state["gifts"]))
                    if not tail:
                        telegram_send(token, chat, "還沒有紀錄", markup=MAIN_KEYBOARD)
                        continue
                    body = render_last(weekly, tail)
                    telegram_send(token, chat, body, html=True, markup=MAIN_KEYBOARD)
                    request_card(token, chat, state, 0)
                elif text.startswith("/collection") or "衣櫃" in text:
                    telegram_send(token, chat, render_collection(), html=True,
                                  markup=MAIN_KEYBOARD)
                elif text.startswith("/recap") or "戰報" in text:
                    try:
                        send_recap_telegram(token, chat, state, week_bounds()[0])
                    except Exception as e:
                        log(f"recap command failed: {e}")
                        telegram_send(token, chat, "戰報產生失敗，請稍後再試（詳見日誌）。",
                                      markup=MAIN_KEYBOARD)
        except Exception as e:
            log(f"telegram poll error: {e}")
            time.sleep(10)


def known_skin(prefab):
    """是不是遊戲認得的造型 prefab（ItemType 大小寫不敏感）。"""
    return bool(prefab) and str(prefab).lower() in SKIN_NAMES


def sync_wardrobe(items):
    """把 GetAllItems 的造型與 ItemID 寫進快照，回傳 (擁有造型數, 新增造型數)。

    沒有名字表時直接跳過；DB 失敗只記 log，絕不影響心跳與開盒。寫完衣櫃後順便做
    「庫存對帳」（reconcile_items），第一次建立基準時不會誤報。
    """
    if not SKIN_NAMES:
        return 0, 0
    skins = [i for i in (items or []) if known_skin(i.get("ItemType"))]
    owned = sorted({str(i.get("ItemType")).lower() for i in skins})
    if not owned:
        return 0, 0
    try:
        added = get_store().sync_inventory(owned)
    except Exception as e:
        log(f"wardrobe sync failed: {e}")
        added = 0
    log(f"wardrobe synced: {len(owned)}/{len(SKIN_NAMES)} skins owned, {added} new")
    reconcile_items(skins)
    return len(owned), added


def reconcile_items(items):
    """庫存對帳：回傳這次新發現、卻沒有禮物紀錄的 [(item_id, prefab)]，並推播一次。

    比對相鄰兩次 GetAllItems 的 ItemID：第一次看到的新 ItemID 若在 gifts 表找不到
    對應的 Key／ItemID，就是「未入帳」（Tick 回應遺失漏記，或手動遊玩／購買）。只通知、
    不自動補進 gifts：那不是確認的掉落，補了會讓每週 8 件進度失真。
    """
    pairs = []
    for i in items or []:
        try:
            item_id = int(i.get("ItemID"))
        except (TypeError, ValueError):
            continue
        if item_id > 0:
            pairs.append((item_id, str(i.get("ItemType") or "").lower()))
    if not pairs:
        return []
    try:
        store = get_store()
        baseline, fresh = store.sync_inventory_items(pairs)
        if baseline or not fresh:
            return []
        recorded = store.gift_keys()
    except Exception as e:
        log(f"inventory reconcile failed: {e}")
        return []
    unmatched = [(iid, prefab) for iid, prefab in fresh if iid not in recorded]
    if not unmatched:
        return []
    log("reconcile: new inventory items without a gift record: "
        + ", ".join(f"{iid}:{prefab}" for iid, prefab in unmatched))
    labels = [skin_label(prefab) for _, prefab in unmatched]
    notify(f"對帳發現 {len(unmatched)} 件未入帳物品",
           f"🔎 <b>庫存對帳</b>\n庫存裡有 {len(unmatched)} 件沒有禮物紀錄的新物品：\n"
           + "\n".join(f"• {esc(label)}" for label in labels)
           + "\n\n可能是漏記的掉落，也可能是手動遊玩或購買取得的。")
    return unmatched


def check_inventory(kl, state, auto_open=True):
    items = kl.inventory()
    if items is None:
        log("inventory query failed")
        return
    count = len(items)
    if state["item_count"] and count > state["item_count"]:
        log(f"inventory grew {state['item_count']} -> {count}")
    state["item_count"] = count
    log(f"holding {count} items")
    sync_wardrobe(items)
    if auto_open:
        open_pending(kl, items)


def open_pending(kl, items=None):
    """未開的禮物盒會讓之後的掉落全部卡住（心跳回 E_UNOPENED_ITEMS），所以收到就開。"""
    if items is None:
        items = kl.inventory() or []
    opened = 0
    for i in items:
        if i.get("Context", 1) == 1:        # Context 1 = 一般物品，其他值 = 未開盒
            continue
        item_id, item_type = i["ItemID"], i.get("ItemType", "?")
        res = kl.open_gift(item_id)
        if res.get("Error"):
            log(f"could not open {item_type} ({item_id}): {res.get('ErrorCode')}")
        else:
            log(f"opened {item_type} ({item_id})")
            opened += 1
    return opened


def run_once(kl, state, check_inv=True, auto_open=True):
    result = kl.tick()
    if result.get("ErrorCode") == "E_INVALID_TOKEN":
        kl.login()
        result = kl.tick()
    if result.get("ErrorCode") == "E_UNOPENED_ITEMS" and auto_open:
        log("drops blocked by unopened gifts, clearing them first")
        if open_pending(kl):
            result = kl.tick()
    state["ticks"] += 1
    state["last_tick"] = int(time.time())
    if not record_gifts(state, result, "tick"):
        if result.get("Error"):
            log(f"heartbeat #{state['ticks']} failed: {result.get('ErrorCode') or result}")
        else:
            log(f"heartbeat #{state['ticks']} ok  "
                f"(week {week_count(state)}/8, total {len(state['gifts'])}, "
                f"{human_duration(state['ticks'] * TICK_INTERVAL)} accrued)")
    elif auto_open:
        open_pending(kl)
    if check_inv:
        check_inventory(kl, state, auto_open)
    save_state(state)
    return result


SCHEDULE_DEFAULTS = {
    "hour": 6,              # 每天幾點開窗（本機時間）
    "daily_minutes": 10,    # 平日只開這麼久，拿每日禮物就關
    "friday_max_hours": 20, # 週五最多掛這麼久（滿 8 件就提早收工）
}
WEEKLY_CAP = 8


def _schedule_cfg():
    cfg = dict(SCHEDULE_DEFAULTS)
    cfg.update(CONFIG.get("schedule") or {})
    return cfg


def schedule_mode(state, now=None):
    """現在該不該開工？回 'friday'、'daily' 或 None（休息）。"""
    cfg = _schedule_cfg()
    now = now or datetime.datetime.now()
    hour = int(cfg["hour"])

    # 最近一次「週五開窗」時間；長窗允許跨到週六凌晨
    days_since_fri = (now.weekday() - 4) % 7
    friday = (now - datetime.timedelta(days=days_since_fri)).replace(
        hour=hour, minute=0, second=0, microsecond=0)
    if now < friday:
        friday -= datetime.timedelta(days=7)
    elapsed_fri = (now - friday).total_seconds()
    if (0 <= elapsed_fri < float(cfg["friday_max_hours"]) * 3600
            and week_count(state) < WEEKLY_CAP):
        return "friday"

    start = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if now < start:
        return None
    return "daily" if (now - start).total_seconds() < float(cfg["daily_minutes"]) * 60 else None


def seconds_to_next_window(now=None):
    cfg = _schedule_cfg()
    now = now or datetime.datetime.now()
    start = now.replace(hour=int(cfg["hour"]), minute=0, second=0, microsecond=0)
    if now < start:
        return (start - now).total_seconds()
    return ((start + datetime.timedelta(days=1)) - now).total_seconds()


def sleep_until_next_window():
    wait = seconds_to_next_window()
    log(f"idle: next window in {wait / 3600:.1f} h")
    end = time.time() + wait
    while time.time() < end:                   # 分段睡，讓 stop/restart 反應快一點
        time.sleep(min(300, max(1, end - time.time())))


def close_session(kl):
    if kl.steam is not None:
        kl.steam.shutdown()
        kl.steam = None
        kl.token = None


def daemon(kl, state, auto_open=True):
    last_daily = 0
    failures = 0
    log("daemon started (scheduled windows: "
        f"{_schedule_cfg()['hour']}:00, daily {_schedule_cfg()['daily_minutes']} min, "
        f"friday up to {_schedule_cfg()['friday_max_hours']} h)")
    if (CONFIG.get("telegram") or {}).get("token") or os.environ.get("DST_TELEGRAM_TOKEN"):
        threading.Thread(target=telegram_loop, args=(state,), daemon=True).start()

    while True:
        mode = schedule_mode(state)
        if mode is None:
            close_session(kl)
            sleep_until_next_window()
            continue

        if kl.steam is None:
            try:
                kl.steam = open_steam()
                kl.token = None
                log(f"window open: {mode}")
            except Exception as e:
                log(f"cannot open Steam: {e}")
                time.sleep(120)
                continue

        delay = TICK_INTERVAL
        try:
            # The Klei token expires after ~10-15 minutes, so log in every cycle
            kl.login()
            result = run_once(kl, state, check_inv=(state["ticks"] % INVENTORY_CHECK_EVERY == 0),
                              auto_open=auto_open)
            if result and result.get("Error"):
                failures += 1
            else:
                failures = 0
            if time.time() - last_daily > DAILY_CHECK_INTERVAL:
                if not record_gifts(state, kl.daily_gift(), "daily"):
                    # 每天只在第一次檢查時記一行，免得日誌被「還沒有」灌滿
                    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
                    if state.get("daily_checked") != today:
                        log(f"daily gift: nothing available yet ({today} UTC)")
                        state["daily_checked"] = today
                save_state(state)
                last_daily = time.time()
            maybe_push_recap(state)         # 換週後第一次進窗：補推上一週的抽卡戰報（一週一次）
        except Exception as e:              # 網路或 Steam 出問題：指數退避後重試
            failures += 1
            delay = min(60 * 2 ** (failures - 1), 900)
            log(f"error: {e} (failures={failures}, retry in {delay}s)")
            if failures == 3:
                notify(f"⚠️ DST bot keeps failing\n{e}")
        finally:
            if kl.steam is not None:
                kl.steam.keepalive()

        # 連續失敗到這個程度，光重試沒用，直接把 Steam 連線重建一次
        if failures >= 5:
            log("rebuilding Steam connection")
            try:
                close_session(kl)
                kl.steam = open_steam()
                failures = 0
            except Exception as e:
                log(f"rebuild failed: {e}")

        if mode == "friday" and week_count(state) >= WEEKLY_CAP:
            log(f"friday target reached ({week_count(state)}/{WEEKLY_CAP}), closing")
            close_session(kl)
            sleep_until_next_window()
            continue

        time.sleep(delay)


def acquire_lock():
    """同一時間只允許一個實例。

    兩個行程各開一個 Steam 工作階段會互相把對方踢掉，看起來就像「跑到一半莫名死掉」。
    鎖在行程結束時由作業系統釋放，所以當掉不會留下死鎖。
    """
    f = open(LOCK_PATH, "a+")
    if os.path.getsize(LOCK_PATH) == 0:
        f.write(".")
        f.flush()
    f.seek(0)
    try:
        if IS_WIN:
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def open_steam(lib=None, timeout=600):
    """A logon task can fire before Steam is ready, so keep retrying instead of dying."""
    deadline = time.time() + timeout
    while True:
        try:
            return Steam(lib)
        except Exception as e:
            if time.time() >= deadline:
                raise
            log(f"waiting for Steam: {e}")
            time.sleep(15)


def selftest():
    import struct
    # Weekly reset is Thursday 21:40 UTC; every key in the game's own drops file lands there
    dt = datetime.datetime.fromtimestamp(1767303600, datetime.timezone.utc)
    assert dt.weekday() == 3 and (dt.hour, dt.minute) == (21, 40), dt
    # Heartbeat interval constant as stored in the client, decoded as float, must be 360 s
    assert struct.unpack("<f", bytes.fromhex("0000b443"))[0] == TICK_INTERVAL
    # 平台分支：Windows 找 .dll，其他平台找 .so
    win_lib = "bin64/steam_api64.dll".replace("/", os.sep)
    nix_lib = "lib64/libsteam_api.so".replace("/", os.sep)
    want = win_lib if IS_WIN else nix_lib
    assert lib_candidates("game")[0] == os.path.join("game", want), lib_candidates("game")
    assert find_lib("no-such-folder") is None
    # 顏色後綴：接得出來的要接，接不出來的不能亂接（需要遊戲才有名字表）
    global GAME_DIR
    game = GAME_DIR or find_game()
    if game:
        GAME_DIR = game
        load_skin_names()
        assert variant_suffix("BODY_BUTTONS_BLUE_SKY") == "Blue Sky"
        assert variant_suffix("LEGS_WORTOX_SURVIVOR") == ""
    print(f"selftest ok (platform={'windows' if IS_WIN else 'posix'}, lib={want})")


SECRET_PATTERNS = (
    # Discord webhook
    (re.compile(r"https://(?:ptb\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_\-]+"),
     "https://discord.com/api/webhooks/***/***"),
    # Telegram bot token（URL 裡的 /bot123:ABC/ 或單獨出現的）
    (re.compile(r"/bot\d+:[A-Za-z0-9_\-]{20,}"), "/bot***:***"),
    (re.compile(r"\b\d{5,}:[A-Za-z0-9_\-]{25,}\b"), "***BOT_TOKEN***"),
    # JSON 裡的 Token / ClientToken / SteamTicket
    (re.compile(r'("(?:Token|ClientToken|SteamTicket|ticket|token)"\s*:\s*")[^"]*(")', re.I),
     r"\1***\2"),
    # Klei pcl-sing token 與帳號 ID
    (re.compile(r"pcl-[A-Za-z0-9_^.\-]{8,}"), "pcl-***"),
    (re.compile(r"\bKU_[A-Za-z0-9\-]{4,}"), "KU_***"),
)


def redact(text):
    """把日誌／設定裡可能出現的 token、webhook、帳號 ID 遮掉，回傳可安全貼出的文字。"""
    out = str(text)
    for pat, repl in SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _config_file_status():
    """回傳 (設定 dict, 錯誤訊息或 None)。doctor 用：壞掉的 config 不能默默當成空的。"""
    if not os.path.exists(CONFIG_PATH):
        return {}, "config.json 不存在（不使用推播，這是允許的）"
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return {}, f"config.json 無法解析：{e}"
    if not isinstance(data, dict):
        return {}, "config.json 最外層不是物件"
    return data, None


def _lock_is_held():
    """唯讀檢查有沒有另一個實例正握著鎖（不建立、不刪除鎖檔）。"""
    if not os.path.exists(LOCK_PATH):
        return False
    try:
        f = open(LOCK_PATH, "r+")
    except OSError:
        return True
    try:
        if IS_WIN:
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        f.close()


def doctor_lines(game=None, lib=None):
    """唯讀環境健檢：不開 Steam、不連網、不改 state/db/config，回傳報告行。"""
    lines = []
    issues = []

    def add(status, title, detail=""):
        if status in ("FAIL", "WARN"):
            issues.append(status)
        lines.append(f"[{status:<4}] {title}" + (f"：{detail}" if detail else ""))

    add("OK", "Python / 平台", f"{sys.version.split()[0]} · {'Windows' if IS_WIN else sys.platform}")
    game_dir = find_game(game)
    if game_dir:
        add("OK", "遊戲目錄", game_dir)
        version_file = os.path.join(game_dir, "version.txt")
        version = _read(version_file).strip() if os.path.isfile(version_file) else ""
        add("OK" if version else "WARN", "version.txt", version or "讀不到 build 號")
        steam_lib = find_lib(game_dir, lib)
        add("OK" if steam_lib else "FAIL", "Steam 程式庫",
            steam_lib or "找不到 steam_api64.dll / libsteam_api.so")
    else:
        add("FAIL", "遊戲目錄", "找不到 DST；可用 --game 指定")

    cfg, err = _config_file_status()
    if err:
        add("WARN" if "不存在" in err else "FAIL", "config.json", err)
    else:
        add("OK", "config.json", "可解析")
    discord = cfg.get("discord_webhook") or os.environ.get("DST_DISCORD_WEBHOOK")
    tg = cfg.get("telegram") or {}
    tok = tg.get("token") or os.environ.get("DST_TELEGRAM_TOKEN")
    chat = tg.get("chat_id") or os.environ.get("DST_TELEGRAM_CHAT_ID")
    add("OK", "Discord 推播", "已設定" if discord else "未設定")
    add("OK" if (bool(tok) == bool(chat)) else "WARN", "Telegram 推播",
        f"token {'已設定' if tok else '未設定'} · chat_id {'已設定' if chat else '未設定'}"
        + ("" if bool(tok) == bool(chat) else "（兩個要一起設定）"))

    if not os.path.isfile(STATE_PATH):
        add("WARN", "state.json", "不存在（還沒跑過 --once？）")
    else:
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                state = json.load(f)
            add("OK", "state.json",
                f"{len(state.get('gifts') or [])} 筆禮物 · {state.get('ticks', 0)} 次心跳 · "
                f"庫存 {state.get('item_count', 0)} 件")
        except Exception as e:
            add("FAIL", "state.json", f"無法解析：{e}")

    if not os.path.isfile(GIFT_DB_PATH):
        add("WARN", "gift_bot.db", "不存在（第一次啟動會自動建立）")
    else:
        try:
            import sqlite3
            uri = "file:" + urllib.parse.quote(os.path.abspath(GIFT_DB_PATH)) + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5)
            try:
                check = conn.execute("PRAGMA integrity_check").fetchone()[0]
                gifts = conn.execute("SELECT COUNT(*) FROM gifts").fetchone()[0]
                try:
                    wardrobe = conn.execute("SELECT COUNT(*) FROM inventory").fetchone()[0]
                except sqlite3.Error:
                    wardrobe = 0
            finally:
                conn.close()
            add("OK" if check == "ok" else "FAIL", "gift_bot.db",
                f"integrity {check} · 禮物 {gifts} 筆 · 衣櫃快照 {wardrobe} 種")
        except Exception as e:
            add("FAIL", "gift_bot.db", f"讀取失敗：{e}")

    held = _lock_is_held()
    add("WARN" if held else "OK", "執行鎖", "另一個實例正在執行" if held else "沒有其他實例")
    if os.path.isfile(LOG_PATH):
        add("OK", "日誌", f"{os.path.getsize(LOG_PATH) / 1024:.0f} KB"
            + ("（已有輪替備份 .log.1）" if os.path.isfile(LOG_PATH + ".1") else ""))
    else:
        add("OK", "日誌", "尚未產生")
    fails, warns = issues.count("FAIL"), issues.count("WARN")
    lines.append(f"結果：{fails} 個 FAIL、{warns} 個 WARN"
                 + ("；把這份報告（或 --bundle 檔）貼出來求助即可。" if fails or warns else "，一切正常。"))
    return lines


DOCTOR_LOG_TAIL = 200


def run_doctor(game=None, lib=None, bundle=None):
    """印出健檢報告；有 bundle 時再把報告＋去識別化日誌尾寫成單一檔案。"""
    report = "\n".join(doctor_lines(game, lib))
    print(report)
    if not bundle:
        return
    tail = ""
    if os.path.isfile(LOG_PATH):
        with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
            tail = "".join(f.readlines()[-DOCTOR_LOG_TAIL:])
    body = redact(report + f"\n\n===== 日誌尾 {DOCTOR_LOG_TAIL} 行（已遮罩） =====\n" + tail)
    with open(bundle, "w", encoding="utf-8") as f:
        f.write(body.rstrip("\n") + "\n")
    print(f"診斷包已寫入：{bundle}")


def main():
    global GAME_DIR, CONFIG
    CONFIG = load_config()
    ap = argparse.ArgumentParser(
        description="Collect Don't Starve Together drops without launching the game.")
    ap.add_argument("--game", help="path to the DST install folder")
    ap.add_argument("--lib", help="path to steam_api64.dll or libsteam_api.so")
    ap.add_argument("--once", action="store_true", help="run a single cycle and exit")
    ap.add_argument("--no-auto-open", action="store_true",
                    help="leave gift boxes wrapped (they will block further drops)")
    ap.add_argument("--stats", action="store_true", help="print this week's progress and exit")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--doctor", action="store_true",
                    help="唯讀環境健檢，印出可貼上的診斷報告（不開 Steam、不連網）")
    ap.add_argument("--bundle", metavar="PATH",
                    help="搭配 --doctor：把報告與去識別化日誌尾寫成檔案")
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return
    if args.stats:
        stats(read_state_json())
        return
    if args.doctor:
        run_doctor(args.game, args.lib, args.bundle)
        return

    lock = acquire_lock()
    if lock is None:
        log("already running in another process, exiting")
        sys.exit(0)

    GAME_DIR = find_game(args.game)
    if not GAME_DIR:
        sys.exit("Could not find Don't Starve Together. Pass --game \"<path to the game folder>\".")
    log(f"game folder: {GAME_DIR}")
    load_skin_names()
    load_icons()

    state = load_state()
    if args.once:
        kl = Klei(open_steam(args.lib))
        kl.login()
        run_once(kl, state, auto_open=not args.no_auto_open)
        log(f"done: {state['ticks']} heartbeats total, {state['item_count']} items")
    else:
        # 常駐模式：Steam 連線由 daemon 依時段開關，休息時不佔用
        daemon(Klei(None), state, auto_open=not args.no_auto_open)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        # pythonw 沒有 stderr，崩潰一定要落進日誌才看得到
        import traceback
        log("FATAL: " + traceback.format_exc().replace("\n", " | "))
        raise
