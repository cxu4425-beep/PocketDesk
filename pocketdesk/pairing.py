"""配對碼、金鑰推導、加解密，以及把目前位置發布出去的 Publisher (MQTT retained 為主、ntfy.sh 備援)。

App 只需記住一組固定的「配對碼」。電腦每次啟動 (外網網址會變) 都把目前的位置加密後
發布到由配對碼推算出的私密主題 (MQTT：pocketdesk/v2/<topic>/loc；ntfy：ntfy.sh/<topic>)，
App 讀取後解密就知道要連哪裡。WebRTC 交握訊息 (sig_encrypt/sig_decrypt) 用同一把金鑰、不同 AAD。
頻道名稱與 AES 金鑰都由 PBKDF2 (20 萬次) 推導，沒有配對碼的人找不到頻道也解不開內容。
Android 端 (PBKDF2WithHmacSHA256 + AES/GCM/NoPadding + updateAAD) 必須與此處逐位元組一致。
"""
import base64
import binascii
import functools
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import __version__

log = logging.getLogger(__name__)

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉容易看錯的 0/O/1/I
CODE_LEN = 16
SALT = b"PocketDesk/pair/v2"
ITERATIONS = 200_000
AAD = b"PocketDesk/v2"
SIG_AAD = b"PocketDesk/v2/sig"     # MQTT 交握訊息 (offer/answer/error)
MQTT_PREFIX = "pocketdesk/v2/"     # MQTT 主題 = MQTT_PREFIX + derive(code)[0] + "/loc" 等
MQTT_MAX = 64 * 1024               # 位置訊息合理上限 (含 ice)
NTFY = "https://ntfy.sh"
PAYLOAD_VERSION = 2
MAX_MESSAGE = 4096  # ntfy 單則訊息上限


# ---------------------------------------------------------------- 配對碼

def new_code() -> str:
    """16 字元 (約 80 bits)，分 4 組："ABCD-EFGH-JKLM-NPQR"。"""
    return format_code("".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN)))


def normalize(code: str) -> str:
    """只留 ASCII 英數字並轉大寫 (Java: replaceAll("[^A-Za-z0-9]","").toUpperCase(Locale.ROOT))。"""
    if not isinstance(code, str):
        return ""
    return re.sub(r"[^A-Za-z0-9]", "", code).upper()


def is_valid(code: str) -> bool:
    n = normalize(code)
    return len(n) == CODE_LEN and all(c in ALPHABET for c in n)


def format_code(code: str) -> str:
    n = normalize(code)
    return "-".join(n[i:i + 4] for i in range(0, len(n), 4))


@functools.lru_cache(maxsize=16)
def _derive(norm: str) -> tuple[str, bytes]:
    dk = hashlib.pbkdf2_hmac("sha256", norm.encode("ascii"), SALT, ITERATIONS, dklen=48)
    return "pd-" + dk[:16].hex(), dk[16:48]


def derive(code: str) -> tuple[str, bytes]:
    """回傳 (ntfy 頻道名稱, 32 bytes AES 金鑰)。結果快取。"""
    return _derive(normalize(code))


# ---------------------------------------------------------------- 加解密

def _seal(key: bytes, obj: dict, aad: bytes) -> str:
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    nonce = os.urandom(12)
    return base64.b64encode(nonce + AESGCM(key).encrypt(nonce, data, aad)).decode("ascii")


def _open(key: bytes, s: str, aad: bytes) -> dict:
    try:
        raw = base64.b64decode(s.strip(), validate=True)
        if len(raw) < 12 + 16:
            raise ValueError("太短")
        data = AESGCM(key).decrypt(raw[:12], raw[12:], aad)
        obj = json.loads(data.decode("utf-8"))
    except (InvalidTag, binascii.Error, UnicodeDecodeError, ValueError, TypeError, AttributeError) as e:
        raise ValueError(f"無法解密：{type(e).__name__}") from None
    if not isinstance(obj, dict):
        raise ValueError("內容不是 JSON 物件")
    return obj


def encrypt(key: bytes, obj: dict) -> str:
    """base64(nonce12 || AES-256-GCM(json, AAD))。"""
    return _seal(key, obj, AAD)


def decrypt(key: bytes, s: str) -> dict:
    """任何失敗 (base64、驗證標籤、JSON) 一律丟 ValueError。"""
    return _open(key, s, AAD)


def sig_encrypt(key: bytes, obj: dict) -> str:
    """MQTT 交握訊息：同 encrypt，但 AAD = b"PocketDesk/v2/sig" (不能拿位置訊息冒充交握，反之亦然)。"""
    return _seal(key, obj, SIG_AAD)


def sig_decrypt(key: bytes, s: str) -> dict:
    return _open(key, s, SIG_AAD)


def mqtt_base(topic: str) -> str:
    """derive() 的 topic → MQTT 主題前綴 ("pocketdesk/v2/pd-...")。"""
    return MQTT_PREFIX + topic


def pair_uri(code: str, name: str) -> str:
    return f"pocketdesk://pair?c={format_code(code)}&n={urllib.parse.quote(name or '', safe='')}"


# ---------------------------------------------------------------- 位置資訊驗證
# App 端 (launcher.html) 照同樣規則檢查；這裡是參考實作，也給測試用。

_PRIVATE_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
_LAN_RE = re.compile(r"^https://(\d{1,3}(?:\.\d{1,3}){3}):(\d{1,5})$")
_TUNNEL_RE = re.compile(r"^https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com$")
_FP_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_AGE = 30 * 86400
MAX_LAN = 8
MAX_FUTURE = 86400
MAX_ICE = 4                 # ice 最多幾組伺服器
MAX_ICE_URLS = 8            # 每組最多幾個網址
MAX_ICE_STR = 512           # 網址 / username / credential 長度上限
_ICE_SCHEMES = ("stun:", "turn:", "turns:")


def is_lan_url(url) -> bool:
    if not isinstance(url, str):
        return False
    m = _LAN_RE.match(url)
    if not m:
        return False
    try:
        ip = ipaddress.ip_address(m.group(1))
    except ValueError:
        return False
    port = int(m.group(2))
    return 1 <= port <= 65535 and any(ip in n for n in _PRIVATE_NETS)


def is_tunnel_url(url) -> bool:
    return isinstance(url, str) and bool(_TUNNEL_RE.match(url))


def _ice_str(v) -> bool:
    return isinstance(v, str) and 0 < len(v) <= MAX_ICE_STR and v.isprintable()


def clean_ice(ice) -> list[dict]:
    """整理 ice 伺服器清單：不是 list 或超過 MAX_ICE 組丟 ValueError；
    個別不合規的伺服器 (網址格式、長度、型別) 略過，不影響其他路線。"""
    if ice is None:
        return []
    if not isinstance(ice, list) or len(ice) > MAX_ICE:
        raise ValueError("ice 格式不合規")
    out = []
    for srv in ice:
        if not isinstance(srv, dict):
            continue
        urls = srv.get("urls")
        if isinstance(urls, str):
            urls = [urls]
        if not isinstance(urls, list) or not urls or len(urls) > MAX_ICE_URLS:
            continue
        if not all(_ice_str(u) and u.lower().startswith(_ICE_SCHEMES) for u in urls):
            continue
        item = {"urls": list(urls)}
        ok = True
        for k in ("username", "credential"):
            if k in srv and srv[k] is not None:
                if not isinstance(srv[k], str) or len(srv[k]) > MAX_ICE_STR:
                    ok = False
                    break
                item[k] = srv[k]
        if ok:
            out.append(item)
    return out


def validate_payload(obj, now: float | None = None) -> dict:
    """驗證解密後的位置資訊；不合規丟 ValueError，合規回傳整理過的 dict。"""
    if not isinstance(obj, dict):
        raise ValueError("payload 不是物件")
    if obj.get("v") != PAYLOAD_VERSION:
        raise ValueError("版本不符")
    ts = obj.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, int):
        raise ValueError("缺少時間戳記")
    now = time.time() if now is None else now
    if ts < now - MAX_AGE or ts > now + MAX_FUTURE:
        raise ValueError("時間戳記過期或在未來")
    key = obj.get("key")
    if not isinstance(key, str) or not (16 <= len(key) <= 128) or not key.isascii() or not key.isprintable():
        raise ValueError("金鑰格式錯誤")
    fp = obj.get("fp")
    if not isinstance(fp, str) or not _FP_RE.match(fp.lower()):
        raise ValueError("指紋格式錯誤")
    lan = obj.get("lan") or []
    if not isinstance(lan, list) or len(lan) > MAX_LAN:
        raise ValueError("區網位址不合規")
    lan = [u for u in lan if is_lan_url(u)]   # 個別不合規的位址略過，不影響其他路線
    tunnel = obj.get("tunnel")
    if tunnel is not None and not is_tunnel_url(tunnel):
        raise ValueError("通道位址不合規")
    name = obj.get("name", "")
    if not isinstance(name, str):
        raise ValueError("名稱格式錯誤")
    try:
        ice = clean_ice(obj.get("ice"))
    except ValueError:
        ice = []        # 與 App 一致：ice 整欄不合規就丟掉，區網/通道仍可用
    return {"v": PAYLOAD_VERSION, "name": name[:64], "lan": list(lan), "tunnel": tunnel,
            "key": key, "fp": fp.lower(), "ts": ts, "ice": ice}


# ---------------------------------------------------------------- Publisher

class Publisher(threading.Thread):
    """把目前位置加密發布出去：MQTT (retained，主要) + ntfy.sh (備援)，兩路各自追蹤成敗。
    位置有變 (notify) 就馬上兩路都發，否則每 6 小時重發；MQTT 重新連上 (notify_mqtt) 只補發 MQTT。
    失敗依 5、10、30、60 秒退避重試失敗的那一路。enabled=False 時什麼都不送 (測試/離線)。

    mqtt 可省略；需有 connected 屬性與 publish(topic, payload, qos=, retain=, wait=) -> bool
    (即 mqtt.MqttLink)。MQTT 沒連上不算失敗，等連上時的 notify_mqtt 再發。"""

    REFRESH = 6 * 3600
    BACKOFF = (5, 10, 30, 60)
    TIMEOUT = 15
    MQTT_WAIT = 10.0          # 等 broker PUBACK 最多幾秒
    LOC_FIX_MIN = 30.0        # retained 位置被別人清掉/蓋掉時，補發的最短間隔 (秒)
    CHANNELS = ("mqtt", "ntfy")

    def __init__(self, code: str, get_info: Callable[[], dict], enabled: bool = True, mqtt=None):
        super().__init__(daemon=True, name="Publisher")
        self.get_info = get_info
        self.enabled = enabled
        self.mqtt = mqtt
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._halt = threading.Event()
        self._code = normalize(code)
        self._topic, self._key = derive(code)
        self._need = set(self.CHANNELS)      # 待發的路線
        # 每一路的「要求版本」：發布途中又有新要求 (notify/set_code) 時，舊的發布成功不能把新要求消掉
        self._gen = {c: 0 for c in self.CHANNELS}
        # 監看自己的 retained 位置 (公開 broker 上任何人都能清掉或蓋掉)：(主題, ts) 為最近一次送出的
        self._watching: str | None = None
        self._loc_sent: tuple[str, int] | None = None
        self._loc_due: float | None = None   # 何時補發 (monotonic)；None = 不用
        self._loc_fix_at = float("-inf")
        self._clear: list[str] = []          # 換配對碼後要清掉的舊 retained 主題
        # 給 /api/admin/status 的 publish 欄位
        self.ok: bool | None = None
        self.last: int | None = None
        self.error: str | None = None
        self.channels: dict[str, bool | None] = {c: None for c in self.CHANNELS}
        self._errors: dict[str, str] = {}

    @property
    def topic(self) -> str:
        return self._topic

    def _request(self, chans) -> None:
        """呼叫端持鎖：標記待發並遞增版本。"""
        for c in chans:
            self._need.add(c)
            self._gen[c] += 1

    def notify(self) -> None:
        with self._lock:
            self._request(self.CHANNELS)
        self._wake.set()

    def notify_mqtt(self) -> None:
        """MQTT (重新) 連上：只補發 MQTT，不必每次斷線重連都打 ntfy。"""
        with self._lock:
            self._request(("mqtt",))
        self._wake.set()

    def _switch(self, code: str, topic: str, key: bytes) -> None:
        """呼叫端持鎖。換頻道並記下舊的 MQTT 主題 (之後清掉 retained，舊位置不留在 broker)。"""
        if self._topic != topic:
            old = mqtt_base(self._topic) + "/loc"
            if old not in self._clear:
                self._clear.append(old)
        self._code, self._topic, self._key = normalize(code), topic, key

    def set_code(self, code: str) -> None:
        topic, key = derive(code)
        with self._lock:
            self._switch(code, topic, key)
            self._request(self.CHANNELS)
            self.channels = {c: None for c in self.CHANNELS}
            self._errors = {}
        self.ok, self.last, self.error = None, None, None
        self._wake.set()

    def stop(self) -> None:
        self._halt.set()
        self._wake.set()

    def status(self) -> dict:
        return {"ok": self.ok, "last": self.last}

    def _post(self, url: str, body: bytes) -> None:
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "User-Agent": f"PocketDesk/{__version__}", "Content-Type": "text/plain"})
        with urllib.request.urlopen(req, timeout=self.TIMEOUT) as resp:
            resp.read()

    def _send_mqtt(self, topic: str, key: bytes, info: dict) -> int:
        m = self.mqtt
        loc = mqtt_base(topic) + "/loc"
        body = encrypt(key, info).encode("ascii")
        if len(body) > MQTT_MAX:
            raise ValueError(f"位置資訊太大 ({len(body)} bytes)")
        # 先改訂新主題並記下 ts 再送：broker 回送的自己那份才對得上，清舊主題也不會誤觸補發
        self._watch(loc, info.get("ts"))
        with self._lock:
            clear = [t for t in self._clear if t != loc]
        for old in clear:
            # 空的 retained 訊息 = 清除；失敗下次再試
            if m.publish(old, b"", qos=1, retain=True, wait=self.MQTT_WAIT):
                with self._lock:
                    if old in self._clear:
                        self._clear.remove(old)
        if not m.publish(loc, body, qos=1, retain=True, wait=self.MQTT_WAIT):
            raise OSError(getattr(m, "error", None) or "MQTT 發布失敗")
        return len(body)

    def _watch(self, loc: str, ts) -> None:
        """訂閱自己的 retained 位置主題 (換配對碼就改訂新的)，並記下這次送出的 ts。"""
        with self._lock:
            old, self._watching = self._watching, loc
            self._loc_sent = (loc, ts)
        if old == loc:
            return
        sub, unsub = getattr(self.mqtt, "subscribe", None), getattr(self.mqtt, "unsubscribe", None)
        if old is not None and unsub is not None:
            try:
                unsub(old)
            except Exception:
                log.debug("取消訂閱位置主題失敗", exc_info=True)
        if sub is not None:
            try:
                sub(loc, self._on_loc, qos=1)
            except Exception:
                log.debug("訂閱位置主題失敗", exc_info=True)

    def _on_loc(self, topic: str, payload: bytes) -> None:
        """MQTT 執行緒：retained 位置被清空、蓋掉或換成舊的 → 排程補發 (限速)。"""
        with self._lock:
            sent, key = self._loc_sent, self._key
            if topic != self._watching or sent is None or sent[0] != topic:
                return
        ok = False
        if payload:
            try:
                ok = decrypt(key, payload.decode("ascii")).get("ts") == sent[1]
            except (ValueError, UnicodeDecodeError):
                ok = False
        if ok:
            return
        with self._lock:
            if self._loc_due is None:
                self._loc_due = max(time.monotonic(), self._loc_fix_at + self.LOC_FIX_MIN)
        log.info("MQTT 上的位置訊息被清除或更改，稍後重新發布")
        self._wake.set()

    def _check_loc_due(self) -> float | None:
        """到時間就把 MQTT 標成待發；回傳距離下次補發還有幾秒 (沒有排程回 None)。"""
        with self._lock:
            due = self._loc_due
            if due is None:
                return None
            now = time.monotonic()
            if now < due:
                return due - now
            self._loc_due = None
            self._loc_fix_at = now
            self._request(("mqtt",))
            return None

    def _send_ntfy(self, topic: str, key: bytes, info: dict) -> int:
        body = encrypt(key, info).encode("ascii")
        if len(body) >= MAX_MESSAGE and "ice" in info:
            # ntfy 單則上限 4096：放不下就拿掉 TURN 憑證 (MQTT 那份有)
            info.pop("ice")
            body = encrypt(key, info).encode("ascii")
        if len(body) >= MAX_MESSAGE:
            raise ValueError(f"位置資訊太大 ({len(body)} bytes)")
        self._post(f"{NTFY}/{topic}", body)
        return len(body)

    def publish_once(self, targets=None) -> bool:
        """送一次 (targets 預設兩路)；嘗試過的每一路都成功才回 True。不丟例外。
        MQTT 沒連上就跳過 (保留待發)，不算成功也不算失敗。"""
        want = set(self.CHANNELS if targets is None else targets)
        with self._lock:
            gens = dict(self._gen)           # 這次發布對應的要求版本 (在讀位置之前取)
        try:
            info = dict(self.get_info() or {})
            code = info.pop("_code", None)
            with self._lock:
                topic, key, mine = self._topic, self._key, self._code
            if isinstance(code, str) and normalize(code) != mine:
                # 配對碼剛重設、set_code 還沒跑：照 info 的配對碼加密，不能把新金鑰發到舊頻道
                topic, key = derive(code)
                with self._lock:
                    self._switch(code, topic, key)
            info.update(v=PAYLOAD_VERSION, ts=int(time.time()))
            if not info.get("ice"):
                info.pop("ice", None)
        except Exception as e:
            self._fail(want, f"{type(e).__name__}: {e}")
            return False
        tried = good = 0
        sizes = []
        for ch in self.CHANNELS:
            if ch not in want:
                continue
            if ch == "mqtt":
                if self.mqtt is None:          # 沒有 MQTT (測試/舊用法)：只走 ntfy
                    with self._lock:
                        self._need.discard(ch)
                    continue
                if not getattr(self.mqtt, "connected", False):
                    continue                   # 等連上 (notify_mqtt)
            tried += 1
            try:
                n = (self._send_mqtt if ch == "mqtt" else self._send_ntfy)(topic, key, dict(info))
            except Exception as e:
                self._fail({ch}, f"{type(e).__name__}: {e}")
                continue
            good += 1
            sizes.append(f"{ch} {n}")
            self._succeed(ch, gens[ch])
        if good:
            log.info("已發布位置 (%s bytes)", ", ".join(sizes))
        return tried > 0 and good == tried

    def _succeed(self, ch: str, gen: int | None = None) -> None:
        with self._lock:
            if gen is None or self._gen[ch] == gen:
                self._need.discard(ch)           # 發布途中有新要求就留著，下一輪再發
            self.channels[ch] = True
            self._errors.pop(ch, None)
            self._summarize()
        self.last = int(time.time())

    def _fail(self, chans, err: str) -> None:
        with self._lock:
            for ch in chans:
                self.channels[ch] = False
                self._errors[ch] = err
            self._summarize()
        log.warning("發布位置失敗 (%s)：%s", "/".join(sorted(chans)), err)

    def _summarize(self) -> None:
        """呼叫端持鎖。ok：任一路目前可用；error：失敗路線的原因。"""
        vals = [v for v in self.channels.values() if v is not None]
        self.ok = any(vals) if vals else None
        errs = sorted(self._errors.items())
        if not errs:
            self.error = None
        elif len(errs) == 1:
            self.error = errs[0][1] if self.mqtt is None else f"{errs[0][0]}: {errs[0][1]}"
        else:
            self.error = "；".join(f"{k}: {v}" for k, v in errs)

    def _wait(self, seconds: float) -> bool:
        woke = self._wake.wait(seconds)
        self._wake.clear()
        return woke

    def run(self) -> None:
        if not self.enabled:
            log.info("位置發布已停用 (離線模式)")
            self._halt.wait()
            return
        fails = 0
        while not self._halt.is_set():
            self._check_loc_due()
            with self._lock:
                pending = set(self._need)
            if pending:
                self.publish_once(pending)
            if self._halt.is_set():
                break
            with self._lock:
                failed = any(self.channels.get(ch) is False for ch in self._need)
            # 有失敗待重試的路線就退避；只剩「MQTT 等連線」不算失敗
            if failed:
                delay = self.BACKOFF[min(fails, len(self.BACKOFF) - 1)]
                fails += 1
                self._wait(delay)
                continue
            fails = 0
            left = self._check_loc_due()
            with self._lock:
                if self._need - {"mqtt"} or ("mqtt" in self._need and getattr(self.mqtt, "connected", False)):
                    continue                     # 發布途中又有新要求 / 該補發了：馬上再發
            timeout = self.REFRESH if left is None else min(self.REFRESH, left)
            if not self._wait(timeout) and timeout >= self.REFRESH:
                with self._lock:
                    self._request(self.CHANNELS)     # 定期重發
