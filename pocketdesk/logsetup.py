"""檔案日誌：%APPDATA%\\PocketDesk\\logs\\pocketdesk.log (1MB × 5 輪替)，自動遮罩存取金鑰。"""
import logging
import logging.handlers
import re
import sys
from pathlib import Path

from . import paths

LOG_NAME = "pocketdesk.log"
FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# WebSocket 依規格用 ?key= 帶金鑰，aiohttp access log 會把網址寫進來；統一遮掉
_PATTERNS = [
    (re.compile(r"(?i)([?&#](?:key|k)=)[^&\s\"'#]+"), r"\1***"),
    (re.compile(r"(?i)(x-pd-key[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+"), r"\1***"),
    (re.compile(r"(?i)([\"']access_key[\"']\s*:\s*[\"'])[^\"']+"), r"\1***"),
]


def redact(text: str) -> str:
    for pat, rep in _PATTERNS:
        text = pat.sub(rep, text)
    return text


class RedactFilter(logging.Filter):
    """把訊息格式化後遮罩金鑰，再放回 record (之後的 handler 都看到遮罩後的內容)。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        red = redact(msg)
        if red != msg:
            record.msg, record.args = red, None
        return True


_installed: list[logging.Handler] = []


def setup(console: bool = False, level: int = logging.INFO) -> Path:
    """設定根 logger；可重複呼叫 (會先移除上次加的 handler)。回傳日誌檔路徑。"""
    root = logging.getLogger()
    for h in _installed:
        root.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    _installed.clear()

    log_path = paths.log_dir() / LOG_NAME
    fmt = logging.Formatter(FORMAT)
    flt = RedactFilter()
    fh = logging.handlers.RotatingFileHandler(log_path, maxBytes=1_000_000, backupCount=5,
                                              encoding="utf-8", delay=True)
    handlers: list[logging.Handler] = [fh]
    if console and sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    for h in handlers:
        h.setFormatter(fmt)
        h.addFilter(flt)  # handler 層級，連子 logger (aiohttp.access) 傳上來的也會過濾
        root.addHandler(h)
        _installed.append(h)
    root.setLevel(level)
    # 第三方套件太吵
    for name in ("aioice", "aiortc", "PIL"):
        logging.getLogger(name).setLevel(max(level, logging.WARNING))
    return log_path
