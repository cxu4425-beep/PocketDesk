"""螢幕列表與背景擷取 (DXGI 優先、失敗退回 mss)。"""
from __future__ import annotations

import ctypes
import logging
import threading
import time
from ctypes import wintypes
from typing import Callable

from .winput import ensure_dpi_aware

ensure_dpi_aware()   # 必須在擷取前設定，座標才會和高 DPI 縮放一致

import cv2  # noqa: E402
import mss  # noqa: E402
import numpy as np  # noqa: E402

try:
    import dxcam  # noqa: E402
except Exception:   # 沒有 GPU / 驅動不支援
    dxcam = None

log = logging.getLogger(__name__)

__all__ = ["list_monitors", "FrameGrabber", "ensure_dpi_aware"]

IDLE_AFTER = 5.0          # 秒；沒有 demand() 就暫停擷取
GEOMETRY_CHECK = 3.0      # 秒；擷取中多久重新確認一次螢幕位置/解析度 (插拔螢幕、改解析度)
FPS_RANGE = (1, 60)
WIDTH_RANGE = (320, 3840)
HEIGHT_RANGE = (180, 4320)
JPEG_QUALITY_RANGE = (20, 95)

_MSS = getattr(mss, "MSS", None) or mss.mss

# ---------------------------------------------------------------- 游標 (Win32)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
CURSOR_SHOWING = 0x0001


class CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("hCursor", wintypes.HANDLE), ("ptScreenPos", wintypes.POINT)]


_user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
_user32.GetCursorInfo.restype = wintypes.BOOL


def _cursor() -> tuple[int, int] | None:
    """目前游標位置；游標隱藏 (例如播放影片) 時回傳 None。"""
    ci = CURSORINFO()
    ci.cbSize = ctypes.sizeof(CURSORINFO)
    if not _user32.GetCursorInfo(ctypes.byref(ci)):
        return None
    if not ci.flags & CURSOR_SHOWING:
        return None
    return ci.ptScreenPos.x, ci.ptScreenPos.y


# ---------------------------------------------------------------- 螢幕列表


def list_monitors() -> list[dict]:
    """[{"index":1,"left":0,"top":0,"width":2560,"height":1440,"primary":True}, ...]
    index 與 mss 一致 (從 1 開始)；mss 的 1 號不一定是主螢幕。"""
    with _MSS() as sct:
        mons = list(sct.monitors[1:])
    out = []
    for i, m in enumerate(mons, 1):
        p = m.get("is_primary")
        if p is None:
            p = m["left"] == 0 and m["top"] == 0   # Windows 主螢幕原點必為 (0,0)
        out.append({"index": i, "left": int(m["left"]), "top": int(m["top"]),
                    "width": int(m["width"]), "height": int(m["height"]), "primary": bool(p)})
    if out and not any(m["primary"] for m in out):
        out[0]["primary"] = True
    if out and sum(m["primary"] for m in out) > 1:
        first = next(m for m in out if m["primary"])
        for m in out:
            m["primary"] = m is first
    return out


def _resolve(index) -> dict:
    """螢幕編號 → dict；不存在就退回主螢幕。"""
    mons = list_monitors()
    if not mons:
        raise RuntimeError("找不到任何螢幕")
    if not isinstance(index, bool) and isinstance(index, int):
        for m in mons:
            if m["index"] == index:
                return m
    return next((m for m in mons if m["primary"]), mons[0])


def _region(mon: dict) -> dict:
    return {k: mon[k] for k in ("left", "top", "width", "height")}


def _same_rect(a: dict, b: dict) -> bool:
    return a.get("index") == b.get("index") and _region(a) == _region(b)


# ---------------------------------------------------------------- 擷取來源 (只能在擷取執行緒使用)


class _MssSource:
    name = "GDI (一般)"

    def __init__(self, mon: dict):
        self.mon = _region(mon)
        self.sct = _MSS()

    def grab(self, force: bool):
        shot = self.sct.grab(self.mon)
        arr = np.frombuffer(shot.bgra, np.uint8).reshape(shot.height, shot.width, 4)
        return arr[:, :, :3]

    def close(self):
        try:
            self.sct.close()
        except Exception:
            pass


def _dx_find(mon: dict) -> tuple[int, int] | None:
    """以桌面座標找出對應的顯示卡與輸出編號 (雙顯卡筆電也適用)。"""
    # 直接取模組內的單例；呼叫 DXFactory() 會每次記一筆警告
    fac = vars(dxcam).get("__factory") or dxcam.DXFactory()
    for di, outs in enumerate(fac.outputs):
        for oi, o in enumerate(outs):
            try:
                o.update_desc()
            except Exception:
                pass
            r = o.desc.DesktopCoordinates
            if (r.left, r.top, r.right - r.left, r.bottom - r.top) == (
                    mon["left"], mon["top"], mon["width"], mon["height"]):
                return di, oi
    return None


class _DxSource:
    name = "DXGI (高速)"

    def __init__(self, mon: dict):
        if dxcam is None:
            raise RuntimeError("dxcam 無法使用")
        loc = _dx_find(mon)
        if loc is None:
            raise RuntimeError("DXGI 找不到對應的輸出")
        self.loc = loc
        self.mon = mon
        self.checked = False
        self.cam = self._create()
        self.fallback: _MssSource | None = None

    def _create(self):
        cam = dxcam.create(device_idx=self.loc[0], output_idx=self.loc[1], output_color="BGR")
        if cam is None:
            raise RuntimeError("dxcam.create 失敗")
        self.checked = False      # 重建後 (例如改解析度造成 ACCESS_LOST) 要重新檢查尺寸
        return cam

    def _gdi(self, force):
        if self.fallback is None:
            self.fallback = _MssSource(self.mon)
        return self.fallback.grab(force)

    def grab(self, force: bool):
        try:
            if self.cam is None:
                self.cam = self._create()
            f = self.cam.grab()
        except Exception:
            # 鎖定畫面 / UAC 會讓 DXGI 失效：釋放後重建，期間沿用上一張畫面
            log.debug("DXGI 擷取失敗，重建", exc_info=True)
            self._release_cam()
            time.sleep(0.5)
            return self._gdi(True) if force else None
        if f is None:
            return self._gdi(True) if force else None   # 畫面靜止時 DXGI 不給影格，補抓一張
        if not self.checked:
            if f.shape[:2] != (self.mon["height"], self.mon["width"]):
                raise RuntimeError(f"DXGI 影格尺寸不符 {f.shape[:2]}")
            self.checked = True
        return f

    def _release_cam(self):
        cam, self.cam = self.cam, None
        if cam is not None:
            try:
                cam.release()
            except Exception:
                pass

    def close(self):
        self._release_cam()
        if self.fallback:
            self.fallback.close()


def _open_source(mon: dict):
    if dxcam is not None:
        src = None
        try:
            src = _DxSource(mon)
            src.grab(True)   # 試抓一張，尺寸不符等問題立刻退回 mss
            log.info("擷取方式: %s", src.name)
            return src
        except Exception as e:
            log.info("DXGI 無法使用，改用一般擷取: %s", e)
            if src is not None:
                src.close()
    src = _MssSource(mon)
    log.info("擷取方式: %s", src.name)
    return src


# ---------------------------------------------------------------- 影像處理

CURSOR_SHAPE = np.array([(0, 0), (0, 17), (4, 13), (7, 20), (10, 19), (7, 12), (12, 12)], np.float32)


def _scale(img: np.ndarray, max_width: int, max_height: int | None = None) -> np.ndarray:
    """等比例縮到 max_width×max_height 以內 (直立螢幕把框轉 90°，長邊對 max_width)，
    寬高一定是偶數 (視訊編碼需要)，輸出連續記憶體。用 INTER_LINEAR (比 INTER_AREA 快約 3 倍)。"""
    h, w = img.shape[:2]
    bw, bh = max_width, max_height or HEIGHT_RANGE[1]
    if h > w:
        bw, bh = bh, bw
    r = min(1.0, bw / w, bh / h)
    tw = max(2, int(round(w * r)))
    th = max(2, int(round(h * r)))
    tw, th = min(tw, w), min(th, h)
    tw, th = max(2, tw - tw % 2), max(2, th - th % 2)
    if (tw, th) != (w, h):
        return cv2.resize(img, (tw, th), interpolation=cv2.INTER_LINEAR)
    return np.ascontiguousarray(img)


def _draw_cursor(img: np.ndarray, cur: tuple[float, float] | None) -> np.ndarray:
    """cur 為相對螢幕的 0..1 座標；超出畫面或隱藏時不畫。回傳新影像 (不改動 base)。"""
    if cur is None:
        return img
    h, w = img.shape[:2]
    x, y = cur[0] * w, cur[1] * h
    if not (0 <= x < w and 0 <= y < h):
        return img
    s = max(1.0, w / 1400)
    pts = (CURSOR_SHAPE * s + (x, y)).astype(np.int32)
    out = img.copy()
    cv2.fillPoly(out, [pts], (255, 255, 255), cv2.LINE_AA)
    cv2.polylines(out, [pts], True, (0, 0, 0), max(1, int(s)), cv2.LINE_AA)
    return out


def _clamp(v, lo, hi, default):
    try:
        if isinstance(v, bool):
            raise TypeError
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError, OverflowError):
        return default


def _fps_value(v, default: int) -> int:
    """fps 0 (設定的「跟隨畫質」) 在這裡不知道畫質，用上限 60 擷取；呼叫端應傳實際 fps。"""
    if not isinstance(v, bool) and isinstance(v, int) and v == 0:
        return FPS_RANGE[1]
    return _clamp(v, *FPS_RANGE, default)


# ---------------------------------------------------------------- FrameGrabber


class FrameGrabber(threading.Thread):
    """背景擷取螢幕，縮放並畫上游標。沒人在看時暫停以節省 CPU。"""

    def __init__(self, monitor: int = 1, fps: int = 30, max_width: int = 1600,
                 max_height: int | None = None):
        super().__init__(daemon=True, name="FrameGrabber")
        self.frame: np.ndarray | None = None
        self.frame_id = 0
        self.monitor: dict = _resolve(monitor)
        self._want = monitor                 # 使用者選的螢幕編號 (暫時不存在時 monitor 會退回主螢幕)
        self._geo_at = time.monotonic()
        self.on_new_frame: Callable[[], None] | None = None
        self._fps = _fps_value(fps, 30)
        self._max_width = _clamp(max_width, *WIDTH_RANGE, 1600)
        self._max_height = _clamp(max_height, *HEIGHT_RANGE, HEIGHT_RANGE[1])
        self._last_demand = 0.0
        self._idle = True
        self._rebuild = False
        self._force = False
        self._lock = threading.Lock()        # frame / frame_id 一起更新
        self._jpeg_lock = threading.Lock()
        self._jpeg_cache: tuple[tuple | None, bytes | None] = (None, None)
        self._wake = threading.Event()
        self._stopped = threading.Event()
        self.source_name = ""

    # ------------------------------------------------------------ 公開

    def demand(self) -> None:
        self._last_demand = time.monotonic()
        if self._idle:
            self._wake.set()

    def set_monitor(self, index: int) -> None:
        m = _resolve(index)
        self._want = index
        self.monitor = m
        self._rebuild = True
        self._wake.set()

    def check_geometry(self) -> bool:
        """重新查詢選定螢幕的位置/大小；有變就更新 monitor 並重建擷取來源。回傳是否有變。"""
        self._geo_at = time.monotonic()
        try:
            m = _resolve(self._want)
        except Exception:
            log.debug("重新查詢螢幕失敗", exc_info=True)
            return False
        if _same_rect(m, self.monitor):
            return False
        log.info("螢幕配置改變：%s → %s", _region(self.monitor), _region(m))
        self.monitor = m
        self._rebuild = True
        return True

    def set_fps(self, fps: int) -> None:
        self._fps = _fps_value(fps, self._fps)

    def set_max_width(self, w: int) -> None:
        self.set_max_size(w, self._max_height)

    def set_max_height(self, h: int) -> None:
        self.set_max_size(self._max_width, h)

    def set_max_size(self, w: int, h: int | None) -> None:
        """畫質的 max_width / max_height；None = 高度不限。"""
        nw = _clamp(w, *WIDTH_RANGE, self._max_width)
        nh = _clamp(h, *HEIGHT_RANGE, HEIGHT_RANGE[1]) if h is not None else HEIGHT_RANGE[1]
        if (nw, nh) != (self._max_width, self._max_height):
            self._max_width, self._max_height = nw, nh
            self._force = True

    def jpeg(self, quality: int, width: int) -> tuple[int, bytes | None]:
        """備援模式用：目前影格的 JPEG (相同參數只壓一次)。"""
        q = _clamp(quality, *JPEG_QUALITY_RANGE, 60)
        width = _clamp(width, 16, 100_000, 100_000)
        with self._lock:
            fid, img = self.frame_id, self.frame
        if img is None:
            return fid, None
        with self._jpeg_lock:
            key = (fid, q, width)
            if self._jpeg_cache[0] != key:
                h, w = img.shape[:2]
                if width < w:
                    img = cv2.resize(img, (width, max(1, int(round(h * width / w)))),
                                     interpolation=cv2.INTER_AREA)
                ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, q])
                if not ok:
                    return fid, None
                self._jpeg_cache = (key, buf.tobytes())
            return fid, self._jpeg_cache[1]

    def stop(self) -> None:
        self._stopped.set()
        self._wake.set()

    # ------------------------------------------------------------ 執行緒

    def _publish(self, img: np.ndarray) -> None:
        with self._lock:
            self.frame = img
            self.frame_id += 1
        cb = self.on_new_frame
        if cb:
            try:
                cb()
            except Exception:
                log.debug("on_new_frame 例外", exc_info=True)

    def _sleep_until(self, t: float) -> bool:
        """睡到 perf_counter() >= t；停止時回 True。Event.wait 解析度可能只有 15.6ms，
        最後一小段改用高解析度的 time.sleep (Python 3.11+ 在 Windows 用高解析度計時器)。"""
        while True:
            left = t - time.perf_counter()
            if left <= 0:
                return self._stopped.is_set()
            if left > 0.03:
                if self._stopped.wait(left - 0.02):
                    return True
            else:
                time.sleep(left)
                return self._stopped.is_set()

    def run(self) -> None:
        src = None
        base = None
        prev_cur = ()
        fails = 0
        next_t = None       # 下一格的絕對截止時間 (perf_counter)；用相對等待誤差會一直累積
        try:
            while not self._stopped.is_set():
                if time.monotonic() - self._last_demand > IDLE_AFTER:
                    next_t = None
                    if not self._idle:
                        self._idle = True
                        if src is not None:   # 閒置時釋放 DXGI 資源
                            src.close()
                            src = None
                    base = None   # 有人重新連線時一定重抓
                    self._geo_at = 0.0   # 恢復擷取時先確認螢幕配置
                    self._wake.wait(1.0)
                    self._wake.clear()
                    continue
                self._idle = False
                start = time.perf_counter()
                if time.monotonic() - self._geo_at >= GEOMETRY_CHECK:
                    self.check_geometry()   # mss 不會因配置改變而出錯，只能定期比對
                mon = self.monitor
                try:
                    if src is None or self._rebuild:
                        self._rebuild = False
                        if src is not None:
                            src.close()
                            src = None
                        base = None
                        src = _open_source(mon)
                        self.source_name = src.name
                    force = base is None or self._force
                    self._force = False
                    raw = src.grab(force)
                    fails = 0
                except Exception as e:
                    fails += 1
                    log.warning("擷取失敗 (%d): %s", fails, e)
                    if src is not None:
                        src.close()
                        src = None
                    next_t = None
                    if self._stopped.wait(min(5.0, 0.5 * fails)):
                        break
                    try:   # 螢幕可能被拔掉，重新對應 (回到使用者選的螢幕，不存在才退回主螢幕)
                        self.monitor = _resolve(self._want)
                        self._geo_at = time.monotonic()
                    except Exception:
                        pass
                    continue
                if raw is not None:
                    base = _scale(raw, self._max_width, self._max_height)
                pos = _cursor()
                cur = None if pos is None else ((pos[0] - mon["left"]) / mon["width"],
                                                (pos[1] - mon["top"]) / mon["height"])
                if base is not None and (raw is not None or cur != prev_cur):
                    self._publish(_draw_cursor(base, cur))
                    prev_cur = cur
                interval = 1.0 / self._fps
                next_t = (start if next_t is None else next_t) + interval
                now = time.perf_counter()
                if now - next_t > interval:
                    next_t = now            # 落後超過一格：重新對時，不連續補抓
                if self._sleep_until(next_t):
                    break
        finally:
            if src is not None:
                src.close()
