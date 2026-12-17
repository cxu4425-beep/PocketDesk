"""「正在被遠端連線」置頂提示視窗 (tkinter)。

show()/hide() 可從任何執行緒呼叫：只把指令放進佇列，由 tk 主執行緒定時取出處理。
"""
from __future__ import annotations

import ctypes
import logging
import queue
import sys
import tkinter as tk
from typing import Callable

log = logging.getLogger("pocketdesk.overlay")

BG = "#1f2329"
FG = "#f2f4f7"
BORDER = "#3a4049"
BTN_BG = "#d9363e"
BTN_ACTIVE = "#b8282f"
DOT = "#ff3b30"
FONT = "Microsoft JhengHei UI"
POLL_MS = 100


def describe(sessions: list[dict]) -> str:
    """「Pixel 8 正在遠端連線」；多台時「Pixel 8 等 3 台裝置正在遠端連線」。"""
    if not sessions:
        return ""
    first = sessions[0] if isinstance(sessions[0], dict) else {}
    name = str(first.get("device") or first.get("ip") or "未知裝置").strip()
    if len(name) > 32:
        name = name[:31] + "…"
    sound = "（含聲音）" if any(isinstance(x, dict) and x.get("audio") for x in sessions) else ""
    if len(sessions) > 1:
        return f"{name} 等 {len(sessions)} 台裝置正在遠端連線{sound}"
    return f"{name} 正在遠端連線{sound}"


class Overlay:
    """畫面上方中央的小型置頂視窗；可拖曳，位置在本次執行內保留。必須在 tk 主執行緒建立。"""

    def __init__(self, root: tk.Misc, on_disconnect: Callable[[], None] | None = None):
        self.root = root
        self.on_disconnect = on_disconnect
        self._q: queue.Queue = queue.Queue()
        self._win: tk.Toplevel | None = None
        self._label: tk.Label | None = None
        self._pos: tuple[int, int] | None = None
        self._drag: tuple[int, int] | None = None
        self._closed = False
        self.visible = False
        root.after(POLL_MS, self._poll)

    # ---- 執行緒安全介面 ----
    def show(self, sessions: list[dict]) -> None:
        self._q.put(("show", list(sessions or [])))

    def hide(self) -> None:
        self._q.put(("hide", None))

    def close(self) -> None:
        """停止輪詢 (root.destroy 會一併關掉視窗)。"""
        self._closed = True

    # ---- tk 執行緒 ----
    def _poll(self):
        if self._closed:
            return
        cmd = None
        while True:
            try:
                cmd = self._q.get_nowait()       # 只有最後一個狀態有意義
            except queue.Empty:
                break
        if cmd is not None:
            try:
                if cmd[0] == "show" and cmd[1]:
                    self._show(cmd[1])
                else:
                    self._hide()
            except tk.TclError:
                log.debug("提示視窗更新失敗", exc_info=True)
        try:
            self.root.after(POLL_MS, self._poll)
        except tk.TclError:
            pass                                 # root 已關閉

    def _build(self):
        w = tk.Toplevel(self.root)
        w.withdraw()
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        try:
            w.attributes("-alpha", 0.93)
        except tk.TclError:
            pass
        frame = tk.Frame(w, bg=BG, padx=12, pady=6, highlightthickness=1,
                         highlightbackground=BORDER, highlightcolor=BORDER)
        frame.pack(fill="both", expand=True)
        dot = tk.Canvas(frame, width=12, height=12, bg=BG, highlightthickness=0)
        dot.create_oval(1, 1, 11, 11, fill=DOT, outline="")
        dot.pack(side="left", padx=(0, 8))
        label = tk.Label(frame, text="", fg=FG, bg=BG, font=(FONT, 10))
        label.pack(side="left")
        btn = tk.Button(frame, text="中斷連線", command=self._disconnect, relief="flat", bd=0,
                        bg=BTN_BG, fg="white", activebackground=BTN_ACTIVE,
                        activeforeground="white", font=(FONT, 9), padx=10, pady=2, cursor="hand2")
        btn.pack(side="left", padx=(14, 0))
        for widget in (w, frame, dot, label):
            widget.bind("<ButtonPress-1>", self._drag_start)
            widget.bind("<B1-Motion>", self._drag_move)
        self._win, self._label = w, label
        self._no_activate(w)

    @staticmethod
    def _no_activate(w: tk.Toplevel):
        """不搶焦點、不出現在 Alt+Tab (WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)。"""
        if sys.platform != "win32":
            return
        try:
            w.update_idletasks()
            user32 = ctypes.windll.user32
            user32.GetParent.restype = ctypes.c_void_p
            user32.GetWindowLongW.restype = ctypes.c_long
            hwnd = user32.GetParent(w.winfo_id()) or w.winfo_id()
            GWL_EXSTYLE = -20
            style = user32.GetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE)
            user32.SetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE,
                                  ctypes.c_long(style | 0x08000000 | 0x00000080))
        except Exception:
            log.debug("設定提示視窗樣式失敗", exc_info=True)

    def _show(self, sessions: list[dict]):
        if self._win is None:
            self._build()
        w = self._win
        self._label.configure(text=describe(sessions))
        w.update_idletasks()
        if self._pos is None:
            x = max(0, (w.winfo_screenwidth() - w.winfo_reqwidth()) // 2)
            pos = (x, 10)
        else:
            pos = self._pos
        w.geometry(f"+{pos[0]}+{pos[1]}")
        if not self.visible:
            w.deiconify()
            self.visible = True
        w.lift()
        w.attributes("-topmost", True)

    def _hide(self):
        if self._win is not None and self.visible:
            self._win.withdraw()
        self.visible = False

    def _drag_start(self, e):
        if self._win is not None:
            self._drag = (e.x_root - self._win.winfo_x(), e.y_root - self._win.winfo_y())

    def _drag_move(self, e):
        if self._win is None or self._drag is None:
            return
        x, y = e.x_root - self._drag[0], e.y_root - self._drag[1]
        self._win.geometry(f"+{x}+{y}")
        self._pos = (x, y)

    def _disconnect(self):
        self._hide()
        if self.on_disconnect:
            try:
                self.on_disconnect()
            except Exception:
                log.exception("中斷連線失敗")
