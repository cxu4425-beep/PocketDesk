"""winput 測試：所有 SendInput 都被替換，不會產生真實輸入。"""
import ctypes
import math
import os

import pytest

from pocketdesk import winput as w

MON = {"index": 1, "left": 0, "top": 0, "width": 1600, "height": 900, "primary": True}


@pytest.fixture
def sent(monkeypatch):
    """記錄 _send 收到的 INPUT，並固定游標/虛擬桌面。"""
    log = []

    def fake_send(inputs):
        for i in inputs:
            if i.type == w.INPUT_MOUSE:
                m = i.mi
                log.append(("m", m.dwFlags, m.dx, m.dy, m.mouseData))
            else:
                k = i.ki
                log.append(("k", k.wVk, k.wScan, k.dwFlags))
        return len(inputs)

    def no_real(*a, **kw):
        raise AssertionError("不應呼叫真實 SendInput")

    monkeypatch.setattr(w, "_send", fake_send)
    monkeypatch.setattr(w.user32, "SendInput", no_real)
    monkeypatch.setattr(w, "_cursor_pos", lambda: (800, 450))
    monkeypatch.setattr(w, "_virtual_screen", lambda: (0, 0, 1600, 900))
    return log


@pytest.fixture
def ctl(sent):
    return w.Controller(lambda: MON)


# ---------------------------------------------------------------- 結構


def test_struct_sizes():
    assert ctypes.sizeof(w.INPUT) == 40
    assert ctypes.sizeof(w.MOUSEINPUT) == 32
    assert ctypes.sizeof(w.KEYBDINPUT) == 24


def test_argtypes_declared():
    assert w.user32.SendInput.restype is not None
    assert w.kernel32.GlobalAlloc.restype is w.wintypes.HGLOBAL
    assert w.kernel32.GlobalLock.restype is w.wintypes.LPVOID
    assert w.kernel32.GlobalLock.argtypes == [w.wintypes.HGLOBAL]
    assert w.user32.GetClipboardData.restype is w.wintypes.HANDLE
    assert w.user32.SetClipboardData.argtypes == [w.wintypes.UINT, w.wintypes.HANDLE]


# ---------------------------------------------------------------- VK 表


def test_vk_table():
    for i in range(1, 13):
        assert w.vk_from_name(f"F{i}") == (0x6F + i, 0)
    assert w.vk_from_name("Enter") == (0x0D, 0)
    assert w.vk_from_name("enter") == (0x0D, 0)
    assert w.vk_from_name("Esc") == (0x1B, 0)
    assert w.vk_from_name("Control") == (0x11, 0)
    assert w.vk_from_name("Meta") == (0x5B, 0)
    assert w.vk_from_name("ArrowLeft") == (0x25, 0)
    for name in ("Backspace", "Tab", "Escape", "Delete", "ArrowUp", "ArrowDown", "ArrowRight",
                 "Home", "End", "PageUp", "PageDown", "Win", "Ctrl", "Alt", "Shift"):
        assert w.vk_from_name(name) is not None, name


def test_vk_single_chars():
    assert w.vk_from_name("a") == (0x41, 0)
    assert w.vk_from_name(" ") == (0x20, 0)
    vk, mods = w.vk_from_name("A")
    assert vk == 0x41 and mods & 1
    assert w.vk_from_name("") is None
    assert w.vk_from_name("NoSuchKey") is None
    assert w.vk_from_name("😀") is None
    assert w.vk_from_name("x" * 100) is None
    assert w.vk_from_name(None) is None


# ---------------------------------------------------------------- 事件


def test_move_absolute(ctl, sent):
    ctl.handle({"t": "move", "x": 0.5, "y": 0.5})
    assert len(sent) == 1
    kind, flags, dx, dy, _ = sent[0]
    assert flags & w.MOUSEEVENTF_ABSOLUTE and flags & w.MOUSEEVENTF_VIRTUALDESK
    # 像素 800,450 → 正規化座標
    assert dx * 1600 // 65536 == 800 and dy * 900 // 65536 == 450


def test_move_corners_exact(ctl, sent):
    ctl.handle({"t": "move", "x": 1, "y": 1})
    _, _, dx, dy, _ = sent[0]
    assert dx * 1600 // 65536 == 1599 and dy * 900 // 65536 == 899
    assert dx <= 65535 and dy <= 65535


def test_rel_accumulates(ctl, sent):
    ctl.handle({"t": "rel", "dx": 0.4, "dy": 0})
    assert sent == []
    ctl.handle({"t": "rel", "dx": 0.7, "dy": 0})
    assert len(sent) == 1
    _, _, dx, _, _ = sent[0]
    assert dx * 1600 // 65536 == 801


def test_rel_clamped_to_monitor(ctl, sent):
    ctl.handle({"t": "rel", "dx": 1e6, "dy": -1e6})
    _, _, dx, dy, _ = sent[0]
    assert dx * 1600 // 65536 == 1599 and dy * 900 // 65536 == 0


def test_middle_button_and_release_all(ctl, sent):
    ctl.handle({"t": "down", "b": 1})
    assert sent[-1][1] == w.MOUSEEVENTF_MIDDLEDOWN
    ctl.handle({"t": "down", "b": 2, "x": 0.1, "y": 0.1})
    assert sent[-1][1] == w.MOUSEEVENTF_RIGHTDOWN
    sent.clear()
    ctl.release_all()
    flags = {e[1] for e in sent}
    assert flags == {w.MOUSEEVENTF_MIDDLEUP, w.MOUSEEVENTF_RIGHTUP}
    sent.clear()
    ctl.release_all()
    assert sent == []


def test_up_clears_held(ctl, sent):
    ctl.handle({"t": "down"})
    ctl.handle({"t": "up"})
    sent.clear()
    ctl.release_all()
    assert sent == []


def test_clicks(ctl, sent):
    ctl.handle({"t": "click"})
    assert [e[1] for e in sent] == [w.MOUSEEVENTF_LEFTDOWN, w.MOUSEEVENTF_LEFTUP]
    sent.clear()
    ctl.handle({"t": "dblclick", "x": 0.2, "y": 0.3})
    assert sent[0][1] & w.MOUSEEVENTF_ABSOLUTE
    assert [e[1] for e in sent[1:]] == [w.MOUSEEVENTF_LEFTDOWN, w.MOUSEEVENTF_LEFTUP] * 2
    sent.clear()
    ctl.handle({"t": "rclick"})
    assert [e[1] for e in sent] == [w.MOUSEEVENTF_RIGHTDOWN, w.MOUSEEVENTF_RIGHTUP]


def test_scroll_vertical_and_horizontal(ctl, sent):
    ctl.handle({"t": "scroll", "dy": -120, "dx": 240})
    assert sent[0][1] == w.MOUSEEVENTF_WHEEL and sent[0][4] == (-120) & 0xFFFFFFFF
    assert sent[1][1] == w.MOUSEEVENTF_HWHEEL and sent[1][4] == 240
    sent.clear()
    ctl.handle({"t": "scroll", "dy": 10**9})
    assert sent[0][4] == w.MAX_SCROLL


def test_text_unicode_and_surrogates(ctl, sent):
    ctl.handle({"t": "text", "text": "中😀\n\x07"})
    units = [e[2] for e in sent if e[3] & w.KEYEVENTF_UNICODE and not e[3] & w.KEYEVENTF_KEYUP]
    assert units == [ord("中"), 0xD83D, 0xDE00]
    enters = [e for e in sent if e[1] == w.VK_RETURN]
    assert len(enters) == 2   # 按下 + 放開；\x07 被丟掉


def test_text_length_limit(ctl, sent):
    ctl.handle({"t": "text", "text": "a" * 10000})
    assert len(sent) == 2 * w.MAX_TEXT


def test_keys_combo_order(ctl, sent):
    ctl.handle({"t": "keys", "keys": ["Ctrl", "c"]})
    seq = [(e[1], bool(e[3] & w.KEYEVENTF_KEYUP)) for e in sent]
    assert seq == [(0x11, False), (0x43, False), (0x43, True), (0x11, True)]


def test_keys_ctrl_uppercase_no_shift(ctl, sent):
    ctl.handle({"t": "keys", "keys": ["Ctrl", "C"]})
    assert w.VK_SHIFT not in [e[1] for e in sent]


def test_keys_implied_shift(ctl, sent):
    ctl.handle({"t": "keys", "keys": ["!"]})
    vks = [e[1] for e in sent]
    assert vks[0] == w.VK_SHIFT and vks[-1] == w.VK_SHIFT


def test_keys_extended_flag(ctl, sent):
    ctl.handle({"t": "keys", "keys": ["ArrowLeft"]})
    assert all(e[3] & w.KEYEVENTF_EXTENDEDKEY for e in sent)
    sent.clear()
    ctl.handle({"t": "keys", "keys": ["F5"]})
    assert not any(e[3] & w.KEYEVENTF_EXTENDEDKEY for e in sent)


def test_keys_limits(ctl, sent):
    ctl.handle({"t": "keys", "keys": ["a"] * 6})
    assert sent == []
    ctl.handle({"t": "keys", "keys": ["Ctrl", 5]})
    assert sent == []


def test_partial_send_tracks_modifiers(ctl, sent, monkeypatch):
    log = []
    monkeypatch.setattr(w, "_send", lambda inputs: (log.append(len(inputs)), 1)[1])
    ctl.handle({"t": "keys", "keys": ["Ctrl", "Shift", "Escape"]})
    assert ctl._held_keys == {0x11, 0x10}
    monkeypatch.setattr(w, "_send", lambda inputs: (log.append([i.ki.wVk for i in inputs]), len(inputs))[1])
    ctl.release_all()
    assert sorted(log[-1]) == [0x10, 0x11]
    assert ctl._held_keys == set()


def test_disabled_sends_nothing(ctl, sent):
    ctl.handle({"t": "down", "b": 0})
    sent.clear()
    ctl.enabled = False   # 關閉時自動放開
    assert [e[1] for e in sent] == [w.MOUSEEVENTF_LEFTUP]
    sent.clear()
    for ev in ({"t": "click"}, {"t": "move", "x": 0.5, "y": 0.5}, {"t": "keys", "keys": ["a"]},
               {"t": "text", "text": "x"}, {"t": "scroll", "dy": 120}):
        ctl.handle(ev)
    assert sent == []
    ctl.enabled = True
    ctl.handle({"t": "click"})
    assert len(sent) == 2


def test_monitor_change_applies_immediately(sent):
    mons = [MON]
    c = w.Controller(lambda: mons[0])
    mons[0] = {"index": 2, "left": 1600, "top": 0, "width": 1600, "height": 900}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(w, "_virtual_screen", lambda: (0, 0, 3200, 900))
        c.handle({"t": "move", "x": 0, "y": 0})
    _, _, dx, _, _ = sent[0]
    assert dx * 3200 // 65536 == 1600


HOSTILE = [
    None, "click", 123, [], [{"t": "click"}], {"t": None}, {"t": 5}, {"t": ["click"]}, {},
    {"t": "unknown"}, {"t": "ping", "ts": 1}, {"t": "info", "mode": "x"}, {"t": "view"},
    {"t": "move"}, {"t": "move", "x": 0.5}, {"t": "move", "x": "0.5", "y": "0.5"},
    {"t": "move", "x": float("nan"), "y": 0.1}, {"t": "move", "x": float("inf"), "y": 0.1},
    {"t": "move", "x": True, "y": False}, {"t": "move", "x": 1e308, "y": -1e308},
    {"t": "move", "x": 10**400, "y": 0}, {"t": "move", "x": {"a": 1}, "y": [1]},
    {"t": "rel", "dx": "a"}, {"t": "rel", "dx": math.nan, "dy": 1}, {"t": "rel", "dx": None},
    {"t": "down", "b": 99}, {"t": "down", "b": "2"}, {"t": "up", "b": -1}, {"t": "down", "b": True},
    {"t": "click", "x": "1"}, {"t": "rclick", "x": 0.1, "y": None},
    {"t": "scroll", "dy": "120"}, {"t": "scroll", "dy": math.inf}, {"t": "scroll", "dx": -10**30},
    {"t": "text"}, {"t": "text", "text": 5}, {"t": "text", "text": None}, {"t": "text", "text": ["a"]},
    {"t": "text", "text": "𐏿\x00" * 300},
    {"t": "keys"}, {"t": "keys", "keys": "Ctrl"}, {"t": "keys", "keys": None},
    {"t": "keys", "keys": [None]}, {"t": "keys", "keys": [["Ctrl"]]}, {"t": "keys", "keys": []},
    {"t": "keys", "keys": ["x" * 10000]}, {"t": "keys", "keys": ["😀", "\x00", "NoKey"]},
    {"t": "keys", "keys": [{"k": 1}]}, {"t": "__init__"}, {"t": "_ev_move", "x": 1, "y": 1},
    {"t": "release_all"}, {"t": "handle"},
]


@pytest.mark.parametrize("ev", HOSTILE, ids=range(len(HOSTILE)))
def test_hostile_never_raises(ctl, sent, ev):
    ctl.handle(ev)


def test_hostile_unknown_events_send_nothing(ctl, sent):
    for ev in (None, {"t": "ping"}, {"t": "info"}, {"t": "view"}, {"t": "_ev_move", "x": 1, "y": 1},
               {"t": "release_all"}, {"t": "move", "x": "a", "y": 1}, {"t": "click", "x": 0.5}):
        ctl.handle(ev)
    assert sent == []


def test_bad_monitor_getter_never_raises(sent):
    c = w.Controller(lambda: None)
    c.handle({"t": "move", "x": 0.5, "y": 0.5})
    c2 = w.Controller(lambda: 1 / 0)
    c2.handle({"t": "move", "x": 0.5, "y": 0.5})


def test_send_exception_never_raises(ctl, monkeypatch):
    def boom(inputs):
        raise OSError("x")
    monkeypatch.setattr(w, "_send", boom)
    ctl.handle({"t": "click"})
    ctl.handle({"t": "down"})
    ctl.release_all()


# ---------------------------------------------------------------- 剪貼簿


def test_set_clipboard_type_check():
    with pytest.raises(TypeError):
        w.set_clipboard_text(None)


@pytest.mark.skipif(os.environ.get("PD_TEST_CLIPBOARD") != "1",
                    reason="會改動真實剪貼簿；設 PD_TEST_CLIPBOARD=1 才跑")
def test_clipboard_roundtrip():
    old = w.get_clipboard_text()
    try:
        w.set_clipboard_text("PocketDesk 測試 😀\n第二行")
        assert w.get_clipboard_text() == "PocketDesk 測試 😀\r\n第二行"
        w.set_clipboard_text("")
        assert w.get_clipboard_text() == ""
    finally:
        w.set_clipboard_text(old)


def test_release_all_by_owner(ctl, sent):
    # A 正在拖曳時 B 斷線：只放開 B 按住的，A 的左鍵維持按下
    ctl.handle({"t": "down", "b": 0}, owner="A")
    ctl.handle({"t": "down", "b": 2}, owner="B")
    sent.clear()
    ctl.release_all(owner="B")
    assert {e[1] for e in sent} == {w.MOUSEEVENTF_RIGHTUP}
    assert ctl._held_buttons == {0}
    sent.clear()
    ctl.release_all(owner="nobody")
    assert sent == []
    ctl.release_all(owner="A")
    assert {e[1] for e in sent} == {w.MOUSEEVENTF_LEFTUP}
    assert ctl._held_buttons == set() and ctl._owners == {}


def test_input_block(monkeypatch):
    c = w.Controller(lambda: MON)
    monkeypatch.setattr(w, "_secure_desktop", lambda: False)
    monkeypatch.setattr(w, "_foreground_elevated", lambda: False)
    assert c.input_block() is None
    monkeypatch.setattr(w, "_foreground_elevated", lambda: True)
    assert c.input_block() == "elevated"
    monkeypatch.setattr(w, "_secure_desktop", lambda: True)
    assert c.input_block() == "secure"


def test_foreground_elevated_levels(monkeypatch):
    """完整性等級比我們高、或連讀都不給讀 → 視為系統管理員視窗。"""
    from types import SimpleNamespace

    def pid(hwnd, ref):
        ref._obj.value = 42
        return 1
    monkeypatch.setattr(w, "user32", SimpleNamespace(GetForegroundWindow=lambda: 7, GetWindowThreadProcessId=pid))
    monkeypatch.setattr(w, "kernel32", SimpleNamespace(OpenProcess=lambda *a: "other", CloseHandle=lambda h: 1,
                                                       GetCurrentProcess=lambda: "me"))
    lv = {"me": 0x2000, "other": 0x2000}
    monkeypatch.setattr(w, "_integrity", lambda h: lv[h])
    assert w._foreground_elevated() is False
    lv["other"] = 0x3000
    assert w._foreground_elevated() is True
    lv["other"] = None
    assert w._foreground_elevated() is False

    def denied(h):
        if h == "other":
            raise PermissionError
        return 0x2000
    monkeypatch.setattr(w, "_integrity", denied)
    assert w._foreground_elevated() is True


def test_input_block_real_call():
    assert w.input_block() in (None, "secure", "elevated")
    assert w._integrity(w.kernel32.GetCurrentProcess()) >= 0x1000


def test_cursor_position(monkeypatch):
    """v2.5：游標在分享螢幕上的比例位置；在別的螢幕或讀不到時為 None。"""
    from types import SimpleNamespace
    pt = {"xy": (400, 675), "ok": 1}

    def get(ref):
        ref._obj.x, ref._obj.y = pt["xy"]
        return pt["ok"]
    c = w.Controller(lambda: MON)
    monkeypatch.setattr(w, "user32", SimpleNamespace(GetCursorPos=get))
    assert c.cursor() == (0.25, 0.75)
    pt["xy"] = (-5, 100)
    assert c.cursor() is None
    pt.update(xy=(400, 675), ok=0)
    assert c.cursor() is None
