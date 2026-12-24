# PocketDesk 隨身桌面 — 通訊協定

本文整理主機（電腦端）與用戶端（App、網頁）之間的通訊格式，供開發與安全審查參考。
**以 [SPEC.md](SPEC.md) 為準**；兩者若有出入，請以 SPEC 為準並回報。

版本：協定 v2（主機 2.3.0）。與 1.x 不相容。2.1 在 v2 上**只做向下相容的增補**：MQTT 位置發布與交握（§7）、
資料通道 RPC（§8）、位置資訊的選用欄位 `ice`、Cloudflare TURN，以及新的畫質內容。2.0 的 App 不需更新也能連 2.1 的主機。
2.2 再增補 **H.264 WebSocket 串流**（`/api/stream/ws`，§9）取代大部分 JPEG 備援，以及 `info` 事件的選用欄位 `why`；
同樣向下相容，APK 不需更新。
2.3 **不改任何訊息格式**：電腦看手機改成低延遲傳輸（手機端擁塞控制、主機轉送佇列縮小、WebSocket 不壓縮，§6），
`lan_detail` 多了選用欄位 `excluded`。舊 App（2.0 / 2.1）可連 2.3 主機，但要 2.3 App 才有電腦看手機的順暢度改善。

---

## 1. Listener

主機同時開三個 listener，共用同一份狀態：

| 名稱 | 位址 | 協定 | 用途 | 提供的路由 |
|---|---|---|---|---|
| local | `127.0.0.1:{local_port}`（預設 8000） | HTTP | 控制台、電腦看手機頁 | 公開 + remote + local 限定 |
| tunnel | `127.0.0.1:{local_port+1}`（預設 8001） | HTTP | cloudflared 的 origin | 公開 + remote |
| lan | `0.0.0.0:{lan_port}`（預設 8443） | HTTPS（自簽） | 區網連線 | 公開 + remote |

- 埠被佔用時：local 依序 8000..8009（tunnel 跟著位移），lan 依序 8443..8452。實際埠寫入狀態與位置資訊。
- 外網：`cloudflared tunnel --protocol http2 --url http://127.0.0.1:{tunnel_port}`，網址為 `https://*.trycloudflare.com`，每次啟動不同。
  2.1 起固定用 `http2`（TCP），避開 QUIC/UDP 不穩的網路每 20–30 秒斷線。
- 控制台與管理 API **只在 local listener**，永遠不經由區網或通道暴露。

### 區網 TLS

- 憑證：EC P-256 自簽，CN=`PocketDesk`，SAN = 區網 IP + `127.0.0.1` + `localhost`，有效 10 年；已存在且未過期就沿用（指紋不變）。
- 指紋：憑證 DER 的 SHA-256，**小寫 hex、無冒號**，共 64 字元。
- App 以位置資訊中的 `fp` **釘選**驗證，不依賴 CA。指紋不符 → 拒絕連線並回到啟動頁顯示「憑證不符」。

---

## 2. 驗證

### 存取金鑰

- `access_key = secrets.token_urlsafe(32)`，存在主機設定中，經由加密的位置資訊交給 App。
- **網頁 HTML 公開、不含任何秘密。** 金鑰放在網址 fragment：

  ```
  https://192.168.0.5:8443/#k=<access_key>
  ```

  fragment 不會送到伺服器，也不進 Referer 或伺服器日誌。頁面載入後讀取 `location.hash`，存入
  `sessionStorage['pd_key']`，並以 `history.replaceState` 移除 fragment。
- 所有 `/api/*` HTTP 請求帶 header：

  ```
  X-PD-Key: <access_key>
  ```

- WebSocket 無法自訂 header，改用 query：`/api/phone/ws?role=...&key=<access_key>`。
- 金鑰比對以位元組進行 `hmac.compare_digest`，含非 ASCII 字元的輸入只會判定失敗，不會造成 500。

### 錯誤回應

| 狀態 | 內容 | 情況 |
|---|---|---|
| `401` | `{"error":"unauthorized"}` | 缺少或錯誤的金鑰 |
| `429` | | 同一 IP 5 分鐘內失敗 10 次 → 封鎖 15 分鐘 |
| `403` | `{"error":"kicked"}` | 該 session 已被主機中斷 |
| `503` | `{"error":"too_many"}` | 同時連線數已滿（WebRTC 8、串流 8、JPEG 備援 16） |
| `403` | | WebSocket / POST 的 `Origin` 與 `Host` 不符 |

### Client IP

- 一般取 TCP 對端位址。
- 只有 listener 為 tunnel 時才採信 `CF-Connecting-IP`（其他 listener 一律忽略，避免偽造）。

### Origin 檢查（防 CSWSH / CSRF）

WebSocket 與 POST：若有 `Origin` header，其 host 必須等於請求的 `Host`，否則 `403`。
沒有 `Origin`（原生 App）允許。

### 回應標頭

- 所有回應：`Referrer-Policy: no-referrer`、`X-Content-Type-Options: nosniff`
- API：`Cache-Control: no-store`
- HTML：

  ```
  Content-Security-Policy: default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline';
    img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self' ws: wss: https://ntfy.sh; frame-ancestors 'none'
  ```

  （電腦端提供的網頁不連 MQTT。App 內建頁 `launcher.html` / `remote.html` 自己的 CSP 需允許 `wss://broker.emqx.io:8084`。）

---

## 3. HTTP API

### 公開（不需金鑰）

| 方法 路徑 | 回應 |
|---|---|
| `GET /` | client.html |
| `GET /static/<file>` | `web/` 內的靜態檔（白名單：`icon.svg`） |
| `GET /ping` | `{"app":"PocketDesk","version":"2.3.0","name":"<device_name>"}`，帶 `Access-Control-Allow-Origin: *` |

`/ping` 是 App 探測區網 / 通道是否可達用的。區網探測由 App 的 Java 端以釘選憑證執行，不經過 WebView 的 fetch。

### remote 路由（需金鑰；三個 listener 都有）

| 方法 路徑 | 請求 | 回應 |
|---|---|---|
| `GET /api/config` | | 見下 |
| `POST /api/offer` | `{"sdp","type","device"}` | `{"sdp","type","session":"<id>"}`（與 MQTT 交握共用 `Server.handle_offer`） |
| `GET /api/frame?last=&w=&q=` | header `X-PD-Session` | `image/jpeg`，header `X-Frame-Id`；10 秒無新畫面 → `204` |
| `POST /api/input` | 事件陣列（§4） | `204` |
| `GET /api/clipboard` | | `{"text":"..."}` |
| `POST /api/clipboard` | `{"text":"..."}`（≤ 1 MB） | `204` |
| `POST /api/upload` | multipart，欄位 `file`（≤ 2 GB，串流寫入） | `{"saved":"<檔名>"}` |
| `POST /api/monitor` | `{"index":2}` | `204` |
| `POST /api/quality` | `{"preset":"smooth"}` | `204` |
| `GET /api/phone/ws?role=phone&key=` | WebSocket | 手機推送畫面（§6） |
| `GET /api/stream/ws?key=&sid=` | WebSocket | 2.2：H.264 視訊串流 + 輸入事件（§9） |

只能看模式（`control:false`）時，`GET`/`POST /api/clipboard` 與 `POST /api/upload` 回 `403 {"error":"view_only"}`。客戶端應定期重讀 `/api/config`（網頁每 12 秒）以反映電腦端的控制權、螢幕與畫質變更。

`GET /api/config` 回應：

```json
{
  "name": "DESKTOP-ABC",
  "version": "2.3.0",
  "control": true,
  "monitors": [{"index":1,"left":0,"top":0,"width":2560,"height":1440,"primary":true}],
  "monitor": 1,
  "quality": "balanced",
  "qualities": {"smooth":"省流量","balanced":"流暢","sharp":"清晰"},
  "iceServers": [{"urls":["stun:stun.l.google.com:19302","stun:stun.cloudflare.com:3478"]}]
}
```

`iceServers` = STUN + 手動 TURN（`turn_url`/`turn_user`/`turn_pass`）+ Cloudflare TURN 臨時憑證（有設定且取得成功時），
TURN 項目格式為 `{"urls":["turn:...","turns:..."],"username":"...","credential":"..."}`。Cloudflare 回傳的網址中含 `:53` 的會被濾掉
（多數網路會攔截 53 埠的非 DNS 流量）。網頁的設定一律由此 API 取得，不再把 JSON 注入 HTML。
同一份 JSON 也可經由資料通道 RPC `config` 取得（§8）。

畫質預設（2.1 起；鍵值沿用 2.0，內容改變）：

| key | 標籤 | 解析度上限（max_width × max_height） | fps | bitrate（起始） | max_bitrate | JPEG 品質 |
|---|---|---|---|---|---|---|
| `smooth` | 省流量 | 1280 × 720 | 30 | 2.5 Mbps | 4 Mbps | 50 |
| `balanced` | **流暢（預設）** | 1280 × 720 | 60 | 6 Mbps | 10 Mbps | 60 |
| `sharp` | 清晰 | 1920 × 1080 | 30 | 8 Mbps | 12 Mbps | 70 |

- 截圖等比縮小到同時不超過 `max_width` 與 `max_height`（`INTER_LINEAR`），不放大。
- 設定 `fps = 0`（預設）時使用畫質的 fps；`1..60` 為手動覆寫。
- 位元率在起始值與上限之間由 aiortc 依網路回饋（REMB / 丟包）自動調整。
- 2.0 的設定檔（`cfg_v < 2`）第一次載入時改為 `quality="balanced"`、`fps=0`、`cfg_v=2` 並存檔。

### Session

- `Session`：`id`、`kind`（`"webrtc"` | `"stream"` | `"fallback"`）、`device`、`ip`、`route`、`since`（epoch 秒）、
  `note`（2.2：用戶端回報的「為何沒走 WebRTC」，見 §4 `info.why`；沒有則為空）。
- WebRTC：`POST /api/offer` 或 MQTT 交握（§7）建立 session，回應中的 `session` 為其 id。輸入事件走 DataChannel。
  經 MQTT 建立的 session `ip` 為 `"mqtt"`，連線來源標籤（via）為「MQTT」。
- 串流（stream，2.2）：以 `/api/stream/ws` 的 `?sid=` 識別，WebSocket 關閉即離線（§9）。
- 備援（fallback）：以 header `X-PD-Session: <id>` 識別；**20 秒沒有請求**視為離線。
- `GET /api/frame` 的參數：`last` = 用戶端已有的 `X-Frame-Id`（long-poll 等到更新的畫面）、`w` = 希望的寬度、`q` = JPEG 品質。
- 被踢掉的 session id 之後的請求一律 `403 {"error":"kicked"}`。
- WebRTC 斷線或 session 被移除時，主機呼叫 `release_all()` 放開所有按住的滑鼠鍵 / 修飾鍵。

### 上傳

- 存到 `~/Downloads/PocketDesk`。
- 檔名清理：去除路徑成分與 Windows 不允許的字元；重名時加 ` (1)`、` (2)`…，不覆蓋既有檔案。

### local 限定路由（只在 local listener，且需金鑰）

| 方法 路徑 | 請求 | 說明 |
|---|---|---|
| `GET /admin` | | admin.html（公開 HTML，金鑰在 fragment） |
| `GET /phone` | | phone.html |
| `GET /api/phone/ws?role=viewer&key=` | WebSocket | 電腦端觀看手機（§6） |
| `GET /api/admin/status` | | 見下 |
| `GET /api/admin/qr.png` | | 配對 QR Code，內容為 `pair_uri` |
| `POST /api/admin/settings` | 部分設定 | 交給 `ConfigStore.update`；回傳新 status |
| `POST /api/admin/reset-pairing` | | 新配對碼 + 新金鑰；踢掉所有連線 |
| `POST /api/admin/kick` | `{"id":"<id>"}` 或 `{"id":null}` | `null` = 全部 |
| `POST /api/admin/turn-test` | | 用目前使用中的 TURN 供應商 (Cloudflare 優先，其次 Open Relay) 實際取一次憑證 → `{"ok":true,"servers":2}` 或 `{"ok":false,"error":"...","servers":0}` |
| `POST /api/admin/action` | `{"name":"open_logs"\|"open_downloads"\|"create_shortcut"\|"restart"\|"quit"}` | |

`GET /api/admin/status` 回應：

```json
{
  "version": "2.3.0",
  "name": "DESKTOP-ABC",
  "pair_code": "ABCD-EFGH-JKLM-NPQR",
  "lan_urls": ["https://192.168.0.5:8443"],
  "lan_detail": [{"ip": "192.168.0.5", "iface": "Wi-Fi", "lan": true},
                 {"ip": "100.64.0.3", "iface": "Tailscale", "lan": false}],
  "tunnel": {"state": "connected", "url": "https://xxxx.trycloudflare.com"},
  "fingerprint": "ab12...",
  "publish": {"ok": true, "last": 1760000000},
  "mqtt": {"enabled": true, "ok": true, "error": null, "signaling": true},
  "turn": {"configured": true, "ok": true, "error": null, "expires": 1760086400,
           "provider": "metered", "saved": {"cloudflare": false, "metered": true}},
  "sessions": [{"id":"...","kind":"webrtc","device":"Pixel 8","ip":"192.168.0.9","route":"區網 P2P 直連","since":1760000000},
               {"id":"...","kind":"stream","device":"Pixel 8","ip":"1.2.3.4","route":"通道串流 (H.264)","since":1760000000,"note":"ice_timeout"}],
  "phone": {"online": false},
  "monitors": [],
  "settings": {"...": "除了 access_key / turn_pass / cf_turn_token / metered_key 以外全部"},
  "restart_required": false,
  "cloudflared": "C:\\...\\cloudflared.exe"
}
```

- `tunnel.state`：`starting` | `downloading` | `connected` | `reconnecting` | `error:<msg>` | `stopped`。
- `cloudflared` 找不到時為 `null`。
- `lan_detail`（2.2）：偵測到的網卡位址與介面名稱，`lan` = 有用在 `lan_urls` 的位址（排在前面），其餘介面（Tailscale / VPN / 全域 IPv6）在後，
  不含 loopback、link-local、multicast。控制台據此標示虛擬網卡，診斷「在家卻走備援」。
  2.3：私有位址但網卡名稱屬於虛擬網卡（VMware / WSL / VirtualBox / Docker 等；Hyper-V 只限 172.16/12 的 Default Switch / WSL 網段，
  外部交換器上的真實區網位址保留）的位址**不放進 `lan_urls` 與位置資訊**（預設路由那張網卡除外；排除後一個都不剩時退回包含它們），
  在 `lan_detail` 以 `"lan": false, "excluded": "virtual"` 列出，控制台標示「已排除」；App 不再白白探測這些連不到的位址。
- `restart_required`：修改了 `local_port` / `lan_port`，需重新啟動才生效。
- `mqtt`（2.1）：`enabled` = 有連 broker（`--offline` 時為 `false`）；`ok` = 目前已連上；`error` = 最近一次連線錯誤；
  `signaling` = 是否接受經 MQTT 的交握（關閉「外網連線」時為 `false`）。`publish` 另有 `channels`（各發布管道的狀態）。
- `turn`：`configured` = 已填 Key ID 與 Token；`ok` = 最近一次取得憑證成功；`error` = 最近一次失敗原因（不含 Token）；
  `expires` = 目前臨時憑證到期時間（epoch 秒），沒有則 `null`。

`POST /api/admin/settings` 可用的鍵（`Settings` 欄位）：`device_name`、`local_port`、`lan_port`（1024..65535）、`internet`、
`allow_control`、`monitor`、`quality`（必須是畫質預設之一）、`fps`（`0` = 跟隨畫質，`1..60`）、`show_indicator`、`notify_on_connect`、`autostart`、
`turn_url`、`turn_user`、`turn_pass`、`cf_turn_key_id`（≤ 128 字，只限英數）、`cf_turn_token`（≤ 512 字，秘密，寫入後不再回傳）、`metered_app`（2.1.1，≤ 63 字，小寫英數與 `-`，自動轉小寫）、`metered_key`（2.1.1，≤ 256 字，`[A-Za-z0-9_-]`，秘密，寫入後不再回傳）。
未知鍵或不合法的值 → 錯誤。

---

## 4. 輸入事件

DataChannel 與 `POST /api/input` 共用，格式為 JSON **陣列**，每個元素一個事件：

```json
[{"t":"rel","dx":12,"dy":-3},{"t":"click"}]
```

| t | 欄位 | 說明 |
|---|---|---|
| `move` | `x`,`y`（0..1） | 絕對移動（相對目前螢幕） |
| `rel` | `dx`,`dy`（參考像素） | 觸控板相對移動；主機乘以 `螢幕寬 / 1600` |
| `down` / `up` | `b`（0 左、1 中、2 右），可選 `x`,`y` | 按下 / 放開 |
| `click` / `dblclick` / `rclick` | 可選 `x`,`y` | |
| `scroll` | `dy`（正 = 往上），可選 `dx` | 120 = 一格 |
| `text` | `text`（≤ 500 字） | Unicode 輸入 |
| `keys` | `keys`：名稱陣列（≤ 5） | 組合鍵，例 `["Ctrl","c"]` |
| `ping` | `ts` | 主機原樣回 `{"t":"pong","ts":...}`；目前不能遙控時多一個 `blk`（2.5.1）：`"secure"` = UAC / 鎖定畫面（畫面也會停住），`"elevated"` = 最前面的視窗是系統管理員權限 |
| `cursor`（2.5） | — | 主機回 `{"t":"cursor","x","y"}`（0..1，相對目前螢幕）；游標不在該螢幕、`allow_control=false` 或舊主機都不回。`/api/input` 沒有回應內容，不適用 |
| `refresh`（2.5.1） | — | 收到資料但解不出新畫面：主機下一格送完整畫面（每條連線最短間隔 0.5 秒）。舊主機忽略 |
| `info` | `mode`,`device`，可選 `why` | 用戶端回報連線方式 / 裝置名稱；`why`（2.2）= WebRTC 失敗原因 |

按鍵名稱：`Enter`、`Backspace`、`Tab`、`Escape`、`Delete`、`ArrowUp`/`ArrowDown`/`ArrowLeft`/`ArrowRight`、`Home`、`End`、
`PageUp`、`PageDown`、`Win`、`Ctrl`、`Alt`、`Shift`、`F1`..`F12`，以及單一字元。

規則：

- 主機驗證型別與範圍；未知事件忽略；惡意輸入不會造成例外。
- `allow_control` 為 `false` 時，控制類事件全部忽略（`ping` / `info` 照常）。
- `info.why`（2.2，選用）：用戶端改走串流 / 備援時回報 WebRTC 為何沒成功，值為
  `ice_timeout`（ICE 逾時，打不通）、`failed`（連線建立後失敗 / 斷開）、`offer_error`（`/api/offer` 交握失敗或被拒）、
  `unsupported`（瀏覽器沒有 `RTCPeerConnection`）。主機清理後存成 `session.note`，寫入日誌並顯示在控制台的連線列表；
  不在這四個值裡的忽略。
- 主機以 Win32 `SendInput` 注入。

---

## 5. 配對與位置資訊

### 配對碼

- 字母表：`ABCDEFGHJKLMNPQRSTUVWXYZ23456789`（32 字，排除 `0 O 1 I`）。
- 16 字元，顯示為 4 組：`ABCD-EFGH-JKLM-NPQR`（32¹⁶ = 2⁸⁰）。
- 正規化：轉大寫、去掉非英數字元；合法 = 正規化後 16 字且都在字母表內。
- 配對連結：`pocketdesk://pair?c=<code>&n=<urlencoded name>`（QR Code 內容相同）。

### 金鑰推導

```
dk    = PBKDF2-HMAC-SHA256(password = normalize(code),
                           salt     = b"PocketDesk/pair/v2",
                           iterations = 200_000,
                           dklen    = 48)
topic = "pd-" + hex(dk[0:16])        # ntfy 主題；MQTT 主題前綴 "pocketdesk/v2/" + topic
key   = dk[16:48]                    # AES-256-GCM 金鑰
```

### 加密

```
AAD        = b"PocketDesk/v2"
ciphertext = base64( nonce(12 bytes, 隨機) || AESGCM(key).encrypt(nonce, utf8(json), AAD) )
```

Python（`cryptography`）與 Android（`javax.crypto`，`PBKDF2WithHmacSHA256` + `AES/GCM/NoPadding`，tag 128 bit）實作必須一致。
MQTT 交握訊息用同一把 `key`，但 AAD 為 `b"PocketDesk/v2/sig"`（§7.3），兩種密文無法互相冒用。

### 發布（MQTT 為主、ntfy.sh 備援）

- **MQTT**：以 retained、QoS 1 發布到 `pocketdesk/v2/{topic}/loc`（broker.emqx.io，§7），body = 上述 ciphertext。
  broker 只保留每個主題最新的一筆 retained 訊息，App 一訂閱就收到。
- **ntfy.sh**：`POST https://ntfy.sh/{topic}`，body = 同樣格式的 ciphertext。ntfy 單則上限 4096 位元組，
  超過時這份副本省略 `ice` 欄位（MQTT 那份不受影響）。
- 發布時機：啟動、位置改變（網址、埠、配對碼）、TURN 臨時憑證更新，以及每 6 小時；失敗依 5、10、30、60 秒退避重試。
- `--offline` 時兩者都不發布。

### 位置資訊 payload v2（加密前）

```json
{"v":2, "name":"DESKTOP-ABC", "lan":["https://192.168.0.5:8443"], "tunnel":"https://xxx.trycloudflare.com",
 "key":"<access_key>", "fp":"<cert sha256 hex>", "ts":1760000000,
 "ice":[{"urls":["turn:turn.cloudflare.com:3478?transport=udp","turns:turn.cloudflare.com:443?transport=tcp"],
         "username":"<臨時帳號>","credential":"<臨時密碼>"}]}
```

`lan` / `tunnel` 是不含金鑰的 base URL；`tunnel` 可為 `null`。
`ice`（2.1，選用）：TURN 伺服器清單，讓 App 在建立 offer 前就有 TURN 可用；STUN 不放進來（用戶端自己內建）。
內容是 Cloudflare 的 24 小時臨時憑證或手動 TURN，**不含** Cloudflare API Token。

### App 端驗證規則

App 解密後，**任一條件不符就丟棄該筆訊息**，繼續看更舊的訊息：

| 欄位 | 規則 |
|---|---|
| `v` | 必須等於 `2` |
| `ts` | 不早於現在 30 天；不晚於現在 1 天 |
| `lan[]` | 每個都必須是 `https://<私有 IP>:<埠>`（例如 RFC 1918 的 10/8、172.16/12、192.168/16），不合格的項目略過 |
| `tunnel` | `null`，或 `https://<子網域>.trycloudflare.com`（只允許 https，主機名必須以 `.trycloudflare.com` 結尾，不得帶帳密或埠） |
| `fp` | 64 位小寫 hex |
| `key` | 非空字串 |
| `ice`（選用） | 陣列，最多 4 項；每項 `urls` 為 1..8 個字串，各 ≤ 512 字且以 `stun:` / `turn:` / `turns:` 開頭；`username`、`credential` 選用、字串 ≤ 512 字。不合格 → 丟棄 `ice`（舊版 App 直接忽略此欄位） |

另外：解密失敗（AAD 錯誤、竄改）一律視為無效訊息。

### App 尋找流程

1. `Android.derive(code)` → `{topic}`（PBKDF2 在 Java 端執行）。
2. 2.1 App：連 `wss://broker.emqx.io:8084/mqtt` 訂閱 `pocketdesk/v2/{topic}/loc` 取 retained 訊息，`Android.decrypt(code, msg)` 並套用上表驗證；
   MQTT 連不上或沒有訊息時改用 ntfy：`GET https://ntfy.sh/{topic}/json?poll=1&since=all`，從最新往回逐筆解密驗證。
   （2.0 App 只用 ntfy。）
3. 同時探測所有 `lan`：`Android.probeAsync(id, url + "/ping", fp, ms)` → `window.onProbe(id, ok)`；由 Java 端以**釘選憑證**執行，
   不信任未通過指紋驗證的回應。
4. 區網全部失敗才探測 `tunnel`（系統 CA + 主機名驗證）。
5. 連線前 `Android.setPin(origin, fp)`，然後 `location.href = base + "/#k=" + key`。
6. 2.1 App：區網探測全部失敗時，不先開通道頁，而是開 App 內建的 `file:///android_asset/remote.html`，
   經 MQTT 交握（§7.3）建立 WebRTC（P2P 或 TURN），控制、剪貼簿、切螢幕、畫質、傳檔都走資料通道（§8）；
   WebRTC 完全失敗才退回 Cloudflare 通道上的電腦端網頁（2.2 起該頁先用 H.264 串流 §9，不支援 WebCodecs 才用 JPEG）。

WebView 只允許 `file:///android_asset/` 與目前釘選的 origin；`decrypt`、`derive`、`startShare`、`setPin`、`probeAsync`
等敏感 bridge 方法只在目前頁面是內建啟動頁時有效。

---

## 6. 電腦看手機 WebSocket

端點：`/api/phone/ws?role=phone&key=`（手機，三個 listener 都有）、`/api/phone/ws?role=viewer&key=`（電腦端觀看，只在 local）。

手機端 URL：`wss://<lan 或 tunnel 主機>/api/phone/ws?role=phone&key=<access_key>`。
走區網時 `Android.startShare(wsUrl, fp)` 以指紋釘選；走通道時 `fp` 為空，使用系統 CA 驗證。

### 二進位影格

```
[flags 1 byte][pts 8 bytes big-endian, 微秒][H.264 Annex-B]
 bit0 = 關鍵影格
 bit1 = 聲音封包（2.4）：資料是一個 Opus 或 AAC-LC 封包，不是 H.264
```

手機 → 主機 → 觀看端原樣轉送。新觀看者加入時，主機會等到下一個關鍵影格才開始送。

**聲音（2.4）**：觀看端送 `{"t":"audio","on":true}` 才會收到 bit1 封包（舊版觀看頁只看 bit0，收到會當成畫面，所以主機絕不主動送）。
主機彙總所有觀看端：有任何一個開著就送 `{"t":"audio","on":true}` 給手機，全部關掉 / 離開就送 `false`；手機只在 `on` 時錄音。
聲音封包在主機端走另一個小佇列（每個觀看端 8 個，滿了丟最舊），不參與視訊的丟格與關鍵影格邏輯。

### 文字訊息

**手機 → 主機**

| 訊息 | 時機 |
|---|---|
| 二進位影格 | 持續 |
| `{"t":"info","name","w","h","vw","vh","control":bool,"audio","acodec","acfg"}` | 啟動、旋轉、每 3 秒 |

`w`/`h` 為手機螢幕尺寸，`vw`/`vh` 為影像尺寸，`control` 表示無障礙服務是否已開啟（可被控制）。
2.4 起：`audio` = 手機能否分享聲音（`ok` / `off` App 設定關閉 / `denied` 沒有錄音權限 / `unsupported` Android 9 以下 /
`error` 擷取失敗）；開始錄音後才有 `acodec`（`opus` 或 `aac`）與 `acfg`（AAC 的 AudioSpecificConfig，base64，≤ 64 字）。
主機只轉送白名單內的值。

**主機 → 手機**

| 訊息 | 說明 |
|---|---|
| `{"t":"via","via":"..."}` | 手機目前經由哪條路連上（區網 / 通道） |
| `{"t":"viewers","n":1}` | 觀看者數量 |
| `{"t":"key"}` | 要求關鍵影格 |
| `{"t":"audio","on":bool}` | 2.4：要不要錄音並送聲音封包（主機彙總觀看端的喇叭開關後送出；狀態改變才送） |
| 觀看端轉來的控制（下表） | |

**觀看端 → 主機**（主機轉給手機）

| 訊息 | 說明 |
|---|---|
| `{"t":"gesture","pts":[[x,y,ms],...]}` | 觸碰 / 滑動 / 長按路徑（座標 0..1，ms 為相對時間） |
| `{"t":"scroll","x","y","dy"}` | 捲動 |
| `{"t":"global","action":"back\|home\|recents\|notifications"}` | 系統按鍵 |
| `{"t":"text","text":"..."}` | 輸入文字 |
| `{"t":"keypress","k":"Backspace\|Enter"}` | 按鍵 |
| `{"t":"key"}` | 要求關鍵影格 |
| `{"t":"audio","on":bool}` | 2.4：喇叭開關（主機不原樣轉送，彙總後才告訴手機） |

**主機 → 觀看端**

| 訊息 | 說明 |
|---|---|
| `{"t":"phone", ...info}` | 手機狀態（`online`、`via`、`name`、`w`、`h`、`vw`、`vh`、`control`） |
| 二進位影格 | |

手機第一次連線且沒有觀看者時，主機會自動以預設瀏覽器開啟電腦看手機頁面。

### 傳輸與延遲（2.3）

電腦看手機**不走 WebRTC / P2P**，一律是這條 WebSocket（區網 `wss://` 或 Cloudflare 通道），所以延遲控制全靠兩端丟舊格：

- **WebSocket 不壓縮**：`role=phone` 與 `role=viewer` 都不協商 permessage-deflate（H.264 壓不小，壓縮只增加延遲與 CPU）。
- **主機轉送佇列**：每個觀看端最多積壓 5 格（約 0.17 秒）。滿了就清掉積壓、丟非關鍵影格直到下一個關鍵影格，並向手機送 `{"t":"key"}`
  （還在等的要求 0.3 秒內最多一次；等超過 1 秒仍沒來會再要求；關鍵影格到了就算滿足，之後再積壓可立刻要求）。關鍵影格一到就清掉舊積壓，延遲不累積。
- **觀看頁（phone.html）**：`VideoDecoder` 的 `decodeQueueSize > 3` → 重設解碼器並送 `{"t":"key"}`（0.5 秒內最多一次）；
  新解碼器要先出過第一格且積壓消化過一次（或出第一格已超過 1 秒）才做這個檢查（設定期間送入的格子也算在佇列裡）；canvas 以
  `{desynchronized: true, alpha: false}` 取得，繪圖不等合成器。
- **手機端（App 2.3.0）**：
  - socket 傳送緩衝 `SO_SNDBUF` 約 64 KB（連線前設定），送出佇列 3 格，每格帶時間戳，超過 150 ms 的舊畫面直接丟；
  - 依每秒的送出佔用時間與佇列等待時間自動調整位元率（`PARAMETER_KEY_VIDEO_BITRATE`；起始 6 Mbps；壅塞 ×0.75、下限 1.5 Mbps；順暢 3 秒 ×1.1、上限 12 Mbps）；
  - 丟格時盡量保留關鍵影格：佇列滿時新來的是關鍵影格就清掉比它舊的；佇列裡有關鍵影格就只丟它之前的；都沒有才清空佇列、
    丟非關鍵影格直到下一個關鍵影格，並立刻自行產生關鍵影格（同一次丟格事件只要求一次，避免關鍵格風暴）；收到 `{"t":"key"}` 也會產生；
  - 編碼最多 30 fps（`KEY_MAX_FPS_TO_ENCODER`）、CBR（編碼器支援時）、低延遲模式、關鍵影格間隔 10 秒；無 B 影格（解碼順序 = 顯示順序）；
  - 分享期間持有 Wi-Fi 低延遲鎖。
- 格式與訊息都沒變：2.0 / 2.1 App 照常可用，只是沒有手機端的擁塞控制（網路慢時延遲較大，主機端仍會丟舊格避免無限累積）。

---

## 7. MQTT（broker.emqx.io）

2.1 新增。用途：(1) 以 retained 訊息發布加密位置資訊；(2) 傳遞加密的 WebRTC offer / answer，讓 App 不必經過 Cloudflare 通道就能交握。
broker 是公開服務，**所有內容都先以配對碼推導的金鑰加密**，broker 只看得到主題名稱（含 PBKDF2 推導的雜湊）與密文。

### 7.1 連線

| | 電腦端（Python） | App（JavaScript） |
|---|---|---|
| 位址 | `mqtts://broker.emqx.io:8883`（TLS，`ssl.create_default_context()` 驗證憑證） | `wss://broker.emqx.io:8084/mqtt`（WebSocket 子協定 `mqtt`） |
| 實作 | `paho-mqtt` 2.x（`CallbackAPIVersion.VERSION2`、`loop_start()` 背景執行緒、`reconnect_delay_set` 自動重連） | `assets/mqtt-lite.js`（MQTT 3.1.1 極簡用戶端） |
| Client ID | `"pd-h-"` + 16 位隨機 hex | `"pd-c-"` + 16 位隨機 hex |
| 其他 | clean session、keepalive 30 秒、不帶帳號密碼 | 同左 |

### 7.2 主題

`B = "pocketdesk/v2/" + topic`（`topic` 即 §5 的 `pd-<32hex>`）

| 主題 | 方向 | retained | 內容 |
|---|---|---|---|
| `B/loc` | 電腦 → 所有 App | **是**（QoS 1） | `encrypt(key, 位置資訊)`，AAD `PocketDesk/v2`（§5） |
| `B/sig/h` | App → 電腦 | 否 | 交握信封（offer） |
| `B/sig/c/<CID>` | 電腦 → 該 App | 否 | 交握信封（answer / error） |

`CID` = App 每次連線自選的 16 位小寫 hex，App 先訂閱 `B/sig/c/<CID>` 再送 offer。

### 7.3 交握信封

```
envelope = base64( nonce(12 bytes) || AESGCM(key).encrypt(nonce, utf8(json), b"PocketDesk/v2/sig") )
```

Python：`pairing.sig_encrypt(key, obj)` / `pairing.sig_decrypt(key, s)`；Java：`PairCrypto.encrypt(key, json, aad)` / `PairCrypto.decrypt(key, msg, aad)`
（App 端由 Java bridge 加解密，AES 金鑰不交給網頁）。

**offer**（App → `B/sig/h`）：

```json
{"t":"offer","id":"<16 hex>","cid":"<16 hex>","ts":1760000000,"sdp":"v=0...","device":"Pixel 8"}
```

**answer**（電腦 → `B/sig/c/<cid>`）：

```json
{"t":"answer","id":"<同 offer 的 id>","sdp":"v=0...","type":"answer","session":"<session id>"}
```

**error**（電腦 → `B/sig/c/<cid>`）：

```json
{"t":"error","id":"<同 offer 的 id>","error":"stale"}
```

| error | 意思 |
|---|---|
| `stale` | `ts` 與電腦時間相差超過 60 秒（防重放；請開啟兩邊的自動校時） |
| `bad` | 格式錯誤（欄位缺漏、型別不符、SDP 無效） |
| `too_many` | 同時 WebRTC 連線數已滿（同 HTTP `503 too_many`） |
| `busy` | 限速（同一 cid 送太多 offer）、主機尚未就緒、電腦關閉了「外網連線」、該客戶端已被中斷，或建立 session 失敗 |

電腦端規則：

- 解密失敗（不同配對碼、竄改、AAD 錯誤）→ 直接丟棄，不回應。
- `|ts - now| > 60` 秒 → `stale`。
- 10 分鐘內重複的 `id` → **靜默丟棄**（防重放，不回應）。
- 同一個 `cid` 10 秒內超過 5 個 offer → `busy`。
- 電腦關閉「外網連線」時，MQTT 交握一律回 `busy`（只限區網的意思包含不接受經 broker 的連線）。
- `device` ≤ 64 字，與 HTTP 一樣去掉控制/格式字元。
- 通過後呼叫 `Server.handle_offer(sdp, device, ip="mqtt", via="mqtt")`（與 `POST /api/offer` 同一段邏輯：同時連線上限、被踢掉的 session、
  `allow_control`、通知與置頂提示都一樣適用）。
- ICE 候選一律包在 SDP 內（非 trickle），因此每次交握只有一來一回兩則訊息。

### 7.4 清除

retained 訊息會一直留在 broker 上直到被覆寫。重設配對碼後舊主題不再更新；測試用的主題應以空 payload（retained）發布來清除。

---

## 8. 資料通道 RPC 與傳檔

2.1 新增，主機對**所有** WebRTC session 提供（HTTP 流程的網頁也可以用，App 內建遠端頁完全靠它）。

### 8.1 `input` 通道的 RPC

除了 §4 的輸入事件陣列外，用戶端可在 `input` 通道送單一 JSON 物件：

```json
{"t":"rpc","id":1,"m":"clipboard.get","a":{}}
```

主機回應：

```json
{"t":"rpc","id":1,"ok":true,"r":{"text":"..."}}
{"t":"rpc","id":1,"ok":false,"e":"view_only"}
```

| `m` | `a` | `r` | 對應 HTTP |
|---|---|---|---|
| `config` | `{}` | 同 `GET /api/config` 的 JSON | `GET /api/config` |
| `clipboard.get` | `{}` | `{"text":"..."}` | `GET /api/clipboard` |
| `clipboard.set` | `{"text":"..."}`（≤ 1 MB） | `{}` | `POST /api/clipboard` |
| `monitor` | `{"index":2}` | `{}` | `POST /api/monitor` |
| `quality` | `{"preset":"balanced"}` | `{}` | `POST /api/quality` |

錯誤碼 `e`：`view_only`（只能看模式下的剪貼簿操作）、`bad`（未知方法或參數不合法）、`error`（執行失敗）。
`id` 為用戶端自訂整數，原樣帶回。

主機在 `input` 通道開啟後主動送一次 `{"t":"enc","name":"h264_nvenc"}`，告知使用中的 H.264 編碼器
（`h264_nvenc` / `h264_qsv` / `h264_amf` / `libx264`），遠端頁顯示在徽章上。

### 8.2 `file` 通道傳檔

用戶端開一條標籤為 `file` 的資料通道（每個檔案一條）：

1. 文字 `{"name":"photo.jpg","size":123456}`
2. 二進位分段，每段 ≤ 16 KB
3. 文字 `{"done":true}`

主機回 `{"saved":"photo (1).jpg"}` 或 `{"error":"..."}`。存檔規則與 `POST /api/upload` 完全相同：
`~/Downloads/PocketDesk`、同一個檔名清理器、重名加 `(1)(2)`、上限 2 GB、只能看模式拒絕（`view_only`）、收到檔案通知。

---

## 9. H.264 WebSocket 串流（2.2）

WebRTC 打不通（行動網路 NAT 擋 P2P、又沒有 TURN）時，電腦端網頁改用這條路：主機以 H.264 編碼畫面，
經 WebSocket（走 Cloudflare 通道或區網 HTTPS）送出，瀏覽器以 WebCodecs `VideoDecoder` 硬體解碼。
同畫質流量約為 JPEG 備援的 1/5–1/10，不需任何第三方中繼。

### 9.1 連線順序（client.html）

```
WebRTC (P2P / TURN)  ──失敗──►  H.264 WebSocket 串流 (若 'VideoDecoder' in window)  ──否則──►  JPEG 備援 (/api/frame)
```

App 內建的 `remote.html` 不變；其「改用通道」會開電腦端的 client.html，自動走上面的順序。

### 9.2 端點與驗證

```
ws(s)://<origin>/api/stream/ws?key=<access_key>&sid=<session id>
```

- 三個 listener 都有（區網 `wss://`、通道 `wss://`、本機 `ws://`）。
- 驗證、Origin 檢查、暴力破解限制與一般 `/api/*` 相同（`?key=` 錯誤 → `401`，封鎖中 → `429`，Origin 不符 → `403`）。
- `sid`：用戶端自產的 session id，必須符合 `^[A-Za-z0-9_-]{8,64}$`，否則 `400 {"error":"session"}`。
- 該 `sid` 已被中斷 → 升級前就回 `403 {"error":"kicked"}`。
- 同時串流數上限 `MAX_STREAM = 8`，超過 → `503 {"error":"too_many"}`。
- WebSocket 心跳 20 秒，單一訊息上限 64 KB（用戶端 → 主機）。
- 同一個 `sid` 重連會取代舊的串流；同 `sid` 的 JPEG 備援 session 會改成串流；`sid` 屬於 WebRTC session → `400 {"error":"session"}`。
- 不是 WebSocket 升級請求 → `400 {"error":"websocket"}`；升級期間名額被搶走 → 升級後以 close code `1013` 關閉。不協商 permessage-deflate。
- Session `kind = "stream"`；連線方式標籤（`route`）由用戶端的 `info.mode` 回報。WebSocket 關閉或被中斷即移除 session，
  並放開該 session 按住的滑鼠鍵 / 修飾鍵。

### 9.3 主機 → 用戶端

| 訊息 | 說明 |
|---|---|
| 文字 `{"t":"enc","name":"h264_nvenc"}` | 連上後的**第一則**訊息：使用中的編碼器（`h264_nvenc` / `h264_qsv` / `h264_amf` / `libx264`） |
| 二進位影格 | 見下 |
| 文字 `{"t":"pong","ts":...}` | 回應用戶端的 `ping` 事件（`ts` 原樣帶回） |
| 文字 `{"t":"rate","kbps":4500}` | 選用、僅供顯示：自動調速改變了目標位元率 |
| 文字 `{"t":"kicked"}` | 被主機中斷；送出後立即關閉 WebSocket |

二進位影格（與 §6 手機轉送相同）：

```
[flags 1 byte][pts 8 bytes big-endian, 微秒][H.264 Annex-B]
 bit0 = 關鍵影格
```

- 關鍵影格內嵌 SPS / PPS（Annex-B 起始碼分隔），用戶端可從 SPS 推出 `avc1.PPCCLL` codec 字串並設定 `VideoDecoder`。
- 新連線的第一格為關鍵影格；用戶端在收到關鍵影格之前的影格一律丟棄。無 B 影格（解碼順序 = 顯示順序）。
- 尺寸 / fps / 螢幕 / 畫質改變或編碼器退回 libx264 時，下一格是帶新 SPS 的關鍵影格。

### 9.4 用戶端 → 主機（文字 JSON）

| 訊息 | 說明 |
|---|---|
| 事件陣列 `[{"t":"rel","dx":3,"dy":1}, ...]` | 與 `POST /api/input` **完全相同**（§4），由同一段邏輯處理：`ping` → `pong`、`info` → 更新 `route` / `device` / `note`、`allow_control=false` 時忽略控制類事件 |
| `{"t":"key"}` | 要求關鍵影格（解碼錯誤、佇列重設後） |
| `{"t":"stats","q":2,"fps":58}` | `q` = 用戶端 `VideoDecoder.decodeQueueSize`，`fps` = 用戶端實際顯示的 fps；供自動調速參考 |
| `{"t":"audio","on":bool}` | 2.4：要不要電腦的聲音（也可放在事件陣列，資料通道與 `/api/input` 相同）。`on` 時主機交錯送 `[0x02][pts][Opus]` |

`key` / `stats` 可以單獨送（JSON 物件），也可以放在事件陣列裡；`key` 主機端每 0.3 秒最多出一個關鍵影格，
間隔內的要求延到 0.3 秒後再出（不丟掉）；收到 `key` 時清掉路上排隊估計與暫停（用戶端已清空解碼佇列）。
用戶端不會送二進位訊息；無法解析（含巢狀過深）或格式不符的訊息直接忽略。被踢 / 被同 `sid` 取代 / 關閉中的連線，之後收到的訊息一律忽略。

### 9.5 背壓與自動調速

TCP 上若照固定速率送，網路變慢時畫面會在緩衝區排隊、延遲愈拉愈長。主機對每條串流：

- **只在可以送時才編碼**：上一格已送完、且 WebSocket 傳輸層寫入緩衝 < 約 256 KB 時才編下一格；否則跳過這一格，
  **不排隊舊畫面**（下一次編的是當下最新的畫面）。
- 影格節奏 = 目前有效 fps（`settings.fps` 或畫質預設的 fps）。
- **AIMD 位元率**：起始 = 畫質預設的 `bitrate`；壅塞（寫入緩衝超過約 150 ms 的資料量，或用戶端回報 `q > 3`）時 ×0.75
  （下限 800 kbps）；連續 5 秒順暢後 ×1.10，上限為畫質的 `max_bitrate`。
- **路上排隊估計**（經 Cloudflare 通道或核心緩衝很大時，主機的寫入緩衝幾乎一直是 0，排隊發生在看不到的地方）：
  每則 `stats` 比較這段期間「送出格數」與用戶端 `fps`，累計出還在路上的格數；估計排隊 > 0.15 秒、或顯示 fps < 送出 × 0.6
  也算壅塞；估計排隊 > 0.25 秒時暫停送出（最多 1 秒）讓用戶端追上。差距 < 5% 不累計；`fps < 1`（背景分頁）與過期的回報不採用
  （`fps < 1` 時估計歸零）。暫停結束後，估計扣掉暫停期間用戶端應顯示的格數（用戶端自己丟掉的格不會再顯示，不能一直算在路上）；
  估計上限為 2 秒的格數。暫停擋不住待送的關鍵影格；寫入緩衝 ≥ 256 KB 時仍跳過。
- 壅塞持續超過 2 秒：解除後強制送一個關鍵影格，讓用戶端從乾淨的畫面重來。
- 畫面靜止：再以半速補送約 1 秒（讓畫質收斂），之後停送，直到畫面改變；期間主機仍回 `pong`。
- 位元率改變時可送 `{"t":"rate","kbps":n}`（僅供顯示）。

### 9.6 用戶端行為（client.html）

- 解碼：`VideoDecoder`（`optimizeForLatency: true`），codec 由關鍵影格的 SPS 推得；`decodeQueueSize > 10` → 重設解碼器並送 `{"t":"key"}`；
  等關鍵影格期間仍收到非關鍵影格時，每 0.5 秒再送一次 `{"t":"key"}`；
  連續 5 次解碼錯誤 → 視為不支援，改用 JPEG 備援。
- 連上後送 `info`：`mode` = 「通道串流 (H.264)」（經 Cloudflare 通道）或「區網串流 (H.264)」，並帶 `why`（WebRTC 失敗原因，§4）。
- 輸入事件改走這條 WebSocket（仍合併連續的 `move` / `rel`），定期送 `ping` 量 RTT、送 `stats`。
- 徽章顯示：解析度 · fps · Mbps · H264/編碼器 · RTT。
- 斷線依指數退避重連；剪貼簿、傳檔、切螢幕、畫質仍走 HTTP API（§3）。

---

## 10. 與 1.x 的差異（安全相關）

| 1.x | 2.0 |
|---|---|
| 區網 HTTP / WS 明文 | 區網 HTTPS / WSS，App 指紋釘選 |
| App 用 `fetch(no-cors)` 探測區網，誰回應都相信，接著送出金鑰 | Java 端以釘選憑證探測，未通過驗證不送金鑰 |
| 金鑰放在網址 query | 金鑰放在 fragment 與 `X-PD-Key` header |
| 配對碼直接當 AES 金鑰與主題種子 | 16 字元配對碼 + PBKDF2 20 萬次 |
| 位置資訊不驗證 | `v`、`ts`、網址格式、`fp` 全部驗證 |
| 無暴力破解限制 | RateLimiter（10 次 / 5 分鐘 → 封鎖 15 分鐘） |
| 設定 JSON 注入 HTML | 頁面改由 `/api/config` 取得 |
| 看不到誰在連線 | Session 清單、中斷、重設配對碼、置頂提示、連線通知 |

## 10. 聲音（2.4）

觀看端的喇叭按鈕預設關閉；分享端（電腦控制台「分享電腦的聲音」、App 設定「分享手機畫面時也分享聲音」）是總開關。
**沒有任何觀看端開喇叭時，分享端不錄音、不編碼、不送。**

### 10.1 手機看電腦（電腦的聲音）

- 擷取：WASAPI loopback（`soundcard` 套件）錄預設喇叭的輸出，48 kHz 立體聲、20 ms 一塊；多條連線共用一個擷取執行緒，
  最後一個訂閱者離開就關掉錄音；預設喇叭換了會自動重開。
- `GET /api/config` 多一個 `audio: bool` = `share_audio` 開著且這台電腦擷取得到聲音；`false` 時用戶端不顯示喇叭。
- 開關：用戶端送 `{"t":"audio","on":bool}`（資料通道、`/api/stream/ws`、`/api/input` 都可）；`share_audio` 關閉時主機一律不擷取。
  `sessions[]` 多 `audio: bool`，電腦螢幕上的連線提示會加註「（含聲音）」。
- **WebRTC**：offer 有 `m=audio`（用戶端加 recvonly 音訊 transceiver）時主機加一條 Opus 音訊軌；沒開喇叭時送靜音。
  沒有 `m=audio` 的舊用戶端維持只有視訊。
- **H.264 串流**：`[0x02][pts 8B][Opus 封包]` 與視訊格交錯；不經過視訊的背壓 / 跳格，等編碼的佇列 5 塊（100 ms）滿了丟最舊，
  傳輸層寫入緩衝 ≥ 256 KB 時丟掉該塊。
- JPEG 備援沒有聲音。

### 10.2 電腦看手機（手機的聲音）

- Android 10+：`AudioPlaybackCaptureConfiguration`（沿用螢幕分享的 MediaProjection，不再問一次）擷取媒體 / 遊戲 / 未知用途的聲音；
  需要 `RECORD_AUDIO` 權限（開始分享時問一次，或在 App 設定打開聲音分享時問）。App 自己禁止被錄的聲音（通話、部分串流平台）錄不到。
- 編碼：MediaCodec Opus 96 kbps；沒有 Opus 編碼器時 AAC-LC 128 kbps（`acodec`/`acfg` 告訴觀看頁）。
- 手機端聲音封包走另一個佇列（12 個，滿了丟最舊），送出執行緒每次先送聲音，不參與視訊的 AIMD / 丟格。

### 10.3 播放（觀看頁）

WebCodecs `AudioDecoder`（`opus`，或 `mp4a.40.2` + `description`）→ `AudioContext` 排程：保留約 80 ms 緩衝，
排程超前 300 ms 或落後就重設到「現在 + 80 ms」，延遲不累積。不做影音同步（兩邊延遲都很低）。
播放端有自己的音量（`GainNode`，0–200%，存在 localStorage：`pd_audio_vol` / `pd_phone_audio_vol`）；WebRTC 音訊軌也經
`createMediaStreamSource` → 同一個 `GainNode` 播放（`<audio>` 元素保持靜音只負責拉資料；不支援時退回元素直接播放，最多 100%）。
音量只影響播放端，不會送給分享端。
瀏覽器要使用者手勢才能出聲：按喇叭本身就是手勢；記住「開」的狀態時，下一次觸碰 / 按鍵會補啟動。
