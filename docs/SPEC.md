# PocketDesk 隨身桌面 — v2.x 技術規格 (實作契約)

本文件是 v2.0 重構與 v2.1 / v2.2 / v2.3 增補的**唯一契約**（v2.1 的增補集中在 §14、v2.2 在 §15、v2.3 在 §16，前面各節已同步更新）。各模組由不同人/agent 平行實作，所有介面以本文件為準。
如需偏離，必須同步更新本文件。

產品名稱：**PocketDesk 隨身桌面**（避免與 Windows 內建「遠端桌面連線」混淆）。
版本：主機 `2.3.0`；Android `versionName 2.3.0 / versionCode 5`（套件名稱維持 `com.cxu.screenshare` 以便覆蓋安裝）。
v2.1 的 Android 原始碼已更新，但**未重新建置/簽章 APK**；2.0.0 App 仍可連 2.1 / 2.2 主機（ntfy 備援 + HTTP 流程）。
v2.2 只改主機與電腦端網頁，**APK 不變**。
v2.3 主機與 App 都有更新（電腦看手機低延遲、無障礙服務偵測與小米引導，§16）；APK 由使用者以 `android/build_apk.py` 自行建置簽章。
UI 語言：繁體中文（字串集中，方便日後翻譯）。

---

## 1. 專案結構

```
screen_share/                     (repo 根目錄)
├─ pocketdesk/                    Python 主機端套件
│  ├─ __init__.py                 __version__ = "2.3.0", APP_NAME = "PocketDesk", APP_TITLE = "PocketDesk 隨身桌面"
│  ├─ __main__.py                 from .app import main; main()
│  ├─ app.py                      進入點：參數、單一執行個體、logging、啟動 Host + 托盤 + 提示視窗
│  ├─ host.py                     Host：組裝並擁有所有元件的生命週期 (見 §4)
│  ├─ paths.py                    資料夾/資源路徑
│  ├─ config.py                   Settings + ConfigStore
│  ├─ logsetup.py                 檔案日誌
│  ├─ security.py                 RateLimiter、金鑰比對、client_ip、Origin 檢查
│  ├─ tls.py                      自簽憑證 + 指紋
│  ├─ pairing.py                  配對碼、金鑰推導、加解密 (位置 / 交握信封)、Publisher(MQTT 為主、ntfy 備援)
│  ├─ mqtt.py                     (v2.1) paho-mqtt 連 broker.emqx.io：retained 位置發布、WebRTC 交握 (§14.2)
│  ├─ turn.py                     (v2.1) CloudflareTurn：取得/快取 Cloudflare TURN 臨時憑證 (§14.4)
│  ├─ tunnel.py                   cloudflared 尋找/下載、Tunnel 執行緒
│  ├─ capture.py                  螢幕列表、FrameGrabber
│  ├─ winput.py                   Controller (Win32 輸入)、剪貼簿
│  ├─ webrtc.py                   ScreenTrack、位元率預設、建立 answer、ICE 清單、aiortc 編碼器替換 (§14.5)
│  ├─ h264.py                     (v2.2) 與 aiortc 無關的 H.264 編碼：編碼器偵測/參數/退回、StreamEncoder (§15.1)
│  ├─ phone_relay.py              手機畫面轉送 (電腦看手機)
│  ├─ server.py                   aiohttp 路由 (remote app / local app)、Session 管理
│  ├─ tray.py                     系統匣圖示 (pystray)
│  ├─ overlay.py                  「正在被遠端連線」置頂提示 (tkinter)
│  ├─ autostart.py                開機自動啟動 (HKCU Run)
│  ├─ singleinstance.py           具名 mutex
│  └─ web/                        靜態網頁
│     ├─ client.html              手機/瀏覽器看電腦 (遠端頁)
│     ├─ phone.html               電腦看手機 (本機頁)
│     ├─ admin.html               主機控制台 (本機頁)
│     └─ icon.svg                 共用圖示
├─ android/                       Android App (無 Gradle，build_apk.py 編譯)；v2.1 新增 assets/remote.html、assets/mqtt-lite.js
├─ packaging/                     build_exe.py、pocketdesk.spec、installer.iss、make_icon.py
├─ tests/                         pytest
├─ docs/                          SPEC.md(本文件)、USER_GUIDE.md、TROUBLESHOOTING.md、PRIVACY.md、PROTOCOL.md、BUILDING.md
├─ README.md  LICENSE(MIT)  CHANGELOG.md  pyproject.toml  requirements.txt  requirements-dev.txt  .gitignore
└─ 啟動.bat                        開發用：python -m pocketdesk
```

舊檔 `screen_share.py`、`client.html`、`phone.html`、`啟動(只限區網).bat`、`config.json`、`遠端桌面.apk` 已在整合時刪除
（`config.json` 的 `device_name` 以外無需遷移：v2 配對機制不相容 v1，第一次啟動產生新配對碼）。

---

## 2. 網路架構

主機同時開三個 listener，**共用同一個 `Server` 物件的狀態**：

| 名稱 | 位址 | 協定 | 用途 | 路由 |
|---|---|---|---|---|
| local | `127.0.0.1:{local_port=8000}` | HTTP | 控制台、電腦看手機頁 | 全部 (remote + local-only) |
| tunnel | `127.0.0.1:{local_port+1=8001}` | HTTP | cloudflared 的 origin | 只有 remote 路由 |
| lan | `0.0.0.0:{lan_port=8443}` | **HTTPS (自簽)** | 區網連線 | 只有 remote 路由 |

- 控制台/管理 API **永遠不會**經由區網或外網通道暴露。
- 區網 TLS 憑證為自簽；App 以「位置資訊」裡的 SHA-256 指紋 **釘選 (pin)** 驗證，不靠 CA。
- 埠被佔用時：local 依序嘗試 8000..8009（tunnel = local+1 一併位移），lan 依序 8443..8452。實際埠寫入狀態與位置資訊。
- 外網：`cloudflared tunnel --url http://127.0.0.1:{tunnel_port}` 快速通道，網址每次啟動不同，經由加密位置資訊告知 App。
- WebRTC 媒體一律 DTLS 加密；ICE 會自動選區網直連 / 網際網路 P2P / TURN（v2.1：Cloudflare Realtime TURN 或手動 TURN）。
- v2.1：位置資訊另以 MQTT retained 訊息發布；App 可經 MQTT 交握 WebRTC，完全不經 Cloudflare 通道（§14）。
  cloudflared 改帶 `--protocol http2`。

### 2.1 驗證

- 存取金鑰 `access_key`（`secrets.token_urlsafe(32)`）。
- **網頁本身 (HTML) 公開、不含任何秘密**；金鑰放在網址 **fragment**：`https://host/#k=<access_key>`（fragment 不會送到伺服器、不進 Referer/日誌）。
  頁面載入後讀取 `location.hash`，存入 `sessionStorage['pd_key']`，並 `history.replaceState` 移除 fragment。
- 所有 `/api/*` HTTP 請求帶 header `X-PD-Key: <key>`；WebSocket 無法帶 header，使用 query `?key=`。
- 驗證失敗回 `401 {"error":"unauthorized"}`；同一 IP 5 分鐘內失敗 10 次 → 封鎖 15 分鐘，期間回 `429`。
- 經由通道的請求以 `CF-Connecting-IP` 為 client IP（只在 listener 為 tunnel 時採信）。
- WebSocket 與 POST：若有 `Origin` header，其 host 必須等於請求的 `Host`，否則 403（防 CSWSH）。無 Origin（原生 App）允許。
- 所有回應加 `Referrer-Policy: no-referrer`、`X-Content-Type-Options: nosniff`、`Cache-Control: no-store`（API）。
  HTML 加 `Content-Security-Policy: default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self' ws: wss: https://ntfy.sh; frame-ancestors 'none'`。

---

## 3. 設定與資料夾

### paths.py
```python
def home() -> Path            # 環境變數 POCKETDESK_HOME 優先 (測試用)，否則 %APPDATA%\PocketDesk；自動建立
def config_path() -> Path     # home()/config.json
def log_dir() -> Path         # home()/logs
def cert_dir() -> Path        # home()/certs
def bin_dir() -> Path         # %LOCALAPPDATA%\PocketDesk\bin (或 home()/bin 若設了 POCKETDESK_HOME)
def downloads_dir() -> Path   # ~/Downloads/PocketDesk
def resource_path(*parts) -> Path  # PyInstaller 打包時用 sys._MEIPASS/pocketdesk/...，否則套件目錄
```

### config.py
```python
QUALITY_PRESETS = {   # v2.1：鍵值不變、內容改變
    "smooth":   {"max_width": 1280, "max_height": 720,  "fps": 30, "bitrate": 2_500_000, "max_bitrate": 4_000_000,  "jpeg": 50, "label": "省流量"},
    "balanced": {"max_width": 1280, "max_height": 720,  "fps": 60, "bitrate": 6_000_000, "max_bitrate": 10_000_000, "jpeg": 60, "label": "流暢"},
    "sharp":    {"max_width": 1920, "max_height": 1080, "fps": 30, "bitrate": 8_000_000, "max_bitrate": 12_000_000, "jpeg": 70, "label": "清晰"},
}

@dataclass
class Settings:
    pair_code: str = ""          # "XXXX-XXXX-XXXX-XXXX"
    access_key: str = ""
    device_name: str = ""        # 預設 socket.gethostname()
    local_port: int = 8000
    lan_port: int = 8443
    internet: bool = True        # 開外網通道
    allow_control: bool = True   # False = 只能看
    monitor: int = 1             # mss 螢幕編號，1 = 主螢幕
    quality: str = "balanced"
    fps: int = 0                 # v2.1：0 = 跟隨畫質的 fps，1..60 = 覆寫
    show_indicator: bool = True  # 有人連線時顯示置頂提示
    notify_on_connect: bool = True
    autostart: bool = False
    turn_url: str = ""
    turn_user: str = ""
    turn_pass: str = ""
    cf_turn_key_id: str = ""     # v2.1：Cloudflare TURN Key ID (≤128，[A-Za-z0-9]*)
    cf_turn_token: str = ""      # v2.1：Cloudflare TURN API Token (≤512，秘密：不進 status/日誌/API 回應)
    metered_app: str = ""        # v2.1.1：Open Relay (Metered) App 名稱 (≤63，^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$，轉小寫)
    metered_key: str = ""        # v2.1.1：Metered API Key (≤256，[A-Za-z0-9_-]*，秘密)
    cfg_v: int = 2               # v2.1：設定版本；load() 時 cfg_v<2 → quality="balanced", fps=0, cfg_v=2 並存檔

class ConfigStore:
    def __init__(self, path: Path | None = None)
    def load(self) -> Settings          # 檔案不存在/壞掉 → 預設值；缺 pair_code/access_key/device_name 就產生並存檔
    @property
    def settings(self) -> Settings      # 目前設定 (copy)
    def update(self, **changes) -> Settings   # 驗證 (未知鍵 → ValueError；quality 不在預設 → ValueError；port 1024..65535)，存檔，通知訂閱者
    def reset_pairing(self) -> Settings # 新配對碼 + 新 access_key，存檔，通知
    def subscribe(self, cb: Callable[[Settings, set[str]], None])  # cb(新設定, 變更的鍵)
```
寫檔要原子化（寫 .tmp 再 os.replace），執行緒安全（Lock）。
v2.1：`fps` 驗證範圍 0..60；有效 fps = `settings.fps or QUALITY_PRESETS[quality]["fps"]`。

---

## 4. Host (host.py) — 組裝與生命週期

```python
class Host:
    def __init__(self, store: ConfigStore, *, offline: bool = False, lan_only: bool | None = None)
        # offline=True: 不發布 ntfy、不開通道 (測試/無網路)；lan_only 覆寫 settings.internet
    def start(self) -> None          # 在背景執行緒啟動 asyncio loop：grabber、server 三個 listener、publisher、tunnel；阻塞到 listener 就緒
    def stop(self) -> None           # 關閉一切 (可重入)
    def status(self) -> dict         # 見 §6 /api/admin/status 的 JSON
    def admin_url(self) -> str       # f"http://127.0.0.1:{local_port}/admin#k={access_key}"
    def phone_viewer_url(self) -> str
    def kick(self, session_id: str | None) -> None   # None = 全部
    def reset_pairing(self) -> None
    on_sessions_changed: Callable[[list[dict]], None] | None   # 給托盤/提示視窗；在 asyncio 執行緒呼叫，接收端自行轉執行緒
    on_event: Callable[[str, str], None] | None                # (title, message) 給托盤通知：裝置連線、檔案收到、手機開始分享…
```
Host 持有：`ConfigStore`、`FrameGrabber`、`Controller`、`Server`、`PhoneRelay`、`Publisher`、`Tunnel`、TLS 憑證。
訂閱 ConfigStore：`monitor`/`quality`/`fps` 即時套用（含編碼器 framerate）；v2.1 `cf_turn_*`/`metered_*` 變更且使用中的供應商或金鑰改變 → 重建 TURN (Cloudflare 優先，其次 Open Relay)、重新發布位置；`allow_control` 即時；`internet` 開/關通道；`autostart` 呼叫 autostart.set_enabled；
`local_port`/`lan_port` 需重啟（status 裡 `restart_required: true`）。

---

## 5. 模組介面

### security.py
```python
class RateLimiter:
    def __init__(self, max_failures=10, window=300.0, block=900.0, clock=time.monotonic)
    def is_blocked(self, ip: str) -> bool
    def fail(self, ip: str) -> None
    def success(self, ip: str) -> None
def check_key(provided: str | None, expected: str) -> bool      # hmac.compare_digest；None/空 → False
def client_ip(request, trust_cf: bool) -> str
def origin_ok(request) -> bool                                   # 無 Origin → True；Origin host == Host → True
```

### tls.py
```python
def ensure_cert(directory: Path, hosts: list[str]) -> tuple[Path, Path, str]
    # EC P-256 自簽，CN="PocketDesk"，SAN = hosts(IP/DNS) + 127.0.0.1 + localhost，有效 10 年
    # 已存在且未過期 → 沿用 (指紋不變，App 不需重新配對)；回傳 (cert, key, fingerprint_hex)
def fingerprint(cert_path: Path) -> str     # DER 的 SHA-256，小寫 hex 無冒號
def server_context(cert: Path, key: Path) -> ssl.SSLContext
```

### pairing.py
```python
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
def new_code() -> str                      # 16 字元，分 4 組："ABCD-EFGH-JKLM-NPQR"
def normalize(code: str) -> str            # 大寫、去掉非英數
def is_valid(code: str) -> bool            # normalize 後 16 字且都在 ALPHABET
def derive(code: str) -> tuple[str, bytes]
    # dk = PBKDF2-HMAC-SHA256(normalize(code), salt=b"PocketDesk/pair/v2", iterations=200_000, dklen=48)
    # topic = "pd-" + dk[:16].hex()     key = dk[16:48]    (結果快取)
AAD = b"PocketDesk/v2"
def encrypt(key: bytes, obj: dict) -> str  # base64(nonce12 || AESGCM(key).encrypt(nonce, json, AAD))
def decrypt(key: bytes, s: str) -> dict
# v2.1：MQTT 交握信封，同一把 key、AAD = b"PocketDesk/v2/sig"
def sig_encrypt(key: bytes, obj: dict) -> str
def sig_decrypt(key: bytes, s: str) -> dict
def pair_uri(code: str, name: str) -> str  # "pocketdesk://pair?c=<code>&n=<urlencoded name>"
NTFY = "https://ntfy.sh"
class Publisher(threading.Thread):
    def __init__(self, code: str, get_info: Callable[[], dict], enabled: bool = True)
    def notify(self) -> None       # 位置有變，盡快重發
    def set_code(self, code) -> None
    def stop(self) -> None
    # 迴圈：POST f"{NTFY}/{topic}"，body = encrypt(key, {**get_info(), "v": 2, "ts": int(time.time())})
    # 成功後等 notify 或 6 小時；失敗退避 5,10,30,60 秒重試；enabled=False 時什麼都不送
    # v2.1：同時以 MQTT retained (QoS1) 發布到 "pocketdesk/v2/"+topic+"/loc" (為主)，ntfy 為備援；
    #       TURN 臨時憑證更新時也重發；4096 位元組限制只套用在 ntfy 副本 (太大就拿掉 "ice")
```
**位置資訊 (payload v2)**：
```json
{"v":2, "name":"DESKTOP-ABC", "lan":["https://192.168.0.5:8443"], "tunnel":"https://xxx.trycloudflare.com",
 "key":"<access_key>", "fp":"<cert sha256 hex>", "ts":1760000000}
```
`lan`/`tunnel` 是不含金鑰的 base URL；`tunnel` 可為 null。
v2.1 選用欄位 `"ice"`：≤4 項 `{"urls":[≤8 個，各以 stun:/turn:/turns: 開頭、≤512 字], "username"?: str≤512, "credential"?: str≤512}`，
`pairing.validate_payload` 與 Java `validatePayload` 都要驗證並放行。

### tunnel.py
```python
DOWNLOAD_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
def find_cloudflared() -> str | None     # PATH、Program Files(x86)/Program Files、bin_dir()
def download_cloudflared(dest_dir: Path, progress=None) -> Path   # 下載到 .part 再改名
class Tunnel(threading.Thread):
    def __init__(self, port: int, on_url: Callable[[str | None], None], on_state: Callable[[str], None] | None = None)
    state: str   # "starting" | "downloading" | "connected" | "reconnecting" | "error:<msg>" | "stopped"
    url: str | None
    def stop(self) -> None
    # 找不到 cloudflared → 自動下載；行程結束 → on_url(None)，10 秒後重開；CREATE_NO_WINDOW
    # v2.1：命令列加 "--protocol", "http2"
```

### capture.py
```python
def list_monitors() -> list[dict]   # [{"index":1,"left":0,"top":0,"width":2560,"height":1440,"primary":True}, ...]
class FrameGrabber(threading.Thread):
    def __init__(self, monitor: int = 1, fps: int = 30, max_width: int = 1600)
    frame: np.ndarray | None     # BGR uint8，寬高皆偶數，已畫上游標
    frame_id: int
    monitor: dict                # 目前螢幕的 dict (同 list_monitors 項目)
    on_new_frame: Callable[[], None] | None   # 由 grabber 執行緒呼叫
    def demand(self) -> None     # 標記有人在看；5 秒無 demand 自動暫停擷取
    def set_monitor(self, index: int) -> None
    def set_fps(self, fps: int) -> None
    def set_max_width(self, w: int) -> None
    # v2.1：縮放改 cv2.INTER_LINEAR，同時遵守畫質的 max_width 與 max_height (等比縮小、不放大)
    def jpeg(self, quality: int, width: int) -> tuple[int, bytes | None]
    def stop(self) -> None
```
DXGI (dxcam) 優先、失敗退回 mss；切換螢幕時重建來源。

### winput.py
```python
class Controller:
    def __init__(self, get_monitor: Callable[[], dict])
    enabled: bool                    # False 時 handle() 忽略控制類事件
    def handle(self, ev: dict) -> None   # 驗證型別/範圍；未知事件忽略；不丟例外
    def release_all(self) -> None    # 放開所有按住的滑鼠鍵/修飾鍵 (斷線時呼叫)
def get_clipboard_text() -> str
def set_clipboard_text(text: str) -> None
```
**輸入事件** (資料通道與 `/api/input` 共用，JSON 陣列)：

| t | 欄位 | 說明 |
|---|---|---|
| `move` | x,y (0..1) | 絕對移動 (相對目前螢幕) |
| `rel` | dx,dy (參考像素，host 乘以 螢幕寬/1600) | 觸控板相對移動 |
| `down` / `up` | b (0 左,1 中,2 右)，可選 x,y | 按下/放開 |
| `click` / `dblclick` / `rclick` | 可選 x,y | |
| `scroll` | dy (正=往上)，可選 dx | 120 = 一格 |
| `text` | text (≤500 字) | Unicode 輸入 |
| `keys` | keys: 名稱陣列 (≤5) | 組合鍵，例 `["Ctrl","c"]`；名稱見 VK 表 (Enter, Backspace, Tab, Escape, Delete, Arrow*, Home, End, PageUp, PageDown, Win, Ctrl, Alt, Shift, F1..F12, 單一字元) |
| `ping` | ts | 主機原樣回 `{"t":"pong","ts":..}` |
| `info` | mode, device | 客戶端回報連線方式/裝置名稱 |

使用 `SendInput`（不用已棄用的 mouse_event/keybd_event），結構大小需符合 64 位元 (`sizeof(INPUT)==40`)。

### webrtc.py
```python
STUN_SERVERS = ["stun:stun.l.google.com:19302", "stun:stun.cloudflare.com:3478"]
def apply_quality(preset: dict) -> None      # 設 aiortc h264/vpx DEFAULT/MAX_BITRATE
class ScreenTrack(MediaStreamTrack):          # kind="video"；從 grabber.frame 取影格，依 fps 送出；落後 >0.5s 重新對時
    def __init__(self, grabber, fps_getter: Callable[[], int])
def ice_servers(settings, extra=None) -> list[dict]   # STUN + 手動 turn_* + extra (Cloudflare TURN)；格式 [{"urls":[...], "username":..., "credential":...}]
async def answer(offer: dict, track: MediaStreamTrack, ice: list[dict]) -> tuple[RTCPeerConnection, dict]
def install_encoder() -> None                 # v2.1：主機啟動時呼叫一次，偵測並替換 aiortc 的 H.264 編碼器 (§14.5)
def tune_ice(timeout=3) -> None              # v2.1：主機啟動時呼叫；aioice 收集候選位址逾時 5→3 秒 (虛擬網卡不再拖慢交握)
def encoder_name() -> str                     # v2.1：目前使用的編碼器，例 "h264_nvenc"
```
v2.2：編碼器偵測與參數（`_encoder_options` / `_open_codec` / `_probe` / `_fallback`、NVENC→QSV→AMF→libx264 選擇）移到 `h264.py`，
`webrtc.py` 改為 import；`FastH264Encoder` 行為不變。`webrtc._to_i420(grabber, fid, img)`（I420 快取，多觀看者共用一次轉換）也供串流使用。

### phone_relay.py
```python
class PhoneRelay:
    def __init__(self, on_change: Callable[[dict], None] | None = None, *, queue_max: int = QUEUE_MAX)   # on_change(phone_info)；v2.3 QUEUE_MAX = 5
    info: dict                       # {"online":bool,"via":str,"name":..,"w","h","vw","vh","control":bool}
    viewer_count: int
    async def handle_phone(self, ws, via: str) -> None
    async def handle_viewer(self, ws) -> None
    async def close_all(self) -> None
```
二進位影格格式：`[flags 1B (bit0=關鍵影格)][pts 8B big-endian µs][H.264 Annex-B]`。
文字訊息見 §7。

### server.py
```python
class Server:
    def __init__(self, *, store: ConfigStore, grabber, controller, relay: PhoneRelay,
                 get_status: Callable[[], dict], on_sessions_changed=None, on_event=None,
                 admin_actions: dict[str, Callable] | None = None)
    def remote_app(self) -> web.Application     # 給 lan / tunnel listener
    def local_app(self) -> web.Application      # 給 local listener (remote 路由 + 本機限定路由)
    sessions: dict[str, Session]                # 目前連線
    async def kick(self, session_id: str | None) -> None
    async def close(self) -> None
```
`Session`：`id, kind ("webrtc"|"stream"|"fallback"), device, ip, route, since(epoch), pc|None`；v2.2 另有 `note`（WebRTC 失敗原因，§15.3）。
fallback 客戶端以 header `X-PD-Session` 識別；20 秒沒有請求視為離線。被踢掉的 session id 之後的請求回 `403 {"error":"kicked"}`。
`handle()` 前若 `allow_control` 為 False，控制類事件忽略 (ping/info 照常)。
WebRTC 連線斷開或 session 被移除時呼叫 `controller.release_all()`。

---

## 6. HTTP API

公開（不需金鑰）：
| 方法 路徑 | 說明 |
|---|---|
| `GET /` | client.html |
| `GET /static/<file>` | `web/` 內的靜態檔 (白名單：icon.svg) |
| `GET /ping` | `{"app":"PocketDesk","version":"2.3.0","name":<device_name>}`，`Access-Control-Allow-Origin: *` |

remote 路由（需金鑰；三個 listener 都有）：
| 方法 路徑 | 請求 | 回應 |
|---|---|---|
| `GET /api/config` | | `{"name","version","control":bool,"monitors":[...],"monitor":int,"quality":str,"qualities":{key:label},"iceServers":[...]}` |
| `POST /api/offer` | `{"sdp","type","device"}` | `{"sdp","type","session":id}`（v2.1：內部改呼叫 `Server.handle_offer`） |
| `GET /api/frame?last=&w=&q=` | header X-PD-Session | `image/jpeg`，header `X-Frame-Id`；10 秒無新畫面 → 204 |
| `POST /api/input` | 事件陣列 | 204 |
| `GET /api/clipboard` | | `{"text": "..."}` |
| `POST /api/clipboard` | `{"text"}` (≤1MB) | 204 |
| `POST /api/upload` | multipart，欄位 `file` (≤2GB，串流寫入) | `{"saved":"檔名"}`，存到 downloads_dir()，檔名清理+重名加 (1)(2) |
| `POST /api/monitor` | `{"index"}` | 204 |
| `POST /api/quality` | `{"preset"}` | 204 |
| `GET /api/phone/ws?role=phone&key=` | WebSocket | 手機推送畫面 (§7) |
| `GET /api/stream/ws?key=&sid=` | WebSocket | v2.2：H.264 視訊串流 + 輸入事件 (§15.2) |

local 限定路由（只在 local listener，且需金鑰）：
| 方法 路徑 | 說明 |
|---|---|
| `GET /admin` | admin.html (公開 HTML，金鑰在 fragment) |
| `GET /phone` | phone.html |
| `GET /api/phone/ws?role=viewer&key=` | 電腦端觀看手機 |
| `GET /api/admin/status` | 見下 |
| `GET /api/admin/qr.png` | 配對 QR Code (內容 = `pair_uri`) |
| `POST /api/admin/settings` | 部分設定 → `ConfigStore.update`；回傳新 status |
| `POST /api/admin/reset-pairing` | 新配對碼+金鑰；踢掉所有連線 |
| `POST /api/admin/kick` | `{"id": str|null}` |
| `POST /api/admin/action` | `{"name": "open_logs"|"open_downloads"|"create_shortcut"|"restart"|"quit"}` |
| `POST /api/admin/turn-test` | v2.1：用目前使用中的 TURN 供應商 (Cloudflare / Open Relay) 實際取一次憑證 → `{"ok":bool,"error"?:str,"servers":int}` |

`/api/admin/status`：
```json
{"version":"2.3.0","name":"DESKTOP-ABC","pair_code":"ABCD-EFGH-JKLM-NPQR",
 "lan_urls":["https://192.168.0.5:8443"],"tunnel":{"state":"connected","url":"https://..."},
 "fingerprint":"ab12...","publish":{"ok":true,"last":1760000000},
 "turn":{"configured":true,"ok":true,"error":null,"expires":1760086400,"provider":"cloudflare","saved":{"cloudflare":true,"metered":false}},
 "sessions":[{"id":"...","kind":"webrtc","device":"Pixel 8","ip":"192.168.0.9","route":"區網 P2P 直連","since":1760000000,"note":""}],
 "phone":{"online":false},"monitors":[...],"settings":{...除了 access_key/turn_pass/cf_turn_token/metered_key 以外全部...},
 "restart_required":false,"cloudflared":"C:\\...\\cloudflared.exe" | null}
```

---

## 7. 電腦看手機 WebSocket 訊息

手機 → 主機：二進位影格；文字 `{"t":"info","name","w","h","vw","vh","control":bool}`（啟動、旋轉、每 3 秒）。
主機 → 手機：`{"t":"via","via"}`、`{"t":"viewers","n"}`、`{"t":"key"}`（要求關鍵影格），以及觀看端轉來的控制：
`{"t":"gesture","pts":[[x,y,ms],...]}`、`{"t":"scroll","x","y","dy"}`、`{"t":"global","action":"back|home|recents|notifications"}`、`{"t":"text","text"}`、`{"t":"keypress","k":"Backspace|Enter"}`。
觀看端 → 主機：上述控制 + `{"t":"key"}`。主機 → 觀看端：`{"t":"phone", ...info}`、二進位影格。
手機第一次連線且沒有觀看者時，主機自動以預設瀏覽器開 `phone_viewer_url()`。

---

## 8. 桌面殼層

- **app.py** `main(argv=None)`：參數 `--minimized`(不開控制台)、`--lan-only`、`--offline`、`--console`(不建托盤/提示，log 到 stdout，給開發/測試)、`--version`。
  流程：單一執行個體 (`Local\PocketDeskHost` mutex；已在執行 → 用瀏覽器開既有的控制台後結束) → logging → ConfigStore → Host.start() → 托盤 → 第一次執行或沒加 `--minimized` 時開控制台 → tkinter 主迴圈 (overlay) 在主執行緒。
  未捕捉例外寫入日誌並以 MessageBox 告知。
- **tray.py** `Tray(host, on_quit)`：圖示 + 選單：開啟控制台 / 複製配對碼 / 看手機畫面 / 允許遠端控制 (勾選) / 中斷所有連線 / 開機自動啟動 (勾選) / 結束。`notify(title, msg)` 顯示氣泡通知。
- **overlay.py** `Overlay(root)`：`show(sessions)` / `hide()`；畫面上方中央小型置頂視窗：「🔴 {裝置} 正在遠端連線　[中斷連線]」；可拖曳；只在 `show_indicator` 時顯示。執行緒安全 (`root.after`)。
- **autostart.py** `is_enabled() -> bool`、`set_enabled(on: bool)`：`HKCU\Software\Microsoft\Windows\CurrentVersion\Run\PocketDesk` = `"<exe>" --minimized`（非打包時用 `pythonw -m pocketdesk --minimized`）。
- **singleinstance.py** `acquire(name) -> bool`。

---

## 9. 網頁

共通：深色系、手機優先、繁中；從 `location.hash` 取 `k`（見 §2.1）；所有 fetch 帶 `X-PD-Key`。

- **client.html**（遠端頁）：v2.1 徽章顯示「實際解析度 · fps · Mbps · 編碼器」（編碼器來自資料通道 `{"t":"enc"}`）。
  v2.2 連線順序：WebRTC → H.264 WebSocket 串流（`'VideoDecoder' in window` 時）→ JPEG 備援（§15.4）。保留 v1 所有功能（WebRTC→fallback、連線方式徽章、觸控板/直接點/觀看、靈敏度、鍵盤含中文、更多鍵、全螢幕、手勢說明），新增：
  螢幕切換（`/api/config` 的 monitors >1 時）、畫質切換、剪貼簿面板（取得電腦剪貼簿 / 傳文字到電腦）、傳檔案到電腦（進度條）、被踢出/金鑰錯誤的明確畫面、`touchcancel` 處理、斷線自動重連（指數退避）。
  在 App 內 (`window.Android`) 顯示「📱 分享手機」，並在連不上時呼叫 `Android.relaunch()`。
- **phone.html**（本機頁）：同 v1，改用 `/api/phone/ws`、金鑰取自 fragment。v2.3：`DECODE_QUEUE_MAX = 3`、canvas `{desynchronized:true, alpha:false}`（§16.2）。
- **admin.html**（本機控制台）：狀態總覽（區網/外網/發布狀態、指紋）、配對碼大字 + QR 圖 (`/api/admin/qr.png`) + 複製、連線中的裝置列表 + 中斷、設定表單（允許控制、外網、螢幕、畫質、FPS(0=跟隨畫質)、提示視窗、通知、開機啟動、TURN；v2.1 加 Cloudflare TURN Key ID/Token、「測試」按鈕與狀態）、重設配對碼（確認對話框）、開啟日誌/下載資料夾、建立桌面捷徑、看手機畫面、結束程式。每 2 秒輪詢 status。

---

## 10. Android App

- minSdk **26**（PBKDF2WithHmacSHA256），targetSdk 35，versionCode 5 / versionName 2.3.0（v2.0 為 3 / 2.0.0，v2.1 為 4 / 2.1.0），App 名稱「PocketDesk 隨身桌面」。
- launcher.html：
  - **多台電腦**：清單（名稱、上次連線方式），新增（輸入配對碼 / 掃描 QR 若支援 BarcodeDetector / 由 `pocketdesk://pair` 連結開啟）、重新命名、刪除。存在 localStorage `pd_pcs = [{id, name, code}]`。
  - 尋找：`Android.derive(code)` → `{topic}`；fetch `https://ntfy.sh/{topic}/json?poll=1&since=all`；從最新往回 `Android.decrypt(code, msg)`；
    先同時 probe 所有 `lan`（`GET {lan}/ping`，由 Java 端以釘選憑證執行：`Android.probe(url, fp, timeoutMs)` 回傳 boolean，非同步以 callback 實作：`Android.probeAsync(id, url, fp, ms)` → `window.onProbe(id, ok)`），失敗再 probe `tunnel`。
  - 連線前呼叫 `Android.setPin(origin, fp)`，再 `location.href = base + "/#k=" + key`。
  - 設定頁：預設觸控模式、靈敏度、保持螢幕常亮。
  - 分享手機：同 v1，WebSocket URL `wss://.../api/phone/ws?role=phone&key=`，`Android.startShare(wsUrl, fp)`（fp 為空表示走通道，不需釘選）。
- MainActivity：
  - `shouldOverrideUrlLoading`：只允許 `file:///android_asset/` 與目前釘選的 origin；其他用外部瀏覽器開。
  - `onReceivedSslError`：憑證 SHA-256 等於釘選指紋 → `handler.proceed()`，否則 `cancel()` 並回到 launcher 顯示「憑證不符」。
  - JS bridge 敏感方法 (`decrypt`/`derive`/`startShare`/`setPin`/`probeAsync`) 只在目前頁面是 launcher 時有效（以 `onPageStarted` 記錄的 URL 判斷，volatile 欄位）。
  - 處理 `pocketdesk://pair?c=...&n=...` intent（manifest intent-filter，singleTask → `onNewIntent`）→ launcher `?pair=<code>&name=<n>`。
  - Android 13+ 返回鍵用 `OnBackInvokedCallback`，以下用 `onBackPressed`。
  - targetSdk 35 edge-to-edge：維持沉浸式全螢幕。
- WsClient：wss 時若有 fp 用自訂 TrustManager 釘選；無 fp 用系統 CA + hostname 驗證。
- ShareService / ControlService：沿用 v1，修正審查發現的問題；v2.3 推流擁塞控制與無障礙偵測見 §16。
- build_apk.py：versionCode/Name 從參數或常數；keystore 密碼可由環境變數 `PD_KS_PASS` 覆寫；輸出 `dist/PocketDesk-<versionName>.apk`（v2.3 為 `PocketDesk-2.3.0.apk`）。
- v2.1（原始碼已改，APK 本輪未建置）：launcher `lookup()` 先讀 MQTT retained 位置（ntfy 備援）；新增內建遠端頁 `assets/remote.html`
  （列入受信任頁，交握走 MQTT、功能走資料通道）與 `assets/mqtt-lite.js`；bridge 新增 `sigEncrypt(code, json)` / `sigDecrypt(code, msg)`
  （AES 金鑰不交給網頁）；`validatePayload` 驗證並保留 `ice`；App 內建頁 CSP 允許 `wss://broker.emqx.io:8084`。

---

## 11. 測試 (pytest)

`python -m pytest -q` 必須全綠，不需螢幕/網路：
- pairing：new_code 格式與熵、normalize、derive 固定向量、encrypt/decrypt 往返、AAD 錯誤會失敗。
- config：預設產生、原子寫入、update 驗證、reset_pairing、subscribe。
- security：RateLimiter（假時鐘）、check_key、origin_ok、client_ip。
- tls：產生憑證、指紋穩定、SAN 內容。
- winput：`ctypes.sizeof(INPUT)==40`、事件驗證（惡意輸入不丟例外）、VK 名稱表。
- server：用假 grabber/controller 建 app，以 aiohttp TestClient 測：公開頁、401/429、Origin 403、/api/config、/api/input 轉給 controller、allow_control=False 時忽略、/api/frame、剪貼簿（mock）、上傳（檔名清理、重名）、admin 路由不存在於 remote_app、kick。
- phone_relay：假手機/觀看端 WebSocket 往返、關鍵影格等待、viewers 計數。
- Java 相容：若有 `javac`，編譯一個小程式驗證 Java 端 derive/decrypt 與 Python 一致（否則 skip）。

## 12. 打包

- `python packaging/build_exe.py`：產生圖示 (`packaging/make_icon.py` → `pocketdesk.ico`)、PyInstaller onedir、windowed、名稱 `PocketDesk`，含 `pocketdesk/web/*`；若系統有 cloudflared 則複製到 `dist/PocketDesk/bin/`；輸出 `dist/PocketDesk-<版本>-win64.zip`；若找得到 Inno Setup `ISCC.exe` 則另外編 `dist/PocketDesk-<版本>-setup.exe`（版本取自 `pocketdesk/__init__.py`，v2.3 為 2.3.0）。
- v2.1：spec 額外收 `pocketdesk.mqtt`、`pocketdesk.turn` 與整個 `paho` 套件。TLS 驗證用 `tls.client_context()`：`ssl.create_default_context()`（Windows 上讀系統憑證存放區）再加上 certifi 的根憑證，打包版不需另附 CA 檔，舊版 Windows 缺根憑證也能連。
- 打包後 `PocketDesk.exe --version` 要能執行並印出版本。

## 13. 整合時確認的偏離與補充 (以實作為準)

- `Server.remote_app(*, via="lan"|"tunnel")`：只有 `via="tunnel"` 才採信 `CF-Connecting-IP`。三個 listener 的 aiohttp access log 一律關閉（`?key=` 不進日誌），`logsetup` 另有遮罩過濾器。
- `/api/frame`、`/api/input` 必須帶 `X-PD-Session`（`^[A-Za-z0-9_-]{8,64}$`），否則 `400 {"error":"session"}`；WebRTC 的 session id 也可用於 `/api/input`。被踢掉的 session id 在**所有** `/api/*` 回 `403 {"error":"kicked"}`（一小時）。
- 只能看模式 (`allow_control=false`)：`GET /api/clipboard`（讀電腦剪貼簿，可能含密碼）、`POST /api/clipboard`、`POST /api/upload` 回 `403 {"error":"view_only"}`。同時連線上限 WebRTC 8（協商中的 offer 也佔名額）、串流 8（v2.2）、備援 16，超過回 `503 {"error":"too_many"}`。
- 本機 listener 的 `/api/*` 只接受 Host 為 `127.0.0.1`/`localhost`/`::1`（防 DNS rebinding）；`role=viewer` 只在本機 listener。跨站請求（`Sec-Fetch-Site: cross-site`，或帶 `Origin` 且與 Host 不符）在驗證前就回 `403 {"error":"forbidden"}`，不計入暴力破解次數；本機 listener 帶正確金鑰的請求不受 `127.0.0.1` 封鎖影響（任何網站都能對 127.0.0.1 發 no-cors 請求，不能讓它鎖住控制台）。
- Session 結束只放開該 session 按住的滑鼠鍵/修飾鍵（`Controller.handle(ev, owner=sid)`、`release_all(owner=sid)`）；最後一個 session 結束時全部放開。
- 上傳檔名與客戶端回報的裝置名稱會去掉 Unicode 控制/格式字元（Cc/Cf/Zl/Zp 等，含 RLO 雙向覆寫與零寬字元）。
- 「連線通知」(`notify_on_connect`) 同時控制「裝置已連線」與「收到檔案」通知。
- 位置資訊：區網位址只發布 RFC1918 (10/8、172.16/12、192.168/16) 的 IPv4、最多 8 個，每 30 秒重新偵測，有變就重新發布；`validate_payload` / App 對個別不合規的區網位址只略過，不會讓整份位置資訊作廢。Publisher 依 `get_info()` 同一份設定快照裡的配對碼加密（重設配對時不會把新金鑰發到舊頻道）。
- FrameGrabber 每 3 秒重新確認選定螢幕的位置/解析度，有變就重建擷取來源（插拔、重排螢幕或改解析度後畫面與輸入座標不會錯位）。
- 控制台按「立即重新啟動」且本機埠已改變時，新執行個體以 `--restart --open-admin` 啟動並開新的控制台；舊分頁顯示新網址。
- Android：螢幕錄製在 Android 14+ 以 `MediaProjectionConfig.createConfigForDefaultDisplay()` 只提供整個畫面；分享中再要求分享 `startShare` 回 false。
- `POST /api/admin/reset-pairing` 回傳新 status 外加 `"access_key"`（控制台頁面據此換用新金鑰）。
- `/api/admin/status` 額外欄位：`ports{local,tunnel,lan}`、`offline`、`publish.enabled`、`publish.error`、`phone.viewers`；沒有通道時 `tunnel.state = "disabled"`。
- `paths.downloads_dir()`：設了 `POCKETDESK_HOME` 時為 `home()/downloads`（測試隔離）。
- `home()/run.json` `{pid, version, admin_url, started}`：讓第二個執行個體開到實際使用的埠。`--console` 模式永遠不自動開瀏覽器（第二個執行個體也只印網址）。
- Host 啟動時以登錄檔 `Run\PocketDesk` 為準同步 `settings.autostart`（安裝程式可能已寫入）。
- Android bridge 另有 `Android.prefs()`（任何受信任頁面，回 `{"mode","sens","keepOn"}`）與 `Android.setPrefs(json)`（僅 launcher）；`setPin`/`startShare`/`probeAsync` 只接受最近一次解密的位置資訊裡的 origin；`Android.topic` 已移除。
- 配對碼正規化只保留 ASCII 英數（Java：`replaceAll("[^A-Za-z0-9]","").toUpperCase(Locale.ROOT)`）。

---

## 14. v2.1 增補契約：MQTT 交握、Cloudflare TURN、硬體編碼

目標：外網也能 720p60 / 1080p30。v2.0 時外網連線實際落到 JPEG 備援（行動網路 NAT 擋 P2P、又沒有 TURN），
Cloudflare 快速通道又因 QUIC 不穩每 20–30 秒重連。v2.1 讓交握脫離通道（MQTT）、P2P 打不通時走 TURN、編碼改用硬體。
訊息格式細節見 [PROTOCOL.md](PROTOCOL.md) §7（MQTT）與 §8（資料通道 RPC）。

### 14.1 新的 App 連線流程

```
App 啟動頁 ──MQTT(加密)──► 取得位置 (retained，含 TURN 臨時憑證)；MQTT 失敗 → ntfy 備援
   ├─ 區網 HTTPS 探測成功 → 開電腦上的頁面 (同 v2.0，最快)
   └─ 否則 → App 內建 file:///android_asset/remote.html
             WebRTC 交握走 MQTT (AES-GCM，配對碼推導的金鑰)
             媒體：P2P → 打不通走 TURN
             控制/剪貼簿/切螢幕/畫質/傳檔 全走資料通道 (§14.3)
             WebRTC 完全失敗才退回 Cloudflare 通道頁面 (JPEG 備援)
```
瀏覽器使用者（非 App）維持 HTTP 流程，但同樣從 `/api/config` 拿得到 TURN。

### 14.2 MQTT（pocketdesk/mqtt.py）

- 主機：`paho-mqtt` 2.x，`CallbackAPIVersion.VERSION2`，`loop_start()` 背景執行緒，TLS 連 `broker.emqx.io:8883`
  （`ssl.create_default_context()`），`reconnect_delay_set` 自動重連；client id `"pd-h-"+16hex`，clean session，keepalive 30 秒。
- App：`wss://broker.emqx.io:8084/mqtt`（子協定 `mqtt`），手寫 `assets/mqtt-lite.js`；client id `"pd-c-"+16hex`。
- 主題前綴 `B = "pocketdesk/v2/" + pairing.derive(code)[0]`：
  - `B/loc`：retained、QoS 1；`pairing.encrypt(key, 位置資訊)`。變更時、每 6 小時、TURN 憑證更新時重發。
    主機也訂閱自己的 `B/loc`：被清空、蓋掉或解出的 `ts` 不是最近一次送出的 → 補發（至少間隔 30 秒）。
  - `B/sig/h`：App → 主機（offer）。
  - `B/sig/c/<CID>`：主機 → App（answer / error），CID = App 自選 16 位小寫 hex。
- 信封：`base64(nonce12 || AESGCM(key, json, AAD b"PocketDesk/v2/sig"))`。
  Python `pairing.sig_encrypt/sig_decrypt`；Java `PairCrypto.encrypt(key,json,aad)/decrypt(key,msg,aad)`。
  - offer `{"t":"offer","id":16hex,"cid":16hex,"ts":unix_sec,"sdp":str,"device":str≤64}`
  - answer `{"t":"answer","id":同,"sdp":str,"type":"answer","session":sid}`
  - error `{"t":"error","id":同,"error":"too_many"|"bad"|"stale"|"busy"}`
  - 兩個方向共用同一把金鑰與 AAD：主機只處理 `t=="offer"`（且需有 cid），App 只處理 `t` 為 `answer`/`error` 的訊息，
    其他一律忽略（防止有人把 App 自己的 offer 轉貼到 `sig/c/<CID>`）。
  - 被中斷後主機會擋該 cid 1 小時；App 自動重試沿用舊 cid，使用者按「重新連線」才換新的 CID。
- 主機規則：`|ts-now|>60` → `stale`；10 分鐘內重複 `id` → 靜默丟棄；同一 cid 10 秒內 >5 個 offer → `busy`；
  名額滿 → `too_many`；offer 不合法 → `bad`；被中斷的客戶端、外網關閉、主機未就緒或建立失敗 → `busy`（以 mqtt.py 實作為準）。
  協商期間發生「中斷全部連線 / 重設配對」(kick(None)) 或該 cid 被中斷：協商完成後關閉該連線並回 `busy`，不建立 session。
  重設配對碼時先同步停掉舊金鑰的交握，再於執行緒推導新金鑰。
- 建立 session：`Server.handle_offer(sdp, device, ip="mqtt", via="mqtt")`，與 HTTP `/api/offer` 共用（`api_offer`/`_finish_offer` 重構而來；
  仍透過模組呼叫 `webrtc.answer` / `webrtc.ScreenTrack`，讓測試的假物件生效）。`VIA_LABELS["mqtt"] = "MQTT"`。
- MQTT 執行緒進 asyncio 用 `Host._call_in_loop`；`Host.stop` 關閉 MQTT；`--offline` 時不連 broker。
- ntfy.sh 保留為位置資訊備援（4096 位元組限制只套用 ntfy；太大時 ntfy 副本省略 `ice`）。

### 14.3 資料通道 RPC 與傳檔（所有 WebRTC session）

- `input` 通道：`{"t":"rpc","id":int,"m":method,"a":{...}}` → `{"t":"rpc","id":int,"ok":true,"r":result}` 或 `{"ok":false,"e":"view_only"|"bad"|"error"}`。
  方法：`config`（同 `GET /api/config`）、`clipboard.get` → `{"text"}`（只能看 → `view_only`）、`clipboard.set` `{"text"≤1MB}`、
  `monitor` `{"index"}`、`quality` `{"preset"}`。
- 主機在 `input` 通道開啟後送一次 `{"t":"enc","name":<編碼器，例 "h264_nvenc">}`。
- `file` 通道：文字 `{"name","size"}` → 二進位分段（≤16KB）→ 文字 `{"done":true}`；主機以與 `POST /api/upload` 相同的
  檔名清理、資料夾、≤2GB、通知存檔，回 `{"saved":name}` 或 `{"error":...}`。

### 14.4 Cloudflare TURN（pocketdesk/turn.py）

```python
class CloudflareTurn:
    def __init__(self, key_id: str, token: str, ttl: int = 86400)
    def get_ice(self) -> list[dict]   # 執行緒安全；有快取，剩餘 <20% ttl 時更新；失敗回傳上次成功的結果或 []
    state: str; error: str | None; expires: int | None
```
- `POST https://rtc.live.cloudflare.com/v1/turn/keys/{key_id}/credentials/generate-ice-servers`，
  `Authorization: Bearer <token>`，body `{"ttl":ttl}` → `{"iceServers":[...]}`；濾掉含 `:53` 的網址。
- `webrtc.ice_servers(settings, extra=None)` 合併 STUN + 手動 `turn_*` + `extra`（Cloudflare），用於 aiortc、`/api/config`、位置資訊 `ice`。
- 設定 `cf_turn_key_id`（≤128，`[A-Za-z0-9]*`）、`cf_turn_token`（≤512，加入 `HIDDEN_SETTINGS`，永不記錄或回傳）。
- `POST /api/admin/turn-test` → `{"ok":bool,"error"?:str,"servers":int}`；status 增加
  `"turn":{"configured":bool,"ok":bool,"error":str|null,"expires":int|null}`。
- 整合時補充（以 host.py 實作為準）：status 另有 `"mqtt":{"enabled","ok","error","signaling"}` 與 `publish.channels`；
  TURN 取得失敗後約 60 秒內不重試（任何例外都算失敗）。連網請求不持有資料鎖，`status()`/`peek()` 不會等待請求，可在 asyncio 執行緒呼叫。

### 14.5 編碼器（webrtc.install_encoder）

- 主機啟動時呼叫一次：依序以開一個極小 context 的方式探測 `h264_nvenc` → `h264_qsv` → `h264_amf` → `libx264`，
  用第一個成功的；環境變數 `PD_ENCODER` 可強制指定。`webrtc.encoder_name()` 回傳目前使用的編碼器。
- 以 aiortc `H264Encoder` 子類別覆寫 `_encode_frame`：framerate = 目前畫質的有效 fps；
  NVENC：preset p1、tune ull、zerolatency 1、delay 0、rc cbr、gop 約 2 秒、無 B 影格、profile baseline；
  libx264：preset ultrafast、tune zerolatency、profile baseline；移除 level 3.1 上限。
- 替換 `aiortc.codecs` 與 `aiortc.rtcrtpsender` 內的 `get_encoder` 參照；SDP 增加 level 4.2 的 `profile-level-id=42e02a` 項目並保持相容。
- 執行中硬體編碼失敗 → 永久退回 libx264。
- 位元率 (REMB) 遲滯：下降 >15% 即套用、上升 >30% 且距上次 ≥5 秒才套用，任兩次調整間隔 ≥1 秒
  （NVENC 動態改位元率與其他編碼器重開都會產生關鍵格）。
- ScreenTrack 從第一張畫面開始計時；落後超過約 2 格就把時間戳跳到現在，不補送重複影格。
  FrameGrabber 以絕對截止時間控制節奏（最後一段用高解析度 `time.sleep`）。

### 14.6 其他

- 畫質預設與 `fps`/`cfg_v` 遷移見 §3；截圖縮放 `INTER_LINEAR` 並遵守 `max_width` 與 `max_height`。
- `tunnel.py` 對 cloudflared 加 `--protocol http2`。
- 依賴新增 `paho-mqtt>=2.1`（requirements.txt、pyproject.toml、PyInstaller spec）。
- 測試：單元測試不連網路（MQTT 用記憶體假 broker、TURN 用假 HTTP）；連 broker.emqx.io 的實連測試只在整合階段、
  以隨機產生的配對碼進行，結束後以空 retained 訊息清除。

---

## 15. v2.2 增補契約：H.264 WebSocket 串流（取代 JPEG 備援）

背景：不使用 TURN 時，WebRTC 打不通（行動網路常見）就只能走 Cloudflare 通道逐張傳 JPEG，卡且畫質低。
v2.2 讓備援改成 H.264 視訊串流 + WebSocket（同樣走通道或區網），瀏覽器以 WebCodecs 硬體解碼；不需第三方中繼或信用卡。
訊息格式細節見 [PROTOCOL.md](PROTOCOL.md) §9。

### 15.1 h264.py

- 從 `webrtc.py` 抽出與 aiortc 無關的部分：`_encoder_options`、`_open_codec`、`_probe`、`_fallback`、編碼器選擇
  （NVENC → QSV → AMF → libx264，`PD_ENCODER` 可強制指定）。`webrtc.py` 改為 import，`FastH264Encoder` 行為不變。
- `StreamEncoder(fps_getter, bitrate)`：`encode(yuv, force_key) -> (is_key, annexb_bytes)`；
  尺寸 / fps 變更自動重開；硬體執行中失敗永久退回 libx264（沿用 `_fallback`）；硬體開不起來（例如 NVENC 同時 session 數上限）
  只有這條串流改用 libx264，不影響其他連線；NVENC 可不重開直接調位元率；輸出 Annex-B，SPS / PPS 隨關鍵格內嵌。
  `close()` 立刻釋放 codec（串流結束 / 被踢 / 同 sid 取代時呼叫，不等 GC）。
- 影格來源：`webrtc._to_i420(grabber, fid, img)`（I420 快取）與 `grabber.demand()`。

### 15.2 `/api/stream/ws`（server.py）

- `ws(s)://<origin>/api/stream/ws?key=<access_key>&sid=<id>`；註冊在 `Server._base_app`（local / tunnel / lan 三個 listener 都有）。
- 驗證 / Origin / 限速沿用 `_guard`；handler 以 `SESSION_RE` 驗證 `sid`（不合 → `400 {"error":"session"}`），
  `_is_kicked(sid)` → 升級前 `403 {"error":"kicked"}`；同時串流數 `MAX_STREAM = 8`，滿 → `503 {"error":"too_many"}`。
- `web.WebSocketResponse(heartbeat=20, max_msg_size=64 * 1024, compress=False)`（v2.3 起明確關閉壓縮）。
- Session `kind="stream"`；關閉 / 被中斷 → 關 socket、釋放編碼器、`_release(owner)`；`kick` 先送 `{"t":"kicked"}` 再關，
  標記被踢後（送 kicked 期間起）該連線送來的訊息一律忽略。
- 主機 → 用戶端：先送文字 `{"t":"enc","name":<編碼器>}`；之後二進位 `[flags 1B (bit0=關鍵格)][pts 8B 大端 µs][Annex-B]`；
  `ping` 事件回 `{"t":"pong","ts"}`；選用 `{"t":"rate","kbps":n}`（位元率改變時，僅供顯示）。
- 用戶端 → 主機（文字 JSON）：與 `POST /api/input` 相同的事件陣列，交給既有 `_handle_events`（含 ping / info / allow_control 規則）；
  `{"t":"key"}` 要求關鍵格；`{"t":"stats","q":decodeQueueSize,"fps":n}` 供調速。
- 背壓：上一格送完且傳輸層寫入緩衝 < 約 256 KB 才編下一格，否則跳過（不排隊舊畫面）；節奏 = `server.effective_fps`。
- AIMD：起始 = 畫質 `bitrate`；壅塞（緩衝 > 約 150 ms 的資料量，或 `q > 3`）×0.75，下限 800 kbps；連續 5 秒順暢 ×1.10，上限畫質 `max_bitrate`；
  壅塞 > 2 秒，解除後強制關鍵格。

### 15.3 診斷「為何沒走直連」

- `info` 事件選用欄位 `why`：`ice_timeout` | `failed` | `offer_error` | `unsupported`（其他值忽略）。主機清理後存成 `session.note`，
  寫入日誌，並出現在 `/api/admin/status` 的 `sessions[].note` 與控制台連線列表。
- 主機啟動與每次區網位址刷新時，記錄偵測到的區網 IP 與介面名稱（含 Tailscale / Hyper-V 等虛擬網卡），控制台顯示這份清單：
  `/api/admin/status` 的 `lan_detail: [{"ip","iface","lan":bool}]`（`lan`=有用在 `lan_urls` 的位址，排在前面；其次 Tailscale / VPN / 全域 IPv6；
  不含 loopback、link-local、multicast；最多 24 筆）。

### 15.4 client.html

- 新模式 `mode='stream'`：WebRTC 失敗後，`'VideoDecoder' in window` 才用；否則（或串流判定失敗）用 JPEG 備援。
- 解碼邏輯沿用 `phone.html`：`codecFromSps`、`VideoDecoder` 設 `optimizeForLatency`、`decodeQueueSize > 10` 重設並送 `{"t":"key"}`、
  錯誤 5 次標記失敗；畫到既有的 `cv` canvas，座標沿用 `activeEl()`。
- 輸入改走 WebSocket（`sendNow` 在 stream 模式送 WS 文字），保留合併 move / rel 的佇列；pong / kicked / enc 與資料通道共用處理。
- 徽章連線方式：經通道（`IS_TUNNEL`）為「通道串流 (H.264)」，否則「區網串流 (H.264)」；資訊列顯示解析度 · fps · Mbps · H264/編碼器 · RTT。
- 斷線重連沿用 `scheduleRetry`。App 內建 `remote.html` 不變（其「改用通道」開 client.html，自動受惠）。

### 15.5 測試與量測

- `tests/test_h264.py`：StreamEncoder 關鍵格、尺寸 / fps 變更重開、硬體失敗退回、Annex-B 含 SPS / PPS。
- `tests/test_stream.py`：`/api/stream/ws` 驗證、`sid`、kick、唯讀、事件轉送、背壓跳格、上限。
- `tools/bench_stream.py`：真 FrameGrabber + 假動態畫面，本機 WebSocket 收流並以 PyAV 解碼；
  目標「流暢 ≥ 57 fps @720p、清晰 ≥ 29 fps @1080p」，模擬限速時自動降速後延遲不累積（佇列 < 0.5 秒）。

---

## 16. v2.3 增補契約：電腦看手機低延遲、無障礙服務偵測

背景：電腦看手機一律經 `/api/phone/ws`（區網 WSS 或 Cloudflare 通道），**不走 WebRTC / P2P**；舊 App 推流沒有擁塞控制，
延遲堆在 TCP 緩衝與 30 格佇列裡，形成「卡 → 追 → 卡」。MIUI / HyperOS 從最近使用滑掉 App 會強制停止它，系統隨即把無障礙服務移出已啟用清單。
**訊息格式不變**（§7），舊 App 照常可連 2.3 主機。

### 16.1 Android 推流（ShareService.java、WsClient.java）

- WsClient：連線**前**設 `SO_SNDBUF` = 32 KB（Linux 會加倍，實際約 64 KB）；送出鎖與接收端分開，接收控制指令不被卡住的送出阻塞
  （寫入中收到 ping 先記下，送完這格再回 pong）；`close()` 可由任何執行緒呼叫（先關 socket，解開卡住的寫入）。
  看門狗：單次寫入卡超過 8 秒 → 關掉連線重連。`info` 只由送出執行緒送。
- 送出佇列 30 → 3 格，每格帶入列時間戳，送出前超過 150 ms 的舊畫面直接丟。
- AIMD 位元率（`MediaCodec.PARAMETER_KEY_VIDEO_BITRATE` 即時調整，起始 6 Mbps，每次新連線重設）：**每秒結算一次**，不看單格耗時
  （動態畫面影格大、送得久是正常的，v2.3.0 初版曾因此一動就降畫質）。該秒內丟過格、送出卡住 > 800 ms 或有畫面在佇列等 > 100 ms
  → ×0.75（下限 1.5 Mbps），並記下降速前的位元率 `cutAt`；送出 < 500 ms 且最久等待 < 50 ms 連續 3 秒 → ×1.1（上限 12 Mbps），
  已接近 `cutAt` 時要連續 8 秒才再試（避免來回震盪），超過 `cutAt` 仍順暢就清掉 `cutAt`。
- 丟格規則（關鍵格可獨立解碼，盡量不丟它、不為了丟它再要一格大的）：
  - 佇列滿、新來的是關鍵格 → 清掉比它舊的，從它開始；
  - 佇列滿、新來的是非關鍵格：佇列中間有關鍵格 → 丟它之前（較舊）的騰出空間（`dropBeforeKey`，只用 `remove(物件)`，不會誤刪它之後的）；
    關鍵格就在最前面 → 丟新來的這格起、標記等關鍵格，關鍵格照送（不立刻再要一格，新的大關鍵格只會又塞在同一處）；
    佇列裡沒有關鍵格 → `dropAll`：清空、丟非關鍵影格直到下一個關鍵影格，並**立刻**要求關鍵格（`PARAMETER_KEY_REQUEST_SYNC_FRAME`）；
    同一次丟格事件只強制要求一次（到該關鍵格送出為止；被清掉的若正是關鍵格則重新要求）。
  - 佇列頭的非關鍵格超過 150 ms → 佇列裡有關鍵格就跳到它（`dropStale`），沒有才 `dropAll`。關鍵格不因「太舊」被丟。
  - 等關鍵格時來的非關鍵格丟掉並自行要求：還沒要過 → 距上次要求 ≥ 250 ms（`KEY_GAP_MS`）就要；已要過還沒來 → 每秒補要一次。
    主機送 `{"t":"key"}` 時直接要求。
- 編碼器建立（`buildCodec`）：先試低延遲設定，失敗換新編碼器用基本設定；都失敗會釋放乾淨再丟例外，成功才寫入 `codec` / `surface` 欄位。
  旋轉時（`doReconfigure`）新編碼器建立、`VirtualDisplay.resize` 或 `setSurface` 任一步失敗 → 釋放新的、尺寸與 surface 接回舊編碼器繼續用，
  3 秒內不再因旋轉重試。`onDestroy` 的 `stop()` 失敗也一定 `release()`。
- 編碼器：`KEY_MAX_FPS_TO_ENCODER = 30`（120Hz 螢幕也只送 30 fps）、`KEY_I_FRAME_INTERVAL` 2 → 10 秒、`KEY_BITRATE_MODE = CBR`、
  `KEY_LATENCY = 1`（API 30+）、高通 `vendor.qti-ext-enc-low-latency.enable`（try/catch）、High profile 且無 B 影格（設定失敗退回預設重試）。
  所有 API 29+ / 30+ 呼叫以 `Build.VERSION.SDK_INT` 判斷。
- 分享期間持有 Wi-Fi 鎖：API 29+ `WIFI_MODE_FULL_LOW_LATENCY`，以下 `WIFI_MODE_FULL_HIGH_PERF`（manifest 需 `android.permission.WAKE_LOCK`）；
  編碼 / 送出執行緒提高優先權；`encodeLoop` 也接住 `OutOfMemoryError` 等 `Throwable`，避免整個行程（含無障礙服務）當掉。

### 16.2 主機（server.py、phone_relay.py、web/phone.html、host.py）

- `/api/phone/ws` 的手機與觀看端、`/api/stream/ws` 都用 `web.WebSocketResponse(..., compress=False)`。
- `phone_relay.QUEUE_MAX` 45 → 5：佇列滿 → 清掉積壓、標記 `need_key`、丟非關鍵影格直到關鍵影格，並向手機送 `{"t":"key"}`
  （`KEY_GAP = 0.3` 秒內最多一次，等超過 `KEY_RETRY = 1.0` 秒再要求）；關鍵影格到達即清掉該觀看端的舊積壓，並重設限流計時
  （限流只擋「還在等」的重複要求，要求滿足後再積壓可立刻要下一格）。`dropped` 為累計丟格數（診斷用）。
- `phone.html`：`DECODE_QUEUE_MAX = 3`（`decodeQueueSize` 超過即重設解碼器並要求關鍵格）；新解碼器設定期間送入的格子也算在佇列裡，
  所以要「出過第一格 (primed) 且佇列消化到門檻以下一次（或出第一格後超過 `SETTLE_MS = 1000`）」才檢查，避免設定慢的硬體解碼器一直被重設、黑畫面。
  觀看頁要求關鍵格有限流：積壓重設 0.5 秒一次、沒有解碼器時收到非關鍵格 1 秒補要一次（轉送端與手機端對觀看端的要求都不限流）。
  canvas `getContext('2d', {desynchronized:true, alpha:false})`。
- `host.lan_ips()`：網卡名稱符合 `VIRTUAL_IFACE_RE`（vmware / vmnet / virtualbox / vbox / wsl / docker / npcap / loopback / host-only，
  不分大小寫）的私有位址不列入 `lan_urls` 與位置資訊（預設路由那張網卡不受此限）。Hyper-V（`hyper-v` / `vethernet`）只排除 172.16/12
  （Default Switch / WSL 的內部網段）：外部交換器會把真正的 Wi-Fi / 乙太網路包成 "Hyper-V Virtual Ethernet Adapter"（Windows 上 ifaddr
  只給這個描述），其 192.168 / 10 位址即使不是預設路由（全通道 VPN、雙網卡）也保留。排除後一個都不剩時退回包含被排除的位址。
  `lan_detail` 以 `"excluded": "virtual"` 標示，控制台顯示「已排除（虛擬網卡）」。
- `phone_relay` 每送一格給觀看端後等 aiohttp 寫入緩衝清空（`_wait_sent`，每 `SEND_POLL = 2 ms` 檢查），讓積壓留在可丟的 5 格佇列，
  而不是藏在 asyncio / 核心緩衝裡；時間一律經 `phone_relay._now()`（測試替換它，不要凍結全域 `time.monotonic`，asyncio 也用它）。

### 16.3 無障礙服務（ControlService.java、MainActivity.java、launcher.html、manifest、xml）

- 偵測：讀 `Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES`，含 ControlService 的 flattened component 即為「已啟用」；
  再配合服務實例是否存活，分辨「設定裡被關掉」與「開著但行程剛被殺」。launcher 底部提示卡：
  - 開始分享時服務未連上 → 顯示（除非使用者選了「不再自動提醒」；分享面板的控制權限卡一律顯示）；
  - App 開啟時只在「之前看過已啟用、現在被關掉」（小米強制停止的情況）才自動顯示，每次開啟最多一次，尊重「不再自動提醒」；
  - App 開啟時若設定開著但服務還沒連上（行程剛重啟、系統正在重新綁定），先等 1.5 秒再確認，避免誤報「卡住」；
  - 提示卡顯示期間每秒重新確認：服務連上 → 自動關閉，狀態改變 → 更新文字；從設定回來且服務已連上 → 自動關閉；返回鍵關閉。
  JS 橋接：`accessibilityEnabled()`、`deviceInfo()`（`{xiaomi, sdk, control, controlSetting}`，受信任頁面）；`openAutostart()`、
  `openBatterySettings()`、`openAppInfo()`（僅 launcher）；`shareStatus` 多 `controlSetting`。
- 深層連結：API 33+ `Settings.ACTION_ACCESSIBILITY_DETAILS_SETTINGS`（`Intent.EXTRA_COMPONENT_NAME`），以下或失敗時退回
  `ACTION_ACCESSIBILITY_SETTINGS` 並帶 `":settings:fragment_args_key"` = flattened component 與 `":settings:show_fragment_args"` bundle。
- 小米 / HyperOS（`Build.MANUFACTURER` 為 Xiaomi / Redmi / POCO）額外按鈕：
  自啟動 `com.miui.securitycenter/com.miui.permcenter.autostart.AutoStartManagementActivity`、
  省電策略 `com.miui.powerkeeper/com.miui.powerkeeper.ui.HiddenAppsConfigActivity`（extras `package_name`、`package_label`），
  失敗（`ActivityNotFoundException` / `SecurityException`）退回 `ACTION_APPLICATION_DETAILS_SETTINGS`；並說明「在最近使用中鎖定 App」。
  Android 13+ 側載提示「允許受限制的設定」。
- 分享通知在服務未連上時多一個「開啟控制權限」動作（開啟 MainActivity，`ACTION_OPEN_A11Y`，再由它走深層連結與退回流程）。
- `accessibility_config.xml` 不訂閱用不到的事件類型（減少喚醒）；手勢派送不受影響。

### 16.4 版本與測試

- 主機 `__version__ = "2.3.0"`（`pyproject.toml`、打包腳本 fallback、`installer.iss` 同步）；App versionCode 5 / versionName 2.3.0（`android/build_apk.py`）。
- pytest 新增：WebSocket `compress=False`、轉送佇列滿時丟舊格並要求關鍵格、關鍵格到達後重設限流、`_wait_sent`、虛擬網卡排除
  （含 Hyper-V 外部交換器保留、全部被排除時退回）。
- `tools/fake_phone_slow.py`：真 `server.py` + `PhoneRelay`（127.0.0.1、18000+ 埠、暫存 `POCKETDESK_HOME`），主機跑在預設事件迴圈
  （Windows = Proactor，與 `host.py` 相同），假手機 / 觀看端 / 限速代理另開執行緒跑 Selector 迴圈；假手機照 `ShareService` 的丟格與 AIMD 規則送 H.264。
  情境：`uplink`（手機上傳限速）、`viewer`（觀看端下載限速，合成情境：觀看頁只接受本機連線，只驗證轉送丟格路徑）、
  `decoder`（模擬 phone.html 的 WebCodecs：解碼器設定時間、解碼速度、偶爾卡住，照 `DECODE_QUEUE_MAX` / primed / settled 規則）。
  調適 5 秒後 p95 < 0.5 秒、最後 2 秒最大 < 0.5 秒、解碼 ≥ 10 fps 才算通過（否則結束碼 1）。
- Java 以 javac 對 `android.jar` 編譯檢查；APK 由使用者自行建置簽章。真機順暢度與小米無障礙行為需實機驗證。
- 之後可做（不在 v2.3）：手機分享改走 WebRTC，外網也能 P2P 直連。

## 17. v2.4 增補契約：聲音分享（雙向）

- 協定見 PROTOCOL §6（bit1 聲音封包、`audio` 訊息、`info` 的 `audio`/`acodec`/`acfg`）、§9.4、§10。
- 主機：`pocketdesk/audio.py`
  - `AudioHub`：一個擷取執行緒，`subscribe(cb)` / `unsubscribe(tok)`，沒有訂閱者就關掉錄音；擷取執行緒自己 `CoInitializeEx`
    （`soundcard` 只在 import 它的執行緒初始化 COM，否則 0x800401F0）。`soundcard` 0.4.5 還在用 numpy 2 移除的 `fromstring`：
    只替換它模組裡的 `numpy` 參考，不動全域。
  - `LoopbackTrack`：WebRTC 音訊軌，`set_enabled()` 才訂閱，最多積壓 3 塊；每格檢查 `allowed()`（總開關）。
  - `OpusEncoder`：PyAV libopus，96 kbps、`application=lowdelay`、20 ms。
- 設定 `share_audio: bool = True`（控制台開關）；改變時 `Server.sync_audio()` 讓每條連線重新決定。
- `Server(audio_hub=...)`；`Session.audio`、`Session.audio_track`；`_Stream.set_audio()` / `sync_audio()` / `_audio_loop()`。
  `webrtc.answer(..., audio_track=)` 只在 offer 有 `m=audio` 時加軌（`webrtc.has_audio()`）。
- 轉送：`PhoneRelay._relay_audio()`、`_Viewer.audio/aq/ev`、`_sync_audio()`（狀態改變才通知手機；新手機連上時有人開著才送 `on:true`）。
- App：`AudioCapture.java`（AudioRecord → MediaCodec Opus/AAC，執行緒優先權 URGENT_AUDIO）；`ShareService` 的 `setAudio()`、
  `audioQueue`、`info` 欄位、通知「含聲音」；`MainActivity.askAudio()`（分享流程：通知權限 → 錄音權限 → 螢幕錄製）；
  `prefs()` 多 `shareAudio`、`audioOk`；manifest 加 `RECORD_AUDIO`。
- 網頁：`client.html`（WebRTC 有 `cfg.audio` 才要音訊；串流解 bit1）、`remote.html`（一律要音訊，舊主機回 inactive）、
  `phone.html`（依 `phone.audio` 顯示 / 停用喇叭）、`launcher.html` 設定、`admin.html` 開關。
- 測試：`tests/test_audio.py`（假擷取來源）、`tests/test_phone_relay.py` 的聲音情境。實機才能驗證：手機聽電腦、電腦聽手機、小米錄音權限。

## 18. v2.5 增補契約：畫面放大

- 只在觀看端以 CSS transform 縮放（1–6 倍），串流解析度不變。`client.html` 與 `remote.html` 的 `zoom*` 程式碼相同；`phone.html` 另有滑鼠版。
- `video` / `canvas` 填滿 `#wrap`（`object-fit: contain`）；座標換算一律用 `fitSize()` + `zoom`，不可再用元素的 `getBoundingClientRect()`（含黑邊）。
- 雙指手勢先判斷 `pinch` / `scroll` / `pan`，放開前不改變。平移不可超出畫面。
- 跟隨游標：觸控板移動後 16 ms 送 `{"t":"cursor"}`；`Controller.cursor()` 回傳比例位置。雙指縮放結束只試探、不移動畫面。
- 主機 2.5.0；App 2.5.0 / versionCode 9。

## 19. v2.5.1 增補契約：行動網路上的 WebRTC

- `rtcnet.install()`（由 `webrtc.tune_ice()` 呼叫，只套用一次）替換 aiortc 1.15 / aioice 0.10 的內部函式；任何一項套用失敗只記警告。aiortc 升級時先跑 `tests/test_rtcnet.py`。
  - RTP 重傳記錄 128 → 2048；重傳上限 = 位元率 50%（突發 48 KB）；補不回來 → 關鍵格（最短間隔 1 秒）。
  - 目標位元率 = min(REMB, 掉包上限)。掉包率以 1 秒視窗統計：>10% 時上限 = 該視窗的位元率 × (1 − 0.5 × 掉包率)，<2% 時每秒 ×1.15。
  - 影格封包以位元率的 2.5 倍為上限平均送出。
  - SCTP 超過 0.35 秒沒收到資料時每 0.25 秒送一次 SACK，讓手機端立刻重送。
  - 第一個 STUN 回應後最多再等 0.4 秒。
- `FastH264Encoder`：目標低於開啟時 60% 就重開（VBV 才會跟著變小）；編出的資料超出目標 0.25 秒時跳格；GOP 10 秒。
- 觀看端 `healthLoop`（每 250 ms）：2.5 秒沒收到影像資料 → 重連並保留舊連線（`spare`，舊連線先恢復就換回來）；有資料但 0.7 秒沒有新畫面 → `{"t":"refresh"}`；8 秒沒有 pong → 重連。
- 同一個 `cid` 的新連線接通後，主機關閉它的舊連線。
- `Controller.input_block()`：`"secure"`（OpenInputDesktop 被拒：UAC / 鎖定畫面）、`"elevated"`（前景視窗完整性等級較高，或權杖不給讀）、`None`。放在 pong 的 `blk`；`allow_control=false` 時不回 `elevated`。
