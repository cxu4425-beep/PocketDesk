# PocketDesk 隨身桌面 — 隱私說明

PocketDesk 是在你自己的電腦與手機之間直接連線的工具。**沒有帳號、沒有我們營運的伺服器、沒有遙測、沒有分析、沒有廣告。**
開發者收不到你的任何資料。

不過，為了讓手機在任何網路下都能找到並連到電腦，PocketDesk 會使用幾個第三方的公開服務。
本文照實說明每一個服務看得到什麼、看不到什麼，以及怎麼關掉它。

---

## 總覽

| 服務 | 用途 | 對方看得到 | 對方看不到 | 怎麼關閉 |
|---|---|---|---|---|
| broker.emqx.io（MQTT，2.1） | 傳遞位置資訊（主）與 WebRTC 交握 | 主題名稱（含配對碼推導的雜湊）、密文、訊息大小與時間、雙方的 IP | 位置資訊與交握內容、配對碼、金鑰 | `--offline`（App 將找不到電腦） |
| ntfy.sh | 傳遞電腦的位置資訊（備援） | 隨機主題名稱、密文、雙方的 IP、時間 | 位置資訊內容、配對碼、金鑰 | `--offline`（App 將找不到電腦） |
| Cloudflare 快速通道 | 外網連線 | 雙方 IP、流量大小與時間；**備援模式的畫面與 API 內容** | WebRTC 模式的畫面與操作 | 關閉「外網連線」或 `--lan-only` |
| STUN（Google、Cloudflare） | WebRTC 取得公網位址 | 雙方的 IP 與埠 | 任何內容 | 只用區網（仍會查詢，但不影響內容） |
| Cloudflare Realtime TURN（你填了金鑰才有，2.1） | P2P 打不通時中繼 WebRTC 媒體 | 雙方 IP、流量大小與時間；你的 Cloudflare 帳號用量 | 畫面與操作（DTLS 端到端加密） | 清空 Cloudflare TURN 欄位 |
| Open Relay / Metered TURN（你填了 API Key 才有，2.1.1） | P2P 打不通時中繼 WebRTC 媒體 | 雙方 IP、流量大小與時間；你的 Metered 帳號用量 | 畫面與操作（DTLS 端到端加密） | 控制台按「清除」 |
| 自訂 TURN（你自己設定才有） | 中繼 WebRTC 媒體 | 雙方 IP、流量大小 | 畫面與操作（DTLS 加密） | 不填 TURN 設定 |
| GitHub | 自動下載 cloudflared（只在找不到時） | 電腦的 IP | 任何其他資料 | 手動放置 cloudflared 或關閉外網 |

---

## broker.emqx.io 與 ntfy.sh：只送出密文

電腦會把「位置資訊」加密後發布到公開的訊息服務：2.1 起以 EMQX 的公開 MQTT 服務 broker.emqx.io 為主（retained 訊息，
App 一連上就拿到最新一筆），[ntfy.sh](https://ntfy.sh) 為備援。App 從那裡取回並解密。

**位置資訊的內容**（加密前）：

- 電腦名稱（`device_name`，預設是 Windows 電腦名稱）
- 區網網址（例如 `https://192.168.0.5:8443`）
- 外網通道網址（`https://xxxx.trycloudflare.com`）
- 存取金鑰
- 區網 HTTPS 憑證的 SHA-256 指紋
- 版本號與時間戳
- （2.1，有設定 TURN 時）TURN 伺服器網址與帳密（Cloudflare 為 24 小時有效的臨時帳密）；不含 Cloudflare API Token 或 Metered API Key

**加密方式**：

- 配對碼經 PBKDF2-HMAC-SHA256（20 萬次）推導出兩樣東西：主題名稱（`pd-` 加 32 位 hex 亂碼）與 AES-256-GCM 金鑰。
  MQTT 主題為 `pocketdesk/v2/pd-<32 位 hex>/...`。
- 配對碼本身**從不送出**，broker 與 ntfy 只看得到隨機的主題名稱和無法解讀的密文。
- 沒有配對碼就無法得知主題名稱，也無法解密內容。

**broker.emqx.io / ntfy.sh 看得到的**：主題名稱、密文與其大小、發布與讀取的時間、電腦與手機連線時的 IP 位址。
MQTT 的用戶端代號是每次隨機產生的（`pd-h-…`、`pd-c-…`），不含電腦名稱或帳號。

### MQTT 交握（2.1）

App 不在同一個網路時，會經由 broker.emqx.io 和電腦交換 WebRTC 連線資訊（offer / answer，內含雙方可能的 IP 位址與埠）。
這些訊息同樣以配對碼推導的金鑰 AES-256-GCM 加密（並使用不同的附加資料，無法與位置資訊互相冒用），
內含時間戳與隨機編號：超過 60 秒或重複的訊息電腦一律拒絕，防止被錄下來重放；同一個 App 送太多次會被限速。
broker 只看得到「某個主題上有人送了幾則密文」，看不到內容，也無法冒充你的手機（沒有金鑰就做不出電腦接受的訊息）。
交握完成後，畫面與操作走 WebRTC，不再經過 broker。

**發布頻率**：啟動時發布一次，之後在位置改變（換網路、通道網址改變、埠改變、重設配對碼）時重發，
否則最多每 6 小時重發一次。不會持續回報你的活動或使用時間。

broker.emqx.io 與 ntfy.sh 都是公開服務：任何知道主題名稱的人都能讀到密文，保存時間由對方決定
（MQTT 的 retained 訊息會一直保留到被下一筆覆寫）。這就是為什麼內容一定要加密，也是為什麼配對碼要當密碼保管。

---

## Cloudflare 快速通道

開啟「外網連線」時，PocketDesk 會執行 Cloudflare 的 `cloudflared`，建立一個暫時的 `trycloudflare.com` 網址，
讓不在同一個網路的手機也能連到電腦。所有經過通道的流量都會經過 Cloudflare 的網路。

- **WebRTC 模式**（徽章顯示「P2P 直連」或「TURN 中繼」）：通道只用來傳送連線設定（信令）。
  畫面與滑鼠鍵盤操作走 WebRTC，一律以 DTLS 端到端加密，Cloudflare 看不到內容。
- **備援模式**（徽章顯示「Cloudflare 通道（備援）」）：畫面以 JPEG 圖片、操作以 HTTPS 請求經由通道傳送。
  HTTPS 加密在 Cloudflare 的邊緣節點終止，**這些內容（畫面、輸入的文字、剪貼簿、上傳的檔案、存取金鑰）在 Cloudflare 端是可被解密的**。
  這是 Cloudflare 快速通道的運作方式，我們照實告知。

若你不希望任何內容經過 Cloudflare：

- 在控制台關閉「外網連線」，或用 `--lan-only` 參數啟動，只在區網使用；或
- 設定 TURN（Open Relay、Cloudflare TURN 或自備），提高 WebRTC 在外網成功的機率，減少落到備援模式的情況。
  2.1 App 經 MQTT 交握時完全不需要通道。

Cloudflare 的資料處理方式依其隱私政策。

---

## Cloudflare Realtime TURN（2.1，選用）

只有你在控制台填了 Cloudflare 的 TURN Key ID 與 API Token 才會使用。

- **用途**：手機與電腦之間 P2P 打不通時，由 Cloudflare 的 TURN 伺服器轉送 WebRTC 封包。
- **Cloudflare 看得到的**：雙方的 IP 位址、流量大小與時間，以及這些用量記在你的 Cloudflare 帳號下。
- **Cloudflare 看不到的**：畫面、滑鼠鍵盤操作、剪貼簿、傳送的檔案。TURN 只轉送已經以 DTLS 端到端加密的封包，
  金鑰只在你的電腦與手機之間協商，這點和 Cloudflare 快速通道的「備援模式」不同。
- **API Token**：只存在電腦的設定檔，電腦用它向 `rtc.live.cloudflare.com` 申請 24 小時有效的臨時帳密；
  交給手機的只有臨時帳密（經加密的位置資訊或需要存取金鑰的 `/api/config`）。Token 不會出現在控制台狀態、API 回應或日誌中。

---

## Open Relay / Metered TURN（2.1.1，選用）

只有你在控制台填了 Open Relay（Metered.ca）的 App 名稱與 API Key 才會使用。

- **用途**：手機與電腦之間 P2P 打不通時，由 Metered 的 TURN 伺服器（`*.relay.metered.ca`）轉送 WebRTC 封包。
- **Metered 看得到的**：雙方的 IP 位址、流量大小與時間，以及這些用量記在你的 Metered 帳號下（註冊時提供的 Email）。
- **Metered 看不到的**：畫面、滑鼠鍵盤操作、剪貼簿、傳送的檔案。TURN 只轉送已經以 **DTLS 加密**的媒體與資料通道，
  金鑰只在你的電腦與手機之間協商，Metered 無法解密。
- **API Key 留在電腦上**：只存在電腦的設定檔，電腦用它向 `<App 名稱>.metered.live` 取得 TURN 帳密（每 12 小時一次）；
  交給手機的只有 TURN 帳密（經加密的位置資訊或需要存取金鑰的 `/api/config`）。
  API Key 不會出現在控制台狀態、API 回應、錯誤訊息或日誌中（請求網址含 API Key，所以錯誤訊息一律不帶網址）。
- **注意**：Metered 的 TURN 帳密可能長期有效。若懷疑外洩（例如手機遺失），到 Metered 控制台刪除或重建帳密 / API Key，
  並在 PocketDesk 重設配對碼。

---

## STUN 伺服器

WebRTC 會詢問 STUN 伺服器（`stun.l.google.com`、`stun.cloudflare.com`）以得知自己的公網 IP 與埠，用於 P2P 打洞。
STUN 伺服器只看得到發出詢問的 IP 與埠，不會經手任何畫面或操作內容。

---

## 不會收集的東西

- 沒有使用統計、當機回報、分析或廣告 SDK。
- 沒有帳號，不需要 Email 或電話。
- 不會把你的畫面、檔案、剪貼簿、按鍵傳到你的電腦與手機以外的地方（除了上面 Cloudflare 備援模式的說明）。
- App 只在你使用時連線，不會在背景追蹤位置。

---

## 本機儲存的資料

**電腦**

| 位置 | 內容 | 敏感度 |
|---|---|---|
| `%APPDATA%\PocketDesk\config.json` | 設定、配對碼、存取金鑰、TURN 密碼、Cloudflare TURN API Token、Metered API Key | 高：等同電腦的遠端存取權（Token / API Key 外洩會被盜用你的 TURN 額度） |
| `%APPDATA%\PocketDesk\logs\` | 日誌：連線的裝置名稱、IP、連線方式、錯誤訊息 | 中：不記錄存取金鑰與畫面內容 |
| `%APPDATA%\PocketDesk\certs\` | 區網 HTTPS 憑證與私鑰 | 中 |
| `%LOCALAPPDATA%\PocketDesk\bin\` | cloudflared.exe | 低 |
| `%USERPROFILE%\Downloads\PocketDesk\` | 從手機收到的檔案 | 依檔案而定 |

**手機（App）**

- 電腦清單：名稱與配對碼（App 的 WebView 本機儲存空間）。
- 設定：預設觸控模式、靈敏度、保持螢幕常亮。
- 連線時的存取金鑰只保存在當次頁面的工作階段儲存空間，關閉後即清除。

---

## 如何完全清除

**電腦**

1. 在控制台關閉「開機自動啟動」（會移除 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\PocketDesk`）。
2. 結束 PocketDesk（系統匣 → 結束）。
3. 安裝版：設定 → 應用程式 → 解除安裝「PocketDesk」。免安裝版：刪除解壓縮的資料夾。
4. 刪除資料夾：`%APPDATA%\PocketDesk`、`%LOCALAPPDATA%\PocketDesk`，以及需要的話 `下載\PocketDesk`。
5. 若忘了第 1 步，可在登錄編輯程式刪除上述 `Run` 下的 `PocketDesk` 值。

**手機**：解除安裝 App 即會刪除所有 App 資料。若曾開啟無障礙服務，解除安裝時會一併移除。

**ntfy.sh / broker.emqx.io 上的密文**：ntfy.sh 依其保存期限自動刪除；broker.emqx.io 的 retained 訊息會保留到被覆寫或由 broker 清除。
重設配對碼後，舊主題就不會再更新，而沒有舊配對碼的人也無法解讀舊密文。

**Cloudflare TURN**：到 Cloudflare 儀表板 → Realtime → TURN 刪除該金鑰，已發出的臨時帳密也會隨之失效或在 24 小時內到期。

**Open Relay（Metered）**：控制台按「清除」刪除電腦上的設定；到 Metered 控制台刪除 API Key / TURN 帳密，必要時刪除 Metered 帳號。

---

## 有疑問？

PocketDesk 是開放原始碼，所有網路行為都可以在原始碼中檢查：位置資訊見 `pocketdesk/pairing.py`，
MQTT 見 `pocketdesk/mqtt.py`，Cloudflare / Open Relay TURN 見 `pocketdesk/turn.py`，外網通道見 `pocketdesk/tunnel.py`，
HTTP 介面與 MQTT 訊息格式見 [通訊協定](PROTOCOL.md)。
