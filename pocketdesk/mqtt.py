"""MQTT (broker.emqx.io)：發布加密位置 (retained) 與 WebRTC 交握 (SPEC：MQTT 交握)。

- MqttLink：paho-mqtt 包裝。TLS 連 broker.emqx.io:8883，背景執行緒 (loop_start) 自動重連，
  連上後重新訂閱 (clean session)，並呼叫 on_connect 回呼 (Publisher 補發 retained 位置)。
- Signaler：收 base+"/sig/h" 的加密 offer → 驗證 (時間、重放、限速) → 在主機 asyncio loop 上
  建立 WebRTC session (與 HTTP /api/offer 共用 Server.handle_offer) → 把加密 answer/error
  發到 base+"/sig/c/<cid>"。所有內容都用配對碼推導的金鑰 AES-GCM 加密 (AAD "PocketDesk/v2/sig")，
  broker 只看得到亂碼；沒有配對碼的人送來的訊息解不開，一律默默丟掉。
"""
from __future__ import annotations

import logging
import re
import secrets
import threading
import time
from collections import OrderedDict, deque
from typing import Callable

from . import pairing, tls

log = logging.getLogger(__name__)

HOST = "broker.emqx.io"
PORT = 8883
KEEPALIVE = 30
RECONNECT = (1, 60)            # 重連等待 (最短, 最長) 秒
STOP_TIMEOUT = 5.0

MAX_SIG = 400_000              # 交握訊息上限 (SDP 上限 200KB，base64 + JSON 包裝)
MAX_SDP = 200_000
MAX_SKEW = 60                  # |ts - now| 超過幾秒視為過期 ("stale")
REPLAY_TTL = 600               # 記住處理過的 offer id 幾秒 (重放直接丟)
MAX_SEEN = 4096
RATE_N, RATE_WINDOW = 5, 10.0  # 同一個 cid 每 10 秒最多 5 個 offer
MAX_CIDS = 1024
HEX16 = re.compile(r"^[0-9a-f]{16}$")
ERRORS = ("too_many", "bad", "stale", "busy")


def new_client_id(prefix: str = "pd-h-") -> str:
    return prefix + secrets.token_hex(8)


# ---------------------------------------------------------------- MqttLink

class MqttLink:
    """paho-mqtt 包裝；執行緒安全。測試可傳 client_factory 換成假的 paho Client。"""

    def __init__(self, host: str = HOST, port: int = PORT, *, client_factory: Callable | None = None,
                 tls: bool = True):
        self.host = host
        self.port = port
        self.tls = tls
        self.client_id = new_client_id()
        self._factory = client_factory
        self._client = None
        self._lock = threading.Lock()
        self._subs: dict[str, tuple[Callable[[str, bytes], None], int]] = {}
        self._on_connect: list[Callable[[], None]] = []
        self._started = False
        self._stopped = False
        self.connected = False
        self.error: str | None = None
        self.since: int | None = None       # 最近一次連上的時間

    # ------------------------------------------------------------ 公開介面

    def add_on_connect(self, fn: Callable[[], None]) -> None:
        with self._lock:
            self._on_connect.append(fn)

    def status(self) -> dict:
        ok = True if self.connected else (False if self.error else None)
        return {"ok": ok, "error": None if self.connected else self.error, "since": self.since}

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        try:
            c = self._make_client()
            with self._lock:
                self._client = c
            c.connect_async(self.host, self.port, keepalive=KEEPALIVE)
            c.loop_start()
            log.info("MQTT 連線中：%s:%d", self.host, self.port)
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            log.warning("MQTT 啟動失敗：%s", self.error)

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            c = self._client
        self.connected = False
        if c is None:
            return

        def close():
            try:
                c.disconnect()
            except Exception:
                pass
            try:
                c.loop_stop()
            except Exception:
                pass

        # loop_stop 會 join 網路執行緒；正在重連等待時可能要一下子，別卡住主機關閉
        t = threading.Thread(target=close, name="MqttStop", daemon=True)
        t.start()
        t.join(STOP_TIMEOUT)

    def subscribe(self, topic: str, handler: Callable[[str, bytes], None], qos: int = 1) -> None:
        """記下訂閱；已連上就馬上訂，之後每次 (重新) 連上都會重訂。handler 在 MQTT 執行緒被呼叫。"""
        with self._lock:
            self._subs[topic] = (handler, qos)
            c = self._client if self.connected else None
        if c is not None:
            try:
                c.subscribe(topic, qos=qos)
            except Exception:
                log.debug("MQTT 訂閱失敗", exc_info=True)

    def unsubscribe(self, topic: str) -> None:
        with self._lock:
            had = self._subs.pop(topic, None)
            c = self._client if self.connected else None
        if had and c is not None:
            try:
                c.unsubscribe(topic)
            except Exception:
                pass

    def publish(self, topic: str, payload, qos: int = 0, retain: bool = False, wait: float = 0) -> bool:
        """沒連上直接回 False (不讓 paho 排隊，免得重連後補送過期的交握)。
        wait > 0：等 broker 確認 (QoS1 PUBACK) 最多 wait 秒。"""
        with self._lock:
            c = self._client if self.connected else None
        if c is None:
            return False
        try:
            info = c.publish(topic, payload, qos=qos, retain=retain)
            if getattr(info, "rc", 0) != 0:
                return False
            if wait and qos > 0:
                info.wait_for_publish(wait)
                return bool(info.is_published())
            return True
        except Exception as e:
            log.debug("MQTT 發布失敗：%s", e)
            return False

    # ------------------------------------------------------------ paho

    def _make_client(self):
        if self._factory is not None:
            c = self._factory(self.client_id)
        else:
            import paho.mqtt.client as paho
            c = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id=self.client_id,
                            clean_session=True, protocol=paho.MQTTv311)
            if self.tls:
                c.tls_set_context(tls.client_context())
        c.reconnect_delay_set(*RECONNECT)
        c.on_connect = self._handle_connect
        c.on_disconnect = self._handle_disconnect
        c.on_connect_fail = self._handle_connect_fail
        c.on_message = self._handle_message
        return c

    def _handle_connect(self, client, userdata, flags, reason_code, properties=None):
        if _is_failure(reason_code):
            self.connected = False
            self.error = f"連線被拒：{reason_code}"
            log.warning("MQTT %s", self.error)
            return
        with self._lock:
            self.connected = True
            subs = [(t, q) for t, (_, q) in self._subs.items()]
            callbacks = list(self._on_connect)
        self.error = None
        self.since = int(time.time())
        log.info("MQTT 已連線 (%s)", self.host)
        for t, q in subs:
            try:
                client.subscribe(t, qos=q)
            except Exception:
                log.debug("MQTT 重新訂閱失敗", exc_info=True)
        for fn in callbacks:
            try:
                fn()
            except Exception:
                log.exception("MQTT on_connect 回呼失敗")

    def _handle_connect_fail(self, client, userdata=None):
        """連不上 broker (DNS/網路/TLS)：paho 會自行依 reconnect_delay 重試。"""
        self.connected = False
        if not self._stopped:
            if self.error is None:
                log.warning("MQTT 無法連線到 %s:%d，稍後自動重試", self.host, self.port)
            self.error = "無法連線到 MQTT broker"

    def _handle_disconnect(self, client, userdata, flags=None, reason_code=None, properties=None):
        was = self.connected
        self.connected = False
        if not self._stopped:
            self.error = f"連線中斷：{reason_code}" if reason_code is not None else "連線中斷"
            if was:
                log.warning("MQTT %s，自動重連", self.error)

    def _handle_message(self, client, userdata, message):
        with self._lock:
            entry = self._subs.get(message.topic)
        if entry is None:
            return
        try:
            entry[0](message.topic, bytes(message.payload or b""))
        except Exception:
            log.exception("MQTT 訊息處理失敗")


def _is_failure(rc) -> bool:
    f = getattr(rc, "is_failure", None)
    if isinstance(f, bool):
        return f
    try:
        return int(rc) != 0
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------- Signaler

class Signaler:
    """MQTT 交握：offer → Server.handle_offer → answer。

    submit(sdp, device, cid) 由 Host 提供：把 Server.handle_offer 排到主機 asyncio loop
    (run_coroutine_threadsafe)，回傳 concurrent.futures.Future (結果為 {"sdp","type","session"})；
    主機還沒就緒回 None。Future 丟出的例外若有 code 屬性 ("too_many"/"bad"/"busy") 就照回給 App。
    """

    def __init__(self, link, submit: Callable, *, clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic):
        self.link = link
        self.submit = submit
        self.clock = clock
        self.monotonic = monotonic
        self.enabled = True             # 關掉外網時回 "busy"
        self._lock = threading.Lock()
        self._base: str | None = None
        self._key: bytes | None = None
        self._seen: OrderedDict[str, float] = OrderedDict()       # offer id -> 到期 (monotonic)
        self._rate: OrderedDict[str, deque] = OrderedDict()       # cid -> 最近 offer 時間
        self.stats = {"offers": 0, "answers": 0, "errors": 0, "dropped": 0}

    @property
    def base(self) -> str | None:
        return self._base

    def set_code(self, code: str) -> None:
        """換配對碼：推導新主題/金鑰 (PBKDF2 慢，別在 asyncio 執行緒呼叫)，改訂新的 sig/h。"""
        topic, key = pairing.derive(code)
        base = pairing.mqtt_base(topic)
        with self._lock:
            old = self._base
            self._base, self._key = base, key
            self._seen.clear()
            self._rate.clear()
        if old == base:
            return
        if old is not None:
            self.link.unsubscribe(old + "/sig/h")
        self.link.subscribe(base + "/sig/h", self._on_message, qos=1)

    def stop(self) -> None:
        with self._lock:
            base, self._base, self._key = self._base, None, None
        if base is not None:
            self.link.unsubscribe(base + "/sig/h")

    # ------------------------------------------------------------ 收

    def _on_message(self, topic: str, payload: bytes) -> None:
        with self._lock:
            base, key = self._base, self._key
        if base is None or key is None or topic != base + "/sig/h":
            return
        if not payload or len(payload) > MAX_SIG:
            self._drop()
            return
        try:
            msg = pairing.sig_decrypt(key, payload.decode("ascii"))
        except (ValueError, UnicodeDecodeError):
            self._drop()        # 沒有金鑰的人送的 (或壞掉)：不回應
            return
        cid = msg.get("cid")
        if not isinstance(cid, str) or not HEX16.match(cid):
            self._drop()        # 不知道回哪裡
            return
        oid = msg.get("id")
        if not isinstance(oid, str) or not HEX16.match(oid) or msg.get("t") != "offer":
            self._reply(base, key, cid, {"t": "error", "id": oid if isinstance(oid, str) else "",
                                         "error": "bad"})
            return
        now_m = self.monotonic()
        if not self._remember(oid, now_m):
            self._drop()        # 重放 / 重複：默默丟掉
            return
        ts = msg.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or abs(ts - self.clock()) > MAX_SKEW:
            self._error(base, key, cid, oid, "stale")
            return
        if not self._allow(cid, now_m):
            self._error(base, key, cid, oid, "busy")
            return
        sdp, device = msg.get("sdp"), msg.get("device", "")
        if not isinstance(sdp, str) or not sdp or len(sdp) > MAX_SDP:
            self._error(base, key, cid, oid, "bad")
            return
        if not isinstance(device, str):
            device = ""
        device = device[:64]
        if not self.enabled:
            self._error(base, key, cid, oid, "busy")
            return
        self.stats["offers"] += 1
        log.info("MQTT 收到連線要求 (%s)", device or "?")
        try:
            fut = self.submit(sdp, device, cid)
        except Exception:
            log.exception("MQTT 交握排程失敗")
            fut = None
        if fut is None:
            self._error(base, key, cid, oid, "busy")
            return
        fut.add_done_callback(lambda f: self._done(f, base, key, cid, oid))

    def _done(self, fut, base, key, cid, oid) -> None:
        try:
            res = fut.result()
        except BaseException as e:      # noqa: BLE001 — 包含 CancelledError
            code = getattr(e, "code", None)
            if code not in ERRORS:
                log.warning("MQTT 交握失敗：%s", e)
                code = "busy"
            self._error(base, key, cid, oid, code)
            return
        if not isinstance(res, dict) or not isinstance(res.get("sdp"), str):
            self._error(base, key, cid, oid, "busy")
            return
        self.stats["answers"] += 1
        self._reply(base, key, cid, {"t": "answer", "id": oid, "sdp": res["sdp"],
                                     "type": res.get("type", "answer"), "session": res.get("session")})

    # ------------------------------------------------------------ 防重放 / 限速

    def _remember(self, oid: str, now: float) -> bool:
        with self._lock:
            while self._seen and next(iter(self._seen.values())) < now:
                self._seen.popitem(last=False)
            if oid in self._seen:
                return False
            self._seen[oid] = now + REPLAY_TTL
            while len(self._seen) > MAX_SEEN:
                self._seen.popitem(last=False)
            return True

    def _allow(self, cid: str, now: float) -> bool:
        with self._lock:
            q = self._rate.get(cid)
            if q is None:
                q = self._rate[cid] = deque()
                while len(self._rate) > MAX_CIDS:
                    self._rate.popitem(last=False)
            else:
                self._rate.move_to_end(cid)
            while q and q[0] <= now - RATE_WINDOW:
                q.popleft()
            if len(q) >= RATE_N:
                return False
            q.append(now)
            return True

    # ------------------------------------------------------------ 送

    def _drop(self) -> None:
        self.stats["dropped"] += 1

    def _error(self, base, key, cid, oid, code) -> None:
        self.stats["errors"] += 1
        log.info("MQTT 交握拒絕：%s", code)
        self._reply(base, key, cid, {"t": "error", "id": oid, "error": code})

    def _reply(self, base, key, cid, obj) -> None:
        try:
            body = pairing.sig_encrypt(key, obj).encode("ascii")
        except Exception:
            log.exception("交握訊息加密失敗")
            return
        if not self.link.publish(base + "/sig/c/" + cid, body, qos=1, retain=False):
            log.warning("MQTT 回覆交握失敗 (未連線)")
