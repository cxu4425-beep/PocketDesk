"""v2.4 電腦聲音分享：擷取預設喇叭的輸出 (WASAPI loopback) → 20ms 一塊 PCM → 給 WebRTC 音訊軌 / Opus 編碼 (WS 串流)。

- AudioHub：一個擷取執行緒，多個訂閱者共用；沒有訂閱者就關掉錄音 (不擷取、不耗電)。
- LoopbackTrack：WebRTC 音訊軌；觀看端開聲音才訂閱，靜音時送靜音格 (aiortc 的 Opus 對靜音幾乎不佔流量)。
- OpusEncoder：WS 串流路徑用 (PyAV libopus)，一塊 20ms PCM → 一個 Opus 封包。
擷取用 soundcard 套件；沒裝或沒有喇叭時 available 為 False，其他功能照常。"""
from __future__ import annotations

import asyncio
import collections
import fractions
import logging
import threading
import time
import types

import numpy as np

log = logging.getLogger(__name__)

RATE = 48000
CHANNELS = 2
FRAME = 960                  # 20ms
FRAME_S = FRAME / RATE
OPUS_BITRATE = 96_000
REOPEN_S = 2.0               # 每隔幾秒檢查預設喇叭有沒有換 (換了就重開)
RETRY_S = 5.0                # 開錄音失敗時多久再試
TRACK_KEEP = 3               # WebRTC 音訊軌最多積壓幾塊 (60ms)，多的丟掉，延遲不累積

_sc = None
_sc_error = None


def _soundcard():
    """延遲載入 soundcard。0.4.5 還在用 numpy 2 移除的 fromstring：只給它的模組一個有 fromstring 的替身，不動全域 numpy。"""
    global _sc, _sc_error
    if _sc is not None or _sc_error is not None:
        return _sc
    try:
        import soundcard.mediafoundation as mf
        if not hasattr(np, "fromstring") or _fromstring_broken():
            shim = types.SimpleNamespace(**{k: getattr(np, k) for k in dir(np) if not k.startswith("__")})
            shim.fromstring = lambda b, dtype=float: np.frombuffer(b, dtype=dtype).copy()
            mf.numpy = shim
        import soundcard
        _sc = soundcard
    except Exception as e:      # 沒裝 / 不是 Windows / COM 失敗
        _sc_error = e
        log.info("無法使用電腦聲音擷取：%s", e)
    return _sc


def _fromstring_broken() -> bool:
    try:
        np.fromstring(b"\0\0\0\0", dtype="float32")
        return False
    except Exception:
        return True


def _com_init() -> bool:
    """這條執行緒初始化 COM (MTA)；成功 (含已初始化 S_FALSE) 回 True，之後要 CoUninitialize。"""
    try:
        import ctypes
        hr = ctypes.windll.ole32.CoInitializeEx(None, 0)   # COINIT_MULTITHREADED
        return hr in (0, 1)
    except Exception:
        return False


def _com_uninit() -> None:
    try:
        import ctypes
        ctypes.windll.ole32.CoUninitialize()
    except Exception:
        pass


def to_s16(block: np.ndarray) -> np.ndarray:
    """float32 (n, ch) → int16 (n, 2)：單聲道複製成立體聲、多聲道取前兩個。"""
    if block.ndim == 1:
        block = block[:, None]
    if block.shape[1] == 1:
        block = np.repeat(block, 2, axis=1)
    elif block.shape[1] > 2:
        block = block[:, :2]
    return (np.clip(block, -1.0, 1.0) * 32767.0).astype(np.int16)


class AudioHub:
    """共用的 loopback 擷取。subscribe(cb) 的 cb(pcm_int16 (960, 2), t_monotonic) 在擷取執行緒呼叫，要很快回來。"""

    def __init__(self, opener=None):
        self._subs: dict[int, object] = {}
        self._next = 0
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._stop = False
        self._opener = opener or self._open_default
        self.error: str | None = None
        self.device: str | None = None

    # ------------------------------------------------------------ 訂閱

    @property
    def available(self) -> bool:
        return self._opener is not self._open_default or _soundcard() is not None

    @property
    def active(self) -> bool:
        with self._lock:
            return bool(self._subs)

    def subscribe(self, cb) -> int:
        with self._lock:
            self._next += 1
            tok = self._next
            self._subs[tok] = cb
            if self._thread is None or not self._thread.is_alive():
                self._stop = False
                self._thread = threading.Thread(target=self._run, name="pd-audio", daemon=True)
                self._thread.start()
        self._wake.set()
        return tok

    def unsubscribe(self, tok: int | None) -> None:
        if tok is None:
            return
        with self._lock:
            self._subs.pop(tok, None)

    def close(self) -> None:
        with self._lock:
            self._subs.clear()
            self._stop = True
        self._wake.set()

    # ------------------------------------------------------------ 擷取

    @staticmethod
    def _open_default():
        """回傳 (名稱, recorder context manager)。"""
        sc = _soundcard()
        if sc is None:
            raise RuntimeError(f"soundcard 無法使用：{_sc_error}")
        sp = sc.default_speaker()
        mic = sc.get_microphone(id=str(sp.name), include_loopback=True)
        return sp.name, mic.recorder(samplerate=RATE, channels=CHANNELS, blocksize=FRAME)

    def _default_name(self):
        sc = _sc
        try:
            return sc.default_speaker().name if sc is not None else None
        except Exception:
            return None

    def _run(self) -> None:
        com = _com_init()          # soundcard 只在 import 它的執行緒初始化 COM；擷取執行緒要自己來
        try:
            while True:
                with self._lock:
                    if self._stop or not self._subs:
                        self._thread = None
                        return
                try:
                    name, rec = self._opener()
                except Exception as e:
                    self.error = str(e)
                    log.warning("開啟電腦聲音擷取失敗：%s", e)
                    self._wake.clear()
                    self._wake.wait(RETRY_S)
                    continue
                self.error, self.device = None, name
                log.info("電腦聲音擷取開始：%s", name)
                try:
                    self._capture(rec, name)
                except Exception as e:
                    self.error = str(e)
                    log.warning("電腦聲音擷取中斷：%s", e)
                    self._wake.clear()
                    self._wake.wait(1.0)
                log.info("電腦聲音擷取停止")
        finally:
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None
            if com:
                _com_uninit()

    def _capture(self, rec, name) -> None:
        buf = np.zeros((0, 2), dtype=np.int16)
        check_at = time.monotonic() + REOPEN_S
        with rec as r:
            while True:
                with self._lock:
                    if self._stop or not self._subs:
                        return
                    subs = list(self._subs.values())
                block = r.record(numframes=FRAME)
                now = time.monotonic()
                if block is None or len(block) == 0:
                    continue
                buf = np.concatenate([buf, to_s16(np.asarray(block, dtype=np.float32))])
                while len(buf) >= FRAME:
                    pcm, buf = buf[:FRAME], buf[FRAME:]
                    for cb in subs:
                        try:
                            cb(pcm, now)
                        except Exception:
                            log.debug("聲音訂閱者出錯", exc_info=True)
                if now >= check_at:
                    check_at = now + REOPEN_S
                    cur = self._default_name()
                    if cur is not None and cur != name:
                        log.info("預設喇叭換成 %s，重新擷取", cur)
                        return


# ---------------------------------------------------------------- WebRTC 音訊軌

def _silence() -> np.ndarray:
    return np.zeros((FRAME, 2), dtype=np.int16)


def make_frame(pcm: np.ndarray, pts: int):
    import av
    f = av.AudioFrame.from_ndarray(np.ascontiguousarray(pcm).reshape(1, -1), format="s16", layout="stereo")
    f.sample_rate = RATE
    f.pts = pts
    f.time_base = fractions.Fraction(1, RATE)
    return f


try:
    from aiortc import MediaStreamTrack as _Track
    from aiortc.mediastreams import MediaStreamError as _TrackError
except Exception:          # 測試環境沒有 aiortc 時仍可匯入本模組
    _Track = object
    _TrackError = RuntimeError


class LoopbackTrack(_Track):
    """電腦聲音的 WebRTC 音訊軌。set_enabled(True) 才訂閱 AudioHub；否則送靜音。"""
    kind = "audio"

    def __init__(self, hub: AudioHub, allowed=lambda: True):
        super().__init__()
        self.hub = hub
        self.allowed = allowed
        self._q: collections.deque = collections.deque()
        self._tok = None
        self._loop = None
        self._t0 = None
        self._pts = 0
        self.want = False

    def set_enabled(self, on: bool) -> None:
        self.want = bool(on)
        self._sync()

    def _sync(self) -> None:
        on = self.want and self.allowed() and self.readyState == "live"
        if on and self._tok is None:
            self._q.clear()
            self._tok = self.hub.subscribe(self._push)
        elif not on and self._tok is not None:
            self.hub.unsubscribe(self._tok)
            self._tok = None
            self._q.clear()

    def _push(self, pcm, t) -> None:          # 擷取執行緒
        self._q.append(pcm)
        while len(self._q) > TRACK_KEEP:
            self._q.popleft()

    def stop(self) -> None:
        super().stop()
        self.hub.unsubscribe(self._tok)
        self._tok = None

    async def recv(self):
        if self.readyState != "live":
            raise _TrackError
        if self._t0 is None:
            self._t0 = time.monotonic()
        else:
            self._pts += FRAME
            wait = self._t0 + self._pts / RATE - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            elif wait < -0.2:                  # 卡住很久：時間軸跳到現在
                self._t0 = time.monotonic() - self._pts / RATE
        self._sync()                           # 控制台關掉聲音分享時立刻停
        pcm = self._q.popleft() if self._q else _silence()
        return make_frame(pcm, self._pts)


# ---------------------------------------------------------------- Opus (WS 串流)

class OpusEncoder:
    def __init__(self, bitrate: int = OPUS_BITRATE):
        import av
        c = av.CodecContext.create("libopus", "w")
        c.sample_rate = RATE
        c.layout = "stereo"
        c.format = "s16"
        c.bit_rate = bitrate
        c.time_base = fractions.Fraction(1, RATE)
        c.options = {"application": "lowdelay", "frame_duration": "20"}
        c.open()
        self.c = c
        self._pts = 0

    def encode(self, pcm: np.ndarray) -> list[bytes]:
        f = make_frame(pcm, self._pts)
        self._pts += FRAME
        return [bytes(p) for p in self.c.encode(f)]
