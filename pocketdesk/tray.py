"""系統匣圖示 (pystray)：開啟控制台、複製配對碼、允許控制、中斷連線、開機啟動、結束。

圖示在執行時用 PIL 畫 (draw_icon)，packaging/make_icon.py 也用同一個函式產生 .ico。
本模組頂層只匯入標準函式庫與 PIL，套件內模組在用到時才匯入 (make_icon 會單獨載入本檔)。
"""
from __future__ import annotations

import logging
import threading
import webbrowser
from typing import Callable

from PIL import Image, ImageDraw

try:
    from . import APP_TITLE
except ImportError:          # 單獨載入 (make_icon) 或套件尚未就緒
    APP_TITLE = "PocketDesk 隨身桌面"

log = logging.getLogger("pocketdesk.tray")

BLUE = (47, 124, 246, 255)
WHITE = (255, 255, 255, 255)
RED = (235, 59, 48, 255)


def draw_icon(size: int = 64, badge: bool = False) -> Image.Image:
    """藍底圓角方形 + 螢幕 + 手機 (幾何同 android/build_apk.py)；badge=True 右上角加紅點。"""
    S = 1024
    k = S / 512
    # 小尺寸加粗線條，不然 16px 會糊掉
    bold = 1.0 if size >= 40 else (1.5 if size >= 24 else 1.8)

    def box(x0, y0, x1, y1):
        return tuple(round(v * k) for v in (x0, y0, x1, y1))

    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, S - 1, S - 1), radius=round(110 * k), fill=BLUE)
    # 螢幕 (外框線寬以中心線為準，同 cv2)
    t = 22 * bold
    d.rounded_rectangle(box(95 - t / 2, 130 - t / 2, 390 + t / 2, 330 + t / 2),
                        radius=round(16 * k), outline=WHITE, width=round(t * k))
    d.rectangle(box(205, 345, 280, 385), fill=WHITE)      # 支架
    d.rectangle(box(165, 380, 320, 400), fill=WHITE)      # 底座
    # 手機：先挖一塊藍底留白，再畫外框
    d.rounded_rectangle(box(330, 215, 430, 410), radius=round(18 * k), fill=BLUE)
    p = 14 * bold
    d.rounded_rectangle(box(345 - p / 2, 230 - p / 2, 415 + p / 2, 395 + p / 2),
                        radius=round(14 * k), outline=WHITE, width=round(p * k))
    if size >= 40:
        d.ellipse(box(372, 367, 388, 383), fill=WHITE)    # Home 鍵
    if badge:
        d.ellipse(box(338, 10, 502, 174), fill=WHITE)
        d.ellipse(box(354, 26, 486, 158), fill=RED)
    return img.resize((size, size), Image.LANCZOS)


def _safe(fn):
    """選單回呼的例外只寫日誌，不讓托盤執行緒掛掉。
    pystray 依 __code__.co_argcount 決定怎麼呼叫，所以簽名要明確寫成 (self, icon, item)。"""
    def wrapper(self, icon=None, item=None):
        try:
            return fn(self, icon, item)
        except Exception:
            log.exception("托盤動作失敗：%s", getattr(fn, "__name__", fn))
    wrapper.__name__ = getattr(fn, "__name__", "wrapper")
    return wrapper


class Tray:
    """系統匣圖示。start() 在 daemon 執行緒跑 pystray；notify/set_active/refresh 可從任何執行緒呼叫。"""

    def __init__(self, host, on_quit: Callable[[], None], *, store=None,
                 on_open_admin: Callable[[], None] | None = None):
        self.host = host
        self.on_quit = on_quit
        self.store = store if store is not None else getattr(host, "store", None)
        self.on_open_admin = on_open_admin
        self._icon = None
        self._thread: threading.Thread | None = None
        self._active = 0
        self._images = {}

    # ---- 圖示 ----
    def _image(self, active: bool) -> Image.Image:
        if active not in self._images:
            self._images[active] = draw_icon(64, badge=active)
        return self._images[active]

    def _title(self) -> str:
        if self._active:
            return f"{APP_TITLE}：{self._active} 台裝置連線中"
        return APP_TITLE

    def _setting(self, name: str, default):
        try:
            return bool(getattr(self.store.settings, name))
        except Exception:
            return default

    # ---- 選單 ----
    def _menu(self):
        from pystray import Menu, MenuItem as Item
        return Menu(
            Item("開啟控制台", self._open_admin, default=True),
            Item("複製配對碼", self._copy_code),
            Item("看手機畫面", self._open_phone),
            Menu.SEPARATOR,
            Item("允許遠端控制", self._toggle_control,
                 checked=lambda item: self._setting("allow_control", True)),
            Item("中斷所有連線", self._kick_all),
            Item("開機自動啟動", self._toggle_autostart,
                 checked=lambda item: self._setting("autostart", False)),
            Menu.SEPARATOR,
            Item("結束", self._quit),
        )

    @_safe
    def _open_admin(self, icon=None, item=None):
        if self.on_open_admin:
            self.on_open_admin()
        else:
            _open_url(self.host.admin_url())

    @_safe
    def _copy_code(self, icon=None, item=None):
        from .winput import set_clipboard_text
        code = self.store.settings.pair_code
        set_clipboard_text(code)
        self.notify("已複製配對碼", code)

    @_safe
    def _open_phone(self, icon=None, item=None):
        _open_url(self.host.phone_viewer_url())

    @_safe
    def _toggle_control(self, icon=None, item=None):
        self.store.update(allow_control=not self._setting("allow_control", True))
        self.refresh()

    @_safe
    def _kick_all(self, icon=None, item=None):
        self.host.kick(None)

    @_safe
    def _toggle_autostart(self, icon=None, item=None):
        # 實際寫登錄檔由 Host 訂閱設定後呼叫 autostart.set_enabled
        self.store.update(autostart=not self._setting("autostart", False))
        self.refresh()

    @_safe
    def _quit(self, icon=None, item=None):
        self.on_quit()

    # ---- 生命週期 ----
    def start(self) -> None:
        import pystray
        self._icon = pystray.Icon("PocketDesk", self._image(bool(self._active)), self._title(),
                                  menu=self._menu())
        self._thread = threading.Thread(target=self._run, name="tray", daemon=True)
        self._thread.start()

    def _run(self):
        try:
            self._icon.run(setup=self._setup)
        except Exception:
            log.exception("托盤圖示執行失敗")

    @staticmethod
    def _setup(icon):
        icon.visible = True

    def stop(self) -> None:
        icon, self._icon = self._icon, None
        if icon is None:
            return
        try:
            icon.visible = False
        except Exception:
            pass
        try:
            icon.stop()
        except Exception:
            log.debug("停止托盤圖示失敗", exc_info=True)
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=3)

    # ---- 狀態 ----
    def notify(self, title: str, msg: str) -> None:
        icon = self._icon
        if icon is None:
            return
        try:
            icon.notify(str(msg)[:250], str(title)[:60])
        except Exception:
            log.debug("托盤通知失敗", exc_info=True)

    def set_active(self, n: int) -> None:
        """有連線時圖示加紅點，提示文字顯示連線數。"""
        changed = bool(n) != bool(self._active)
        self._active = max(0, int(n or 0))
        icon = self._icon
        if icon is None:
            return
        try:
            if changed:
                icon.icon = self._image(bool(self._active))
            icon.title = self._title()
        except Exception:
            log.debug("更新托盤圖示失敗", exc_info=True)

    def refresh(self) -> None:
        """設定變了 (例如從控制台改) 時更新勾選狀態。"""
        icon = self._icon
        if icon is None:
            return
        try:
            icon.update_menu()
        except Exception:
            log.debug("更新托盤選單失敗", exc_info=True)


def _open_url(url: str) -> None:
    threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
