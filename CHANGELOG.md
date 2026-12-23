# 更新紀錄

格式參考 [Keep a Changelog](https://keepachangelog.com/zh-TW/1.1.0/)，版本號遵循 [語意化版本](https://semver.org/lang/zh-TW/)。

## 2.5.0 — 2026-12

新增**畫面放大**（最多 6 倍，雙向）。只在觀看的那一邊放大，不影響被看的裝置與其他觀看者。

- **手機看電腦**：雙指張開 / 捏合縮放，或按工具列「🔍 放大」切換 150 / 200 / 300 / 100%。
  - 觸控板模式：放大後畫面自動跟著游標走，游標移動也變得更精細；雙指上下滑仍是捲動。
  - 直接點模式：放大後雙指滑動 = 移動畫面，點擊位置會正確換算。
  - 觀看模式：單指拖動畫面，點兩下放大 / 還原。
  - 用電腦瀏覽器看：Ctrl+滾輪縮放，Ctrl+拖曳移動畫面。
- **電腦看手機**：Ctrl+滾輪、Ctrl 加 + / - / 0，或下方「－ 🔍 100% ＋」按鈕；放大後 Ctrl+拖曳移動畫面。
- 畫面比視窗小時會自動等比填滿視窗（以前最多只顯示原始大小）。
- 修正：App 內的觀看模式以前其實無法用雙指縮放。
- 協定：新增 `{"t":"cursor"}` 詢問游標位置（舊主機不回應時不跟隨游標，改用雙指移動畫面）。
- 編譯 APK 時若沒設定 `PD_KS_PASS`，會在終端機詢問簽章密碼（輸入時不顯示、不儲存）。
- App 2.5.0（versionCode 9）。

## 2.4.1 — 2026-12

- **可以自己調整播放出來的音量（0–200%）**：手機看電腦時在「⋯ 選單 → 聲音音量」；電腦看手機時在觀看頁喇叭按鈕旁的滑桿。
  各裝置會記住自己的音量。超過 100% 是在播放端放大（聲音本身較小時有用），不影響分享端。
- WebRTC 直連的聲音改經 WebAudio 的音量節點播放（不支援時退回 `<audio>` 元素，最多 100%）。
- App 2.4.1（versionCode 8）：內建的手機看電腦頁面加上音量設定。

## 2.4.0 — 2026-12

新增**聲音分享（雙向）**。電腦端與 App 都要更新（主機 2.4.0、App 2.4.0 / versionCode 7）。

- **手機看電腦時聽得到電腦的聲音**：工具列新增 🔇/🔊「聲音」按鈕（預設關閉，按一下才出聲，會記住）。
  WebRTC 直連走 Opus 音訊軌；區網 / 通道串流與畫面交錯送 Opus 封包。JPEG 備援沒有聲音。
- **電腦看手機時聽得到手機的聲音**（Android 10 以上）：觀看頁新增喇叭按鈕；手機用系統的「播放音訊擷取」，
  只錄得到影片、音樂、遊戲的聲音（通話與禁止錄音的 App 錄不到）。第一次會詢問錄音權限。
- **可以設定要不要分享**：電腦控制台「分享電腦的聲音」、App 設定「分享手機畫面時也分享聲音」，關掉就完全不錄音。
- 沒有人開喇叭時，分享端不錄音、不編碼、不送，不多花流量和電量；有人在聽時，電腦上的連線提示與手機通知會標示「含聲音」。
- 舊版 App / 觀看頁不會收到聲音封包（主機只送給明確要聲音的觀看端），可以和 2.4 主機混用。
- 新依賴：`soundcard`（WASAPI loopback）。

## App 2.3.1 — 2026-11

只更新 App（versionCode 6），電腦端維持 2.3.0。

- 修正**電腦看手機時「一動就糊」**：2.3.0 只要單一影格送超過 50 ms 就當作網路塞住、調降位元率，而畫面在動時影格本來就比較大，
  於是一動就降畫質，而且要很久才回升。改成每秒依「送出佔了多少時間」與「畫面在佇列等多久」判斷；起始 6 Mbps、範圍 1.5–12 Mbps，
  順暢 3 秒 ×1.1，接近上次降速的位元率時放慢試探，避免畫質來回震盪。
- socket 傳送緩衝再縮小為約 64 KB（App 設 32 KB，Android 會加倍），慢網路下的延遲更低。

## 2.3.0 — 2026-11

修正**電腦看手機卡頓**（換任何網路都一樣卡）與**手機無障礙服務自己關掉**（小米 / HyperOS 尤其明顯）。

> 電腦端與 **App 都要更新**：主機 2.3.0、App 2.3.0（versionCode 5，請以 `android/build_apk.py` 自行建置簽章、覆蓋安裝）。
> 訊息格式不變，舊 App（2.0 / 2.1）仍可連 2.3 主機，但沒有手機端的擁塞控制。

### 修正

- **電腦看手機延遲越積越大、「卡 → 追 → 卡」**：原因是手機推流（一律走 WebSocket，不走 P2P）完全沒有擁塞控制，
  延遲堆在 TCP 緩衝（約 2 秒）與 30 格佇列（約 1 秒）裡。App 2.3.0：
  - socket 傳送緩衝 `SO_SNDBUF` 約 64 KB；送出佇列 30 → 3 格，超過 150 ms 的舊畫面直接丟；
  - AIMD 自動調速（`PARAMETER_KEY_VIDEO_BITRATE`；每秒依送出佔用時間與佇列等待判斷，不因單一大影格降速——修正「一動就糊」；起始 6 Mbps、範圍 1.5–12 Mbps；壅塞 ×0.75；順暢 3 秒 ×1.1，接近上次上限時 8 秒才再試）；
  - 丟格後立刻要求關鍵格（同一次丟格只要求一次，避免關鍵格風暴）；丟格時保留關鍵格（佇列滿時新來的關鍵格取代舊的、
    佇列裡有關鍵格就只丟它之前的，不再連關鍵格一起丟又要一格大的）；接收控制指令不再被卡住的送出鎖阻塞。
  - 旋轉換編碼器失敗時保留原本的編碼器繼續用（不再漏掉硬體編碼器、或釋放仍在使用的 surface）；停止分享時 `stop()` 失敗也一定釋放編碼器。
- **編碼器**：最多 30 fps（120Hz 螢幕不再輸出 120 fps）、CBR、低延遲模式（`KEY_LATENCY`、高通低延遲擴充）、
  關鍵格間隔 2 → 10 秒（需要時另外要求）、High profile 無 B 影格（不支援時退回預設）。
- 分享期間持有 **Wi-Fi 低延遲鎖**（Android 10+ `WIFI_MODE_FULL_LOW_LATENCY`，以下 `HIGH_PERF`；新增 `WAKE_LOCK` 權限）；編碼 / 送出執行緒提高優先權。
- 編碼迴圈接住 `OutOfMemoryError` 等嚴重錯誤，避免整個 App 行程（連同無障礙服務）當掉。

### 新增

- **無障礙服務偵測**：讀系統的已啟用清單，分辨「設定裡被關掉」與「開著但 App 剛被殺」；App 開啟時與開始分享時檢查，
  關掉了就顯示提示卡，一鍵直接開到 PocketDesk 的無障礙設定項目（Android 13+ 用 `ACTION_ACCESSIBILITY_DETAILS_SETTINGS`，失敗退回一般無障礙頁）。
- **小米 / HyperOS 引導**：一鍵前往「自啟動管理」、「省電策略 → 無限制」、App 資訊頁，並說明在最近使用中鎖定 App；
  Android 13+ 側載提示「允許受限制的設定」。分享通知在服務未啟用時多一個「開啟控制權限」。

### 變更

- 主機：`/api/phone/ws`（手機與觀看端）與 `/api/stream/ws` 關閉 WebSocket 壓縮（`compress=False`，H.264 壓不小只增加延遲）。
- 主機：手機畫面轉送佇列 45 → 5 格，滿了丟非關鍵影格並要求關鍵格（要求滿足後再積壓可立刻再要）；看手機頁解碼佇列門檻 10 → 3
  （新解碼器出第一格並消化設定期間的積壓後才檢查，避免慢的硬體解碼器一直被重設而黑畫面；要求關鍵格有限流）、canvas `desynchronized`。
- 主機：區網位址排除 VMware / WSL / VirtualBox / Docker 等虛擬網卡與 Hyper-V Default Switch（172.16/12）（預設路由網卡除外；
  Hyper-V 外部交換器上的真實區網位址保留；全部被排除時退回包含它們），`lan_detail` 以 `excluded` 標示，控制台顯示「已排除（虛擬網卡）」。
- App 啟動時的無障礙提示：設定開著但服務還沒連上（系統正在重新綁定）時先等 1.5 秒再判斷，提示卡顯示期間每秒重新確認，
  服務連上就自動收起，不再誤顯示「卡住，請關掉再打開」。
- `accessibility_config.xml` 不再訂閱用不到的事件，減少喚醒。
- 文件：疑難排解新增「電腦看手機很卡 / 延遲越來越大」與「小米 / HyperOS：無障礙服務自己關掉」；使用說明更新無障礙服務與順暢度說明。

### 已知限制

- MIUI / HyperOS 從最近使用滑掉 App 時會強制停止它，系統隨即關閉其無障礙服務——這是系統行為，App 無法自行重新開啟，只能引導設定。
- 電腦看手機仍不走 P2P，外網時受 Cloudflare 通道與手機上傳頻寬限制（之後考慮改走 WebRTC）。

## 2.2.0 — 2026-11

備援模式改成 **H.264 視訊串流**：WebRTC 打不通時不再逐張傳 JPEG，改經 WebSocket（Cloudflare 通道或區網）傳 H.264，
手機以 WebCodecs 硬體解碼。同畫質流量約為 JPEG 的 1/5–1/10，**不需要 TURN、不需要信用卡**。

> 只更新電腦端（含電腦端網頁），**APK 不變**（手機繼續用 2.0.0 App；App 開啟的電腦端頁面自動受惠）。

### 新增

- **`/api/stream/ws` H.264 串流**（三個 listener 都有）：`?key=<存取金鑰>&sid=<session id>`；連上先送 `{"t":"enc","name":...}`，
  之後送二進位影格 `[flags 1B (bit0=關鍵格)][pts 8B 大端 µs][Annex-B]`（與電腦看手機相同格式，關鍵格內嵌 SPS/PPS）。
  用戶端送與 `POST /api/input` 相同的事件陣列，另有 `{"t":"key"}`（要求關鍵格）與 `{"t":"stats","q","fps"}`。
  Session `kind="stream"`，同時上限 8（`503 too_many`），被中斷時先送 `{"t":"kicked"}`。格式見 [通訊協定](docs/PROTOCOL.md#9-h264-websocket-串流22)。
- **背壓與自動調速**：只在 socket 寫入緩衝低於約 256 KB 時才編下一格，忙就跳過（不排隊舊畫面，延遲不累積）；
  AIMD 位元率：起始為畫質預設位元率，壅塞 ×0.75（下限 800 kbps），順暢 5 秒 ×1.10（上限為畫質 max_bitrate），塞超過 2 秒解除後強制關鍵格。
- **電腦端網頁新連線順序**：WebRTC → H.264 串流（瀏覽器有 `VideoDecoder` 時）→ JPEG 備援。徽章顯示「通道串流 (H.264)」或
  「區網串流 (H.264)」，以及解析度 · fps · Mbps · 編碼器 · RTT。
- **診斷「為何沒走直連」**：`info` 事件新增選用欄位 `why`（`ice_timeout` / `failed` / `offer_error` / `unsupported`），
  主機存成 session 的 `note`，寫入日誌並顯示在控制台連線列表（`/api/admin/status` 的 `sessions[].note`）。
  主機啟動與每次區網位址刷新時記錄偵測到的區網 IP 與網路卡名稱（含虛擬網卡），控制台顯示這份清單。
- 新模組 `pocketdesk/h264.py`：`StreamEncoder`（尺寸 / fps 變更自動重開、硬體失敗永久退回 libx264、NVENC 不重開調位元率）。
- 效能量測工具 `tools/bench_stream.py`。

### 變更

- 編碼器偵測與參數（NVENC → QSV → AMF → libx264）從 `webrtc.py` 抽到 `h264.py`，WebRTC 的編碼行為不變。
- WebRTC 視訊軌：畫面正在動時，取樣若剛好早於擷取一點點就最多等半格新畫面，不再因相位碰撞送出重複格（實測「不同畫面」fps 穩定達標）。
- 文件：使用說明新增三種連線方式的說明；疑難排解新增「H.264 串流的問題」與「在家卻走串流 / 備援」。

## 2.1.1 — 2026-11

新增**免費、不用信用卡**的 TURN 中繼選項：Open Relay（Metered.ca）。

> 只更新電腦端，**APK 不變**（手機繼續用 2.0.0 App）。

### 新增

- **Open Relay（Metered）TURN**：控制台「TURN 中繼」可選「Open Relay（Metered，免費 20GB/月，不用信用卡）」或
  「Cloudflare（每月 1000GB 免費，需綁信用卡）」。Open Relay 只要填 App 名稱（`<名稱>.metered.live`）與 API Key，
  電腦用 `GET https://<名稱>.metered.live/api/v1/turn/credentials?apiKey=…` 取得 TURN 帳密，每 12 小時更新（視為 24 小時有效）。
  Metered 回傳的每個網址一組，會把相同帳密合併成一組（最多 8 個網址，優先保留 turn: 80/443 UDP/TCP 與 turns:443），
  符合位置訊息 `ice` 欄位的限制（最多 4 組、每組 8 個網址）。申請步驟見 [使用說明](docs/USER_GUIDE.md#設定-turn-中繼建議)。
- 新設定 `metered_app`（App 名稱，自動轉小寫）、`metered_key`（API Key，秘密：不出現在狀態、API 回應、錯誤訊息與日誌）。
  舊設定檔照常載入。
- 狀態 `turn` 多了 `provider`（`"cloudflare"` / `"metered"` / `null`）與 `saved`（各供應商是否已存好金鑰）。

### 變更

- 供應商選擇：Cloudflare 有設定就優先，其次 Open Relay，都沒有就不使用 TURN。
  只有使用中的供應商或其金鑰變更時才重建並重發位置資訊。`POST /api/admin/turn-test` 測試使用中的供應商。
- `turn.py` 重構：快取 / 退避 / 雙鎖邏輯抽成共用基底類別，`CloudflareTurn` 行為不變，新增 `MeteredTurn`。
  urllib 錯誤訊息會去除 API Key 與完整網址。

## 2.1.0 — 2026-11

外網順暢化：**MQTT 交握 + Cloudflare TURN 中繼 + 硬體編碼**。目標是外網也能 720p 60fps / 1080p 30fps。

> **本輪只更新電腦端與 App 原始碼，APK 沒有重新建置/簽章。** 手機上的 2.0.0 App 可以繼續使用：
> 電腦端仍同時發布 ntfy.sh 位置資訊，App 打開的電腦端遠端頁也拿得到 TURN；
> App 內建遠端頁（全程走 MQTT + WebRTC，不經 Cloudflare 通道）要等下次建置新 APK 才會生效。

### 新增

- **MQTT（broker.emqx.io）**：電腦把加密的位置資訊以 retained 訊息發布到
  `pocketdesk/v2/<主題>/loc`，App 一連上就拿到最新位置；WebRTC 交握（offer/answer）也改走 MQTT
  （`.../sig/h`、`.../sig/c/<cid>`），內容以配對碼推導的金鑰 AES-256-GCM 加密，含時間戳與隨機 id 防重放，並限速。
  ntfy.sh 保留為備援。主機端依賴新增 `paho-mqtt>=2.1`。
- **Cloudflare Realtime TURN**：控制台可填 Cloudflare 的 TURN Key ID 與 API Token，主機自動取得 24 小時臨時憑證、
  到期前自動更新，並以加密位置資訊、`/api/config` 交給用戶端。行動網路 P2P 打不通時改由 TURN 中繼，不再掉到 JPEG 備援。
  控制台有「測試」按鈕（`POST /api/admin/turn-test`），狀態多一欄 `turn`。申請步驟見 [使用說明](docs/USER_GUIDE.md#設定-cloudflare-turn建議)。
- **硬體 H.264 編碼**：啟動時依序偵測 NVENC → QSV → AMF → libx264，使用第一個可用的（環境變數 `PD_ENCODER` 可強制指定）；
  低延遲參數（無 B 影格、CBR、約 2 秒一個關鍵影格）；硬體編碼執行中失敗會永久退回 libx264。
  移除 aiortc 的 level 3.1（約 720p30）限制，SDP 另宣告 level 4.2。
- **資料通道 RPC**：WebRTC 連線可經由 `input` 通道呼叫 `config`、`clipboard.get`、`clipboard.set`、`monitor`、`quality`，
  並以 `file` 通道傳檔，完全不需要 HTTP（給 App 內建遠端頁用）；主機連上後回報使用中的編碼器（`{"t":"enc"}`）。
- 連線方式新增「MQTT」（session 的 via 標籤）。

### 變更

- **畫質預設重新定義**（鍵值不變）：`smooth` = 省流量 720p 30fps 2.5/4 Mbps；
  `balanced` = **流暢 720p 60fps 6/10 Mbps（預設）**；`sharp` = 清晰 1080p 30fps 8/12 Mbps。
  每個預設多了 `fps` 與 `max_height`。舊設定第一次載入時自動改為「流暢」並把 FPS 設為「跟隨畫質」（`cfg_v=2`）。
- `fps` 設定：`0` = 跟隨畫質（新預設），`1..60` = 手動覆寫。
- 截圖縮放改用 `INTER_LINEAR`，同時遵守畫質的最大寬度與最大高度（2560→1920 由約 10ms 降到約 3ms）。
- `/api/offer` 與 MQTT 交握共用同一段建立 session 的邏輯（`Server.handle_offer`）。
- 主機收集 ICE 候選位址的逾時由 5 秒縮短為 3 秒（`webrtc.tune_ice()`）：電腦有虛擬網卡（Hyper-V、VMware、VPN）時，
  每次交握不再白等 5 秒。
- cloudflared 改用 `--protocol http2`，避開部分網路 QUIC/UDP 不穩造成的 20–30 秒斷線。
- 位置資訊 payload v2 新增選用欄位 `ice`（TURN 臨時憑證，最多 4 組）；ntfy 備援超過 4096 位元組時省略 `ice`。
  舊版 App 會忽略此欄位，相容。
- `cf_turn_token` 與 `turn_pass`、`access_key` 一樣不會出現在 status、日誌或 API 回應。
- 連 broker.emqx.io 與 Cloudflare API 的 TLS 驗證：系統憑證庫再加上 certifi 的根憑證（`tls.client_context()`），
  很久沒更新的 Windows 也能連上。

### 文件

- PROTOCOL / SPEC 補上 MQTT 主題與信封、資料通道 RPC、TURN 與編碼器；使用說明加上 Cloudflare TURN 申請步驟與新畫質；
  隱私說明加上 broker.emqx.io 與 Cloudflare TURN；疑難排解加上 MQTT 被封鎖、TURN 測試失敗、畫質選擇。

## 2.0.0 — 2026

第一個正式版本。從原型全面重寫，**配對機制與 1.x 不相容**：升級後所有手機都要用新的配對碼重新加入。

### 改名

- 產品改名為「**PocketDesk 隨身桌面**」，避免與 Windows 內建的「遠端桌面連線」混淆。
- Android 套件名稱維持 `com.cxu.screenshare`，可直接覆蓋安裝 1.x 的 App（versionCode 3 / versionName 2.0.0）。

### 新增

- **Windows 安裝程式與免安裝 zip**（PyInstaller 打包，可內附 cloudflared）。
- **系統匣圖示**：開啟控制台、複製配對碼、看手機畫面、允許遠端控制、中斷所有連線、開機自動啟動、結束。
- **本機控制台**（只限 127.0.0.1）：狀態總覽、配對碼與 QR Code、連線中的裝置、設定、重設配對碼。
- **連線可見性**：連線中的裝置清單（裝置名稱、IP、連線方式、時間）、個別或全部中斷、
  畫面上方「正在遠端連線」置頂提示、連線通知。
- **只能看模式**、**開機自動啟動**、**單一執行個體**（重複開啟會打開既有的控制台）。
- **多螢幕切換**、**畫質切換**（流暢 / 平衡 / 清晰）、FPS 設定。
- **剪貼簿雙向**：取得電腦剪貼簿、傳文字到電腦。
- **傳檔案到電腦**：存到「下載\PocketDesk」，有進度條，重名自動加 (1)(2)。
- **自訂 TURN 伺服器**，改善行動網路下 P2P 打不通的情況。
- 被中斷 / 金鑰錯誤時有明確的畫面；斷線自動重連（指數退避）；`touchcancel` 處理。
- App：**多台電腦**清單（新增、重新命名、刪除）、掃描 QR Code、`pocketdesk://pair` 配對連結、設定頁（預設觸控模式、靈敏度、保持螢幕常亮）。
- 檔案日誌（`%APPDATA%\PocketDesk\logs`）；未捕捉的例外會寫入日誌並跳出提示。
- 命令列參數：`--minimized`、`--lan-only`、`--offline`、`--console`、`--version`。
- 完整的 pytest 測試（不需螢幕與網路）與使用說明、疑難排解、隱私、通訊協定、建置文件。

### 變更

- 程式拆分為 `pocketdesk` 套件（設定、安全、TLS、配對、通道、擷取、輸入、WebRTC、手機轉送、伺服器、桌面殼層）。
- 設定與資料改存於 `%APPDATA%\PocketDesk`（設定檔原子寫入）。
- 埠被佔用時自動改用下一個埠（本機 8000..8009、區網 8443..8452），App 自動得知，不需重新配對。
- 滑鼠鍵盤改用 Win32 `SendInput`；斷線時自動放開所有按住的按鍵。
- 網頁設定改由 `/api/config` 取得，不再把 JSON 注入 HTML。
- Android minSdk 提高到 26（Android 8.0），targetSdk 35。

### 安全性（安全審查 10 項全部修正）

1. **嚴重** — App 以 `fetch(no-cors)` 探測區網、相信任何回應者並送出存取金鑰。
   → 區網改為 HTTPS 自簽憑證，App 以加密位置資訊中的 SHA-256 指紋釘選；探測改由 Java 端以釘選憑證執行。
2. **高** — App 的 JS bridge 對所有載入的頁面開放。
   → WebView 導覽白名單（內建啟動頁 + 目前釘選的電腦），敏感 bridge 方法只在啟動頁有效。
3. **高** — 區網使用明文 HTTP / WS。→ 區網 HTTPS / WSS listener。
4. **高** — 只有一把固定金鑰，看不到誰在連線。
   → Session 清單、中斷連線、重設配對碼、置頂提示、連線通知。
5. **中** — WebView 對任何來源授予所有媒體權限。→ 只授予內建啟動頁。
6. **中** — 配對碼直接當 AES 金鑰與主題種子。→ 16 字元配對碼 + PBKDF2-HMAC-SHA256 20 萬次推導。
7. **中** — keystore 密碼寫死在原始碼。→ 改由環境變數 `PD_KS_PASS` 提供（必填），keystore 移出專案資料夾（`PD_KEYSTORE`）。
8. **中** — 金鑰放在網址 query（會進瀏覽紀錄與日誌）。→ 改放網址 fragment `#k=`，API 用 `X-PD-Key` header。
9. **中** — 位置資訊未經檢查就採信。
   → 驗證 `v == 2`、時間戳（不超過 30 天、不超前 1 天）、區網網址必須是 `https://<私有 IP>:<埠>`、
   通道必須是 `https://*.trycloudflare.com`、指紋為 64 位 hex。
10. **低** — 金鑰比對遇到非 ASCII 字元會丟例外（500）→ 以位元組比對，不再 500；
    設定 JSON 注入 `<script>` → 改由 `/api/config` 取得；沒有暴力破解限制 → 同一 IP 5 分鐘失敗 10 次封鎖 15 分鐘。

另外：所有回應加上 `Referrer-Policy`、`X-Content-Type-Options`、`Cache-Control: no-store`（API）與 CSP；
WebSocket 與 POST 檢查 `Origin`（防 CSWSH）；控制台與管理 API 只在 127.0.0.1。

### 發布前審查修正

- 安全：任何網站都能對 127.0.0.1 連發請求把本機控制台與手機觀看頁鎖住 15 分鐘 → 本機 listener 先拒絕跨站請求（不計失敗），帶正確金鑰不受封鎖影響。
- 安全：只能看模式下仍可讀取電腦剪貼簿 → `GET /api/clipboard` 也回 `view_only`；手機端在只能看時隱藏剪貼簿與傳檔。
- 安全：上傳檔名與裝置名稱去掉 RLO 等雙向覆寫/零寬字元（避免用 U+202E 讓 `.exe` 顯示成 `.pdf`）。
- 安全：Android 簽章金鑰不再放在專案資料夾，`build_apk.py` 沒設定 `PD_KS_PASS` 就拒絕建置（搬移步驟見 BUILDING.md §6）。
- 安全：cloudflared 簽章必須完全是「Cloudflare, Inc.」；打包時附帶的 cloudflared 也要先通過簽章驗證。
- 修正：重設配對碼的瞬間，新金鑰可能用舊配對碼發布到舊頻道。
- 修正：插拔/重排螢幕或改解析度後，畫面範圍與遙控座標錯位。
- 修正：換 Wi-Fi / DHCP 換位址後，發布的區網網址不會更新（現在每 30 秒重新偵測）。
- 修正：電腦有 VPN/TUN 網卡 (198.18.x 等) 時 App 整份位置資訊作廢、完全找不到電腦。
- 修正：一個連線結束會放開其他連線正在拖曳的滑鼠鍵；同時送來的 offer 可超過 WebRTC 上限；多個觀看者重複轉換畫面格式且卡住 asyncio。
- 修正：已在執行時再開一次 PocketDesk 不會打開控制台；改本機埠後「立即重新啟動」控制台停在「正在重新啟動」。
- 修正：關閉「連線通知」後仍會跳出收到檔案通知；cloudflared 的錯誤訊息沒有寫進日誌。
- 修正（手機網頁）：實體鍵盤 Shift 組合鍵沒有送出；短暫斷線後狀態一直顯示「連線中斷」；網路切換時卡在「連線中」；
  電腦端改了控制權/螢幕/畫質不會同步（現在每 12 秒重新讀取）；放棄重連後返回頁面會在錯誤畫面後面連線。
- 修正（電腦看手機）：沒有 H.264 硬體解碼器的電腦會無限要求關鍵影格，現在可退回軟體解碼，連續失敗會顯示錯誤。
- 修正（控制台）：重設配對時正在輪詢的請求會把頁面鎖住。
- 修正（App）：Android 11+ 鍵盤蓋住輸入框；Android 14+ 可選「單一 App」錄製導致遙控錯位；
  分享給 A 時再選 B 會顯示成分享給 B；取消後的查詢會蓋掉另一台電腦的位置資訊；從最近使用清單重開會再跳出配對確認；
  旋轉時停止分享可能留下未釋放的編碼器。
- 安裝程式：解除安裝要等使用者確認後才結束 PocketDesk；升級時清掉舊版的 `_internal`。

### 移除

- 舊的單檔原型 `screen_share.py`、`client.html`、`phone.html`、`啟動(只限區網).bat`（改用 `--lan-only` 參數或控制台的「外網連線」開關）。
- 1.x 的配對碼與設定不再使用（只沿用電腦名稱）。

---

## 1.x（原型，「遠端桌面」）

早期以單一 Python 檔案與 Android App 組成的原型，未正式發布，沒有逐版紀錄。主要功能：

- 手機瀏覽器或 App 看電腦畫面並以觸控板 / 直接點操作，可輸入中文。
- WebRTC（H.264）畫面傳輸，失敗時退回 JPEG long-poll 備援，並以 getStats 顯示連線方式徽章。
- DXGI（dxcam）擷取、失敗退回 mss，畫面疊加游標。
- Cloudflare 快速通道提供外網連線。
- 透過 ntfy.sh 發布加密的位置資訊，App 以配對碼自動找到電腦。
- Android App（不使用 Gradle，以 `build_apk.py` 直接建置）。
- 電腦看手機（MediaProjection + WebCodecs H.264），以無障礙服務讓電腦控制手機。

