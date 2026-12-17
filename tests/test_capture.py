"""capture 測試：影像處理不需螢幕；真實擷取只讀取畫面，沒有螢幕時自動 skip。"""
import time

import numpy as np
import pytest

from pocketdesk import capture as c


def _monitors():
    try:
        return c.list_monitors()
    except Exception:
        return []


needs_screen = pytest.mark.skipif(not _monitors(), reason="沒有可擷取的螢幕")


# ---------------------------------------------------------------- 不需螢幕


@pytest.mark.parametrize("w,h,mw", [(2560, 1440, 1600), (1365, 767, 1600), (1001, 333, 640),
                                    (3, 3, 1600), (7680, 4321, 3840)])
def test_scale_even(w, h, mw):
    img = np.zeros((h, w, 3), np.uint8)
    out = c._scale(img, mw)
    oh, ow = out.shape[:2]
    assert ow % 2 == 0 and oh % 2 == 0
    assert ow <= max(mw, 2)
    assert out.flags["C_CONTIGUOUS"] and out.dtype == np.uint8 and out.shape[2] == 3


def test_scale_noncontiguous_input():
    bgra = np.zeros((100, 200, 4), np.uint8)
    out = c._scale(bgra[:, :, :3], 1600)
    assert out.shape == (100, 200, 3) and out.flags["C_CONTIGUOUS"]


@pytest.mark.parametrize("w,h,mw,mh,out", [
    (2560, 1440, 1280, 720, (1280, 720)),       # 16:9 → 720p
    (2560, 1440, 1920, 1080, (1920, 1080)),     # 16:9 → 1080p
    (2560, 1600, 1280, 720, (1152, 720)),       # 16:10：高度先到上限
    (3440, 1440, 1280, 720, (1280, 536)),       # 超寬：寬度先到上限
    (1440, 2560, 1280, 720, (720, 1280)),       # 直立螢幕：框轉 90°
    (1280, 720, 1920, 1080, (1280, 720)),       # 不放大
    (1366, 768, 1280, 720, (1280, 720)),
])
def test_scale_max_height(w, h, mw, mh, out):
    o = c._scale(np.zeros((h, w, 3), np.uint8), mw, mh)
    assert (o.shape[1], o.shape[0]) == out


def test_scale_uses_inter_linear(monkeypatch):
    seen = []
    real = c.cv2.resize

    def spy(img, size, interpolation=None):
        seen.append(interpolation)
        return real(img, size, interpolation=interpolation)
    monkeypatch.setattr(c.cv2, "resize", spy)
    c._scale(np.zeros((1440, 2560, 3), np.uint8), 1280, 720)
    assert seen == [c.cv2.INTER_LINEAR]


def test_fps_value_zero_means_max():
    assert c._fps_value(0, 30) == 60
    assert c._fps_value(15, 30) == 15 and c._fps_value("x", 30) == 30 and c._fps_value(False, 30) == 30


@pytest.mark.parametrize("cur", [None, (0.0, 0.0), (0.999, 0.999), (-0.5, 0.5), (1.5, 2.0), (0.5, 0.5)])
def test_draw_cursor_bounds(cur):
    img = np.zeros((90, 160, 3), np.uint8)
    out = c._draw_cursor(img, cur)
    assert out.shape == img.shape
    assert not img.any()   # 不改動原圖
    if cur == (0.5, 0.5):
        assert out.any()


def test_clamp():
    assert c._clamp("x", 1, 60, 30) == 30
    assert c._clamp(True, 1, 60, 30) == 30
    assert c._clamp(1000, 1, 60, 30) == 60
    assert c._clamp(float("inf"), 1, 60, 30) == 30


# ---------------------------------------------------------------- 真實螢幕 (唯讀)


@needs_screen
def test_list_monitors_primary():
    mons = c.list_monitors()
    assert sum(m["primary"] for m in mons) == 1
    for i, m in enumerate(mons, 1):
        assert m["index"] == i
        assert set(m) == {"index", "left", "top", "width", "height", "primary"}
        assert m["width"] > 0 and m["height"] > 0


@needs_screen
def test_invalid_monitor_falls_back_to_primary():
    g = c.FrameGrabber(monitor=99)
    assert g.monitor["primary"]
    g.set_monitor(-5)
    assert g.monitor["primary"]


@needs_screen
def test_grabber_produces_frame():
    g = c.FrameGrabber(monitor=1, fps=15, max_width=1280)
    called = []
    g.on_new_frame = lambda: called.append(1)
    assert g.jpeg(60, 640) == (0, None)
    g.start()
    try:
        deadline = time.monotonic() + 8
        while g.frame is None and time.monotonic() < deadline:
            g.demand()
            time.sleep(0.05)
        f = g.frame
        assert f is not None, "8 秒內沒有拿到畫面"
        assert f.dtype == np.uint8 and f.ndim == 3 and f.shape[2] == 3
        assert f.shape[0] % 2 == 0 and f.shape[1] % 2 == 0
        assert f.shape[1] <= 1280
        assert g.frame_id >= 1 and called
        fid, data = g.jpeg(60, 640)
        assert isinstance(data, bytes) and data[:2] == b"\xff\xd8"
        assert fid >= 1
        fid2, data2 = g.jpeg(60, 640)
        if fid2 == fid:
            assert data2 is data   # 相同參數只壓一次
        g.set_max_width(640)
        g.set_fps(1000)
        assert g._fps == 60
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and (g.frame is None or g.frame.shape[1] > 640):
            g.demand()
            time.sleep(0.05)
        assert g.frame.shape[1] <= 640 and g.frame.shape[1] % 2 == 0
    finally:
        g.stop()
        g.join(3)
    assert not g.is_alive(), "stop() 後執行緒沒有結束"


@needs_screen
def test_grabber_callback_exception_is_swallowed():
    g = c.FrameGrabber(fps=10, max_width=640)

    def bad():
        raise RuntimeError("boom")
    g.on_new_frame = bad
    g.start()
    try:
        deadline = time.monotonic() + 8
        while g.frame_id < 1 and time.monotonic() < deadline:
            g.demand()
            time.sleep(0.05)
        assert g.is_alive()
        assert g.frame is not None
    finally:
        g.stop()
        g.join(3)


def test_check_geometry_follows_display_changes(monkeypatch):
    # 插拔/重排螢幕或改解析度：選定螢幕的座標改變要更新 (輸入對應用的也是 monitor)
    layout = [{"index": 1, "left": 0, "top": 0, "width": 1920, "height": 1080, "primary": True},
              {"index": 2, "left": 1920, "top": 0, "width": 1280, "height": 1024, "primary": False}]
    monkeypatch.setattr(c, "list_monitors", lambda: [dict(m) for m in layout])
    g = c.FrameGrabber(monitor=2)
    assert g.monitor["left"] == 1920
    assert g.check_geometry() is False and g._rebuild is False
    layout[1] = dict(layout[1], left=-2560, width=2560, height=1440)   # 改到左邊、換解析度
    assert g.check_geometry() is True and g._rebuild is True
    assert (g.monitor["left"], g.monitor["width"]) == (-2560, 2560)
    del layout[1]                                                       # 拔掉 → 退回主螢幕
    assert g.check_geometry() is True and g.monitor["index"] == 1
    layout.append({"index": 2, "left": 1920, "top": 0, "width": 1280, "height": 1024, "primary": False})
    assert g.check_geometry() is True and g.monitor["index"] == 2      # 插回來 → 回到選定的螢幕


def test_set_max_size_forces_rebuild(monkeypatch):
    monkeypatch.setattr(c, "_resolve", lambda i: {"index": 1, "left": 0, "top": 0, "width": 2560,
                                                  "height": 1440, "primary": True})
    g = c.FrameGrabber(monitor=1, fps=0, max_width=1280, max_height=720)
    assert (g._fps, g._max_width, g._max_height) == (60, 1280, 720)
    g._force = False
    g.set_max_size(1280, 720)
    assert g._force is False                    # 沒變不重抓
    g.set_max_size(1920, 1080)
    assert (g._max_width, g._max_height, g._force) == (1920, 1080, True)
    g._force = False
    g.set_max_width(1280)
    assert (g._max_width, g._max_height, g._force) == (1280, 1080, True)
    g.set_max_height(720)
    assert g._max_height == 720
    g.set_max_size(1280, None)                  # None = 高度不限
    assert g._max_height == c.HEIGHT_RANGE[1]
    assert c.FrameGrabber(monitor=1)._max_height == c.HEIGHT_RANGE[1]   # 舊呼叫方式相容
    g.set_fps(0)
    assert g._fps == 60
