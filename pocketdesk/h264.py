"""H.264 編碼器 (與 aiortc 無關的部分)：硬體優先選擇 NVENC → QSV → AMF → libx264、低延遲參數、
執行中失敗退回 libx264，以及 WebSocket 串流用的 StreamEncoder (輸出 Annex-B)。
WebRTC 的 FastH264Encoder (webrtc.py) 與 /api/stream/ws (server.py) 共用這裡的選擇與參數。"""
from __future__ import annotations

import fractions
import logging
import os
import threading
import time
from fractions import Fraction
from typing import Callable

import av
import numpy as np

log = logging.getLogger(__name__)

CLOCK_RATE = 90000
ENCODER_ORDER = ("h264_nvenc", "h264_qsv", "h264_amf", "libx264")
SOFTWARE = "libx264"
# VBV 緩衝 = 0.15 秒的資料量：限制關鍵格大小 (不限時 1080p 關鍵格可達 450KB，傳送要 0.3 秒以上)
VBV_SECONDS = 0.15
# 串流 (TCP 不掉封包) 不需要定期關鍵格：10 秒一個，其餘靠客戶端 {"t":"key"} 要求
STREAM_GOP_SECONDS = 10
# 串流可以在開啟中直接改位元率的編碼器 (FFmpeg 會 reconfig)：NVENC 任何方向都行但會出一個關鍵格
# (重開 NVENC 要 0.1~0.2 秒，更糟)；libx264 不出關鍵格，但 VBV maxrate 開啟後改不了，只能往下調，
# 超過開啟時的位元率要重開
STREAM_DYNAMIC = {"h264_nvenc", SOFTWARE}
# 降到開啟時位元率的 60% 以下就重開：VBV 緩衝 (bufsize) 開啟後改不了，不重開的話關鍵格仍是舊位元率的大小
STREAM_REOPEN_BELOW = 0.6
NVENC_DYNAMIC_UP = 2.0          # NVENC 往上最多動態調到開啟時的 2 倍，再高就重開

_enc_lock = threading.Lock()
_enc_name: str | None = None     # select_encoder 選定的編碼器；None = 尚未偵測 (用 libx264)


def _encoder_options(name: str) -> dict:
    if name == "h264_nvenc":
        return {"preset": "p1", "tune": "ull", "zerolatency": "1", "delay": "0", "rc": "cbr",
                "profile": "baseline", "forced-idr": "1", "bf": "0"}
    if name == "h264_qsv":      # 本機無 Intel 顯示卡，參數未實測
        return {"preset": "veryfast", "profile": "baseline", "async_depth": "1", "look_ahead": "0"}
    if name == "h264_amf":
        return {"usage": "ultralowlatency", "quality": "speed", "rc": "cbr",
                "profile": "constrained_baseline", "forced_idr": "1", "bf": "0"}
    return {"preset": "ultrafast", "tune": "zerolatency", "profile": "baseline"}


def _open_codec(name: str, width: int, height: int, bitrate: int, fps: int, gop: int | None = None):
    """開一個 H.264 編碼 context。time_base 用 90kHz。gop 預設約 2 秒 (WebRTC 遺失時另靠 PLI 補)。
    沒設 GLOBAL_HEADER，SPS/PPS 會內嵌在每個關鍵格前面 (Annex-B)。"""
    c = av.CodecContext.create(name, "w")
    c.width = width
    c.height = height
    c.pix_fmt = "yuv420p"
    c.bit_rate = int(bitrate)
    c.framerate = fractions.Fraction(fps, 1)
    c.time_base = fractions.Fraction(1, CLOCK_RATE)
    c.gop_size = max(int(gop) if gop else fps * 2, 2)
    c.max_b_frames = 0
    opts = _encoder_options(name)
    opts["maxrate"] = str(int(bitrate))
    opts["bufsize"] = str(max(int(bitrate * VBV_SECONDS), 100_000))
    c.options = opts
    c.open()
    return c


def _probe(name: str) -> bool:
    """實際開一個小 context 並編幾格，確認這台電腦能用 (驅動/顯示卡)。"""
    try:
        c = _open_codec(name, 320, 240, 1_000_000, 30)
        img = np.zeros((360, 320), np.uint8)
        n = 0
        for i in range(3):
            f = av.VideoFrame.from_ndarray(img, format="yuv420p")
            f.pts = i * 3000
            f.time_base = Fraction(1, CLOCK_RATE)
            n += sum(len(bytes(p)) for p in c.encode(f))
        n += sum(len(bytes(p)) for p in c.encode(None))
        return n > 0
    except Exception as e:
        log.debug("編碼器 %s 無法使用：%s", name, e)
        return False


def _fallback(name: str, err: Exception) -> None:
    """硬體編碼器執行中出錯 → 之後一律改用 libx264 (WebRTC 與串流都是)。"""
    global _enc_name
    with _enc_lock:
        if _enc_name != SOFTWARE:
            log.warning("編碼器 %s 失敗 (%s)，改用 %s", name, err, SOFTWARE)
            _enc_name = SOFTWARE


def select_encoder(probe: Callable[[str], bool] | None = None) -> str:
    """偵測 NVENC → QSV → AMF → libx264 (環境變數 PD_ENCODER 可指定)，只偵測一次。回傳選用的名稱。
    probe 預設 _probe (webrtc.install_encoder 傳自己的，方便測試替換)。"""
    global _enc_name
    probe = probe or _probe
    with _enc_lock:
        if _enc_name is not None:
            return _enc_name
    forced = os.environ.get("PD_ENCODER", "").strip()
    if forced:
        cands = [forced] if forced == SOFTWARE else [forced, SOFTWARE]
    else:
        cands = list(ENCODER_ORDER)
    chosen = SOFTWARE
    for n in cands:
        if n == SOFTWARE or probe(n):
            chosen = n
            break
        if forced:
            log.warning("PD_ENCODER=%s 無法使用，改用 %s", forced, SOFTWARE)
    with _enc_lock:
        if _enc_name is None:
            _enc_name = chosen
            log.info("視訊編碼器：%s", chosen)
        return _enc_name


def encoder_name() -> str:
    """目前使用中的 H.264 編碼器名稱 (尚未偵測時是 libx264)。"""
    return _enc_name or SOFTWARE


def nal_types(data: bytes) -> list[int]:
    """Annex-B 位元流裡各 NAL 的類型 (測試/除錯用)。"""
    out, i, n = [], 0, len(data)
    while True:
        i = data.find(b"\x00\x00\x01", i)
        if i < 0 or i + 3 >= n:
            return out
        out.append(data[i + 3] & 0x1F)
        i += 3


# ---------------------------------------------------------------- 串流編碼器


class StreamEncoder:
    """WebSocket 串流用：I420 → H.264 Annex-B (關鍵格內嵌 SPS/PPS)。
    尺寸或 fps 變更自動重開；硬體執行中失敗永久退回 libx264；硬體開不起來 (例如 NVENC 同時 session 數上限)
    只有這條串流改用 libx264；位元率小幅調整不重開 (見 _dynamic_ok)。
    encode() 會阻塞 (在執行緒呼叫)；同一時間只能一個執行緒使用。用完要 close() (硬體 session 有限)。"""

    def __init__(self, fps_getter: Callable[[], int], bitrate: int):
        self.fps_getter = fps_getter
        self.target = max(1, int(bitrate))
        self.codec = None
        self._name: str | None = None
        self._fps = 0
        self._bitrate = 0
        self._open_br = 0            # 開啟時的位元率 (動態調整的範圍以它為準)
        self._t0: float | None = None
        self._last_pts = -1
        self._sw_only = False        # 這條串流開不了硬體編碼器：只用 libx264 (不影響其他連線)
        self._closed = False

    @property
    def name(self) -> str:
        return self._name or encoder_name()

    @property
    def bitrate(self) -> int:
        return self._bitrate or self.target

    def set_bitrate(self, bitrate: int) -> None:
        """下一格生效。"""
        self.target = max(1, int(bitrate))

    def close(self) -> None:
        """釋放編碼器 (可在別的執行緒呼叫)。編碼中的那一格持有自己的參考，編完才真正釋放；之後不再保留 codec。"""
        self._closed = True
        self.codec = None

    def _fps_now(self) -> int:
        try:
            v = int(self.fps_getter())
        except Exception:
            v = 0
        return max(1, min(60, v)) if v > 0 else 30

    def encode(self, yuv: np.ndarray, force_key: bool = False) -> tuple[bool, bytes]:
        """回傳 (是否關鍵格, Annex-B 位元組)；編碼器暫時沒輸出時回 (False, b"")。"""
        try:
            try:
                return self._encode(yuv, force_key)
            except Exception as e:
                name = self._name or encoder_name()
                if name == SOFTWARE:
                    raise
                _fallback(name, e)
                self.codec = None
                return self._encode(yuv, True)
        finally:
            if self._closed:             # 編碼中被 close()：這裡開的 codec 也不能留著
                self.codec = None

    def _pts(self) -> int:
        now = time.monotonic()
        if self._t0 is None:
            self._t0 = now
        pts = max(self._last_pts + 1, round((now - self._t0) * CLOCK_RATE))
        self._last_pts = pts
        return pts

    def _dynamic_ok(self) -> bool:
        """新位元率能不能在開啟中直接改 (不重開)。"""
        if self._name not in STREAM_DYNAMIC:
            return False
        up = NVENC_DYNAMIC_UP if self._name == "h264_nvenc" else 1.0
        return self._open_br * STREAM_REOPEN_BELOW <= self.target <= self._open_br * up

    def _encode(self, yuv: np.ndarray, force_key: bool) -> tuple[bool, bytes]:
        h, w = yuv.shape[0] * 2 // 3, yuv.shape[1]
        name = SOFTWARE if self._sw_only else encoder_name()
        fps = self._fps_now()
        c = self.codec
        if c is not None and (name != self._name or (w, h) != (c.width, c.height) or fps != self._fps):
            c = self.codec = None
        if c is not None and self.target != self._bitrate:
            if self._dynamic_ok():
                c.bit_rate = self.target         # NVENC 會出一個關鍵格；libx264 不會
                self._bitrate = self.target
            else:
                c = self.codec = None
        if c is None:
            gop = fps * STREAM_GOP_SECONDS
            try:
                c = _open_codec(name, w, h, self.target, fps, gop=gop)
            except Exception as e:
                if name == SOFTWARE:
                    raise
                # 開不起來多半是硬體 session 數量上限 (GeForce NVENC)：只有這條串流改用 libx264，
                # 不要讓全部連線 (含 WebRTC) 永久退回軟體編碼
                log.warning("編碼器 %s 開啟失敗 (%s)，這條串流改用 %s", name, e, SOFTWARE)
                self._sw_only = True
                name = SOFTWARE
                c = _open_codec(name, w, h, self.target, fps, gop=gop)
            self._name, self._fps, self._bitrate = name, fps, self.target
            self._open_br = self.target
            self.codec = c
            force_key = True
        frame = av.VideoFrame.from_ndarray(yuv, format="yuv420p")
        frame.pts = self._pts()
        frame.time_base = Fraction(1, CLOCK_RATE)
        frame.pict_type = av.video.frame.PictureType.I if force_key else av.video.frame.PictureType.NONE
        pkts = c.encode(frame)
        data = b"".join(bytes(p) for p in pkts)
        return any(p.is_keyframe for p in pkts), data
