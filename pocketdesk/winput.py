"""Win32 輸入控制 (SendInput) 與剪貼簿。

所有真正送出輸入的動作都集中在 _send()，測試時替換它即可，不會動到真實滑鼠鍵盤。
注意：Ctrl+Alt+Del 是安全注意序列 (SAS)，SendInput 無法送出。
"""
from __future__ import annotations

import ctypes
import logging
import math
import re
import threading
import time
from ctypes import wintypes
from typing import Callable

log = logging.getLogger(__name__)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# ---------------------------------------------------------------- DPI


def ensure_dpi_aware() -> None:
    """設定行程為 Per-Monitor DPI 感知 (可重複呼叫)。座標與擷取畫面才會一致。"""
    try:
        f = user32.SetProcessDpiAwarenessContext
        f.argtypes = [wintypes.HANDLE]
        f.restype = wintypes.BOOL
        if f(wintypes.HANDLE(-4)):   # PER_MONITOR_AWARE_V2
            return
    except Exception:
        pass
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


ensure_dpi_aware()

# ---------------------------------------------------------------- 結構 (64 位元正確)

ULONG_PTR = ctypes.c_size_t

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79
MAPVK_VK_TO_VSC = 0


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


# ---------------------------------------------------------------- Win32 函式型別

user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
user32.VkKeyScanW.restype = ctypes.c_short
user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.MapVirtualKeyW.restype = wintypes.UINT

user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL

advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
user32.OpenInputDesktop.restype = wintypes.HANDLE
user32.CloseDesktop.argtypes = [wintypes.HANDLE]
user32.CloseDesktop.restype = wintypes.BOOL
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
advapi32.OpenProcessToken.restype = wintypes.BOOL
advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                                         ctypes.POINTER(wintypes.DWORD)]
advapi32.GetTokenInformation.restype = wintypes.BOOL
advapi32.GetSidSubAuthorityCount.argtypes = [wintypes.LPVOID]
advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
advapi32.GetSidSubAuthority.argtypes = [wintypes.LPVOID, wintypes.DWORD]
advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = wintypes.LPVOID
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.restype = wintypes.HGLOBAL
kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalSize.restype = ctypes.c_size_t

# ---------------------------------------------------------------- VK 表

VK: dict[str, int] = {
    "Enter": 0x0D, "Backspace": 0x08, "Tab": 0x09, "Escape": 0x1B, "Delete": 0x2E, "Insert": 0x2D,
    "ArrowLeft": 0x25, "ArrowUp": 0x26, "ArrowRight": 0x27, "ArrowDown": 0x28,
    "Home": 0x24, "End": 0x23, "PageUp": 0x21, "PageDown": 0x22,
    "Win": 0x5B, "Ctrl": 0x11, "Alt": 0x12, "Shift": 0x10,
    "Space": 0x20, "CapsLock": 0x14, "PrintScreen": 0x2C, "ContextMenu": 0x5D, "Pause": 0x13,
    "NumLock": 0x90, "ScrollLock": 0x91,
    **{f"F{i}": 0x6F + i for i in range(1, 13)},
}
# 別名 (含瀏覽器 KeyboardEvent.key 的名稱)
ALIASES: dict[str, str] = {
    "esc": "Escape", "del": "Delete", "ins": "Insert", "return": "Enter",
    "control": "Ctrl", "meta": "Win", "os": "Win", "super": "Win", "cmd": "Win",
    "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight",
    "pgup": "PageUp", "pgdn": "PageDown", "apps": "ContextMenu", "menu": "ContextMenu",
    "spacebar": "Space", "prtsc": "PrintScreen",
}
_VK_LOWER = {k.lower(): v for k, v in VK.items()}
_VK_LOWER.update({a: VK[t] for a, t in ALIASES.items()})
# 延伸鍵 (需加 KEYEVENTF_EXTENDEDKEY 才不會被當成數字鍵盤)
EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x2C, 0x5B, 0x5C, 0x5D, 0x90}
MODIFIERS = {0x10, 0x11, 0x12, 0x5B}
VK_RETURN, VK_TAB, VK_SHIFT, VK_CONTROL, VK_MENU = 0x0D, 0x09, 0x10, 0x11, 0x12

MAX_TEXT = 500
MAX_KEYS = 5
MAX_KEY_NAME = 20
MAX_SCROLL = 2400
REL_REFERENCE = 1600   # rel 事件的參考寬度


def vk_from_name(name: str) -> tuple[int, int] | None:
    """名稱 → (vk, 隱含修飾鍵位元 1=Shift 2=Ctrl 4=Alt)；無法對應回傳 None。"""
    if not isinstance(name, str) or not name or len(name) > MAX_KEY_NAME:
        return None
    if len(name) == 1:
        if name == " ":
            return VK["Space"], 0
        if ord(name) > 0xFFFF or ord(name) < 0x20:
            return None
        try:
            r = int(user32.VkKeyScanW(name))
        except Exception:
            return None
        if r == -1:
            return None
        vk, mods = r & 0xFF, (r >> 8) & 0xFF
        if vk in (0, 0xFF):
            return None
        return vk, mods & 0x07
    vk = _VK_LOWER.get(name.lower())
    return (vk, 0) if vk is not None else None


# ---------------------------------------------------------------- 低階 (測試時替換)


def _send(inputs: list[INPUT]) -> int:
    """唯一實際送出輸入的地方。回傳成功送出的數量。"""
    n = len(inputs)
    if not n:
        return 0
    arr = (INPUT * n)(*inputs)
    sent = user32.SendInput(n, arr, ctypes.sizeof(INPUT))
    if sent != n:
        log.debug("SendInput 只送出 %d/%d (err=%d)", sent, n, ctypes.get_last_error())
    return int(sent)


def _cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        return 0, 0
    return pt.x, pt.y


def _virtual_screen() -> tuple[int, int, int, int]:
    g = user32.GetSystemMetrics
    return (g(SM_XVIRTUALSCREEN), g(SM_YVIRTUALSCREEN),
            max(1, g(SM_CXVIRTUALSCREEN)), max(1, g(SM_CYVIRTUALSCREEN)))


def _scan(vk: int) -> int:
    try:
        return int(user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)) & 0xFFFF
    except Exception:
        return 0


def _mouse(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
    i = INPUT(type=INPUT_MOUSE)
    i.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
    return i


def _key(vk: int, up: bool) -> INPUT:
    flags = KEYEVENTF_KEYUP if up else 0
    if vk in EXTENDED:
        flags |= KEYEVENTF_EXTENDEDKEY
    i = INPUT(type=INPUT_KEYBOARD)
    i.ki = KEYBDINPUT(vk, _scan(vk), flags, 0, 0)
    return i


def _unicode(unit: int, up: bool) -> INPUT:
    i = INPUT(type=INPUT_KEYBOARD)
    i.ki = KEYBDINPUT(0, unit, KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0), 0, 0)
    return i


# ---------------------------------------------------------------- 驗證


def _num(v, lo: float, hi: float) -> float | None:
    """數值驗證：拒絕 bool/字串/NaN/inf，夾到範圍內。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        f = float(v)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return min(max(f, lo), hi)


_BUTTONS = {
    0: (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    1: (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    2: (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
}
_CONTROL_EVENTS = {"move", "rel", "down", "up", "click", "dblclick", "rclick", "scroll", "text", "keys"}


class _Invalid(Exception):
    pass


# ---------------------------------------------------------------- Controller


# ---------------------------------------------------------------- 現在能不能遙控

ERROR_ACCESS_DENIED = 5
DESKTOP_READOBJECTS = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_INTEGRITY_LEVEL = 25


def _secure_desktop() -> bool:
    """輸入桌面是不是切到 UAC / 鎖定畫面 (一般權限的程式打不開它)。"""
    h = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    if h:
        user32.CloseDesktop(h)
        return False
    return ctypes.get_last_error() == ERROR_ACCESS_DENIED


def _integrity(process) -> int | None:
    """行程的完整性等級 (一般 0x2000、系統管理員 0x3000)；沒有權限讀取時丟 PermissionError。"""
    tok = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(process, TOKEN_QUERY, ctypes.byref(tok)):
        if ctypes.get_last_error() == ERROR_ACCESS_DENIED:
            raise PermissionError
        return None
    try:
        buf, n = ctypes.create_string_buffer(128), wintypes.DWORD()
        if not advapi32.GetTokenInformation(tok, TOKEN_INTEGRITY_LEVEL, buf, len(buf), ctypes.byref(n)):
            return None
        sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]      # TOKEN_MANDATORY_LABEL.Label.Sid
        return advapi32.GetSidSubAuthority(sid, advapi32.GetSidSubAuthorityCount(sid)[0] - 1)[0]
    finally:
        kernel32.CloseHandle(tok)


def _foreground_elevated() -> bool:
    """前景視窗的權限比我們高：Windows (UIPI) 會默默丟掉我們送的輸入。"""
    hwnd = user32.GetForegroundWindow()
    pid = wintypes.DWORD()
    if not hwnd or not user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
        return False
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h:
        return False
    try:
        mine = _integrity(kernel32.GetCurrentProcess())
        theirs = _integrity(h)
        return mine is not None and theirs is not None and theirs > mine
    except PermissionError:
        return True
    finally:
        kernel32.CloseHandle(h)


def input_block() -> str | None:
    if _secure_desktop():
        return "secure"
    return "elevated" if _foreground_elevated() else None


class Controller:
    """把手機送來的事件轉成 Win32 輸入。每個事件都重新讀取目前螢幕。"""

    def __init__(self, get_monitor: Callable[[], dict]):
        self.get_monitor = get_monitor
        self._enabled = True
        self._lock = threading.RLock()
        self._frac = [0.0, 0.0]          # 觸控板模式累積的小數位移
        self._held_buttons: set[int] = set()
        self._held_keys: set[int] = set()
        self._owners: dict[tuple[str, int], object] = {}   # ("b"/"k", 碼) -> 按下它的 session
        self._owner = None                                  # 目前處理中事件的來源

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = bool(value)
        if not self._enabled:
            self.release_all()

    # ------------------------------------------------------------ 公開

    def handle(self, ev: dict, owner=None) -> None:
        """owner：事件來源 (session id)，斷線時 release_all(owner=...) 只放開它按住的。"""
        try:
            if not isinstance(ev, dict):
                return
            t = ev.get("t")
            if not isinstance(t, str) or t not in _CONTROL_EVENTS or not self._enabled:
                return
            with self._lock:
                self._owner = owner
                try:
                    getattr(self, "_ev_" + t)(ev)
                finally:
                    self._owner = None
        except _Invalid:
            log.debug("忽略無效事件: %.200r", ev)
        except Exception:
            log.debug("輸入事件處理失敗", exc_info=True)

    def release_all(self, owner=None) -> None:
        """放開按住的滑鼠鍵/修飾鍵；給 owner 時只放開該來源按下的。"""
        try:
            with self._lock:
                def mine(kind, code):
                    return owner is None or self._owners.get((kind, code)) == owner
                buttons = sorted(b for b in self._held_buttons if mine("b", b))
                keys = sorted(vk for vk in self._held_keys if mine("k", vk))
                inputs = [_mouse(_BUTTONS[b][1]) for b in buttons] + [_key(vk, True) for vk in keys]
                for b in buttons:
                    self._held_buttons.discard(b)
                    self._owners.pop(("b", b), None)
                for vk in keys:
                    self._held_keys.discard(vk)
                    self._owners.pop(("k", vk), None)
                if owner is None:
                    self._frac = [0.0, 0.0]
                if inputs:
                    _send(inputs)
        except Exception:
            log.debug("release_all 失敗", exc_info=True)

    def input_block(self) -> str | None:
        """現在為什麼不能遙控："secure" = UAC / 鎖定畫面，"elevated" = 前景視窗權限比我們高，None = 可以。"""
        return input_block()

    def cursor(self) -> tuple[float, float] | None:
        """游標在目前分享螢幕上的位置 (0..1)；不在這個螢幕上或讀不到時為 None。"""
        try:
            left, top, w, h = self._monitor()
            pt = wintypes.POINT()
            if not user32.GetCursorPos(ctypes.byref(pt)):
                return None
            x, y = (pt.x - left) / w, (pt.y - top) / h
            return (x, y) if 0 <= x <= 1 and 0 <= y <= 1 else None
        except Exception:
            log.debug("讀取游標位置失敗", exc_info=True)
            return None

    # ------------------------------------------------------------ 座標

    def _monitor(self) -> tuple[int, int, int, int]:
        m = self.get_monitor() or {}
        left, top = int(m.get("left", 0)), int(m.get("top", 0))
        w, h = max(1, int(m.get("width", 1))), max(1, int(m.get("height", 1)))
        return left, top, w, h

    @staticmethod
    def _abs_move(px: int, py: int) -> INPUT:
        """像素座標 → SendInput 絕對座標 (整個虛擬桌面 0..65535)。"""
        vx, vy, vw, vh = _virtual_screen()
        nx = min(65535, max(0, ((px - vx) * 65536 + vw - 1) // vw))
        ny = min(65535, max(0, ((py - vy) * 65536 + vh - 1) // vh))
        return _mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)

    def _point(self, ev: dict, required: bool) -> INPUT | None:
        """取出 x,y (0..1)；只給一個或型別錯誤視為無效事件。"""
        has_x, has_y = "x" in ev, "y" in ev
        if not has_x and not has_y:
            if required:
                raise _Invalid
            return None
        x, y = _num(ev.get("x"), 0.0, 1.0), _num(ev.get("y"), 0.0, 1.0)
        if x is None or y is None:
            raise _Invalid
        left, top, w, h = self._monitor()
        return self._abs_move(left + int(x * (w - 1) + 0.5), top + int(y * (h - 1) + 0.5))

    @staticmethod
    def _button(ev: dict) -> int:
        b = ev.get("b", 0)
        return b if (not isinstance(b, bool) and isinstance(b, int) and b in _BUTTONS) else 0

    # ------------------------------------------------------------ 事件

    def _ev_move(self, ev):
        _send([self._point(ev, True)])

    def _ev_rel(self, ev):
        dx, dy = _num(ev.get("dx", 0), -10000, 10000), _num(ev.get("dy", 0), -10000, 10000)
        if dx is None or dy is None:
            raise _Invalid
        left, top, w, h = self._monitor()
        scale = w / REL_REFERENCE   # 讓手感在不同解析度下一致
        self._frac[0] += dx * scale
        self._frac[1] += dy * scale
        ix, iy = int(self._frac[0]), int(self._frac[1])
        if not ix and not iy:
            return
        self._frac[0] -= ix
        self._frac[1] -= iy
        cx, cy = _cursor_pos()
        px = min(max(cx + ix, left), left + w - 1)
        py = min(max(cy + iy, top), top + h - 1)
        _send([self._abs_move(px, py)])

    def _press(self, ev, down: bool):
        b = self._button(ev)
        inputs = []
        mv = self._point(ev, False)
        if mv is not None:
            inputs.append(mv)
        inputs.append(_mouse(_BUTTONS[b][0 if down else 1]))
        _send(inputs)
        if down:
            self._held_buttons.add(b)
            self._owners[("b", b)] = self._owner
        else:
            self._held_buttons.discard(b)
            self._owners.pop(("b", b), None)

    def _ev_down(self, ev):
        self._press(ev, True)

    def _ev_up(self, ev):
        self._press(ev, False)

    def _clicks(self, ev, b: int, n: int):
        inputs = []
        mv = self._point(ev, False)
        if mv is not None:
            inputs.append(mv)
        d, u = _BUTTONS[b]
        for _ in range(n):
            inputs += [_mouse(d), _mouse(u)]
        _send(inputs)
        self._held_buttons.discard(b)
        self._owners.pop(("b", b), None)

    def _ev_click(self, ev):
        self._clicks(ev, 0, 1)

    def _ev_dblclick(self, ev):
        self._clicks(ev, 0, 2)

    def _ev_rclick(self, ev):
        self._clicks(ev, 2, 1)

    def _ev_scroll(self, ev):
        dy = _num(ev.get("dy", 0), -MAX_SCROLL, MAX_SCROLL)
        dx = _num(ev.get("dx", 0), -MAX_SCROLL, MAX_SCROLL)
        if dy is None or dx is None:
            raise _Invalid
        inputs = []
        if int(dy):
            inputs.append(_mouse(MOUSEEVENTF_WHEEL, data=int(dy)))      # 正 = 往上
        if int(dx):
            inputs.append(_mouse(MOUSEEVENTF_HWHEEL, data=int(dx)))     # 正 = 往右
        _send(inputs)

    def _ev_text(self, ev):
        text = ev.get("text")
        if not isinstance(text, str):
            raise _Invalid
        text = text[:MAX_TEXT].replace("\r\n", "\n").replace("\r", "\n")
        inputs: list[INPUT] = []
        for ch in text:
            if ch == "\n":
                inputs += [_key(VK_RETURN, False), _key(VK_RETURN, True)]
                continue
            if ch == "\t":
                inputs += [_key(VK_TAB, False), _key(VK_TAB, True)]
                continue
            code = ord(ch)
            if code < 0x20 or code == 0x7F or 0xD800 <= code <= 0xDFFF:
                continue   # 其他控制字元與孤立代理字元丟掉
            if code < 0x10000:
                units = [code]
            else:
                code -= 0x10000
                units = [0xD800 + (code >> 10), 0xDC00 + (code & 0x3FF)]
            for u in units:
                inputs += [_unicode(u, False), _unicode(u, True)]
        _send(inputs)

    def _ev_keys(self, ev):
        names = ev.get("keys")
        if not isinstance(names, list) or not names or len(names) > MAX_KEYS:
            raise _Invalid
        if not all(isinstance(n, str) for n in names):
            raise _Invalid
        codes: list[int] = []
        implied = 0
        for n in names:
            r = vk_from_name(n)
            if r is None:
                continue
            vk, mods = r
            codes.append(vk)
            implied |= mods
        if not codes:
            return
        # 單一字元需要 Shift 等 (例如 "!")：只在單獨按這個鍵時自動補上
        if len(names) == 1 and implied:
            pre = [m for bit, m in ((2, VK_CONTROL), (4, VK_MENU), (1, VK_SHIFT)) if implied & bit]
            codes = pre + codes
        seq, seen = [], set()
        for c in codes:
            if c not in seen:
                seen.add(c)
                seq.append(c)
        inputs = [_key(c, False) for c in seq] + [_key(c, True) for c in reversed(seq)]
        sent = _send(inputs)
        if sent < len(inputs):
            # 只送出一部分：保守記住按下的修飾鍵，斷線時 release_all 會放開
            for c in seq:
                if c in MODIFIERS:
                    self._held_keys.add(c)
                    self._owners[("k", c)] = self._owner


# ---------------------------------------------------------------- 剪貼簿

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
_clip_lock = threading.Lock()


class _Clipboard:
    """OpenClipboard 需要一個擁有者視窗 (hwnd=NULL 時 SetClipboardData 依文件會失敗)。"""

    def __enter__(self):
        self.hwnd = user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, None, None, None, None)
        for _ in range(10):   # 其他程式可能正佔用剪貼簿
            if user32.OpenClipboard(self.hwnd):
                return self
            time.sleep(0.02)
        if self.hwnd:
            user32.DestroyWindow(self.hwnd)
        raise OSError("無法開啟剪貼簿 (被其他程式佔用)")

    def __exit__(self, *exc):
        user32.CloseClipboard()
        if self.hwnd:
            user32.DestroyWindow(self.hwnd)
        return False


def get_clipboard_text() -> str:
    """讀取電腦剪貼簿文字；沒有文字或失敗回傳 ""。"""
    try:
        with _clip_lock, _Clipboard():
            if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return ""
            h = user32.GetClipboardData(CF_UNICODETEXT)
            if not h:
                return ""
            p = kernel32.GlobalLock(h)
            if not p:
                return ""
            try:
                n = kernel32.GlobalSize(h) // 2
                s = ctypes.wstring_at(p, n) if n else ""
            finally:
                kernel32.GlobalUnlock(h)
            i = s.find("\0")
            return s if i < 0 else s[:i]
    except Exception:
        log.debug("讀取剪貼簿失敗", exc_info=True)
        return ""


def set_clipboard_text(text: str) -> None:
    """寫入電腦剪貼簿；失敗丟 OSError。"""
    if not isinstance(text, str):
        raise TypeError("text must be str")
    text = re.sub(r"(?<!\r)\n", "\r\n", text.replace("\0", ""))
    data = text.encode("utf-16-le") + b"\0\0"
    with _clip_lock, _Clipboard():
        if not user32.EmptyClipboard():
            raise OSError("EmptyClipboard 失敗")
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not h:
            raise OSError("GlobalAlloc 失敗")
        try:
            p = kernel32.GlobalLock(h)
            if not p:
                raise OSError("GlobalLock 失敗")
            try:
                ctypes.memmove(p, data, len(data))
            finally:
                kernel32.GlobalUnlock(h)
            if not user32.SetClipboardData(CF_UNICODETEXT, h):
                raise OSError(f"SetClipboardData 失敗 (err={ctypes.get_last_error()})")
        except BaseException:
            kernel32.GlobalFree(h)   # 系統未接手才需要釋放
            raise
