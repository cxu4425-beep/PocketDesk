"""aiohttp 路由：remote app (lan / tunnel) 與 local app (控制台)，以及連線 Session 管理 (SPEC §2、§5、§6)。
v2.2：/api/stream/ws H.264 WebSocket 串流 (SPEC §15、PROTOCOL §9)。"""
import asyncio
import io
import json
import logging
import math
import os
import re
import secrets
import socket
import struct
import threading
import time
import unicodedata
import uuid
from collections import deque
from dataclasses import dataclass, field

from aiohttp import web

from . import __version__, capture, config, pairing, paths, security, webrtc, winput
from . import audio as paudio
from . import h264 as pdh264

log = logging.getLogger(__name__)

FRAME_TIMEOUT = 10.0          # /api/frame 長輪詢最多等幾秒
SESSION_TIMEOUT = 20.0        # fallback 客戶端幾秒沒請求視為離線
SWEEP_INTERVAL = 5.0
CONNECT_TIMEOUT = 60.0        # WebRTC 一直連不上就移除
NOTIFY_DELAY = 2.0            # fallback 等 info (裝置名稱) 最多幾秒再發連線通知
KICK_TTL = 3600.0             # 被踢的 session id 記多久
MAX_FALLBACK = 16
MAX_WEBRTC = 8
REFRESH_MIN = 0.5            # 秒；同一條連線的 refresh 最短間隔
MAX_EVENTS = 200              # 一次最多處理幾個輸入事件
MAX_DC_MESSAGE = 64 * 1024
CLIPBOARD_MAX = 1024 * 1024
MAX_RPC_MESSAGE = 6 * CLIPBOARD_MAX + 4096   # clipboard.set 的 JSON (跳脫後可能變長)
RPC_REPLY_MAX = 240 * 1024    # 瀏覽器 SCTP max-message-size 約 256KB，回覆超過就回錯誤
MAX_FILE_CHUNK = 256 * 1024   # "file" 資料通道單一二進位片段上限 (規格 ≤16KB，放寬容錯)
FILE_FLUSH = 1024 * 1024      # 累積多少再寫檔 (少開執行緒)
UPLOAD_MAX = 2 * 1024 ** 3
WS_PHONE_MAX = 16 * 1024 * 1024
WS_VIEWER_MAX = 64 * 1024
# ---- H.264 WebSocket 串流 (/api/stream/ws)
MAX_STREAM = 8
WS_STREAM_MAX = 64 * 1024     # 用戶端 → 主機單一訊息上限
STREAM_BUF_SKIP = 256 * 1024  # 傳輸層寫入緩衝超過就跳過這一格 (不排隊舊畫面)
STREAM_CONGEST_S = 0.15       # 寫入緩衝超過幾秒的資料量算壅塞
STREAM_CONGEST_MIN = 24 * 1024    # 壅塞門檻下限 (低位元率時一格 P 格就可能超過 150ms 的量)
STREAM_HIGH_HOLD = 0.1        # 緩衝持續偏高多久才算壅塞 (單一關鍵格送出中不算)
STREAM_MIN_BITRATE = 800_000
STREAM_DOWN = 0.75            # AIMD：壅塞 ×0.75
STREAM_UP = 1.10              # 連續順暢 STREAM_UP_AFTER 秒 ×1.10
STREAM_UP_AFTER = 5.0
STREAM_DOWN_INTERVAL = 1.0    # 兩次降速至少隔幾秒 (每次調整多半會出關鍵格)
STREAM_KEY_AFTER = 2.0        # 壅塞超過幾秒，解除後強制關鍵格
STREAM_REFINE_S = 1.0         # 畫面停住後續編幾秒 (CBR 會把文字補清楚)，之後不再送
STREAM_STATS_TTL = 3.0        # 用戶端 stats 多久內有效
STREAM_CLIENT_Q = 3           # 用戶端解碼佇列超過 → 壅塞
STREAM_FPS_RATIO = 0.6        # 用戶端顯示 fps < 送出 fps × 0.6 → 壅塞 (通道裡排隊時只看得到這個)
STREAM_FPS_SLACK = 0.95       # 用戶端顯示 fps < 送出 fps × 0.95 才把差額算進路上排隊 (容許計數誤差)
STREAM_QUEUE_CONGEST = 0.15   # 估計路上排隊超過幾秒 → 壅塞 (降速)
STREAM_HOLD_S = 0.25          # 估計路上排隊超過幾秒 → 暫停送出讓用戶端追上 (不讓延遲累積)
STREAM_HOLD_MAX = 1.0         # 一次最多暫停幾秒
STREAM_KEY_MIN = 0.3          # 用戶端要求關鍵格的最小間隔 (秒)；間隔內的要求延到時間到才出，不丟掉
STREAM_BACKLOG_MAX_S = 2.0    # 路上排隊估計的上限 (幾秒的格數)，免得估錯時一直暫停
STREAM_SNDBUF = 128 * 1024    # 串流 socket 的核心送出緩衝；太大時排隊都在核心裡，主機看不到壅塞
AUDIO_QUEUE = 5               # 聲音：等編碼的 20ms 塊最多幾塊 (100ms)，滿了丟最舊的
SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
VIA_KEY = web.AppKey("pd_via", str)
_RequestKey = getattr(web, "RequestKey", None)       # aiohttp 3.13+
IP_KEY = _RequestKey("pd_ip", str) if _RequestKey else "pd_ip"

CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self' ws: wss: https://ntfy.sh; "
       "frame-ancestors 'none'")
STATIC_FILES = {"icon.svg": "image/svg+xml"}
VIA_LABELS = {"lan": "區網", "tunnel": "外網 (Cloudflare 通道)", "local": "本機", "mqtt": "MQTT"}
ADMIN_ACTIONS = ("open_logs", "open_downloads", "create_shortcut", "restart", "quit")
DELAYED_ACTIONS = {"restart", "quit"}     # 先回 204 再執行，免得連線先斷
WHY_CODES = frozenset({"ice_timeout", "failed", "offer_error", "unsupported"})   # info.why 允許的值
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                  *(f"LPT{i}" for i in range(1, 10))}
BAD_CHARS = set('<>:"/\\|?*')
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


def _error(status: int, error: str, **extra) -> web.Response:
    return web.json_response({"error": error, **extra}, status=status)


class BadRequest(Exception):
    """輸入格式錯誤 → 400。"""


class OfferError(Exception):
    """handle_offer 拒絕：code = "too_many" (名額滿) / "bad" (offer 不合法) / "busy" (被中斷的客戶端)。
    MQTT 交握把 code 原樣回給 App；HTTP 對應 503 / 400 / 403。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _RpcError(Exception):
    """RPC 失敗：訊息就是回給客戶端的 e ("view_only" / "bad" / "error")。"""


def effective_fps(s) -> int:
    """實際 fps：設定 0 = 依畫質 (預設)，1..60 = 進階覆寫。"""
    fps = getattr(s, "fps", 0)
    if isinstance(fps, int) and not isinstance(fps, bool) and 1 <= fps <= 60:
        return fps
    preset = config.QUALITY_PRESETS.get(getattr(s, "quality", ""), {})
    try:
        return max(1, min(60, int(preset.get("fps", 30))))
    except (TypeError, ValueError):
        return 30


def _close_quiet(f) -> None:
    try:
        f.close()
    except Exception:
        pass


def _unlink_quiet(path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


_STRIP_CATEGORIES = {"Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn"}


def strip_unsafe(text: str) -> str:
    """去掉控制/格式字元 (含 RLO 等雙向覆寫、零寬字元、換行)，避免顯示時偽裝副檔名或裝置名稱。"""
    return "".join(c for c in text if unicodedata.category(c) not in _STRIP_CATEGORIES)


def clean_label(text) -> str:
    """客戶端回報的裝置名稱/路線：去掉不安全字元、限長。"""
    return strip_unsafe(text).strip()[:64] if isinstance(text, str) else ""


def sanitize_filename(name) -> str:
    """上傳檔名清理：只留 basename、去掉控制/格式字元與 Windows 禁用字元、避開保留名、限長。"""
    name = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in strip_unsafe(name) if c not in BAD_CHARS)
    name = name.strip(" .")
    if len(name) > 150:
        stem, ext = os.path.splitext(name)
        ext = ext[:20]
        name = (stem[:150 - len(ext)] + ext).strip(" .")
    if name.split(".")[0].strip().upper() in RESERVED_NAMES:
        name = "_" + name
    return name or "file"


def _unique_candidates(name: str):
    yield name
    stem, ext = os.path.splitext(name)
    for i in range(1, 10000):
        yield f"{stem} ({i}){ext}"
    yield f"{stem} ({uuid.uuid4().hex[:8]}){ext}"


@dataclass
class Session:
    id: str
    kind: str                 # "webrtc" | "stream" | "fallback"
    device: str = ""
    ip: str = ""
    route: str = ""
    since: float = field(default_factory=time.time)
    pc: object = None
    via: str = ""
    last_seen: float = field(default_factory=time.monotonic)
    created: float = field(default_factory=time.monotonic)
    refresh_at: float = 0.0   # 上次因 refresh 要求出關鍵格的時間
    channel: object = None
    notified: bool = False
    cid: str = ""             # MQTT 交握的客戶端 id (被踢時一併封鎖)
    note: str = ""            # 用戶端回報「為何沒走 WebRTC」(info.why)
    stream: object = None     # kind="stream" 的 _Stream
    audio: bool = False       # v2.4：觀看端開了喇叭 ({"t":"audio","on":true})
    audio_track: object = None   # kind="webrtc" 的 audio.LoopbackTrack (offer 有要音訊時)

    def to_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "device": self.device, "ip": self.ip,
                "route": self.route, "since": int(self.since), "note": self.note, "audio": self.audio}


def _num(v):
    """JSON 數字 (排除 bool / NaN / 無限大)；不合法回 None。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) else None


def _put_drop_oldest(q: asyncio.Queue, item) -> None:
    """放進佇列；滿了先丟最舊的 (即時聲音寧可跳一小段也不要延遲累積)。"""
    if q.full():
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
    q.put_nowait(item)


class _Stream:
    """一條 /api/stream/ws 的送出端：等新畫面 → 背壓檢查 → AIMD 調速 → 編碼 (執行緒) → 送出。
    同一時間只有一格在編/送；寫入緩衝太滿就跳格，下一次編的是當下最新的畫面。"""

    def __init__(self, server, sess: Session, ws, transport):
        self.server = server
        self.sess = sess
        self.ws = ws
        self.transport = transport
        self.task = None
        self.closing = False
        self.enc = None
        self.enc_sent = None          # 已告知用戶端的編碼器名稱
        self.force_key = True
        self.key_at = 0.0             # 上次接受用戶端要求關鍵格的時間
        self.key_pending = False      # 節流期間收到的關鍵格要求 (時間到就出)
        self.stats = None             # (monotonic, q, fps)
        self.stats_mark = (time.monotonic(), 0)   # (上次 stats 時間, 當時已送格數)
        self.stats_congested = False  # 上次 stats 判定的壅塞
        self.backlog = 0.0            # 估計還在路上 (通道/核心緩衝) 排隊的格數
        self.hold_until = 0.0         # 暫停送出到何時 (讓用戶端消化路上排隊的畫面)
        self.hold_drain = 0.0         # 這次暫停期間用戶端應該消化掉的格數 (暫停結束後從 backlog 扣掉)
        self.skip_at = 0.0            # 上次計入「跳過」的時間 (每個影格間隔只算一格)
        self.preset = None            # 目前套用的畫質 key
        self.bitrate = 0
        self.max_bitrate = 0
        self.down_at = 0.0            # 上次降速
        self.clean_since = None       # 開始順暢的時間
        self.congest_since = None     # 開始壅塞的時間
        self.high_since = None        # 寫入緩衝開始偏高的時間
        self.sent_times = deque()     # 最近送出影格的時間 (算送出 fps)
        self.t0 = time.monotonic()
        self.last_pts = -1
        self.frames = self.skipped = self.bytes = 0
        self.audio_want = False       # v2.4：用戶端要聲音
        self.audio_tok = None         # AudioHub 訂閱
        self.audio_q = None           # asyncio.Queue[(pcm, t)]
        self.audio_task = None
        self.audio_sent = 0
        self._tune_socket()

    # ---------------------------------------------------- 傳輸層

    def _tune_socket(self):
        try:
            sock = self.transport.get_extra_info("socket") if self.transport is not None else None
            if sock is not None:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, STREAM_SNDBUF)
        except (OSError, AttributeError, ValueError):
            log.debug("設定串流 socket 送出緩衝失敗", exc_info=True)

    def buffered(self) -> int:
        """傳輸層還沒送出的位元組 (TLS 另加底層 TCP transport 的緩衝)。"""
        t = self.transport
        if t is None:
            return 0
        try:
            n = t.get_write_buffer_size()
        except Exception:
            return 0
        inner = getattr(getattr(t, "_ssl_protocol", None), "_transport", None)
        if inner is not None and inner is not t:
            try:
                n += inner.get_write_buffer_size()
            except Exception:
                pass
        return n

    async def send_json(self, obj) -> bool:
        if self.ws.closed:
            return False
        try:
            await self.ws.send_str(json.dumps(obj, ensure_ascii=False))
            return True
        except (ConnectionError, RuntimeError):
            return False

    # ---------------------------------------------------- 用戶端訊息

    def active(self) -> bool:
        """還能處理這條連線的輸入嗎 (被踢 / 被同 sid 取代 / 正在關閉後一律忽略)。"""
        srv, sid = self.server, self.sess.id
        return not self.closing and srv.sessions.get(sid) is self.sess and not srv._is_kicked(sid)

    async def on_text(self, data: str):
        if not self.active():
            return
        self.sess.last_seen = time.monotonic()
        try:
            obj = json.loads(data)
        except (ValueError, RecursionError):      # 格式錯誤 / 巢狀太深：忽略
            return
        if isinstance(obj, dict):
            obj = [obj]
        if not isinstance(obj, list):
            return
        events = []
        for ev in obj[:MAX_EVENTS]:
            t = ev.get("t") if isinstance(ev, dict) else None
            if t == "key":
                self.request_key()
            elif t == "stats":
                self.on_stats(ev)
            else:
                events.append(ev)
        if events:
            for reply in self.server._handle_events(self.sess, events):
                await self.send_json(reply)

    # ---------------------------------------------------- 聲音 (v2.4，flags bit1)

    def set_audio(self, on: bool):
        self.audio_want = bool(on)
        self.sync_audio()

    def sync_audio(self):
        """依「用戶端要不要 + 控制台總開關 + 擷取可用」開關訂閱；沒人要就不擷取。"""
        hub = self.server.audio_hub
        on = (self.audio_want and not self.closing and hub is not None and hub.available
              and self.server.store.settings.share_audio)
        if on and self.audio_tok is None:
            loop = asyncio.get_running_loop()
            q = self.audio_q = asyncio.Queue(maxsize=AUDIO_QUEUE)

            def push(pcm, t, q=q):
                loop.call_soon_threadsafe(_put_drop_oldest, q, pcm)

            self.audio_tok = hub.subscribe(push)
            self.audio_task = self.server._spawn(self._audio_loop(q))
        elif not on and self.audio_tok is not None:
            self._stop_audio()

    def _stop_audio(self):
        hub = self.server.audio_hub
        if hub is not None:
            hub.unsubscribe(self.audio_tok)
        self.audio_tok = None
        task, self.audio_task = self.audio_task, None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _audio_loop(self, q):
        """Opus 編碼後交錯送出 [0x02][pts][Opus]；不經過視訊的背壓/跳格，寫入緩衝太滿就丟這一塊 (聲音不排隊)。"""
        try:
            enc = paudio.OpusEncoder()
        except Exception:
            log.warning("Opus 編碼器無法使用，不分享聲音", exc_info=True)
            return
        try:
            while not self.closing and not self.ws.closed:
                pcm = await q.get()
                if self.buffered() >= STREAM_BUF_SKIP:
                    continue
                pts = int((time.monotonic() - self.t0) * 1_000_000)
                for pkt in enc.encode(pcm):
                    await self.ws.send_bytes(struct.pack(">BQ", 2, pts) + pkt)
                    self.audio_sent += 1
        except asyncio.CancelledError:
            raise
        except (ConnectionError, RuntimeError) as e:
            log.debug("聲音送出中斷：%s", e)
        except Exception:
            log.exception("聲音編碼/送出失敗")

    def request_key(self):
        # 用戶端剛清空解碼佇列：路上排隊的估計與暫停都不再成立，關鍵格也不該被暫停擋住
        self.backlog = self.hold_drain = self.hold_until = 0.0
        if self.force_key:
            return                                    # 還沒送出的關鍵格就能滿足這次要求
        now = time.monotonic()
        if now - self.key_at >= STREAM_KEY_MIN:       # 防止每格都要關鍵格
            self.key_at = now
            self.force_key = True
        else:
            self.key_pending = True                   # 節流中：時間到再出，不能丟 (用戶端只要一次)

    def _promote_key(self, now: float):
        if self.key_pending and now - self.key_at >= STREAM_KEY_MIN:
            self.key_pending = False
            self.key_at = now
            self.force_key = True

    def _key_wait(self, now: float, timeout: float) -> float:
        """等新畫面的逾時：有延後的關鍵格要求時醒來得早一點。"""
        if self.key_pending:
            return min(timeout, max(0.01, self.key_at + STREAM_KEY_MIN - now))
        return timeout

    def on_stats(self, ev: dict):
        """用戶端回報 {q, fps}。經 Cloudflare 通道 (或核心緩衝很大) 時排隊發生在主機看不到的地方，
        只能從「送出幾格 vs 用戶端顯示幾格」估計路上排隊的格數 (backlog)：
        排隊估計 > 0.15 秒 (或顯示 fps < 送出 × 0.6) → 壅塞降速；> 0.25 秒 → 暫停送出讓用戶端追上。"""
        q, fps = _num(ev.get("q")), _num(ev.get("fps"))
        if q is None and fps is None:
            return
        now = time.monotonic()
        self.stats = (now, q, fps)
        mark, self.stats_mark = self.stats_mark, (now, self.frames)
        if fps is None or fps < 1:              # 分頁在背景 / 畫面靜止：不判斷，估計歸零
            self.stats_congested = False
            self.backlog = self.hold_drain = 0.0
            return
        period = now - mark[0]
        if period < 0.2:
            self.stats_mark = mark              # 太密：併到下一則一起算
            return
        if period > STREAM_STATS_TTL * 2:       # 太久沒回報 (背景分頁計時器被節流)：重新起算
            self.stats_congested = False
            return
        sent = self.frames - mark[1]
        rate = sent / period
        deficit = sent - fps * period           # 這段期間送出但還沒顯示的格數
        if rate >= 10 and fps < rate * STREAM_FPS_SLACK:
            self.backlog += max(0.0, deficit)
        else:                                   # 跟得上 / 正在消化：只往下修
            self.backlog = max(0.0, self.backlog + min(0.0, deficit))
        if self.hold_drain and now >= self.hold_until:
            # 暫停結束：真的在路上排隊的格數，暫停期間用戶端會顯示掉 (上面 deficit 為負已扣)；
            # 用戶端自己丟掉的格 (解碼器重置、等關鍵格) 永遠不會顯示，差額不會回來，這裡補扣
            self.backlog = max(0.0, self.backlog - max(0.0, self.hold_drain + min(0.0, deficit)))
            self.hold_drain = 0.0
        self.backlog = min(self.backlog, fps * STREAM_BACKLOG_MAX_S)
        delay = self.backlog / fps              # 估計排隊秒數
        self.stats_congested = delay > STREAM_QUEUE_CONGEST or (rate >= 10 and fps < rate * STREAM_FPS_RATIO)
        if delay > STREAM_HOLD_S:
            hold = min(STREAM_HOLD_MAX, delay)
            self.hold_until = now + hold
            self.hold_drain = fps * hold

    def holding(self) -> bool:
        return time.monotonic() < self.hold_until

    # ---------------------------------------------------- 調速

    def _apply_preset(self, s):
        key = getattr(s, "quality", "")
        if key == self.preset:
            return
        preset = config.QUALITY_PRESETS.get(key) or config.QUALITY_PRESETS["balanced"]
        self.preset = key
        br = int(preset.get("bitrate", 4_000_000))
        self.max_bitrate = max(br, int(preset.get("max_bitrate", br)))
        self._set_bitrate(br)
        self.clean_since = self.congest_since = self.high_since = None

    def _set_bitrate(self, br):
        br = int(max(STREAM_MIN_BITRATE, min(self.max_bitrate or br, br)))
        if br == self.bitrate:
            return
        first = self.bitrate == 0
        self.bitrate = br
        if self.enc is not None:
            self.enc.set_bitrate(br)
        if not first:          # 僅供顯示；起始值不送 (第一則訊息必須是 enc)
            self.server._spawn(self.send_json({"t": "rate", "kbps": round(br / 1000)}))

    def sent_fps(self, now: float) -> float:
        while self.sent_times and now - self.sent_times[0] > 2.0:
            self.sent_times.popleft()
        return len(self.sent_times) / 2.0

    def congested(self, now: float, buf: int) -> bool:
        limit = max(STREAM_CONGEST_MIN, self.bitrate / 8 * STREAM_CONGEST_S)
        if buf > limit:
            if self.high_since is None:
                self.high_since = now
        else:
            self.high_since = None
        if self.high_since is not None and now - self.high_since >= STREAM_HIGH_HOLD:
            return True
        st = self.stats
        if st is not None and now - st[0] <= STREAM_STATS_TTL:
            q = st[1]
            if (q is not None and q > STREAM_CLIENT_Q) or self.stats_congested:
                return True
        return False

    def adapt(self, now: float, buf: int):
        """AIMD：壅塞 ×0.75 (最多每秒一次，下限 800kbps)；連續順暢 5 秒 ×1.10 (上限畫質 max_bitrate)；
        壅塞超過 2 秒，解除後強制關鍵格。"""
        if self.congested(now, buf):
            self.clean_since = None
            if self.congest_since is None:
                self.congest_since = now
            if now - self.down_at >= STREAM_DOWN_INTERVAL and self.bitrate > STREAM_MIN_BITRATE:
                self.down_at = now
                self._set_bitrate(self.bitrate * STREAM_DOWN)
            return
        if self.congest_since is not None:
            if now - self.congest_since > STREAM_KEY_AFTER:
                self.force_key = True             # 用戶端從乾淨的畫面重來
            self.congest_since = None
        if self.clean_since is None:
            self.clean_since = now
        elif now - self.clean_since >= STREAM_UP_AFTER:
            self.clean_since = now
            if self.bitrate < self.max_bitrate and self.sent_fps(now) >= 5:   # 有在送才往上試
                self._set_bitrate(self.bitrate * STREAM_UP)

    # ---------------------------------------------------- 送出迴圈

    def start(self):
        self.task = self.server._spawn(self.run())

    def _pts(self, now: float) -> int:
        pts = max(self.last_pts + 1, int((now - self.t0) * 1_000_000))
        self.last_pts = pts
        return pts

    async def run(self):
        srv = self.server
        g = srv.grabber
        self._apply_preset(srv.store.settings)
        self.enc = pdh264.StreamEncoder(lambda: effective_fps(srv.store.settings), self.bitrate)
        last_fid, last_t, changed_at = None, 0.0, 0.0
        try:
            while not self.ws.closed and not self.closing:
                s = srv.store.settings
                self._apply_preset(s)
                interval = 1.0 / effective_fps(s)
                g.demand()
                ev = srv._frame_waiter()          # 先拿等待物件再讀 frame_id，不會漏掉中間的新畫面
                now = time.monotonic()
                self._promote_key(now)
                wait = last_t + interval * 0.9 - now
                if wait > 0:                      # 節奏上限 = 有效 fps
                    await asyncio.sleep(wait)
                    continue
                if g.frame is None:
                    await srv._wait_on(ev, 0.5)
                    continue
                fresh = g.frame_id != last_fid
                if not fresh and not self.force_key:
                    if now - changed_at > STREAM_REFINE_S:
                        await srv._wait_on(ev, self._key_wait(now, 0.5))     # 畫面沒變：等下一張
                        continue
                    if now - last_t < interval * 2:       # 補畫質的重複格放慢一點，新畫面優先
                        await srv._wait_on(ev, last_t + interval * 2 - now)
                        continue
                buf = self.buffered()
                self.adapt(now, buf)
                # 寫入緩衝太滿就跳格；暫停 (消化路上排隊) 擋不住關鍵格：用戶端剛重置解碼器，沒有東西要消化
                if buf >= STREAM_BUF_SKIP or (self.holding() and not self.force_key):
                    if now - self.skip_at >= interval:    # 每 10ms 檢查一次，但每個影格間隔只算跳過一格
                        self.skip_at = now
                        self.skipped += 1
                    await asyncio.sleep(min(interval, 0.01))
                    continue
                lock = getattr(g, "_lock", None)
                if lock is not None:
                    with lock:
                        fid, img = g.frame_id, g.frame
                else:
                    fid, img = g.frame_id, g.frame
                if fid != last_fid:
                    changed_at = now
                last_fid, last_t = fid, now
                yuv = await webrtc._to_i420(g, fid, img)
                force, self.force_key = self.force_key, False
                pts = self._pts(now)
                is_key, data = await asyncio.to_thread(self.enc.encode, yuv, force)
                if self.ws.closed or self.closing:
                    break
                if not data:
                    continue
                if self.enc.name != self.enc_sent:      # 執行中退回 libx264：告知用戶端
                    self.enc_sent = self.enc.name
                    if not await self.send_json({"t": "enc", "name": self.enc.name}):
                        break
                await self.ws.send_bytes(struct.pack(">BQ", 1 if is_key else 0, pts) + data)
                self.frames += 1
                self.bytes += len(data)
                self.sent_times.append(time.monotonic())
        except asyncio.CancelledError:
            raise
        except (ConnectionError, RuntimeError) as e:
            log.debug("串流送出中斷：%s", e)
        except Exception:
            log.exception("串流編碼/送出失敗")
        finally:
            if not self.closing:
                self.close()
            self._release_encoder()

    def _release_encoder(self):
        """立刻釋放編碼器 (NVENC 同時 session 數有上限，不能等 GC)。編碼中的執行緒持有自己的參考，
        編完那一格才真正釋放。"""
        enc = self.enc
        if enc is not None:
            enc.close()

    def close(self):
        """非阻塞：停止送出迴圈、背景關閉 WebSocket。"""
        if self.closing:
            return
        self.closing = True
        task = self.task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        self._stop_audio()
        log.info("串流結束：%s %s，送出 %d 格 (%.1f MB)、跳過 %d 格，最後位元率 %d kbps",
                 self.sess.device or "?", self.sess.ip, self.frames, self.bytes / 1e6,
                 self.skipped, self.bitrate // 1000)
        if not self.ws.closed:
            self.server._spawn(self._close_ws())
        self._release_encoder()

    async def _close_ws(self):
        try:
            await asyncio.wait_for(self.ws.close(), 3)
        except Exception:
            pass

    async def send_kicked(self):
        try:
            await asyncio.wait_for(self.send_json({"t": "kicked"}), 1)
        except Exception:
            pass


class Server:
    def __init__(self, *, store, grabber, controller, relay, get_status, on_sessions_changed=None,
                 on_event=None, admin_actions=None, get_ice=None, turn_test=None, audio_hub=None):
        self.store = store
        self.audio_hub = audio_hub    # v2.4：audio.AudioHub (None = 不分享聲音)
        self.grabber = grabber
        self.controller = controller
        self.relay = relay
        self.get_status = get_status
        self.on_sessions_changed = on_sessions_changed
        self.on_event = on_event
        self.admin_actions = admin_actions if admin_actions is not None else {}
        self.get_ice = get_ice        # () -> list[dict]：額外 ICE (Cloudflare TURN)；可能連網，在執行緒呼叫
        self.turn_test = turn_test    # () -> {"ok","error"?,"servers"}：控制台「測試 TURN」
        self.sessions: dict[str, Session] = {}
        self.limiter = security.RateLimiter()
        self.frame_timeout = FRAME_TIMEOUT
        self._blocked = None          # 上次的 input_block() 結果 (變了才記日誌)
        self._kicked: dict[str, float] = {}       # session id -> 到期 (monotonic)
        self._kick_gen = 0                         # kick(None) 次數：協商中的 offer 完成時據此作廢
        self._pending_offers = 0                   # 正在協商中的 WebRTC (先佔名額)
        self._loop = None
        self._frame_event = None
        self._sweeper = None
        self._running_apps = 0
        self._monitors = (0.0, [])
        self._tasks = set()

    # ------------------------------------------------------------ app 組裝

    def _base_app(self, via: str) -> web.Application:
        app = web.Application(middlewares=[self._guard], client_max_size=2 * CLIPBOARD_MAX + 4096)
        app[VIA_KEY] = via
        app.on_response_prepare.append(self._on_prepare)
        app.on_startup.append(self._on_startup)
        app.on_cleanup.append(self._on_cleanup)
        app.router.add_get("/", self.page_client)
        app.router.add_get("/static/{name}", self.static)
        app.router.add_get("/ping", self.ping)
        app.router.add_get("/api/config", self.api_config)
        app.router.add_post("/api/offer", self.api_offer)
        app.router.add_get("/api/frame", self.api_frame)
        app.router.add_post("/api/input", self.api_input)
        app.router.add_get("/api/clipboard", self.api_clipboard_get)
        app.router.add_post("/api/clipboard", self.api_clipboard_set)
        app.router.add_post("/api/upload", self.api_upload)
        app.router.add_post("/api/monitor", self.api_monitor)
        app.router.add_post("/api/quality", self.api_quality)
        app.router.add_get("/api/phone/ws", self.api_phone_ws)
        app.router.add_get("/api/stream/ws", self.api_stream_ws)
        return app

    def remote_app(self, *, via: str = "lan") -> web.Application:
        """給 lan / tunnel listener；via="tunnel" 時才採信 CF-Connecting-IP。"""
        if via not in ("lan", "tunnel"):
            raise ValueError(via)
        return self._base_app(via)

    def local_app(self) -> web.Application:
        app = self._base_app("local")
        app.router.add_get("/admin", self.page_admin)
        app.router.add_get("/phone", self.page_phone)
        app.router.add_get("/api/admin/status", self.admin_status)
        app.router.add_get("/api/admin/qr.png", self.admin_qr)
        app.router.add_post("/api/admin/settings", self.admin_settings)
        app.router.add_post("/api/admin/reset-pairing", self.admin_reset_pairing)
        app.router.add_post("/api/admin/kick", self.admin_kick)
        app.router.add_post("/api/admin/action", self.admin_action)
        app.router.add_post("/api/admin/turn-test", self.admin_turn_test)
        return app

    async def _on_startup(self, app):
        self._running_apps += 1
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        if self.grabber is not None and getattr(self.grabber, "on_new_frame", None) is None:
            self.grabber.on_new_frame = self.notify_frame
        if self._sweeper is None or self._sweeper.done():
            self._sweeper = asyncio.ensure_future(self._sweep_loop())

    async def _on_cleanup(self, app):
        self._running_apps -= 1
        if self._running_apps <= 0 and self._sweeper is not None:
            self._sweeper.cancel()
            self._sweeper = None

    # ------------------------------------------------------------ middleware / 標頭

    @web.middleware
    async def _guard(self, request, handler):
        if not request.path.startswith("/api/"):
            return await handler(request)
        via = request.app[VIA_KEY]
        if via == "local" and request.url.host not in LOCAL_HOSTS:
            return _error(403, "forbidden")     # 防 DNS rebinding：本機 listener 只接受 127.0.0.1/localhost
        if via == "local" and self._cross_site(request):
            # 任何網站都能對 127.0.0.1 發 no-cors GET：先拒絕、不計失敗，免得把本機控制台封鎖
            return _error(403, "forbidden")
        ip = security.client_ip(request, trust_cf=(via == "tunnel"))
        request[IP_KEY] = ip
        is_ws = request.headers.get("Upgrade", "").lower() == "websocket"
        # 金鑰只走 header；WebSocket 無法帶 header 才用 ?key=
        provided = request.headers.get("X-PD-Key")
        if provided is None and is_ws:
            provided = request.query.get("key")
        key_ok = security.check_key(provided, self.store.settings.access_key)
        # 本機 listener 帶正確金鑰一律放行 (就算 127.0.0.1 被封鎖)；遠端照常先查封鎖
        if not (via == "local" and key_ok) and self.limiter.is_blocked(ip):
            return _error(429, "blocked")
        if not key_ok:
            self.limiter.fail(ip)
            return _error(401, "unauthorized")
        self.limiter.success(ip)
        if (request.method == "POST" or is_ws) and not security.origin_ok(request):
            return _error(403, "forbidden")
        sid = request.headers.get("X-PD-Session")
        if sid and self._is_kicked(sid):
            return _error(403, "kicked")
        try:
            return await handler(request)
        except BadRequest as e:
            return _error(400, str(e) or "bad_request")

    @staticmethod
    def _cross_site(request) -> bool:
        """瀏覽器標示為跨站的請求 (Sec-Fetch-Site)，或 Origin 與 Host 不符。"""
        if (request.headers.get("Sec-Fetch-Site") or "").lower() == "cross-site":
            return True
        return request.headers.get("Origin") is not None and not security.origin_ok(request)

    async def _on_prepare(self, request, response):
        h = response.headers
        h.setdefault("Referrer-Policy", "no-referrer")
        h.setdefault("X-Content-Type-Options", "nosniff")
        if request.path.startswith("/api/"):
            h["Cache-Control"] = "no-store"
        if (response.content_type or "").startswith("text/html"):
            h["Content-Security-Policy"] = CSP
            h.setdefault("X-Frame-Options", "DENY")
            h.setdefault("Cache-Control", "no-cache")

    # ------------------------------------------------------------ 工具

    @staticmethod
    async def _json(request, kind=dict):
        try:
            data = json.loads(await request.text())
        except (ValueError, UnicodeDecodeError):
            raise BadRequest("invalid_json") from None
        if not isinstance(data, kind):
            raise BadRequest("invalid_body")
        return data

    def _emit(self, title, message):
        if self.on_event:
            try:
                self.on_event(title, message)
            except Exception:
                log.exception("on_event 失敗")

    def _sessions_changed(self):
        if self.on_sessions_changed:
            try:
                self.on_sessions_changed([s.to_dict() for s in self.sessions.values()])
            except Exception:
                log.exception("on_sessions_changed 失敗")

    def _spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _is_kicked(self, sid) -> bool:
        exp = self._kicked.get(sid)
        if exp is None:
            return False
        if exp < time.monotonic():
            self._kicked.pop(sid, None)
            return False
        return True

    def _notify_connect(self, sess: Session):
        if sess.notified or sess.id not in self.sessions:
            return
        sess.notified = True
        log.info("裝置已連線：%s %s %s", sess.device or "?", sess.ip, sess.kind)
        if self.store.settings.notify_on_connect:
            self._emit("裝置已連線", f"{sess.device or '未知裝置'}（{sess.ip}）")

    def _release(self, owner=None):
        """owner=None 放開全部；否則只放開該 session 按住的鍵/滑鼠鍵。"""
        try:
            if owner is None:
                self.controller.release_all()
            else:
                self.controller.release_all(owner=owner)
        except Exception:
            log.exception("release_all 失敗")

    async def _monitor_list(self) -> list:
        ts, mons = self._monitors
        if time.monotonic() - ts > 5.0 or not mons:
            try:
                mons = await asyncio.to_thread(capture.list_monitors)
            except Exception:
                log.exception("list_monitors 失敗")
                mons = mons or []
            self._monitors = (time.monotonic(), mons)
        return mons

    # ------------------------------------------------------------ 影格通知

    def notify_frame(self):
        """擷取執行緒有新影格時呼叫 (執行緒安全)。"""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._pulse)
            except RuntimeError:
                pass

    def _pulse(self):
        if self._frame_event is not None:
            self._frame_event.set()
            self._frame_event = None

    async def _wait_frame(self, timeout):
        await self._wait_on(self._frame_waiter(), timeout)

    def _frame_waiter(self) -> asyncio.Event:
        """下一張新影格會 set 的 Event (先拿再讀 frame_id，才不會漏掉中間的通知)。"""
        if self._frame_event is None:
            self._frame_event = asyncio.Event()
        return self._frame_event

    @staticmethod
    async def _wait_on(ev: asyncio.Event, timeout):
        if ev.is_set():
            return
        try:
            await asyncio.wait_for(ev.wait(), max(0.0, timeout))
        except asyncio.TimeoutError:
            pass

    # ------------------------------------------------------------ Session

    def _add_session(self, sess: Session):
        self.sessions[sess.id] = sess
        self._sessions_changed()

    async def _remove_session(self, sid: str):
        sess = self.sessions.pop(sid, None)
        if sess is None:
            return
        log.info("連線結束：%s %s（%d 秒，%s）", sess.device or "?", sess.ip,
                 time.monotonic() - sess.created, getattr(sess.pc, "connectionState", "") or sess.kind)
        st, sess.stream = sess.stream, None       # 拆掉 Session ↔ _Stream 的循環參考
        if st is not None:
            st.close()
        at, sess.audio_track = sess.audio_track, None
        if at is not None:
            at.stop()                    # 取消 AudioHub 訂閱 (沒人聽就停止擷取)                   # 非阻塞：停止送出、背景關閉 WebSocket、釋放編碼器
        if sess.pc is not None:
            try:
                await sess.pc.close()
            except Exception:
                pass
        # 只放開這個 session 按住的輸入，別打斷其他人正在拖曳；全部斷線就全放開
        self._release(None if not self.sessions else sid)
        self._sessions_changed()

    def _fallback_session(self, request) -> Session:
        """依 X-PD-Session 找到 (或建立) fallback session，並更新最後活動時間。"""
        sid = request.headers.get("X-PD-Session", "")
        if not SESSION_RE.match(sid):
            raise BadRequest("session")
        sess = self.sessions.get(sid)
        if sess is None:
            if sum(1 for s in self.sessions.values() if s.kind == "fallback") >= MAX_FALLBACK:
                raise web.HTTPServiceUnavailable(text=json.dumps({"error": "too_many"}),
                                                 content_type="application/json")
            sess = Session(id=sid, kind="fallback", ip=request[IP_KEY], via=request.app[VIA_KEY])
            self._add_session(sess)
            asyncio.get_running_loop().call_later(NOTIFY_DELAY, self._notify_connect, sess)
        sess.last_seen = time.monotonic()
        return sess

    def _handle_events(self, sess: Session | None, events) -> list:
        """處理輸入事件 (資料通道與 /api/input 共用)；回傳要回給客戶端的訊息。"""
        if isinstance(events, dict):
            events = [events]
        if not isinstance(events, list):
            return []
        replies, changed = [], False
        allow = self.store.settings.allow_control
        for ev in events[:MAX_EVENTS]:
            if not isinstance(ev, dict):
                continue
            t = ev.get("t")
            if t == "ping":
                pong = {"t": "pong", "ts": ev.get("ts")}
                blk = self._input_block(allow)
                if blk:
                    pong["blk"] = blk                # v2.5.1：告訴觀看端現在為什麼不能操控
                replies.append(pong)
            elif t == "refresh":                     # v2.5.1：觀看端收到資料但解不出新畫面
                self._refresh_video(sess)
            elif t == "audio":
                if sess is None:
                    continue
                on = ev.get("on") is True
                if on != sess.audio:
                    sess.audio, changed = on, True
                    log.info("%s %s %s聲音", sess.device or "?", sess.ip, "開啟" if on else "關閉")
                if sess.audio_track is not None:
                    sess.audio_track.set_enabled(on)
                if sess.stream is not None:
                    sess.stream.set_audio(on)
            elif t == "info":
                if sess is None:
                    continue
                mode, device = ev.get("mode"), ev.get("device")
                if isinstance(mode, str) and clean_label(mode) != sess.route:
                    sess.route, changed = clean_label(mode), True
                device = clean_label(device)
                if device and device != sess.device:
                    sess.device, changed = device, True
                why = clean_label(ev.get("why"))
                if why in WHY_CODES and why != sess.note:     # 只收文件列出的值 (其他忽略，免得洗日誌)
                    # 診斷「在家卻走備援」：用戶端回報 WebRTC 為何沒成功
                    sess.note, changed = why, True
                    log.info("未走 WebRTC 直連 (%s)：%s %s，改用 %s", why, sess.device or "?", sess.ip,
                             sess.route or sess.kind)
                if sess.kind in ("fallback", "stream"):
                    self._notify_connect(sess)
            elif t == "cursor":                      # v2.5：放大時觀看端的畫面跟著游標
                pos = self.controller.cursor() if allow else None
                if pos is not None:
                    replies.append({"t": "cursor", "x": round(pos[0], 4), "y": round(pos[1], 4)})
            elif allow:
                try:
                    self.controller.handle(ev, owner=sess.id if sess is not None else None)
                except Exception:
                    log.exception("controller.handle 失敗")
        if changed:
            self._sessions_changed()
        return replies

    def _input_block(self, allow: bool) -> str:
        """"secure" (UAC / 鎖定畫面)、"elevated" (前景視窗是系統管理員權限) 或 ""。"""
        fn = getattr(self.controller, "input_block", None)
        try:
            kind = fn() if fn is not None else None
        except Exception:
            log.debug("檢查輸入限制失敗", exc_info=True)
            return ""
        if kind != self._blocked:
            self._blocked = kind
            log.info("電腦畫面狀態：%s", {"secure": "UAC 或鎖定畫面 (畫面停住、無法遙控)",
                                          "elevated": "前景視窗以系統管理員身分執行 (無法遙控該視窗)"}.get(kind, "可以遙控"))
        return kind if kind == "secure" or (kind and allow) else ""

    @staticmethod
    def _refresh_video(sess: Session | None):
        now = time.monotonic()
        if sess is None or sess.pc is None or now - sess.refresh_at < REFRESH_MIN:
            return
        sess.refresh_at = now
        webrtc.request_keyframe(sess.pc)

    async def _drop_replaced(self, sess: Session):
        """同一支手機重新連上了：舊的那條已經沒用，別再對它送畫面 (否則要等約 30 秒才逾時)。"""
        for s in list(self.sessions.values()):
            if s is not sess and s.kind == "webrtc" and s.cid == sess.cid and s.created < sess.created:
                await self._remove_session(s.id)

    async def _sweep_loop(self):
        while True:
            await asyncio.sleep(SWEEP_INTERVAL)
            try:
                await self._sweep()
            except Exception:
                log.exception("session 清理失敗")

    async def _sweep(self):
        now = time.monotonic()
        for sid, s in list(self.sessions.items()):
            if s.kind == "fallback" and now - s.last_seen > SESSION_TIMEOUT:
                await self._remove_session(sid)
            elif (s.kind == "webrtc" and now - s.last_seen > CONNECT_TIMEOUT
                  and getattr(s.pc, "connectionState", "") in ("new", "connecting")):
                await self._remove_session(sid)
            elif s.kind == "stream" and (s.stream is None or s.stream.ws.closed):
                await self._remove_session(sid)
        for sid, exp in list(self._kicked.items()):
            if exp < now:
                self._kicked.pop(sid, None)

    async def kick(self, session_id: str | None) -> None:
        targets = list(self.sessions) if session_id is None else [session_id]
        if session_id is None:
            self._kick_gen += 1                    # 正在協商 (還沒進 sessions) 的 offer 也一併作廢
        exp = time.monotonic() + KICK_TTL
        for sid in targets:              # 先全部標記：送 kicked 等待期間，其他目標的輸入也立刻被擋
            self._kicked[sid] = exp
        for sid in targets:
            sess = self.sessions.get(sid)
            if sess is None:
                continue
            if sess.cid:
                self._kicked["cid:" + sess.cid] = exp    # MQTT 客戶端沒有 X-PD-Session，改以 cid 擋
            ch = sess.channel
            if ch is not None and getattr(ch, "readyState", "") == "open":
                try:
                    ch.send(json.dumps({"t": "kicked"}))    # 讓客戶端停止自動重連
                except Exception:
                    pass
            if sess.stream is not None:
                await sess.stream.send_kicked()
            log.info("中斷連線：%s %s", sess.device or "?", sess.ip)
            await self._remove_session(sid)
        if session_id is None:
            try:
                await self.relay.close_phone()
            except Exception:
                log.exception("中斷手機分享失敗")

    async def close(self) -> None:
        if self._sweeper is not None:
            self._sweeper.cancel()
            self._sweeper = None
        for sid in list(self.sessions):
            await self._remove_session(sid)
        try:
            await self.relay.close_all()
        except Exception:
            log.exception("relay.close_all 失敗")
        for t in list(self._tasks):
            t.cancel()
        self._release()

    # ------------------------------------------------------------ 公開頁面

    async def _html(self, name):
        path = paths.resource_path("web", name)
        try:
            body = await asyncio.to_thread(path.read_bytes)
        except OSError:
            raise web.HTTPNotFound() from None
        return web.Response(body=body, content_type="text/html", charset="utf-8")

    async def page_client(self, request):
        return await self._html("client.html")

    async def page_admin(self, request):
        return await self._html("admin.html")

    async def page_phone(self, request):
        return await self._html("phone.html")

    async def static(self, request):
        name = request.match_info["name"]
        ctype = STATIC_FILES.get(name)
        if ctype is None:
            raise web.HTTPNotFound()
        try:
            body = await asyncio.to_thread(paths.resource_path("web", name).read_bytes)
        except OSError:
            raise web.HTTPNotFound() from None
        return web.Response(body=body, content_type=ctype, headers={"Cache-Control": "max-age=3600"})

    async def ping(self, request):
        return web.json_response({"app": "PocketDesk", "version": __version__,
                                  "name": self.store.settings.device_name},
                                 headers={"Access-Control-Allow-Origin": "*"})

    # ------------------------------------------------------------ remote API

    async def _ice(self) -> list:
        """STUN + 手動 TURN + 主機提供的額外 ICE (Cloudflare TURN 臨時憑證)。"""
        s = self.store.settings
        extra = []
        if self.get_ice is not None:
            try:
                extra = list(await asyncio.to_thread(self.get_ice) or [])
            except Exception:
                log.exception("取得 TURN 憑證失敗")
        if not extra:
            return webrtc.ice_servers(s)
        try:
            return webrtc.ice_servers(s, extra)
        except TypeError:       # 舊版 ice_servers(settings) 沒有 extra 參數
            return webrtc.ice_servers(s) + extra

    async def config_dict(self) -> dict:
        """GET /api/config 與資料通道 RPC "config" 共用。"""
        s = self.store.settings
        return {
            "name": s.device_name, "version": __version__, "control": s.allow_control,
            "monitors": await self._monitor_list(), "monitor": s.monitor, "quality": s.quality,
            "qualities": {k: v["label"] for k, v in config.QUALITY_PRESETS.items()},
            "iceServers": await self._ice(),
            "audio": self.audio_available(),
        }

    def audio_available(self) -> bool:
        """用戶端要不要顯示喇叭按鈕：控制台總開關開著、而且這台電腦擷取得到聲音。"""
        hub = self.audio_hub
        return bool(self.store.settings.share_audio and hub is not None and hub.available)

    def sync_audio(self):
        """控制台改了聲音總開關：每條連線重新決定要不要擷取。"""
        for sess in list(self.sessions.values()):
            if sess.audio_track is not None:
                sess.audio_track.set_enabled(sess.audio)
            if sess.stream is not None:
                sess.stream.sync_audio()

    async def api_config(self, request):
        return web.json_response(await self.config_dict())

    async def api_offer(self, request):
        body = await self._json(request)
        sdp, typ = body.get("sdp"), body.get("type")
        if not isinstance(sdp, str) or typ != "offer":
            raise BadRequest("invalid_offer")
        try:
            res = await self.handle_offer(sdp, body.get("device"), ip=request[IP_KEY],
                                          via=request.app[VIA_KEY])
        except OfferError as e:
            if e.code == "too_many":
                return _error(503, "too_many")
            if e.code == "busy":
                return _error(403, "kicked")
            raise BadRequest("invalid_offer") from None
        return web.json_response(res)

    async def handle_offer(self, sdp, device, ip: str = "mqtt", via: str = "mqtt", cid: str = "") -> dict:
        """建立 WebRTC session (HTTP /api/offer 與 MQTT 交握共用)。
        回傳 {"sdp","type","session"}；拒絕時丟 OfferError。"""
        if not isinstance(sdp, str) or not sdp:
            raise OfferError("bad")
        if cid and self._is_kicked("cid:" + cid):
            raise OfferError("busy")
        # 協商 (ICE/STUN) 會 await 好幾秒：先佔名額，否則同時送來的 offer 都會通過檢查
        if sum(1 for s in self.sessions.values() if s.kind == "webrtc") + self._pending_offers >= MAX_WEBRTC:
            raise OfferError("too_many")
        device = clean_label(device)
        gen = self._kick_gen
        self._pending_offers += 1
        try:
            ice = await self._ice()
            track = webrtc.ScreenTrack(self.grabber, lambda: effective_fps(self.store.settings))
            atrack = None
            if self.audio_hub is not None:
                atrack = paudio.LoopbackTrack(self.audio_hub, lambda: self.audio_available())
            try:
                offer = {"sdp": sdp, "type": "offer"}
                if atrack is not None:
                    pc, answer = await webrtc.answer(offer, track, ice, audio_track=atrack)
                else:
                    pc, answer = await webrtc.answer(offer, track, ice)
            except ValueError:
                raise OfferError("bad") from None
            if self._kick_gen != gen or (cid and self._is_kicked("cid:" + cid)):
                # 協商期間被中斷全部連線 / 重設配對：不建立 session
                try:
                    await pc.close()
                except Exception:
                    log.debug("關閉作廢的連線失敗", exc_info=True)
                raise OfferError("busy")
            sess = self._finish_offer(pc, device, ip, via, cid)
            if atrack is not None and webrtc.has_audio(sdp):
                sess.audio_track = atrack
        finally:
            self._pending_offers -= 1
        return {"sdp": answer["sdp"], "type": answer["type"], "session": sess.id}

    def _finish_offer(self, pc, device, ip, via, cid="") -> Session:
        sess = Session(id=secrets.token_urlsafe(12), kind="webrtc", device=device,
                       ip=ip, pc=pc, via=via, cid=cid or "")

        @pc.on("datachannel")
        def on_datachannel(channel):
            if getattr(channel, "label", "input") == "file":
                self._file_channel(sess, channel)
            else:
                self._input_channel(sess, channel)

        @pc.on("connectionstatechange")
        async def on_state():
            state = pc.connectionState
            if state == "connected":
                self._notify_connect(sess)
                if sess.cid:
                    await self._drop_replaced(sess)
            elif state in ("failed", "closed"):
                await self._remove_session(sess.id)

        self._add_session(sess)
        return sess

    # ------------------------------------------------------------ 資料通道

    @staticmethod
    def _dc_send(channel, obj) -> bool:
        try:
            channel.send(json.dumps(obj, ensure_ascii=False))
            return True
        except Exception:
            return False

    def _input_channel(self, sess: Session, channel):
        """"input" 通道：輸入事件、ping/info、RPC；開通後先告知使用中的編碼器。"""
        sess.channel = channel

        @channel.on("message")
        def on_message(message):
            if not isinstance(message, str) or len(message) > MAX_RPC_MESSAGE:
                return
            try:
                events = json.loads(message)
            except ValueError:
                return
            if isinstance(events, dict) and events.get("t") == "rpc":
                self._spawn(self._rpc(sess, channel, events))
                return
            if len(message) > MAX_DC_MESSAGE:
                return
            if isinstance(events, list):
                rpcs = [e for e in events if isinstance(e, dict) and e.get("t") == "rpc"]
                if rpcs:
                    for r in rpcs[:8]:
                        self._spawn(self._rpc(sess, channel, r))
                    events = [e for e in events if not (isinstance(e, dict) and e.get("t") == "rpc")]
            for reply in self._handle_events(sess, events):
                self._dc_send(channel, reply)

        def send_enc():
            fn = getattr(webrtc, "encoder_name", None)
            try:
                name = fn() if fn is not None else "libx264"
            except Exception:
                name = "unknown"
            self._dc_send(channel, {"t": "enc", "name": str(name)})

        if getattr(channel, "readyState", "open") == "open":
            send_enc()
        else:
            channel.on("open", send_enc)

    async def _rpc(self, sess: Session, channel, msg: dict):
        rid = msg.get("id")
        if isinstance(rid, bool) or not isinstance(rid, int):
            return
        sess.last_seen = time.monotonic()
        try:
            reply = {"t": "rpc", "id": rid, "ok": True, "r": await self._rpc_call(msg.get("m"), msg.get("a"))}
        except _RpcError as e:
            reply = {"t": "rpc", "id": rid, "ok": False, "e": str(e)}
        except Exception:
            log.exception("RPC %s 失敗", msg.get("m"))
            reply = {"t": "rpc", "id": rid, "ok": False, "e": "error"}
        text = json.dumps(reply, ensure_ascii=False)
        if len(text.encode("utf-8", "surrogatepass")) > RPC_REPLY_MAX:
            text = json.dumps({"t": "rpc", "id": rid, "ok": False, "e": "error"})
        try:
            channel.send(text)
        except Exception:
            pass

    async def _rpc_call(self, m, a):
        a = a if isinstance(a, dict) else {}
        s = self.store.settings
        if m == "config":
            return await self.config_dict()
        if m in ("clipboard.get", "clipboard.set") and not s.allow_control:
            raise _RpcError("view_only")     # 只能看：也不能讀電腦剪貼簿 (可能有密碼)
        if m == "clipboard.get":
            try:
                text = await asyncio.to_thread(winput.get_clipboard_text)
            except OSError:
                raise _RpcError("error") from None
            return {"text": text or ""}
        if m == "clipboard.set":
            text = a.get("text")
            if not isinstance(text, str) or len(text.encode("utf-8", "surrogatepass")) > CLIPBOARD_MAX:
                raise _RpcError("bad")
            try:
                await asyncio.to_thread(winput.set_clipboard_text, text)
            except OSError:
                raise _RpcError("error") from None
            return {}
        if m == "monitor":
            idx = a.get("index")
            if isinstance(idx, bool) or not isinstance(idx, int):
                raise _RpcError("bad")
            if idx not in {x.get("index") for x in await self._monitor_list()}:
                raise _RpcError("bad")
            try:
                self.store.update(monitor=idx)
            except ValueError:
                raise _RpcError("bad") from None
            return {}
        if m == "quality":
            preset = a.get("preset")
            if not isinstance(preset, str) or preset not in config.QUALITY_PRESETS:
                raise _RpcError("bad")
            try:
                self.store.update(quality=preset)
            except ValueError:
                raise _RpcError("bad") from None
            return {}
        raise _RpcError("bad")

    def _file_channel(self, sess: Session, channel):
        """"file" 通道傳檔：文字 {"name","size"} → 二進位片段 → 文字 {"done":true}；
        存檔規則與 POST /api/upload 相同。訊息照順序排進佇列，由單一工作依序寫檔。"""
        q: asyncio.Queue = asyncio.Queue()
        self._spawn(self._file_worker(sess, channel, q))

        @channel.on("message")
        def on_message(message):
            q.put_nowait(message)

        @channel.on("close")
        def on_close():
            q.put_nowait(None)

    async def _file_worker(self, sess: Session, channel, q: asyncio.Queue):
        up = None           # 進行中的上傳

        async def abort(err=None):
            nonlocal up
            if up is not None:
                u, up = up, None
                await asyncio.to_thread(_close_quiet, u["f"])
                await asyncio.to_thread(_unlink_quiet, u["tmp"])
            if err:
                self._dc_send(channel, {"error": err})

        async def flush():
            if up["buf"]:
                data = b"".join(up["buf"])
                up["buf"].clear()
                up["pending"] = 0
                await asyncio.to_thread(up["f"].write, data)

        async def start(obj):
            nonlocal up
            await abort()                    # 新檔案開始：丟掉沒完成的舊檔
            if not self.store.settings.allow_control:
                return self._dc_send(channel, {"error": "view_only"})
            size = obj.get("size")
            if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                return self._dc_send(channel, {"error": "bad"})
            if size > UPLOAD_MAX:
                return self._dc_send(channel, {"error": "too_large"})
            name = sanitize_filename(obj.get("name"))
            dest = paths.downloads_dir()
            tmp = dest / f".{uuid.uuid4().hex}.part"
            try:
                await asyncio.to_thread(dest.mkdir, parents=True, exist_ok=True)
                f = await asyncio.to_thread(open, tmp, "wb")
            except OSError:
                return self._dc_send(channel, {"error": "io"})
            up = {"name": name, "size": size, "got": 0, "tmp": tmp, "dest": dest, "f": f,
                  "buf": [], "pending": 0}

        async def finish():
            nonlocal up
            if up["got"] != up["size"]:
                return await abort("bad")
            try:
                await flush()
                await asyncio.to_thread(up["f"].close)
                final = await asyncio.to_thread(self._place_file, up["tmp"], up["dest"], up["name"])
            except OSError:
                return await abort("io")
            size, up = up["got"], None
            log.info("收到檔案：%s (%d bytes，資料通道)", final, size)
            if self.store.settings.notify_on_connect:   # 「連線通知」開關同時管收到檔案的通知
                self._emit("收到檔案", final)
            self._dc_send(channel, {"saved": final})

        try:
            while True:
                msg = await q.get()
                if msg is None:
                    break
                sess.last_seen = time.monotonic()
                if isinstance(msg, (bytes, bytearray, memoryview)):
                    if up is None:
                        continue         # 這個檔案已出錯/沒開始：丟掉片段直到下一個標頭
                    if len(msg) > MAX_FILE_CHUNK:
                        await abort("bad")
                        continue
                    up["got"] += len(msg)
                    if up["got"] > up["size"]:
                        await abort("too_large")
                        continue
                    up["buf"].append(bytes(msg))
                    up["pending"] += len(msg)
                    if up["pending"] >= FILE_FLUSH:
                        try:
                            await flush()
                        except OSError:
                            await abort("io")
                    continue
                obj = None
                if isinstance(msg, str) and len(msg) <= 4096:
                    try:
                        obj = json.loads(msg)
                    except ValueError:
                        obj = None
                if not isinstance(obj, dict):
                    await abort("bad")
                elif obj.get("done") is True:
                    if up is not None:
                        await finish()
                elif "name" in obj:
                    await start(obj)
                else:
                    await abort("bad")
        finally:
            if up is not None:
                u, up = up, None
                _close_quiet(u["f"])
                _unlink_quiet(u["tmp"])

    async def api_frame(self, request):
        """備援模式：長輪詢，有新影格才回 JPEG。"""
        self._fallback_session(request)
        q = request.query
        try:
            last = int(q.get("last", "-1"))
        except ValueError:
            last = -1
        preset = config.QUALITY_PRESETS.get(self.store.settings.quality, {})
        try:
            quality = max(20, min(90, int(q.get("q", preset.get("jpeg", 60)))))
            width = max(320, min(4000, int(q.get("w", 4000))))
        except ValueError:
            raise BadRequest("invalid_query") from None
        g = self.grabber
        deadline = time.monotonic() + self.frame_timeout
        while True:
            g.demand()
            if g.frame is not None and g.frame_id != last:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return web.Response(status=204)
            await self._wait_frame(min(remaining, 0.5))
        fid, data = await asyncio.to_thread(g.jpeg, quality, width)
        if not data:
            return web.Response(status=204)
        return web.Response(body=data, content_type="image/jpeg", headers={"X-Frame-Id": str(fid)})

    async def api_input(self, request):
        events = await self._json(request, (list, dict))
        sid = request.headers.get("X-PD-Session", "")
        sess = self.sessions.get(sid)
        if sess is not None and sess.kind in ("webrtc", "stream"):
            sess.last_seen = time.monotonic()
        else:
            sess = self._fallback_session(request)
        self._handle_events(sess, events)
        return web.Response(status=204)

    async def api_clipboard_get(self, request):
        if not self.store.settings.allow_control:
            return _error(403, "view_only")     # 只能看：也不能讀電腦剪貼簿 (可能有密碼)
        try:
            text = await asyncio.to_thread(winput.get_clipboard_text)
        except OSError:
            return _error(503, "clipboard_busy")
        return web.json_response({"text": text or ""})

    async def api_clipboard_set(self, request):
        if not self.store.settings.allow_control:
            return _error(403, "view_only")
        body = await self._json(request)
        text = body.get("text")
        if not isinstance(text, str):
            raise BadRequest("invalid_text")
        if len(text.encode("utf-8", "surrogatepass")) > CLIPBOARD_MAX:
            return _error(413, "too_large")
        try:
            await asyncio.to_thread(winput.set_clipboard_text, text)
        except OSError:
            return _error(503, "clipboard_busy")
        return web.Response(status=204)

    async def api_upload(self, request):
        if not self.store.settings.allow_control:
            return _error(403, "view_only")
        if request.content_length is not None and request.content_length > UPLOAD_MAX + 1024 * 1024:
            return _error(413, "too_large")
        try:
            reader = await request.multipart()
        except (ValueError, AssertionError, KeyError):
            raise BadRequest("invalid_multipart") from None
        part = None
        try:
            for _ in range(8):
                part = await reader.next()
                if part is None or getattr(part, "name", None) == "file":
                    break
                await part.release()
        except ValueError:
            raise BadRequest("invalid_multipart") from None
        if part is None or getattr(part, "name", None) != "file":
            raise BadRequest("no_file")
        name = sanitize_filename(part.filename)
        dest = paths.downloads_dir()
        await asyncio.to_thread(dest.mkdir, parents=True, exist_ok=True)
        tmp = dest / f".{uuid.uuid4().hex}.part"
        size, f = 0, await asyncio.to_thread(open, tmp, "wb")
        ok = False
        try:
            while True:
                chunk = await part.read_chunk(256 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > UPLOAD_MAX:
                    return _error(413, "too_large")
                await asyncio.to_thread(f.write, chunk)
            await asyncio.to_thread(f.close)
            final = await asyncio.to_thread(self._place_file, tmp, dest, name)
            ok = True
        finally:
            if not f.closed:
                f.close()
            if not ok:
                try:
                    tmp.unlink()
                except OSError:
                    pass
        log.info("收到檔案：%s (%d bytes)", final, size)
        if self.store.settings.notify_on_connect:   # 「連線通知」開關同時管收到檔案的通知
            self._emit("收到檔案", final)
        return web.json_response({"saved": final})

    @staticmethod
    def _place_file(tmp, dest, name) -> str:
        """.part 改成正式檔名；不覆蓋既有檔案，重名加 (1)(2)…"""
        for cand in _unique_candidates(name):
            target = dest / cand
            if target.exists():
                continue
            try:
                os.rename(tmp, target)      # Windows 上目標已存在會失敗，不會覆蓋
            except FileExistsError:
                continue
            return cand
        raise OSError("無法決定檔名")

    async def api_monitor(self, request):
        body = await self._json(request)
        idx = body.get("index")
        if isinstance(idx, bool) or not isinstance(idx, int):
            raise BadRequest("invalid_index")
        if idx not in {m.get("index") for m in await self._monitor_list()}:
            raise BadRequest("invalid_index")
        try:
            self.store.update(monitor=idx)
        except ValueError as e:
            raise BadRequest(str(e)) from None
        return web.Response(status=204)

    async def api_quality(self, request):
        body = await self._json(request)
        preset = body.get("preset")
        if not isinstance(preset, str) or preset not in config.QUALITY_PRESETS:
            raise BadRequest("invalid_preset")
        try:
            self.store.update(quality=preset)
        except ValueError as e:
            raise BadRequest(str(e)) from None
        return web.Response(status=204)

    async def api_phone_ws(self, request):
        role = request.query.get("role")
        via = request.app[VIA_KEY]
        if role == "phone":
            # H.264 壓不下去：不要 permessage-deflate (只會多花 CPU、增加延遲)
            ws = web.WebSocketResponse(heartbeat=20, max_msg_size=WS_PHONE_MAX, compress=False)
            await ws.prepare(request)
            await self.relay.handle_phone(ws, VIA_LABELS.get(via, via))
            return ws
        if role == "viewer":
            if via != "local":
                return _error(403, "forbidden")
            ws = web.WebSocketResponse(heartbeat=20, max_msg_size=WS_VIEWER_MAX, compress=False)
            await ws.prepare(request)
            await self.relay.handle_viewer(ws)
            return ws
        raise BadRequest("invalid_role")

    async def api_stream_ws(self, request):
        """H.264 WebSocket 串流 (PROTOCOL §9)；金鑰 (?key=)、Origin、限速已由 _guard 檢查。"""
        sid = request.query.get("sid", "")
        if not SESSION_RE.match(sid):
            raise BadRequest("session")
        if self._is_kicked(sid):
            return _error(403, "kicked")
        old = self.sessions.get(sid)
        if old is not None and old.kind == "webrtc":
            raise BadRequest("session")
        if sum(1 for x in self.sessions.values() if x.kind == "stream" and x.id != sid) >= MAX_STREAM:
            return _error(503, "too_many")
        # H.264 壓不下去，不要 permessage-deflate (瀏覽器預設會要求，白花 CPU)
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=WS_STREAM_MAX, compress=False)
        if not ws.can_prepare(request).ok:
            raise BadRequest("websocket")
        await ws.prepare(request)
        old = self.sessions.get(sid)
        if self._is_kicked(sid) or (old is not None and old.kind == "webrtc"):
            await ws.close()
            return ws
        if old is not None:
            await self._remove_session(sid)      # 同一個 sid 重連 / 從 JPEG 備援改走串流：換成新的
        if sum(1 for x in self.sessions.values() if x.kind == "stream") >= MAX_STREAM:
            await ws.close(code=1013)            # prepare 期間名額被搶走
            return ws
        via = request.app[VIA_KEY]
        sess = Session(id=sid, kind="stream", ip=request[IP_KEY], via=via)
        st = _Stream(self, sess, ws, request.transport)
        sess.stream = st
        self._add_session(sess)
        log.info("串流連線：%s (%s)，編碼器 %s", sess.ip, VIA_LABELS.get(via, via), pdh264.encoder_name())
        asyncio.get_running_loop().call_later(NOTIFY_DELAY, self._notify_connect, sess)
        try:
            st.enc_sent = pdh264.encoder_name()
            if await st.send_json({"t": "enc", "name": st.enc_sent}):    # 第一則訊息
                st.start()
                async for msg in ws:
                    if msg.type == web.WSMsgType.TEXT:
                        await st.on_text(msg.data)
                    elif msg.type == web.WSMsgType.ERROR:
                        break
        finally:
            st.close()
            if self.sessions.get(sid) is sess:
                await self._remove_session(sid)
        return ws

    # ------------------------------------------------------------ local 限定 (控制台)

    async def admin_status(self, request):
        return web.json_response(self.get_status())

    async def admin_qr(self, request):
        s = self.store.settings
        uri = pairing.pair_uri(s.pair_code, s.device_name)

        def make():
            import qrcode
            buf = io.BytesIO()
            qrcode.make(uri, border=2).save(buf, format="PNG")
            return buf.getvalue()

        return web.Response(body=await asyncio.to_thread(make), content_type="image/png")

    async def admin_settings(self, request):
        body = await self._json(request)
        if {"access_key", "pair_code"} & body.keys():
            raise BadRequest("請改用「重設配對碼」")
        try:
            self.store.update(**body)
        except (ValueError, TypeError) as e:
            raise BadRequest(str(e)) from None
        return web.json_response(self.get_status())

    async def admin_reset_pairing(self, request):
        new = self.store.reset_pairing()
        await self.kick(None)
        # 舊金鑰立即失效，控制台頁面要換用新金鑰
        return web.json_response({**self.get_status(), "access_key": new.access_key})

    async def admin_kick(self, request):
        body = await self._json(request)
        sid = body.get("id")
        if sid is not None and not isinstance(sid, str):
            raise BadRequest("invalid_id")
        await self.kick(sid)
        return web.Response(status=204)

    async def admin_turn_test(self, request):
        if self.turn_test is None:
            return web.json_response({"ok": False, "error": "not_available", "servers": 0})
        try:
            res = await asyncio.to_thread(self.turn_test)
        except Exception as e:
            log.exception("TURN 測試失敗")
            return web.json_response({"ok": False, "error": f"{type(e).__name__}: {e}"[:200], "servers": 0})
        return web.json_response(res)

    async def admin_action(self, request):
        body = await self._json(request)
        name = body.get("name")
        fn = self.admin_actions.get(name) if name in ADMIN_ACTIONS else None
        if fn is None:
            raise BadRequest("unknown_action")
        if name in DELAYED_ACTIONS:
            # 另開執行緒稍後執行：quit/restart 會停止這個 event loop，不能在 loop 裡同步做
            threading.Timer(0.3, fn).start()
        else:
            try:
                await asyncio.to_thread(fn)
            except Exception as e:
                log.exception("admin action %s 失敗", name)
                return _error(500, "action_failed", detail=str(e)[:200])
        return web.Response(status=204)
