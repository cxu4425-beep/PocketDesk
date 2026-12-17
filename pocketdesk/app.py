"""PocketDesk 進入點：參數、單一執行個體、logging、啟動 Host + 托盤 + 提示視窗。

執行緒分工：
- 主執行緒：tkinter 主迴圈 (提示視窗)；--console 時改為等待結束事件的迴圈
- Host：自己的 asyncio 執行緒 (回呼也在那裡觸發，這裡不在回呼裡做重活)
- 托盤：pystray 在 daemon 執行緒
結束一律回到主執行緒做 shutdown()，避免在 asyncio 執行緒裡呼叫 host.stop() 造成死結。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

try:
    from . import __version__, APP_NAME, APP_TITLE
except ImportError:
    __version__, APP_NAME, APP_TITLE = "2.0.0", "PocketDesk", "PocketDesk 隨身桌面"

log = logging.getLogger("pocketdesk.app")

MUTEX_NAME = "Local\\PocketDeskHost"
RUN_FILE = "run.json"            # 執行中的 admin_url / pid，給第二個執行個體開對的埠
RESTART_WAIT = 20.0              # 重新啟動時等舊行程釋放 mutex 的秒數


# ---------------------------------------------------------------- 參數

def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog=APP_NAME, description=APP_TITLE)
    p.add_argument("--minimized", action="store_true", help="啟動時不開控制台")
    p.add_argument("--lan-only", action="store_true", help="只在區網使用，不開外網通道")
    p.add_argument("--offline", action="store_true", help="不發布位置、不開通道 (測試/無網路)")
    p.add_argument("--console", action="store_true", help="不建托盤/提示視窗，日誌輸出到終端機")
    p.add_argument("--version", action="store_true", help="顯示版本後結束")
    p.add_argument("--restart", action="store_true", help=argparse.SUPPRESS)  # 內部用：重新啟動
    p.add_argument("--open-admin", action="store_true", help=argparse.SUPPRESS)  # 內部用：重啟後開控制台
    return p.parse_args(argv)


# ---------------------------------------------------------------- 主控台 / 輸出

def _attach_console(alloc: bool = False) -> None:
    """打包成 windowed exe 時沒有 stdout：接上導向的檔案/管線，或父行程的主控台。"""
    if sys.platform != "win32" or (sys.stdout is not None and sys.stderr is not None):
        return
    try:
        import msvcrt
        k32 = ctypes.windll.kernel32
        k32.GetStdHandle.restype = ctypes.c_void_p
        invalid = ctypes.c_void_p(-1).value

        def _from_handle(n):
            h = k32.GetStdHandle(n)
            if h and h != invalid and k32.GetFileType(ctypes.c_void_p(h)) in (1, 2, 3):
                fd = msvcrt.open_osfhandle(h, os.O_WRONLY)
                return open(fd, "w", encoding="utf-8", errors="replace", buffering=1)
            return None

        out = _from_handle(-11) if sys.stdout is None else sys.stdout
        err = _from_handle(-12) if sys.stderr is None else sys.stderr
        if out is None and (k32.AttachConsole(ctypes.c_uint(-1 & 0xFFFFFFFF)) or (alloc and k32.AllocConsole())):
            out = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
            err = err or out
        if out is not None:
            sys.stdout = out
            sys.stderr = err or out
    except Exception:
        pass


def _out(text: str) -> None:
    try:
        if sys.stdout is not None:
            print(text, flush=True)
    except Exception:
        pass


def _message_box(text: str, title: str = APP_TITLE, error: bool = True, wait: bool = True) -> None:
    if sys.platform != "win32":
        return
    flags = (0x10 if error else 0x40) | 0x10000 | 0x40000   # ICON | SETFOREGROUND | TOPMOST

    def _show():
        try:
            ctypes.windll.user32.MessageBoxW(None, str(text), str(title), flags)
        except Exception:
            pass
    if wait:
        _show()
    else:
        threading.Thread(target=_show, daemon=True).start()


def _open_url(url: str, wait: float = 0.0) -> None:
    """用預設瀏覽器開網址 (背景執行緒，避免卡住)。測試時會被替換。
    wait > 0：最多等這麼多秒 (程式馬上要結束時用；daemon 執行緒會在結束時被砍掉)。"""
    t = threading.Thread(target=webbrowser.open, args=(url,), daemon=True)
    t.start()
    if wait > 0:
        t.join(wait)


def _set_dpi_awareness() -> None:
    """Per-Monitor v2：提示視窗清晰，座標與 mss/dxcam 的實體像素一致。"""
    if sys.platform != "win32":
        return
    try:
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


# ---------------------------------------------------------------- 單一執行個體

_fallback_mutex = None


def _fallback_acquire(name: str) -> bool:
    """singleinstance 模組不可用時的備援 (同樣用具名 mutex)。"""
    global _fallback_mutex
    if _fallback_mutex:
        return True
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.restype = ctypes.c_void_p
    h = k32.CreateMutexW(None, False, name)
    if not h:
        return True                       # 建不了 mutex 就不擋
    if k32.GetLastError() == 183:         # ERROR_ALREADY_EXISTS
        k32.CloseHandle(ctypes.c_void_p(h))
        return False
    _fallback_mutex = h
    return True


def _acquire_instance(wait: float = 0.0) -> bool:
    try:
        from .singleinstance import acquire
    except Exception:
        if sys.platform != "win32":
            return True
        acquire = _fallback_acquire
    deadline = time.monotonic() + wait
    while True:
        try:
            if acquire(MUTEX_NAME):
                return True
        except Exception:
            log.exception("檢查單一執行個體失敗")
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def _run_file() -> Path:
    from . import paths
    return paths.home() / RUN_FILE


def _write_run_file(admin_url: str) -> None:
    try:
        path = _run_file()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pid": os.getpid(), "version": __version__,
                                   "admin_url": admin_url, "started": int(time.time())}),
                       encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        log.warning("寫入 %s 失敗", RUN_FILE, exc_info=True)


def _remove_run_file() -> None:
    try:
        path = _run_file()
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("pid") == os.getpid():
            path.unlink()
    except Exception:
        pass


def _valid_admin_url(url) -> bool:
    return isinstance(url, str) and url.startswith("http://127.0.0.1:") and "/admin" in url


def _existing_admin_url() -> str | None:
    """另一個執行個體的控制台網址：先讀 run.json，讀不到再用 config.json 組。"""
    try:
        data = json.loads(_run_file().read_text(encoding="utf-8"))
        if _valid_admin_url(data.get("admin_url")):
            return data["admin_url"]
    except Exception:
        pass
    try:
        from . import paths
        cfg = json.loads(paths.config_path().read_text(encoding="utf-8"))
        port = int(cfg.get("local_port") or 8000)
        key = str(cfg.get("access_key") or "")
        if 1024 <= port <= 65535 and key:
            return f"http://127.0.0.1:{port}/admin#k={key}"
    except Exception:
        pass
    return None


# ---------------------------------------------------------------- 日誌 / 例外

def _setup_logging(console: bool) -> None:
    try:
        from . import logsetup
        fn = getattr(logsetup, "setup", None)
        if fn is not None:
            try:
                fn(console=console)
            except TypeError:
                fn()
    except Exception:
        pass
    root = logging.getLogger()
    if not root.handlers:                 # logsetup 不可用 → 自己開檔案日誌
        try:
            from logging.handlers import RotatingFileHandler
            from . import paths
            d = paths.log_dir()
            d.mkdir(parents=True, exist_ok=True)
            h = RotatingFileHandler(d / "pocketdesk.log", maxBytes=2_000_000, backupCount=3,
                                    encoding="utf-8")
            h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
            root.addHandler(h)
        except Exception:
            pass
        root.setLevel(logging.INFO)
    if console and sys.stdout is not None and not any(
            type(h) is logging.StreamHandler for h in root.handlers):
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s",
                                         "%H:%M:%S"))
        root.addHandler(h)


def _log_location() -> str:
    try:
        from . import paths
        return str(paths.log_dir())
    except Exception:
        return "%APPDATA%\\PocketDesk\\logs"


def _crash_text(exc: BaseException) -> str:
    return (f"{APP_TITLE} 發生未預期的錯誤。\n\n{type(exc).__name__}: {exc}\n\n"
            f"詳細資訊已寫入日誌：\n{_log_location()}")


_last_box = 0.0


def _install_excepthooks(console: bool) -> None:
    def _report(exc, wait):
        global _last_box
        if console or time.monotonic() - _last_box < 60:     # 一分鐘內最多跳一次
            return
        _last_box = time.monotonic()
        _message_box(_crash_text(exc), wait=wait)

    def sys_hook(tp, value, tb):
        if issubclass(tp, KeyboardInterrupt):
            return
        log.critical("未捕捉的例外", exc_info=(tp, value, tb))
        _report(value, wait=True)

    def thread_hook(a):
        if a.exc_type is SystemExit:
            return
        log.error("執行緒 %s 未捕捉的例外", a.thread.name if a.thread else "?",
                  exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
        _report(a.exc_value, wait=False)

    sys.excepthook = sys_hook
    threading.excepthook = thread_hook


def _make_host(store, *, offline: bool, lan_only):
    """建立 Host (測試時會被替換成假的)。"""
    from .host import Host
    return Host(store, offline=offline, lan_only=lan_only)


def _redact(url: str) -> str:
    return url.split("#", 1)[0]


# ---------------------------------------------------------------- App

class App:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.console = bool(args.console)
        self.store = None
        self.host = None
        self.tray = None
        self.overlay = None
        self.root = None
        self.first_run = False
        self._quit = threading.Event()
        self._restart = False
        self._stopped = False
        self._stop_lock = threading.Lock()
        self._sessions: list[dict] = []

    # ---- 啟動 ----
    def run(self) -> int:
        from . import config, paths
        self.first_run = not paths.config_path().exists()
        self.store = config.ConfigStore()
        self.store.load()
        lan_only = True if self.args.lan_only else None
        self.host = _make_host(self.store, offline=bool(self.args.offline), lan_only=lan_only)
        self.host.on_sessions_changed = self._on_sessions
        self.host.on_event = self._on_event
        # 控制台的「結束 / 重新啟動」：Host 轉給 Server 的 admin_actions
        self.host.on_quit = self.request_quit
        self.host.on_restart = self.request_restart
        try:
            self.host.start()
        except Exception as e:
            log.exception("主機啟動失敗")
            self._safe_stop_host()
            if self.console:
                _out(f"主機啟動失敗：{e}")
            else:
                _message_box(f"{APP_TITLE} 無法啟動。\n\n{type(e).__name__}: {e}\n\n"
                             f"詳細資訊已寫入日誌：\n{_log_location()}")
            return 1

        url = self.host.admin_url()
        _write_run_file(url)
        try:
            self.store.subscribe(self._on_settings)
        except Exception:
            log.warning("訂閱設定失敗", exc_info=True)
        log.info("控制台：%s", _redact(url))          # 金鑰不寫進日誌

        try:
            if self.console:
                return self._run_console(url)
            return self._run_gui(url)
        finally:
            self.shutdown()
            if self._restart:
                self._spawn_restart()

    def _want_admin(self) -> bool:
        if self.args.restart:
            # 重新啟動預設不開新分頁；本機埠改了舊分頁就失效，才開新的控制台
            return bool(getattr(self.args, "open_admin", False))
        return self.first_run or not self.args.minimized

    def _run_gui(self, url: str) -> int:
        import tkinter as tk
        from .overlay import Overlay
        from .tray import Tray

        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(APP_TITLE)
        self.root.report_callback_exception = self._tk_error
        self.overlay = Overlay(self.root, on_disconnect=self._kick_all)
        try:
            self.tray = Tray(self.host, self.request_quit, store=self.store,
                             on_open_admin=self.open_admin)
            self.tray.start()
        except Exception:
            self.tray = None
            log.exception("系統匣圖示建立失敗，改由控制台操作")
            _message_box(f"{APP_TITLE} 無法建立系統匣圖示，請從控制台操作或結束程式。",
                         error=False, wait=False)
        if self._want_admin() or self.tray is None:
            _open_url(url)
        if self._sessions:
            self._refresh_indicators()
        self.root.after(200, self._pump)
        try:
            self.root.mainloop()
        except KeyboardInterrupt:
            pass
        return 0

    def _pump(self):
        if self._quit.is_set():
            try:
                self.root.quit()
            except Exception:
                pass
            return
        self.root.after(200, self._pump)

    def _run_console(self, url: str) -> int:
        _out(f"{APP_TITLE} {__version__} 已啟動")
        _out(f"控制台：{url}")
        _out("按 Ctrl+C 結束")
        try:
            while not self._quit.wait(0.5):
                pass
        except KeyboardInterrupt:
            log.info("收到 Ctrl+C，結束")
        return 0

    # ---- 結束 ----
    def request_quit(self) -> None:
        """任何執行緒都可呼叫；實際關閉在主執行緒。"""
        log.info("要求結束")
        self._quit.set()

    def request_restart(self) -> None:
        log.info("要求重新啟動")
        self._restart = True
        self._quit.set()

    def _safe_stop_host(self):
        try:
            if self.host is not None:
                self.host.stop()
        except Exception:
            log.exception("停止主機失敗")

    def shutdown(self) -> None:
        """可重入：托盤 → 提示視窗 → Host → tk → run.json。"""
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
        self._quit.set()
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                log.exception("停止托盤失敗")
        if self.overlay is not None:
            self.overlay.close()
        self._safe_stop_host()
        if self.root is not None:
            try:
                self.root.destroy()
            except Exception:
                pass
        _remove_run_file()
        log.info("已結束")

    def _local_port_moved(self) -> bool:
        """設定的本機埠和目前實際使用的不同 (重啟後控制台網址會變)。"""
        try:
            port = getattr(self.host, "local_port", None)
            return bool(port) and self.store.settings.local_port != port
        except Exception:
            return False

    def _restart_command(self) -> tuple[list[str], str | None, int]:
        flags = ["--restart"]
        if self._local_port_moved():
            flags.append("--open-admin")
        for on, flag in ((self.args.lan_only, "--lan-only"), (self.args.offline, "--offline"),
                         (self.console, "--console")):
            if on:
                flags.append(flag)
        cflags = 0x10 if self.console else (0x08 | 0x200)  # NEW_CONSOLE / DETACHED | NEW_GROUP
        if getattr(sys, "frozen", False):
            return [sys.executable, *flags], None, cflags
        exe = sys.executable
        pyw = Path(exe).with_name("pythonw.exe")
        if not self.console and pyw.exists():
            exe = str(pyw)
        return [exe, "-m", "pocketdesk", *flags], str(Path(__file__).resolve().parent.parent), cflags

    def _spawn_restart(self) -> None:
        cmd, cwd, cflags = self._restart_command()
        try:
            subprocess.Popen(cmd, cwd=cwd, close_fds=True,
                             creationflags=cflags if sys.platform == "win32" else 0)
            log.info("已啟動新的執行個體")
        except Exception:
            log.exception("重新啟動失敗")

    # ---- Host 回呼 (asyncio 執行緒) ----
    def _on_sessions(self, sessions) -> None:
        self._sessions = [s for s in (sessions or []) if isinstance(s, dict)]
        if self.console:
            log.info("連線中的裝置：%d", len(self._sessions))
            return
        self._refresh_indicators()

    def _indicator_enabled(self) -> bool:
        try:
            return bool(self.store.settings.show_indicator)
        except Exception:
            return True

    def _refresh_indicators(self) -> None:
        sessions = self._sessions
        if self.tray is not None:
            self.tray.set_active(len(sessions))
        if self.overlay is not None:
            if sessions and self._indicator_enabled():
                self.overlay.show(sessions)
            else:
                self.overlay.hide()

    def _on_event(self, title: str, message: str) -> None:
        log.info("事件：%s — %s", title, message)
        # 「裝置已連線」「收到檔案」是否通知由 Server 依 notify_on_connect 決定，其餘事件一律顯示
        if self.console or self.tray is None:
            return
        self.tray.notify(title, message)

    def _on_settings(self, settings, changed) -> None:
        changed = set(changed or ())
        if "show_indicator" in changed:
            self._refresh_indicators()
        if self.tray is not None and changed & {"allow_control", "autostart"}:
            self.tray.refresh()

    # ---- 動作 ----
    def open_admin(self) -> None:
        if self.host is not None:
            _open_url(self.host.admin_url())

    def _kick_all(self) -> None:
        threading.Thread(target=self._kick_all_now, name="kick", daemon=True).start()

    def _kick_all_now(self):
        try:
            self.host.kick(None)
        except Exception:
            log.exception("中斷所有連線失敗")

    def _tk_error(self, tp, value, tb):
        log.error("提示視窗錯誤", exc_info=(tp, value, tb))


# ---------------------------------------------------------------- main

def main(argv=None) -> int:
    args = parse_args(argv)
    if args.version:
        _attach_console(alloc=False)
        _out(f"{APP_NAME} {__version__}")
        return 0
    if args.console:
        _attach_console(alloc=True)
    _set_dpi_awareness()

    if not _acquire_instance(RESTART_WAIT if args.restart else 0.0):
        url = _existing_admin_url()
        if args.console:
            # --console 一律不自動開瀏覽器 (開發/測試用)
            _out(f"{APP_TITLE} 已經在執行中。")
            if url:
                _out(f"控制台：{url}")
        elif url:
            _open_url(url, wait=10.0)    # 馬上要結束：等瀏覽器真的開了再走
        elif not args.console:
            _message_box(f"{APP_TITLE} 已經在執行中，請從系統匣圖示開啟控制台。", error=False)
        return 0

    _setup_logging(args.console)
    _install_excepthooks(args.console)
    log.info("%s %s 啟動 (pid %d, frozen=%s)", APP_NAME, __version__, os.getpid(),
             bool(getattr(sys, "frozen", False)))
    app = App(args)
    try:
        return app.run()
    except KeyboardInterrupt:
        app.shutdown()
        return 0
    except Exception as e:
        log.critical("程式異常結束", exc_info=True)
        app.shutdown()
        if args.console:
            _out(_crash_text(e))
        else:
            _message_box(_crash_text(e))
        return 1
