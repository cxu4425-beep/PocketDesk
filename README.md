# PocketDesk 隨身桌面

用手機或瀏覽器**看、控制你的 Windows 電腦**；也能反過來，**在電腦上看、控制手機**。
不用註冊帳號、不用設定路由器，在家裡的 Wi-Fi 或外面的行動網路都能連。

> PocketDesk 和 Windows 內建的「遠端桌面連線」(RDP) 是不同的東西：它不需要 Windows 專業版、不會登出目前的使用者，
> 你在手機上看到的就是電腦螢幕上正在顯示的畫面。

版本：主機 2.5.1 ／ Android App 2.5.1（versionCode 10；需自行以 `android/build_apk.py` 建置簽章，見 [建置說明](docs/BUILDING.md)）　授權：[MIT](LICENSE)

---

## 功能

- **自動挑選最快的連線方式**：區網直連 → 網際網路 P2P → TURN 中繼 → Cloudflare 通道備援。畫面左上角的徽章會顯示目前走哪一種。
- **外網也順暢（2.1）**：WebRTC 交握走加密的 MQTT（broker.emqx.io），行動網路打不通 P2P 時由 **TURN** 中繼
  （Open Relay 免費不用信用卡，或 Cloudflare，見 [使用說明](docs/USER_GUIDE.md#設定-turn-中繼建議)）；電腦端自動使用 NVENC / QSV / AMF 硬體編碼。
- **三種操作模式**：🖱 觸控板（像筆電觸控板，支援手勢）、👆 直接點（點哪裡游標就到哪裡）、👁 觀看（只看不動）。
- **畫面放大**（2.5）：雙指張合或「🔍 放大」，最多 6 倍；觸控板模式會自動跟著游標。電腦看手機用 Ctrl+滾輪。
- **完整鍵盤**：可直接用手機輸入法打中文；「更多鍵」提供 Ctrl+C、Alt+Tab、Win 等組合鍵。
- **多螢幕切換**、**畫質切換**：省流量（720p 30fps）/ **流暢（720p 60fps，預設）** / 清晰（1080p 30fps）。
- **剪貼簿雙向**：取得電腦剪貼簿、把手機上的文字傳到電腦剪貼簿。
- **傳檔案到電腦**：存到「下載\PocketDesk」，有進度條。
- **電腦看手機**：手機從 App 分享畫面，電腦用瀏覽器看，開啟無障礙服務後還能用滑鼠控制手機（2.3：推流自動調速、丟舊畫面，延遲不再累積；無障礙服務被關掉時會提示並引導重新開啟）。
- **看得到誰在連線**：系統匣圖示、控制台的連線清單（可個別中斷）、畫面上方的「正在遠端連線」置頂提示、連線通知。
- **只能看模式**、**開機自動啟動**、Cloudflare TURN 或自訂 TURN 伺服器。

---

## 快速開始（一般使用者）

1. **安裝電腦端**：執行 `PocketDesk-2.3.0-setup.exe`，或把 `PocketDesk-2.3.0-win64.zip` 解壓縮到任意資料夾。
   - 程式沒有數位簽章，Windows 可能跳出「Windows 已保護您的電腦」，請按「其他資訊 → 仍要執行」。詳見 [疑難排解](docs/TROUBLESHOOTING.md#smartscreen-警告)。
2. **開啟 PocketDesk.exe**。第一次啟動會：
   - 跳出 Windows 防火牆提示 → 勾選「**私人網路**」並按「允許」（區網直連需要）。
   - 自動開啟瀏覽器裡的**控制台**，上面有大字的**配對碼**和 QR Code。
   - 右下角系統匣出現 PocketDesk 圖示，關掉控制台後程式仍在背景執行。
3. **手機安裝 App**：把 `PocketDesk-2.3.0.apk` 傳到 Android 手機安裝（Android 8.0 以上）。
4. **配對**：打開 App →「新增電腦」→ 掃描控制台上的 QR Code，或手動輸入 16 字元配對碼。
5. 點清單裡的電腦即可連線。之後電腦換網路、重開機都不用重新配對。
6. （建議）外網常用行動網路的話，到控制台填入 Cloudflare TURN 的 Key ID 與 API Token，按「測試」。

完整操作請看 [使用說明](docs/USER_GUIDE.md)。

> 目前只提供 Android App。用一般瀏覽器連線屬於進階用法（需要自行取得存取金鑰，且區網的自簽憑證會出現警告），
> 說明見 [使用說明](docs/USER_GUIDE.md#用瀏覽器連線進階)。

---

## 快速開始（開發者）

需求：Windows 10/11、Python 3.11 以上（開發環境使用 3.14）。

```bat
git clone <repo> screen_share
cd screen_share
python -m pip install -r requirements-dev.txt

rem 啟動（開發模式：不建系統匣、日誌輸出到終端機）
python -m pocketdesk --console

rem 跑測試（不需要螢幕、網路）
python -m pytest -q
```

也可以直接雙擊 `啟動.bat`：它會安裝 `requirements.txt` 後執行 `python -m pocketdesk`，參數會原樣轉傳。

| 參數 | 說明 |
|---|---|
| `--minimized` | 啟動時不開控制台（開機自動啟動時使用） |
| `--lan-only` | 只在區網使用，不開 Cloudflare 外網通道 |
| `--offline` | 不發布位置資訊、不開通道（測試或無網路時） |
| `--console` | 不建系統匣與提示視窗，日誌輸出到 stdout |
| `--version` | 印出版本後結束 |

| 環境變數 | 說明 |
|---|---|
| `POCKETDESK_HOME` | 改用指定資料夾存放設定、日誌、憑證（測試時避免動到正式設定） |
| `PD_ENCODER` | 強制使用某個 H.264 編碼器（`h264_nvenc`、`h264_qsv`、`h264_amf`、`libx264`），預設自動偵測 |
| `PD_KS_PASS` | 建置 APK 時的 keystore 密碼（見 [建置說明](docs/BUILDING.md)） |

程式結構、介面契約見 [docs/SPEC.md](docs/SPEC.md)；打包 exe / APK 見 [docs/BUILDING.md](docs/BUILDING.md)。

---

## 安全模型摘要

| 項目 | 做法 |
|---|---|
| 配對 | 16 字元配對碼（約 80 位元熵），經 PBKDF2-HMAC-SHA256 20 萬次推導出主題名稱與 AES-256-GCM 金鑰。配對碼本身從不送出。 |
| 找到電腦 | 電腦把「位置資訊」（區網網址、通道網址、存取金鑰、憑證指紋、TURN 臨時憑證）加密後發布到 MQTT（broker.emqx.io，retained）與 ntfy.sh（備援）；只有知道配對碼的 App 解得開。App 會檢查版本、時間戳與網址格式，不合格一律丟棄。 |
| 交握 | 經 MQTT 的 WebRTC offer/answer 以同一把金鑰、不同 AAD 加密，含時間戳與隨機 id（60 秒外或重複一律拒絕）並限速。broker 只看得到主題雜湊與密文。 |
| 區網連線 | HTTPS（自簽 EC P-256 憑證）。App 以位置資訊裡的 SHA-256 指紋**釘選**驗證，指紋不符就拒絕連線並顯示「憑證不符」。 |
| 外網連線 | WebRTC P2P，打不通時經 Cloudflare TURN 中繼（只轉送 DTLS 加密的封包）；最後才退回 Cloudflare 快速通道（https）。WebRTC 畫面與控制一律 DTLS 端到端加密。TURN 的 API Token 只存在電腦上，送給用戶端的只有 24 小時臨時憑證。 |
| 存取金鑰 | 網頁放在網址 fragment（`#k=`，不會送到伺服器）、API 走 `X-PD-Key` header。唯一例外是 WebSocket（瀏覽器無法自訂 WebSocket 的 header）：金鑰放在 `?key=`，經外網通道時 Cloudflare 看得到這段網址；電腦端不記錄存取日誌，日誌中的 `key=` 一律遮罩。 |
| 暴力破解 | 同一 IP 5 分鐘內失敗 10 次 → 封鎖 15 分鐘。本機控制台拒絕跨站請求（不計失敗），帶正確金鑰時不受封鎖影響。 |
| 控制台 | 只綁 `127.0.0.1`，永遠不會經由區網或外網暴露。 |
| 可見性 | 連線清單、個別中斷、置頂提示、連線通知；「重設配對碼」會立即踢掉所有連線並讓舊手機失效。 |
| App | WebView 只允許 App 內建頁面與目前釘選的電腦；解密、分享等敏感功能只在內建啟動頁有效；相機/麥克風權限只給內建頁。 |
| 隱私 | 沒有帳號、沒有遙測、沒有分析。詳見 [隱私說明](docs/PRIVACY.md)。 |

**請把配對碼當密碼保管**：知道配對碼的人就能找到並控制你的電腦。懷疑外洩時，到控制台按「重設配對碼」。

---

## 文件

- [使用說明](docs/USER_GUIDE.md)：配對、手勢、鍵盤、剪貼簿、傳檔、電腦看手機、控制台設定
- [疑難排解](docs/TROUBLESHOOTING.md)：防火牆、行動網路、TURN、MQTT、憑證不符、埠被佔用、SmartScreen…
- [隱私說明](docs/PRIVACY.md)：哪些資料會經過第三方（ntfy.sh、broker.emqx.io、Cloudflare）
- [通訊協定](docs/PROTOCOL.md)：HTTP API、MQTT 主題與交握、資料通道 RPC、WebSocket 訊息、位置資訊格式
- [建置說明](docs/BUILDING.md)：打包 exe 與 APK、keystore 保管
- [更新紀錄](CHANGELOG.md)

## 授權

[MIT License](LICENSE) © 2026 PocketDesk contributors
