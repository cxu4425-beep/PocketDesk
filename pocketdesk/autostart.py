"""開機自動啟動：HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\PocketDesk。"""
import logging
import sys
from pathlib import Path

from . import APP_NAME

log = logging.getLogger(__name__)

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = APP_NAME


def command() -> str:
    """打包版：'"<exe>" --minimized'。
    開發版：Run 機碼啟動時工作目錄是 system32，未安裝套件時 `-m pocketdesk` 會找不到，
    所以把專案根目錄加進 sys.path 再以 runpy 執行。"""
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" --minimized'
    exe = Path(sys.executable).resolve()
    pyw = exe.with_name("pythonw.exe")
    if pyw.exists():
        exe = pyw
    root = str(Path(__file__).resolve().parent.parent)
    if "'" in root or '"' in root:
        return f'"{exe}" -m pocketdesk --minimized'
    boot = (f"import sys;sys.path.insert(0,r'{root}');import runpy;"
            f"runpy.run_module('pocketdesk',run_name='__main__',alter_sys=True)")
    return f'"{exe}" -c "{boot}" --minimized'


def _winreg():
    if sys.platform != "win32":
        return None
    import winreg
    return winreg


def is_enabled() -> bool:
    winreg = _winreg()
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, VALUE_NAME)
            return bool(val)
    except OSError:
        return False


def set_enabled(on: bool) -> None:
    winreg = _winreg()
    if winreg is None:
        return
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, VALUE_NAME, 0, winreg.REG_SZ, command())
            else:
                try:
                    winreg.DeleteValue(k, VALUE_NAME)
                except FileNotFoundError:
                    pass
    except OSError as e:
        log.warning("無法設定開機自動啟動：%s", e)
        raise
    log.info("開機自動啟動：%s", "開" if on else "關")
