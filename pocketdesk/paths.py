"""資料夾與資源路徑。

所有使用者資料放在 %APPDATA%\\PocketDesk；測試時以環境變數 POCKETDESK_HOME 整個改到暫存目錄，
避免碰到真正的設定、憑證或下載資料夾。
"""
import os
import sys
from pathlib import Path

from . import APP_NAME

ENV_HOME = "POCKETDESK_HOME"


def _override() -> Path | None:
    v = os.environ.get(ENV_HOME, "").strip()
    return Path(v) if v else None


def _mk(p: Path) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    return p


def home() -> Path:
    """POCKETDESK_HOME 優先，否則 %APPDATA%\\PocketDesk；自動建立。"""
    p = _override()
    if p is None:
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        p = Path(base) / APP_NAME
    return _mk(p)


def config_path() -> Path:
    return home() / "config.json"


def log_dir() -> Path:
    return _mk(home() / "logs")


def cert_dir() -> Path:
    return _mk(home() / "certs")


def bin_dir() -> Path:
    """cloudflared 下載位置：%LOCALAPPDATA%\\PocketDesk\\bin (設了 POCKETDESK_HOME 則 home()/bin)。"""
    if _override() is not None:
        return _mk(home() / "bin")
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return _mk(Path(base) / APP_NAME / "bin")


def _known_downloads() -> Path | None:
    # 使用者可能搬過「下載」資料夾，先問 Windows 真正的位置
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        import uuid
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                        ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

        u = uuid.UUID("{374DE290-123F-4565-9164-39C4925E467B}")  # FOLDERID_Downloads
        g = GUID(u.fields[0], u.fields[1], u.fields[2],
                 (ctypes.c_ubyte * 8).from_buffer_copy(u.bytes[8:]))
        out = ctypes.c_wchar_p()
        shell32 = ctypes.windll.shell32
        if shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(out)) != 0:
            return None
        try:
            return Path(out.value) if out.value else None
        finally:
            ctypes.windll.ole32.CoTaskMemFree(out)
    except Exception:
        return None


def downloads_dir() -> Path:
    """收到的檔案：「下載」\\PocketDesk (設了 POCKETDESK_HOME 則 home()/downloads)；自動建立。"""
    if _override() is not None:
        return _mk(home() / "downloads")
    base = _known_downloads() or (Path.home() / "Downloads")
    return _mk(base / APP_NAME)


def resource_path(*parts: str) -> Path:
    """套件內資源 (web/ 等)；PyInstaller 打包時在 sys._MEIPASS/pocketdesk 底下。"""
    meipass = getattr(sys, "_MEIPASS", None)
    base = Path(meipass) / "pocketdesk" if meipass else Path(__file__).resolve().parent
    return base.joinpath(*parts)
