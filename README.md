# dst-gift-bot

[繁體中文](README.md) ｜ [English](README.en.md) ｜ [简体中文](README.zh-CN.md)

不用開啟遊戲，就能領 **Don't Starve Together** 的掛機禮物與每日禮物。

一支背景執行的 Python 腳本，直接呼叫遊戲自己用的 Klei 端點、送出同一個 6 分鐘心跳，
並記錄每一件實際進帳的禮物。

> 對 build `762172` 逆向與實測。所有結論都有反組譯、封包或 API 實測支撐——
> 詳見 [REPORT.md](REPORT.md) 與 [dst-endpoints](https://github.com/oddstab/dst-endpoints)。

---

## 原理

遊戲本身並沒有「玩」出禮物。它在執行時每 360 秒送一次 HTTP 請求：

```
POST https://items.kleientertainment.com/clientitems/DST/Tick
{"Token": "pcl-sing^KU_...^DontStarveTogether^..."}
```

Klei 的物品伺服器就只憑這個心跳累積掉落時間。它從來不知道你在世界裡、在主選單，
還是根本沒開遊戲。本工具送的就是同一個心跳。

```
steam_api64.dll  ->  Steam 驗證票          （不啟動遊戲行程）
      |
      v
POST /login/LoginViaSteam  ->  Klei token   （約 10~15 分鐘失效，每輪更新）
      |
      v
POST /clientitems/DST/Tick        每 360 秒   <- 掉落時間在這裡累積
POST /clientitems/DST/DailyGift   每小時     <- 額外的每日禮物
POST /clientitems/DST/GetAllItems 每 36 分鐘 <- 核對物品是否真的進帳
```

## 需求

- Windows（需要 `steam_api64.dll`）
- Steam 用戶端**要開著並已登入**（腳本不開任何視窗，但 Steam 必須在跑）
- 帳號擁有 Don't Starve Together
- Python 3.8+，只用標準函式庫，不需 pip 安裝任何東西

## 快速開始

```bat
git clone https://github.com/oddstab/dst-gift-bot.git
cd dst-gift-bot
python src/dst_gift_bot.py --once
```

安裝路徑會自動從 Steam 登錄檔與 `libraryfolders.vdf` 找出來。找不到時自己指定：

```bat
python src/dst_gift_bot.py --game "D:\Steam\steamapps\common\Don't Starve Together"
```

正式常駐（每 6 分鐘一次心跳，Ctrl+C 停止）：

```bat
python src/dst_gift_bot.py
```

### 跑到 Linux／VM（選用）

同一個腳本也能在 Linux 跑，靠的是 Linux 版 DST 附的 `libsteam_api.so`。該機器上要有一個
**已登入的 Linux 版 Steam 用戶端**（Steam 就是工作階段本身，這點跟 Windows 一樣）。

```bash
python3 src/dst_gift_bot.py --game ~/.steam/steam/steamapps/common/"Don't Starve Together"
```

腳本會依平台自動挑 `bin64/steam_api64.dll` 或 `lib64/libsteam_api.so`，也可以用 `--lib` 指定。
要常駐：

```bash
sudo cp dst-gift-bot.service /etc/systemd/system/
sudo systemctl enable --now dst-gift-bot
```

（`WorkingDirectory` 與 `User` 記得照你的環境改。）

> 注意：這條路徑已在 Ubuntu 26.04 驗證過平台判斷與錯誤處理，但**實際取票尚未實測**，
> 因為需要 Linux 版 DST 的 `libsteam_api.so`。Windows 路徑是唯一經過完整驗證的。

### 開機自動啟動（Windows 工作排程）

```powershell
powershell -ExecutionPolicy Bypass -File .\install-task.ps1
```

會用 `pythonw.exe`（不跳視窗）在登入後 30 秒啟動，程序掛掉自動重啟，且不設執行時間上限。
延遲是留給 Steam 連線的時間；機器人本身也會等 Steam 就緒，最多等 10 分鐘。

要移除：

```powershell
powershell -ExecutionPolicy Bypass -File .\install-task.ps1 -Uninstall
```

## 會產生什麼

| 檔案 | 內容 |
|---|---|
| `state.json` | 心跳次數、目前物品數等計數（及舊格式禮物備份） |
| `gift_bot.db` | SQLite：每件收到的禮物（時間、來源、key、item、原始回應）、Telegram 圖片 file_id 快取、衣櫃造型快照（`inventory`）、ItemID 對帳（`inventory_items`）與週報狀態（`meta`） |
| `dst_gift_bot.log` | 每次心跳、登入、掉落各一行（超過 5MB 輪替成 `.log.1`） |
| `icons_recap/` | 每週抽卡戰報拼圖 PNG（第一次產生時現場合成） |

真實的一次執行（當時遊戲是關閉的）：

```
23:03:38 logged in as KU_XXXX-XXXX (build 762172)
23:03:40 GIFT RECEIVED via tick: {'time': ..., 'source': 'tick', 'key': 438145790423324876}
23:03:45 inventory grew 2536 -> 2537
```

`Tick` 回傳的 `key`，正好就是庫存裡新增那件物品的 `ItemID`——整條鏈就是這樣對起來的。

## 通知與進度（選用）

複製 `config.example.json` 成 `config.json`，填入 Discord webhook 或 Telegram bot：

```json
{
  "discord_webhook": "https://discord.com/api/webhooks/...",
  "telegram": { "token": "123456:ABC", "chat_id": "12345678" }
}
```

收到禮物時推播造型名稱，連續失敗 3 次也會通知。兩個都填就兩邊都送，都不填就完全不送。
也可以用環境變數 `DST_DISCORD_WEBHOOK`、`DST_TELEGRAM_TOKEN` + `DST_TELEGRAM_CHAT_ID`。

設定 Telegram 之後，可以直接對機器人下指令：

| 指令 | 作用 |
|---|---|
| `/stats` | 本週進度條、重置倒數、庫存與累積時數 |
| `/last` | 本週造型一覽（可翻頁的造型卡） |
| `/collection` | 衣櫃收藏護照：收集率、稀有度、部位與上次同步時間 |
| `/recap` | 本週抽卡戰報：造型拼圖＋稀有度統計（每週重置後第一次開窗會自動推上一週一次） |
| `/help` | 指令說明 |

```
🎁 DST 掉落進度
████████ 8/8 計時掉落

每日禮物 1 件 · 庫存 2556 件
累積 3d 04h
⏳ 重置 Fri 2026-11-27 05:40（還有 6d 01h）

最近
👕 紐扣襯衫 · 2026-11-20 14:19
🪑 精靈頭燈 · 2026-11-20 13:06
```

收到禮物時會**附上造型圖**，而且是從你本機安裝的遊戲現地合成的：
`data/anim/dynamic/<prefab>.dyn` 解開後是一張 `KTEX`（BC3）圖集，裁出最大的一塊就是造型。
全程不連任何外部網站。格式細節見 `REPORT.md` 的 §A.7。

造型名稱取自遊戲自己的字串表（`scripts/skin_strings.lua` 的 4145 筆），
繁中翻譯來自 `scripts/languages/chinese_t.po`。顯示的是官方名稱加顏色後綴
（例：`紐扣襯衫 · Blue Sky`），不是 `BODY_BUTTONS_BLUE_SKY` 這種代碼，
而且完全離線、不需要連任何第三方網站。後綴只在能確定是顏色時才接——接錯比不接更糟。

每次庫存檢查（36 分鐘）會把 `GetAllItems` 的造型寫進衣櫃快照，`/collection` 就能看到收集率；
推播與造型卡會標示「✨ 新造型」或「🔁 同款第 n 件」。每週重置後第一次開窗，會把上一週的
掉落排成 2×4 拼圖自動推一次「抽卡戰報」（同一週只推一次；`/recap` 可隨時看本週）。

每次庫存檢查也會比對相鄰兩次的 `ItemID`：第一次看到的新物品若在 `gifts` 表找不到對應的
禮物紀錄，會推一則「庫存對帳」通知（只通知、不自動補登，因為也可能是手動遊玩或購買）。

> 一個 bot token 同時只能有一個程式在收指令（Telegram `getUpdates` 的限制），
> 所以不要讓別的程式輪詢同一個 token。

看本週進度（純本機讀檔，不需要 Steam、不連網）：

```bash
python src/dst_gift_bot.py --stats
```

```
week      2026-11-20 05:40 -> 2026-11-27 05:40  (local)
drops     8/8 timed + 1 daily
reset in  6d 01h  (Fri 2026-11-27 05:40 local)
total     18 gifts, 759 heartbeats (3d 04h), 2556 items
```

### 環境健檢（`--doctor`）

```bash
python src/dst_gift_bot.py --doctor
python src/dst_gift_bot.py --doctor --bundle diag.txt
```

唯讀檢查遊戲目錄、`version.txt`、Steam 程式庫、config/state、SQLite integrity、執行鎖與日誌，
不開 Steam、不連網、不改任何執行期檔案。加上 `--bundle` 會把報告和日誌最後 200 行寫成單一檔案，
並自動遮罩 Telegram bot token、Discord webhook、Klei token 與 KU 帳號，適合貼出來求助。

## 執行時段（預設）

| 時段 | 行為 |
|---|---|
| 每天 `06:00` 起 10 分鐘 | 開一次，領每日禮物與當下能領的掉落，然後關掉 |
| 週五 `06:00` 起 | 掛到本週 8/8 滿，或最多 20 小時（可跨午夜） |
| 其他時間 | 不登入、不送心跳，Steam 也不會顯示在玩 DST |

要改時間就在 `config.json` 放：

```json
{"schedule": {"hour": 6, "daily_minutes": 10, "friday_max_hours": 20}}
```

（`hour` 是本機時間。程式常駐但休息時完全不碰網路；改完設定要重啟排程才會生效。）

## 常見問題

### 需要安裝遊戲嗎？

需要。腳本要載入 `steam_api64.dll`，並從安裝目錄讀 `version.txt`。

### 需要遊戲在執行嗎？

不需要，這正是重點。

### 需要專用伺服器嗎？

不需要，而且專用伺服器本身產不出掉落——它的執行檔根本沒有
`Tick` 這個端點。

### 為什麼 Steam 會顯示我在玩 DST？

Steam 判斷「在玩某個遊戲」的依據，是有沒有行程用
`steam_api64.dll` 以該 appid 建立了 Steam 使用者 session，它不看遊戲視窗、也不看行程名稱。
`SteamAPI_Init()` 正是做這件事：透過本機 IPC 連上執行中的 Steam 用戶端，以 `322330`
建立 local user 並註冊成執行中，Steam 用戶端就把帳號標成 in-game。
這是取得你帳號 ticket 的必要代價，關掉腳本就會恢復。匿名登入
（`SteamAPI_InitAnonymousUser`）雖然不會顯示，但也拿不到屬於你帳號的票。

### Klei 改了東西怎麼辦？

`version.txt` 的 build 號是執行時讀的，會自動帶進
`User-Agent`，例行更新通常照跑。若驗證流程變了，腳本會記錄 `E_INVALID_TOKEN`
並中斷該輪，不會默默失敗。

## 注意

- 非官方工具。它用的是遊戲自己的端點與 token 流程，但 Klei 並未背書；
  風險等級等同「把遊戲最小化掛著」。
- 每週上限是 8 件計時掉落（外加 1 件每日）。本工具不會提高上限，
  只是不需要開視窗就能達到。
- 禮物盒會**自動開啟**。未開的盒子會讓之後的掉落全部卡住（心跳回 `E_UNOPENED_ITEMS`），
  所以機器人一收到就開，查庫存時也會順手清掉殘留的盒子。要保留不開用 `--no-auto-open`。

## 文件

- [REPORT.md](REPORT.md) — 完整逆向報告：反組譯位址、360 秒常數、重置排程、
  為什麼掛機有效、五種方案的可行性對照。
- [dst-endpoints](https://github.com/oddstab/dst-endpoints) — 另一個 repo，把用戶端
  執行檔裡所有 Klei 端點逐一實測，記錄哪些還活著、哪些已下架、各自吃哪個認證欄位。

## 授權

MIT
