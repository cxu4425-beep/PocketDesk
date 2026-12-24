"""WebRTC：螢幕視訊軌、位元率/fps 預設、aiortc 的 H.264 編碼器替換 (硬體優先)、建立 answer。
編碼器選擇與參數在 h264.py (與 WebSocket 串流共用)；資料通道與連線狀態由 server.py 處理。"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
import weakref
from fractions import Fraction
from typing import Callable

import av
import cv2
from aiortc import (MediaStreamTrack, RTCConfiguration, RTCIceServer, RTCPeerConnection,
                    RTCSessionDescription)
from aiortc.codecs import h264, vpx
from aiortc.mediastreams import MediaStreamError

from . import h264 as pdh264
from . import rtcnet
from .h264 import ENCODER_ORDER, SOFTWARE, VBV_SECONDS, _encoder_options, _open_codec, _probe  # noqa: F401

log = logging.getLogger(__name__)

STUN_SERVERS = ["stun:stun.l.google.com:19302", "stun:stun.cloudflare.com:3478"]
CLOCK_RATE = 90000
MAX_SDP = 200_000
DEFAULT_FPS = 30
# 畫面正在動 (上次換畫面在 2 格內) 但這次取樣還沒換：最多等半格新畫面，
# 避免和擷取執行緒相位撞在一起時送出重複格、下一格又跳過一張
FRESH_MOTION = 2.0
FRESH_WAIT = 0.5

# ---------------------------------------------------------------- 畫質 / fps

_preset_fps = DEFAULT_FPS      # 目前畫質的 fps (apply_quality 設定)
_fps_override = 0              # 0 = 跟隨畫質
_track_fps: int | None = None  # 視訊軌最近實際使用的 fps (編碼器的 framerate 跟著它)


def _clamp_fps(v, default: int) -> int:
    try:
        if isinstance(v, bool):
            raise TypeError
        v = int(v)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(1, min(60, v)) if v > 0 else default


def apply_quality(preset: dict, fps: int = 0) -> None:
    """設 aiortc h264/vpx 的 DEFAULT/MAX_BITRATE 與目前的 fps。
    aiortc 預設是給視訊通話用的，螢幕文字會糊。上限對進行中的連線也生效 (實際值仍依網路自動調整)，
    起始位元率只對之後的新連線有效。fps：0 = 用畫質的 fps，1..60 = 覆寫。"""
    global _preset_fps, _fps_override
    br = int(preset.get("bitrate", 4_000_000))
    mx = int(preset.get("max_bitrate", br * 2))
    for codec in (h264, vpx):
        lo = getattr(codec, "MIN_BITRATE", 0)
        b = max(lo, br)
        codec.MAX_BITRATE = max(b, mx)
        codec.DEFAULT_BITRATE = b
    _preset_fps = _clamp_fps(preset.get("fps"), DEFAULT_FPS)
    _fps_override = _clamp_fps(fps, 0)


def current_fps() -> int:
    """編碼器使用的 fps：視訊軌最近用的值，沒有就用設定/畫質的值。"""
    return _track_fps or _fps_override or _preset_fps


# ---------------------------------------------------------------- 視訊軌


class _I420Cache:
    """同一個 grabber 的同一張影格只轉一次 I420 (多個觀看者共用)。"""

    def __init__(self):
        self.fid = None
        self.yuv = None
        self.lock = asyncio.Lock()


_caches: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _cache_for(grabber) -> _I420Cache | None:
    try:
        c = _caches.get(grabber)
        if c is None:
            c = _caches[grabber] = _I420Cache()
        return c
    except TypeError:      # 不能弱參考的物件 (測試替身)
        return None


async def _to_i420(grabber, fid, img):
    """BGR → I420；在執行緒池做，不佔 asyncio 執行緒 (HTTP、資料通道輸入都在這條 loop 上)。"""
    c = _cache_for(grabber)
    if c is None:
        return await asyncio.to_thread(cv2.cvtColor, img, cv2.COLOR_BGR2YUV_I420)
    async with c.lock:
        if c.fid != fid or c.yuv is None:
            c.yuv = await asyncio.to_thread(cv2.cvtColor, img, cv2.COLOR_BGR2YUV_I420)
            c.fid = fid
        return c.yuv


class ScreenTrack(MediaStreamTrack):
    """把 FrameGrabber 的畫面當作 WebRTC 視訊軌送出。fps_getter 回傳 0 = 跟隨畫質。"""
    kind = "video"

    def __init__(self, grabber, fps_getter: Callable[[], int]):
        super().__init__()
        self.g = grabber
        self.fps_getter = fps_getter
        self._t0: float | None = None
        self._pts = 0
        self._fid = None              # 上次送出的 frame_id
        self._fid_at = 0.0            # 上次換畫面的時間

    def _fps(self) -> int:
        global _track_fps
        try:
            v = int(self.fps_getter())
        except Exception:
            v = 0
        f = _clamp_fps(v, 0) or _fps_override or _preset_fps
        _track_fps = f
        return f

    async def recv(self) -> av.VideoFrame:
        if self.readyState != "live":
            raise MediaStreamError
        # 依 90kHz 時鐘控制節奏，每格重新讀 fps。落後超過約 2 格 (卡頓、啟動) 就把時間戳跳到現在，
        # 不全速補送一串同樣的畫面 (補送會讓接收端誤判時鐘、多出播放延遲)
        if self._t0 is not None:
            step = int(CLOCK_RATE / self._fps())
            self._pts += step
            now = time.monotonic()
            wait = self._t0 + self._pts / CLOCK_RATE - now
            if wait > 0:
                await asyncio.sleep(wait)
            elif wait < -2 * step / CLOCK_RATE:
                self._pts = max(self._pts, round((now - self._t0) * CLOCK_RATE))
        self.g.demand()
        while self.g.frame is None:
            await asyncio.sleep(0.02)
            if self.readyState != "live":
                raise MediaStreamError
            self.g.demand()
        if self._t0 is None:
            # 等到第一張畫面才開始計時 (開啟擷取要 0.1~0.5 秒，不能算進節奏)
            self._fps()
            self._t0 = time.monotonic()
            self._pts = 0
        await self._wait_fresh()
        lock = getattr(self.g, "_lock", None)
        if lock is not None:
            with lock:      # frame / frame_id 一起讀
                fid, img = self.g.frame_id, self.g.frame
        else:
            fid, img = self.g.frame_id, self.g.frame
        if fid != self._fid:
            self._fid, self._fid_at = fid, time.monotonic()
        yuv = await _to_i420(self.g, fid, img)      # 畫面沒變就不重算，多個觀看者共用
        if self.readyState != "live":
            raise MediaStreamError
        vf = await asyncio.to_thread(av.VideoFrame.from_ndarray, yuv, format="yuv420p")
        vf.pts = self._pts
        vf.time_base = Fraction(1, CLOCK_RATE)
        return vf

    async def _wait_fresh(self):
        fid = self.g.frame_id
        if fid != self._fid:
            return
        step = 1.0 / (_track_fps or self._fps())
        now = time.monotonic()
        if now - self._fid_at >= FRESH_MOTION * step:      # 畫面靜止：不等
            return
        deadline = now + FRESH_WAIT * step
        while self.g.frame_id == fid and time.monotonic() < deadline:
            await asyncio.sleep(0.002)
            if self.readyState != "live":
                raise MediaStreamError


# ---------------------------------------------------------------- H.264 編碼器
# 編碼器選擇、低延遲參數、執行中退回 libx264 在 h264.py (WebSocket 串流共用)；這裡只放 aiortc 相關的部分。
# 注意：本模組的 h264 是 aiortc.codecs.h264，PocketDesk 的編碼器模組叫 pdh264。

# 可以在開啟中直接改 bit_rate 的編碼器 (NVENC 支援動態調整，省下重開 context 的時間)；其他的要重建。
# 注意：兩種做法都會產生關鍵格 (FFmpeg nvenc 改位元率時會 forceIDR)，所以位元率變動要節流 (見下)
_DYNAMIC_BITRATE = {"h264_nvenc"}
# 位元率遲滯：下降超過 15% 就套用 (擁塞要快)，上升要超過 30% 且距上次調整至少 5 秒；
# 任何調整之間至少隔 1 秒。不然 REMB 每秒更新一次，每一兩秒就一個關鍵格
BITRATE_DOWN = 0.15
BITRATE_UP = 0.30
BITRATE_UP_INTERVAL = 5.0
BITRATE_MIN_INTERVAL = 1.0
SKIP_DEBT = 0.25       # 秒；編出來的資料超出目標位元率這麼多時先跳格 (畫面太複雜，編碼器壓不到目標)
SKIP_DRAIN = 1.25      # 欠的量用目標位元率的幾倍來還 (網路通常還有一點餘裕)
SKIP_DEBT_MAX = 0.6    # 最多記這麼多：再慢也維持每秒幾格
LEVEL42 = "42e02a"     # constrained baseline level 4.2 (1080p60)

_enc_lock = threading.Lock()
_installed = False               # 已替換 aiortc 的 get_encoder
_orig_get_encoder = None


class FastH264Encoder(h264.H264Encoder):
    """取代 aiortc 的 H264Encoder：硬體編碼優先、低延遲參數、framerate 跟著畫質 fps、不鎖 level 3.1。"""

    def __init__(self) -> None:
        super().__init__()
        self._name: str | None = None
        self._fps = 0
        self._bitrate = 0
        self._open_br = 0            # 開啟時的位元率 (VBV 緩衝以它為準，開啟後改不了)
        self._rate_at = 0.0          # 上次套用位元率的時間 (monotonic)
        self._debt = 0.0             # 超出目標位元率的資料量 (秒)
        self._debt_at = 0.0
        self._key_due = False        # 跳過的那一格原本要出關鍵格

    def _reset(self) -> None:
        self.buffer_data = b""
        self.buffer_pts = None
        self.codec = None

    def _retarget(self, target: int, now: float) -> bool:
        return _bitrate_due(self._bitrate, target, now - self._rate_at)

    def _skip(self, now: float) -> bool:
        """這一格要不要跳過 (不編碼，參考畫面不受影響)。網路變慢時寧可少幾格，也不要塞到整個凍結。"""
        self._debt = max(0.0, self._debt - (now - self._debt_at) * SKIP_DRAIN)
        self._debt_at = now
        return self._debt > SKIP_DEBT

    def _encode_frame(self, frame: av.VideoFrame, force_keyframe: bool):
        force_keyframe = self._key_due = force_keyframe or self._key_due
        if self._skip(time.monotonic()):
            return
        self._key_due = False
        try:
            data = self._encode_raw(frame, force_keyframe)
        except Exception as e:
            name = self._name or ""
            if name == SOFTWARE:
                raise
            pdh264._fallback(name, e)
            self._reset()
            data = self._encode_raw(frame, True)
        if data:
            self._debt = min(SKIP_DEBT_MAX, self._debt + len(data) * 8 / max(1, self.target_bitrate))
            yield from self._split_bitstream(data)

    def _encode_raw(self, frame: av.VideoFrame, force_keyframe: bool) -> bytes:
        name = pdh264._enc_name or SOFTWARE
        fps = current_fps()
        target = self.target_bitrate
        now = time.monotonic()
        if self.codec is not None:
            if (name != self._name or frame.width != self.codec.width
                    or frame.height != self.codec.height or fps != self._fps):
                self._reset()
            elif self._retarget(target, now):
                if (self._name in _DYNAMIC_BITRATE and self._open_br * pdh264.STREAM_REOPEN_BELOW <= target
                        <= self._open_br * pdh264.NVENC_DYNAMIC_UP):
                    self.codec.bit_rate = target     # 不重開 context (仍會出一個關鍵格)
                    self._bitrate, self._rate_at = target, now
                else:
                    self._reset()
        if self.codec is None:
            self._name, self._fps, self._bitrate, self._rate_at = name, fps, target, now
            self._open_br = target           # 降很多就重開：不然關鍵格仍是舊位元率的大小，會塞爆變慢的網路
            # 遺失靠重傳、PLI 和用戶端的 refresh 補，不用每 2 秒一個關鍵格 (網路慢時很佔頻寬)
            self.codec = _open_codec(name, frame.width, frame.height, target, fps,
                                     gop=fps * pdh264.STREAM_GOP_SECONDS)
            force_keyframe = True
        # 強制完整畫面 (PLI/新連線)；其他時候交給編碼器決定
        frame.pict_type = av.video.frame.PictureType.I if force_keyframe else av.video.frame.PictureType.NONE
        return b"".join(bytes(p) for p in self.codec.encode(frame))


def _bitrate_due(cur: int, target: int, since: float) -> bool:
    """位元率要不要改 (since = 距上次調整秒數)。"""
    if cur <= 0:
        return True
    if since < BITRATE_MIN_INTERVAL:
        return False
    if target < cur * (1 - BITRATE_DOWN):
        return True
    return target > cur * (1 + BITRATE_UP) and since >= BITRATE_UP_INTERVAL


def _patched_get_encoder(codec):
    if codec.mimeType.lower() == "video/h264" and _installed and pdh264._enc_name is not None:
        return FastH264Encoder()
    return _orig_get_encoder(codec)


def _add_level42() -> None:
    """在 aiortc 的編解碼清單加 profile-level-id 42e02a (排在 42e01f 前面，answer 優先宣告它)。"""
    import aiortc.codecs as codecs
    from aiortc.rtcrtpparameters import RTCRtpCodecParameters
    video = codecs.CODECS["video"]
    if any(c.parameters.get("profile-level-id") == LEVEL42 for c in video):
        return
    idx = next((i for i, c in enumerate(video)
                if c.mimeType.lower() == "video/h264" and c.parameters.get("profile-level-id") == "42e01f"), None)
    if idx is None:
        return
    base = video[idx]
    used = {c.payloadType for c in video}
    pt = next(p for p in range(96, 128) if p not in used and p + 1 not in used)
    main = RTCRtpCodecParameters(mimeType=base.mimeType, clockRate=base.clockRate, payloadType=pt,
                                 rtcpFeedback=list(base.rtcpFeedback),
                                 parameters=dict(base.parameters, **{"profile-level-id": LEVEL42}))
    rtx = RTCRtpCodecParameters(mimeType="video/rtx", clockRate=base.clockRate, payloadType=pt + 1,
                                parameters={"apt": pt})
    video[idx:idx] = [main, rtx]


def install_encoder() -> str:
    """主機啟動時呼叫一次：偵測 NVENC → QSV → AMF → libx264 (環境變數 PD_ENCODER 可指定，見 h264.select_encoder)，
    並替換 aiortc 的 H.264 編碼器。回傳選用的編碼器名稱。"""
    global _installed, _orig_get_encoder
    chosen = pdh264.select_encoder(probe=lambda n: _probe(n))     # 經由本模組的 _probe (測試可替換)
    import aiortc.codecs as codecs
    import aiortc.rtcrtpsender as rtcrtpsender
    with _enc_lock:
        if not _installed:
            if _orig_get_encoder is None:
                _orig_get_encoder = codecs.get_encoder
            codecs.get_encoder = _patched_get_encoder
            rtcrtpsender.get_encoder = _patched_get_encoder
            _add_level42()
            _installed = True
    return pdh264._enc_name or chosen


def encoder_name() -> str:
    """目前使用中的 H.264 編碼器名稱 (尚未偵測時是 aiortc 原本的 libx264)。"""
    return pdh264.encoder_name()


# ---------------------------------------------------------------- ICE / answer

ICE_GATHER_TIMEOUT = 3     # 秒；aioice 預設 5
_ice_tuned = False


def tune_ice(timeout: float = ICE_GATHER_TIMEOUT) -> None:
    """aioice 收集候選位址時，每張網卡的 STUN/TURN 回應最多等 5 秒；虛擬網卡 (Hyper-V、VMware、VPN)
    永遠等不到，每次交握都白等 5 秒。縮短為 3 秒 (正常網卡的 STUN/TURN 回應通常不到 0.5 秒)。只套用一次。"""
    global _ice_tuned
    rtcnet.install()           # 掉封包、頻寬變化、斷訊恢復 (行動網路)
    with _enc_lock:
        if _ice_tuned:
            return
        try:
            from aioice import ice as aice
            orig = aice.Connection.get_component_candidates

            async def get_component_candidates(self, component, addresses, timeout=timeout):
                return await orig(self, component, addresses, timeout=timeout)

            aice.Connection.get_component_candidates = get_component_candidates
            _ice_tuned = True
        except Exception:
            log.debug("無法調整 aioice 收集逾時", exc_info=True)


def _get(settings, name: str) -> str:
    v = settings.get(name, "") if isinstance(settings, dict) else getattr(settings, name, "")
    return v if isinstance(v, str) else ""


def _valid_ice(s) -> dict | None:
    if not isinstance(s, dict):
        return None
    urls = s.get("urls")
    if isinstance(urls, str):
        urls = [urls]
    if not isinstance(urls, list):
        return None
    urls = [u for u in urls if isinstance(u, str) and u.lower().startswith(("stun:", "turn:", "turns:"))]
    if not urls:
        return None
    out = {"urls": urls}
    for k in ("username", "credential"):
        if isinstance(s.get(k), str):
            out[k] = s[k]
    return out


def ice_servers(settings, extra: list[dict] | None = None) -> list[dict]:
    """STUN + 手動 TURN + extra (例如 Cloudflare TURN 臨時憑證)；前端 RTCPeerConnection 的格式。"""
    servers = [{"urls": list(STUN_SERVERS)}]
    url = _get(settings, "turn_url").strip()
    if url.startswith(("turn:", "turns:")):
        servers.append({"urls": [url], "username": _get(settings, "turn_user"),
                        "credential": _get(settings, "turn_pass")})
    for s in extra or []:
        v = _valid_ice(s)
        if v is not None:
            servers.append(v)
    return servers


def _rtc_ice(ice: list[dict]) -> list[RTCIceServer]:
    out = []
    for s in ice or []:
        if not isinstance(s, dict) or not s.get("urls"):
            continue
        out.append(RTCIceServer(urls=s["urls"], username=s.get("username") or None,
                                credential=s.get("credential") or None))
    return out


def request_keyframe(pc) -> None:
    """下一格出完整畫面。"""
    for s in pc.getSenders():
        fn = getattr(s, "_send_keyframe", None)
        if s.kind == "video" and fn is not None:
            fn()


def has_audio(sdp: str) -> bool:
    """offer 有沒有音訊 m 行 (舊用戶端沒有：不能加音訊軌)。"""
    return any(line.startswith("m=audio") for line in sdp.splitlines())


async def answer(offer: dict, track: MediaStreamTrack, ice: list[dict],
                 audio_track: MediaStreamTrack | None = None) -> tuple[RTCPeerConnection, dict]:
    """依 offer 建立連線並加上視訊軌；offer 有要音訊 (m=audio，v2.4 起的用戶端) 且有給 audio_track 才加音訊軌。
    offer 格式錯誤丟 ValueError (server 回 400)。"""
    if not isinstance(offer, dict):
        raise ValueError("offer must be an object")
    sdp = offer.get("sdp")
    if not isinstance(sdp, str) or not sdp or len(sdp) > MAX_SDP or offer.get("type") != "offer":
        raise ValueError("invalid offer")
    pc = RTCPeerConnection(RTCConfiguration(iceServers=_rtc_ice(ice)))
    try:
        await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
        pc.addTrack(track)
        if audio_track is not None and has_audio(sdp):
            pc.addTrack(audio_track)
        await pc.setLocalDescription(await pc.createAnswer())
    except BaseException as e:
        try:
            await asyncio.shield(pc.close())
        except BaseException:
            pass
        if isinstance(e, ValueError) or not isinstance(e, Exception):
            raise
        raise ValueError(f"invalid offer: {e}") from e
    desc = pc.localDescription
    return pc, {"sdp": desc.sdp, "type": desc.type}
