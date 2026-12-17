"""mqtt.py：MqttLink (假 paho client)、Signaler 交握 (記憶體 broker + 假 WebRTC)。全程不連網。"""
import asyncio
import concurrent.futures
import json
import secrets
import threading
import time

import pytest

from pocketdesk import mqtt, pairing

from conftest import FakeBroker, FakeLink

CODE = "ABCD-EFGH-JKLM-NPQR"
TOPIC, KEY = pairing.derive(CODE)
BASE = pairing.mqtt_base(TOPIC)


# ---------------------------------------------------------------- MqttLink (假 paho)

class FakeInfo:
    def __init__(self, rc=0, published=True):
        self.rc = rc
        self._pub = published
        self.waited = None

    def wait_for_publish(self, timeout=None):
        self.waited = timeout

    def is_published(self):
        return self._pub


class FakePaho:
    def __init__(self, client_id):
        self.client_id = client_id
        self.calls = []
        self.info = FakeInfo()
        self.on_connect = self.on_disconnect = self.on_message = None

    def reconnect_delay_set(self, lo, hi):
        self.calls.append(("delay", lo, hi))

    def connect_async(self, host, port, keepalive=60):
        self.calls.append(("connect_async", host, port, keepalive))

    def loop_start(self):
        self.calls.append(("loop_start",))

    def loop_stop(self):
        self.calls.append(("loop_stop",))

    def disconnect(self):
        self.calls.append(("disconnect",))

    def subscribe(self, topic, qos=0):
        self.calls.append(("subscribe", topic, qos))

    def unsubscribe(self, topic):
        self.calls.append(("unsubscribe", topic))

    def publish(self, topic, payload, qos=0, retain=False):
        self.calls.append(("publish", topic, payload, qos, retain))
        return self.info


class RC:
    def __init__(self, failure):
        self.is_failure = failure

    def __str__(self):
        return "Not authorized" if self.is_failure else "Success"


class Msg:
    def __init__(self, topic, payload):
        self.topic, self.payload = topic, payload


@pytest.fixture
def link():
    made = []

    def factory(cid):
        c = FakePaho(cid)
        made.append(c)
        return c

    lk = mqtt.MqttLink("broker.test", 8883, client_factory=factory)
    lk.made = made
    yield lk
    lk.stop()


def test_link_connect_subscribe_publish(link):
    got, connects = [], []
    link.add_on_connect(lambda: connects.append(1))
    link.subscribe("a/sig/h", lambda t, p: got.append((t, p)))
    assert link.publish("x", b"1") is False                      # 還沒連上：不排隊
    link.start()
    c = link.made[0]
    assert link.client_id.startswith("pd-h-") and len(link.client_id) == 5 + 16
    assert c.client_id == link.client_id
    assert ("connect_async", "broker.test", 8883, mqtt.KEEPALIVE) in c.calls
    assert ("loop_start",) in c.calls and ("delay", *mqtt.RECONNECT) in c.calls
    assert link.status()["ok"] is None

    c.on_connect(c, None, {}, RC(False), None)
    assert link.connected and connects == [1]
    assert ("subscribe", "a/sig/h", 1) in c.calls                # 連上才訂閱
    assert link.status() == {"ok": True, "error": None, "since": link.since}

    assert link.publish("t/loc", b"data", qos=1, retain=True, wait=3) is True
    assert c.calls[-1] == ("publish", "t/loc", b"data", 1, True) and c.info.waited == 3
    c.info = FakeInfo(published=False)
    assert link.publish("t/loc", b"data", qos=1, retain=True, wait=1) is False   # 沒等到 PUBACK
    c.info = FakeInfo(rc=4)
    assert link.publish("t", b"x") is False

    c.on_message(c, None, Msg("a/sig/h", b"hello"))
    c.on_message(c, None, Msg("other", b"nope"))
    assert got == [("a/sig/h", b"hello")]

    link.subscribe("b", lambda t, p: None)                       # 已連上：馬上訂
    assert c.calls[-1] == ("subscribe", "b", 1)
    link.unsubscribe("b")
    assert c.calls[-1] == ("unsubscribe", "b")

    # 斷線 → 自動重連後重新訂閱並再次回呼
    c.on_disconnect(c, None, None, RC(True), None)
    assert not link.connected and link.status()["ok"] is False and link.status()["error"]
    assert link.publish("t", b"x") is False
    n = len(c.calls)
    c.on_connect(c, None, {}, RC(False), None)
    assert ("subscribe", "a/sig/h", 1) in c.calls[n:] and connects == [1, 1]

    link.stop()
    assert ("disconnect",) in c.calls and ("loop_stop",) in c.calls
    link.stop()                                                  # 可重入


def test_link_connect_refused(link):
    link.start()
    c = link.made[0]
    c.on_connect(c, None, {}, RC(True), None)
    assert not link.connected
    assert "被拒" in link.status()["error"] and link.status()["ok"] is False
    c.on_connect_fail(c, None)                    # 連不上 (DNS/網路)：paho 自行重試
    assert link.status() == {"ok": False, "error": "無法連線到 MQTT broker", "since": None}
    c.on_connect(c, None, {}, RC(False), None)
    assert link.status()["ok"] is True and link.status()["error"] is None


def test_link_handler_exception_does_not_break(link):
    link.subscribe("t", lambda tp, p: 1 / 0)
    link.start()
    c = link.made[0]
    c.on_connect(c, None, {}, RC(False), None)
    c.on_message(c, None, Msg("t", b"x"))       # 只記錄，不丟出


def test_real_paho_client_construction():
    """真的 paho Client：VERSION2 回呼、TLS、clean session；只建立物件不連線。"""
    import ssl
    import paho.mqtt.client as paho
    lk = mqtt.MqttLink()
    c = lk._make_client()
    assert isinstance(c, paho.Client)
    assert c._callback_api_version == paho.CallbackAPIVersion.VERSION2
    assert c._clean_session is True
    assert c._ssl_context is not None and c._ssl_context.verify_mode == ssl.CERT_REQUIRED
    assert c._client_id == lk.client_id.encode()
    assert (lk.host, lk.port) == ("broker.emqx.io", 8883)


# ---------------------------------------------------------------- Signaler (假 submit)

def offer(**kw):
    m = {"t": "offer", "id": secrets.token_hex(8), "cid": "c" * 16, "ts": int(time.time()),
         "sdp": "v=0 offer", "device": "Pixel 8"}
    m.update(kw)
    return m


class Harness:
    """主機 Signaler + App 端 (另一個 link，訂閱 sig/c/<cid>)。"""

    def __init__(self, submit=None, clock=time.time, mono=time.monotonic):
        self.broker = FakeBroker()
        self.host = FakeLink(self.broker)
        self.app = FakeLink(self.broker)
        self.calls = []
        self.replies = []
        self.cond = threading.Condition()
        self.sig = mqtt.Signaler(self.host, submit or self.answer_now, clock=clock, monotonic=mono)
        self.sig.set_code(CODE)
        self.listen("c" * 16)

    def answer_now(self, sdp, device, cid):
        self.calls.append((sdp, device, cid))
        f = concurrent.futures.Future()
        f.set_result({"sdp": "answer:" + sdp, "type": "answer", "session": "S1"})
        return f

    def listen(self, cid):
        def on(topic, payload):
            with self.cond:
                self.replies.append(pairing.sig_decrypt(KEY, payload.decode()))
                self.cond.notify_all()
        self.app.subscribe(BASE + "/sig/c/" + cid, on)

    def send(self, msg, key=KEY, enc=pairing.sig_encrypt):
        payload = enc(key, msg) if isinstance(msg, dict) else msg
        self.app.publish(BASE + "/sig/h", payload, qos=1)

    def wait(self, n, timeout=5.0):
        with self.cond:
            assert self.cond.wait_for(lambda: len(self.replies) >= n, timeout), self.replies
        return self.replies


def test_signaler_offer_answer():
    h = Harness()
    assert BASE + "/sig/h" in h.host.subs
    m = offer()
    h.send(m)
    r = h.wait(1)[0]
    assert r == {"t": "answer", "id": m["id"], "sdp": "answer:v=0 offer", "type": "answer", "session": "S1"}
    assert h.calls == [("v=0 offer", "Pixel 8", "c" * 16)]
    topic, payload, qos, retain = h.host.published[-1]
    assert topic == BASE + "/sig/c/" + "c" * 16 and qos == 1 and retain is False
    with pytest.raises(ValueError):          # 回覆用交握 AAD，不能當位置訊息解
        pairing.decrypt(KEY, payload.decode())
    assert h.sig.stats["answers"] == 1


def test_signaler_replay_dropped_silently():
    h = Harness()
    m = offer()
    h.send(m)
    h.wait(1)
    h.send(m)                                # 同一個 id 重送 (重放)
    h.send(dict(m))
    time.sleep(0.05)
    assert len(h.replies) == 1 and len(h.calls) == 1
    assert h.sig.stats["dropped"] == 2


def test_signaler_replay_expires():
    now = [1000.0]
    h = Harness(mono=lambda: now[0])
    m = offer()
    h.send(m)
    h.wait(1)
    now[0] += mqtt.REPLAY_TTL + 1
    h.send(dict(m, ts=int(time.time())))
    h.wait(2)
    assert len(h.calls) == 2


@pytest.mark.parametrize("skew", [-61, 61, 3600])
def test_signaler_stale(skew):
    h = Harness()
    m = offer(ts=int(time.time()) + skew)
    h.send(m)
    assert h.wait(1)[0] == {"t": "error", "id": m["id"], "error": "stale"}
    assert h.calls == []


def test_signaler_stale_bad_type():
    h = Harness()
    for ts in ("123", True, None):
        m = offer(ts=ts)
        h.send(m)
    assert [r["error"] for r in h.wait(3)] == ["stale"] * 3


def test_signaler_rate_limit():
    now = [500.0]
    h = Harness(mono=lambda: now[0])
    for _ in range(mqtt.RATE_N + 2):
        h.send(offer())
    rs = h.wait(mqtt.RATE_N + 2)
    assert [r["t"] for r in rs] == ["answer"] * mqtt.RATE_N + ["error"] * 2
    assert rs[-1]["error"] == "busy"
    # 其他 cid 不受影響
    h.listen("d" * 16)
    h.send(offer(cid="d" * 16))
    assert h.wait(mqtt.RATE_N + 3)[-1]["t"] == "answer"
    # 10 秒後恢復
    now[0] += mqtt.RATE_WINDOW + 0.1
    h.send(offer())
    assert h.wait(mqtt.RATE_N + 4)[-1]["t"] == "answer"


def test_signaler_bad_messages():
    h = Harness()
    h.send(b"not base64 !!!")
    h.send(offer(), key=b"\x00" * 32)                       # 金鑰錯
    h.send(offer(), enc=pairing.encrypt)                    # 位置訊息的 AAD
    h.send(offer(cid="C" * 16))                             # cid 大寫 → 不知道回哪
    h.send(offer(cid="c" * 15))
    h.send(b"x" * (mqtt.MAX_SIG + 1))
    time.sleep(0.05)
    assert h.replies == [] and h.calls == []
    assert h.sig.stats["dropped"] == 6
    # cid 正確但其他欄位錯：回 "bad"
    h.send(offer(id="XYZ"))
    h.send(offer(t="answer"))
    h.send(offer(sdp=""))
    h.send(offer(sdp=123))
    h.send(offer(sdp="x" * (mqtt.MAX_SDP + 1)))
    rs = h.wait(5)
    assert [r["error"] for r in rs] == ["bad"] * 5
    assert rs[0]["id"] == "XYZ"
    assert h.calls == []


def test_signaler_device_truncated_and_non_string():
    h = Harness()
    h.send(offer(device="x" * 100))
    h.send(offer(device=123))
    h.wait(2)
    assert h.calls[0][1] == "x" * 64 and h.calls[1][1] == ""


def test_signaler_submit_errors():
    class Rejected(Exception):
        def __init__(self, code):
            super().__init__(code)
            self.code = code

    mode = {"v": None}

    def submit(sdp, device, cid):
        if mode["v"] == "none":
            return None
        if mode["v"] == "raise":
            raise RuntimeError("boom")
        f = concurrent.futures.Future()
        if mode["v"] == "bad_result":
            f.set_result(None)
        else:
            f.set_exception(mode["v"])
        return f

    h = Harness(submit=submit)
    expect = []
    for v, code in ((Rejected("too_many"), "too_many"), (Rejected("bad"), "bad"), (Rejected("busy"), "busy"),
                    (RuntimeError("x"), "busy"), (Rejected("weird"), "busy"), ("none", "busy"),
                    ("raise", "busy"), ("bad_result", "busy"),
                    (concurrent.futures.CancelledError(), "busy")):
        mode["v"] = v
        h.send(offer())
        expect.append(code)
    assert [r["error"] for r in h.wait(len(expect))] == expect


def test_signaler_async_future_answer():
    """submit 回傳的 Future 晚一點才完成 (模擬 ICE 收集)：MQTT 執行緒不能被卡住。"""
    pending = []

    def submit(sdp, device, cid):
        f = concurrent.futures.Future()
        pending.append(f)
        return f

    h = Harness(submit=submit)
    m1, m2 = offer(), offer()
    h.send(m1)
    h.send(m2)                       # 第一個還沒回，第二個照樣受理
    assert len(pending) == 2 and h.replies == []
    pending[1].set_result({"sdp": "a2", "type": "answer", "session": "S2"})
    pending[0].set_result({"sdp": "a1", "type": "answer", "session": "S1"})
    rs = h.wait(2)
    assert [(r["id"], r["sdp"]) for r in rs] == [(m2["id"], "a2"), (m1["id"], "a1")]


def test_signaler_disabled_replies_busy():
    h = Harness()
    h.sig.enabled = False
    h.send(offer())
    assert h.wait(1)[0]["error"] == "busy" and h.calls == []


def test_signaler_set_code_switches_topic():
    h = Harness()
    new = "ZZZZ-ZZZZ-ZZZZ-ZZZZ"
    topic2, key2 = pairing.derive(new)
    h.sig.set_code(new)
    base2 = pairing.mqtt_base(topic2)
    assert BASE + "/sig/h" not in h.host.subs and base2 + "/sig/h" in h.host.subs
    h.send(offer())                  # 舊頻道：沒人聽
    time.sleep(0.05)
    assert h.replies == []
    got = []
    h.app.subscribe(base2 + "/sig/c/" + "c" * 16, lambda t, p: got.append(pairing.sig_decrypt(key2, p.decode())))
    h.app.publish(base2 + "/sig/h", pairing.sig_encrypt(key2, offer()))
    assert got and got[0]["t"] == "answer"
    h.sig.set_code(new)              # 同一個碼：不重複訂閱
    h.sig.stop()
    assert base2 + "/sig/h" not in h.host.subs


def test_signaler_reply_when_disconnected_is_dropped():
    h = Harness()
    h.host.fail_publish = True
    h.send(offer())
    time.sleep(0.05)
    assert h.replies == []


# ---------------------------------------------------------------- Signaler + 真的 Server (假 WebRTC)

async def _wait_for(pred, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError("逾時")
        await asyncio.sleep(0.01)


async def test_signaler_end_to_end_with_server(env, make_client, monkeypatch):
    from pocketdesk import server as srv
    from conftest import FakeChannel
    await make_client(local=False)               # 啟動 server (sweeper 等)
    loop = asyncio.get_running_loop()
    code = env.store.settings.pair_code
    topic, key = pairing.derive(code)
    base = pairing.mqtt_base(topic)

    def submit(sdp, device, cid):
        return asyncio.run_coroutine_threadsafe(
            env.server.handle_offer(sdp, device, ip="mqtt", via="mqtt", cid=cid), loop)

    broker = FakeBroker()
    host_link, app_link = FakeLink(broker), FakeLink(broker)
    sig = mqtt.Signaler(host_link, submit)
    await asyncio.to_thread(sig.set_code, code)
    cid = secrets.token_hex(8)
    replies = []
    app_link.subscribe(base + "/sig/c/" + cid, lambda t, p: replies.append(pairing.sig_decrypt(key, p.decode())))

    def send(**kw):
        m = {"t": "offer", "id": secrets.token_hex(8), "cid": cid, "ts": int(time.time()),
             "sdp": "v=0", "device": "Pixel‮ 8"}
        m.update(kw)
        # 模擬 paho 網路執行緒收到訊息
        threading.Thread(target=app_link.publish, args=(base + "/sig/h", pairing.sig_encrypt(key, m))).start()
        return m

    m = send()
    await _wait_for(lambda: len(replies) == 1)
    r = replies[0]
    assert r["t"] == "answer" and r["id"] == m["id"] and r["sdp"] == "answer-sdp" and r["type"] == "answer"
    sess = env.server.sessions[r["session"]]
    assert (sess.kind, sess.via, sess.ip, sess.cid, sess.device) == ("webrtc", "mqtt", "mqtt", cid, "Pixel 8")
    assert srv.VIA_LABELS["mqtt"] == "MQTT"

    # 資料通道照常運作 (RPC / 輸入)
    pc = env.pcs[-1]
    ch = FakeChannel()
    await pc.emit("datachannel", ch)
    await ch.emit("message", json.dumps({"t": "rpc", "id": 1, "m": "config"}))
    await _wait_for(lambda: any('"rpc"' in x for x in ch.sent))

    # 不合法的 SDP (假 answer 丟 ValueError) → "bad"
    send(sdp="bad sdp")
    await _wait_for(lambda: len(replies) == 2)
    assert replies[1]["error"] == "bad"

    # 名額滿 → "too_many"
    monkeypatch.setattr(srv, "MAX_WEBRTC", 1)
    send()
    await _wait_for(lambda: len(replies) == 3)
    assert replies[2]["error"] == "too_many"
    monkeypatch.setattr(srv, "MAX_WEBRTC", 8)

    # 被踢：同一個 cid 不能再用 MQTT 連回來
    await env.server.kick(r["session"])
    assert ch.sent[-1] == json.dumps({"t": "kicked"})
    send()
    await _wait_for(lambda: len(replies) == 4)
    assert replies[3]["error"] == "busy"
    assert env.server._pending_offers == 0
