"""設定 (Settings) 與存檔 (ConfigStore)。

設定檔：%APPDATA%\\PocketDesk\\config.json。寫檔一律原子化 (寫 .tmp 再 os.replace)，全程持鎖。
"""
import dataclasses
import json
import re
import logging
import os
import secrets
import socket
import threading
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Callable

from . import pairing, paths

log = logging.getLogger(__name__)

# 鍵值沿用 v2.0 (舊設定不會被重設)，內容在 v2.1 改為 720p30 / 720p60 / 1080p30
QUALITY_PRESETS = {
    "smooth":   {"max_width": 1280, "max_height": 720,  "fps": 30, "bitrate": 2_500_000,
                 "max_bitrate": 4_000_000,  "jpeg": 50, "label": "省流量"},
    "balanced": {"max_width": 1280, "max_height": 720,  "fps": 60, "bitrate": 6_000_000,
                 "max_bitrate": 10_000_000, "jpeg": 60, "label": "流暢"},
    "sharp":    {"max_width": 1920, "max_height": 1080, "fps": 30, "bitrate": 8_000_000,
                 "max_bitrate": 12_000_000, "jpeg": 70, "label": "清晰"},
}
CFG_VERSION = 2             # 設定格式版本；舊版載入時遷移畫質/fps
CF_KEY_ID_RE = re.compile(r"[A-Za-z0-9]*")
METERED_APP_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)?")   # <name>.metered.live 的 <name>
METERED_KEY_RE = re.compile(r"[A-Za-z0-9_-]*")

# 埠被佔用時往後找的範圍 (SPEC §2)：local 8000..8009 (+tunnel = local+1)，lan 8443..8452
LOCAL_PORT_TRIES = 10
LAN_PORT_TRIES = 10


@dataclass
class Settings:
    pair_code: str = ""          # "XXXX-XXXX-XXXX-XXXX"
    access_key: str = ""
    device_name: str = ""        # 預設 socket.gethostname()
    local_port: int = 8000
    lan_port: int = 8443
    internet: bool = True        # 開外網通道
    allow_control: bool = True   # False = 只能看
    share_audio: bool = True     # v2.4：觀看端開喇叭時分享電腦的聲音 (False = 完全不擷取)
    monitor: int = 1             # mss 螢幕編號，1 = 主螢幕
    quality: str = "balanced"
    fps: int = 0                 # 0 = 跟隨畫質，1..60 = 進階覆寫
    show_indicator: bool = True  # 有人連線時顯示置頂提示
    notify_on_connect: bool = True
    autostart: bool = False
    turn_url: str = ""
    turn_user: str = ""
    turn_pass: str = ""
    cf_turn_key_id: str = ""     # Cloudflare Realtime TURN 金鑰 ID
    cf_turn_token: str = ""      # Cloudflare API 權杖 (秘密，不出現在狀態/日誌)
    metered_app: str = ""        # Open Relay (Metered) App 名稱：<name>.metered.live 的 <name>
    metered_key: str = ""        # Metered API Key (秘密，不出現在狀態/日誌)
    cfg_v: int = CFG_VERSION


_FIELDS = {f.name: f for f in fields(Settings)}
_DEFAULTS = Settings()
_DEFAULT_QUALITY = _DEFAULTS.quality
# 配對碼/金鑰只能走 reset_pairing，避免控制台 API 被拿來設定弱金鑰
_PROTECTED = {"pair_code", "access_key"}
_INTERNAL = {"cfg_v"}       # 只在 load() 遷移時改


def preset_of(s) -> dict:
    """設定對應的畫質 dict (不認得就用預設畫質)。"""
    return QUALITY_PRESETS.get(getattr(s, "quality", ""), QUALITY_PRESETS[_DEFAULT_QUALITY])


def effective_fps(s) -> int:
    """實際 fps：設定 fps 為 0 時用畫質的 fps。"""
    f = getattr(s, "fps", 0)
    if isinstance(f, int) and not isinstance(f, bool) and 1 <= f <= 60:
        return f
    return int(preset_of(s)["fps"])


def new_access_key() -> str:
    return secrets.token_urlsafe(32)


def _check_field(name: str, value):
    """驗證單一欄位並回傳正規化後的值；不合法丟 ValueError。"""
    typ = type(getattr(_DEFAULTS, name))
    if typ is bool:
        if not isinstance(value, bool):
            raise ValueError(f"{name} 必須是 true/false")
        return value
    if typ is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} 必須是整數")
        if name in ("local_port", "lan_port") and not 1024 <= value <= 65535:
            raise ValueError(f"{name} 必須在 1024..65535")
        if name == "fps" and not 0 <= value <= 60:
            raise ValueError("fps 必須在 0..60 (0 = 跟隨畫質)")
        if name == "cfg_v" and not 0 <= value <= 1000:
            raise ValueError("cfg_v 不合法")
        if name == "monitor" and not 1 <= value <= 64:
            raise ValueError("monitor 必須 >= 1")
        return value
    # 字串欄位
    if not isinstance(value, str):
        raise ValueError(f"{name} 必須是字串")
    if name == "quality":
        if value not in QUALITY_PRESETS:
            raise ValueError(f"未知的畫質：{value}")
        return value
    if name == "device_name":
        v = "".join(c for c in value if c.isprintable()).strip()
        if not v or len(v) > 64:
            raise ValueError("裝置名稱需 1..64 字")
        return v
    if name == "turn_url":
        v = value.strip()
        if v and not v.lower().startswith(("stun:", "turn:", "turns:")):
            raise ValueError("TURN 網址必須以 turn:、turns: 或 stun: 開頭")
        if len(v) > 512:
            raise ValueError("TURN 網址太長")
        return v
    if name == "cf_turn_key_id":
        v = value.strip()
        if len(v) > 128 or not CF_KEY_ID_RE.fullmatch(v):
            raise ValueError("Cloudflare TURN 金鑰 ID 只能是英數字 (最多 128 字)")
        return v
    if name == "cf_turn_token":
        v = value.strip()
        if len(v) > 512 or not v.isascii() or not all(c.isprintable() and not c.isspace() for c in v):
            raise ValueError("Cloudflare API 權杖格式錯誤")
        return v
    if name == "metered_app":
        v = value.strip().lower()
        if len(v) > 63 or not METERED_APP_RE.fullmatch(v):
            raise ValueError("Open Relay App 名稱只能是英數字與連字號 (最多 63 字，不能以連字號開頭或結尾)")
        return v
    if name == "metered_key":
        v = value.strip()
        if len(v) > 256 or not METERED_KEY_RE.fullmatch(v):
            raise ValueError("Metered API Key 格式錯誤 (只能是英數字、- 與 _，最多 256 字)")
        return v
    if name in ("turn_user", "turn_pass"):
        if len(value) > 256:
            raise ValueError(f"{name} 太長")
        return value
    if name == "pair_code":
        if not pairing.is_valid(value):
            raise ValueError("配對碼格式錯誤")
        return pairing.format_code(value)
    if name == "access_key":
        if len(value) < 16 or not value.isascii() or not value.isprintable():
            raise ValueError("存取金鑰格式錯誤")
        return value
    return value


def _check_ports(s: Settings) -> None:
    """local (含 tunnel = local+1) 與 lan 的換埠範圍不可重疊。"""
    local = set(range(s.local_port, s.local_port + LOCAL_PORT_TRIES + 1))
    lan = set(range(s.lan_port, s.lan_port + LAN_PORT_TRIES))
    if local & lan:
        raise ValueError("local_port 與 lan_port 太接近 (埠範圍重疊)")
    if s.local_port + LOCAL_PORT_TRIES > 65535 or s.lan_port + LAN_PORT_TRIES - 1 > 65535:
        raise ValueError("埠號太大，沒有換埠空間")


class ConfigStore:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else paths.config_path()
        self._lock = threading.RLock()
        self._settings: Settings | None = None
        self._subs: list[Callable[[Settings, set[str]], None]] = []

    # ------------------------------------------------------------ 讀檔
    def load(self) -> Settings:
        """檔案不存在/壞掉 → 預設值；缺 pair_code/access_key/device_name 就產生並存檔。"""
        with self._lock:
            raw = self._read_raw()
            s = Settings()
            for name in _FIELDS:
                if name not in raw:
                    continue
                try:
                    setattr(s, name, _check_field(name, raw[name]))
                except ValueError:
                    log.warning("設定 %s 的值不合法，改用預設值", name)
            try:
                _check_ports(s)
            except ValueError:
                log.warning("設定的埠號互相衝突，改用預設值")
                s.local_port, s.lan_port = _DEFAULTS.local_port, _DEFAULTS.lan_port
            dirty = set(raw) != set(_FIELDS)
            v = raw.get("cfg_v")
            if isinstance(v, bool) or not isinstance(v, int) or v < CFG_VERSION:
                # v2.0 → v2.1：畫質內容改了，舊的 fps 30 會讓「流暢」只有 30fps
                s.quality, s.fps, s.cfg_v, dirty = _DEFAULT_QUALITY, 0, CFG_VERSION, True
            if not s.pair_code:
                s.pair_code, dirty = pairing.new_code(), True
            if not s.access_key:
                s.access_key, dirty = new_access_key(), True
            if not s.device_name:
                s.device_name, dirty = _default_name(), True
            self._settings = s
            if dirty:
                self._save()
            return dataclasses.replace(s)

    def _read_raw(self) -> dict:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as e:
            log.warning("無法讀取設定檔 %s：%s", self.path, e)
            return {}
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError("不是 JSON 物件")
            return data
        except ValueError as e:
            # 壞掉的檔案留一份備份，方便事後查原因
            bad = self.path.with_name(self.path.name + ".bad")
            log.warning("設定檔損毀 (%s)，備份到 %s 並使用預設值", e, bad)
            try:
                os.replace(self.path, bad)
            except OSError:
                pass
            return {}

    # ------------------------------------------------------------ 寫檔
    def _save(self) -> None:
        assert self._settings is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        data = json.dumps(asdict(self._settings), ensure_ascii=False, indent=2)
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for i in range(5):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                # 防毒/索引程式短暫鎖住檔案時重試
                if i == 4:
                    raise
                time.sleep(0.05 * (i + 1))

    # ------------------------------------------------------------ 公開介面
    @property
    def settings(self) -> Settings:
        with self._lock:
            if self._settings is None:
                return self.load()
            return dataclasses.replace(self._settings)

    def update(self, **changes) -> Settings:
        """驗證 → 存檔 → 通知訂閱者。任何一個值不合法就整批不套用 (ValueError)。"""
        unknown = set(changes) - set(_FIELDS)
        if unknown:
            raise ValueError(f"未知的設定：{', '.join(sorted(unknown))}")
        if set(changes) & _PROTECTED:
            raise ValueError("配對碼/存取金鑰只能用 reset_pairing 重設")
        if set(changes) & _INTERNAL:
            raise ValueError("cfg_v 不能修改")
        clean = {k: _check_field(k, v) for k, v in changes.items()}
        with self._lock:
            if self._settings is None:
                self.load()
            new = dataclasses.replace(self._settings, **clean)
            _check_ports(new)
            changed = {k for k in clean if getattr(self._settings, k) != getattr(new, k)}
            if changed:
                self._settings = new
                self._save()
            result = dataclasses.replace(self._settings)
        if changed:
            self._notify(result, changed)
        return result

    def reset_pairing(self) -> Settings:
        with self._lock:
            if self._settings is None:
                self.load()
            self._settings.pair_code = pairing.new_code()
            self._settings.access_key = new_access_key()
            self._save()
            result = dataclasses.replace(self._settings)
        self._notify(result, {"pair_code", "access_key"})
        return result

    def subscribe(self, cb: Callable[[Settings, set[str]], None]) -> None:
        with self._lock:
            self._subs.append(cb)

    def _notify(self, s: Settings, changed: set[str]) -> None:
        # 在鎖外呼叫；回呼丟例外只記錄，不影響其他訂閱者
        with self._lock:
            subs = list(self._subs)
        for cb in subs:
            try:
                cb(dataclasses.replace(s), set(changed))
            except Exception:
                log.exception("設定變更回呼失敗")


def _default_name() -> str:
    try:
        name = socket.gethostname().strip()
    except OSError:
        name = ""
    return (name or "PocketDesk")[:64]
