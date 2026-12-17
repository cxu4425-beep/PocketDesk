"""phone_relay.py：假手機 / 觀看端 WebSocket 往返、關鍵影格等待、viewers 計數 (SPEC §7、§11)。"""
import asyncio
import json
import struct

import pytest_asyncio
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from pocketdesk.phone_relay import PhoneRelay, clean_control, clean_info


def frame(key: bool, n: int = 0) -> bytes:
    return bytes([1 if key else 0]) + struct.pack(">Q", n) + b"\x00\x00\x00\x01" + bytes([n % 256]) * 4


class Ctx:
    def __init__(self, relay, client, changes):
        self.relay = relay
        self.client = client
        self.changes = changes

    async def phone(self, via="區網"):
        ws = await self.client.ws_connect("/phone", params={"via": via})
        assert await ws.receive_json(timeout=2) == {"t": "via", "via": via}
        assert (await ws.receive_json(timeout=2))["t"] == "viewers"
        return ws

    async def viewer(self):
        ws = await self.client.ws_connect("/viewer")
        msg = await ws.receive_json(timeout=2)
        assert msg["t"] == "phone"
        return ws


@pytest_asyncio.fixture
async def ctx():
    changes = []
    relay = PhoneRelay(on_change=changes.append, queue_max=3)

    async def phone(request):
        ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024)
        await ws.prepare(request)
        await relay.handle_phone(ws, request.query.get("via", "區網"))
        return ws

    async def viewer(request):
        ws = web.WebSocketResponse(max_msg_size=64 * 1024)
        await ws.prepare(request)
        await relay.handle_viewer(ws)
        return ws

    app = web.Application()
    app.router.add_get("/phone", phone)
    app.router.add_get("/viewer", viewer)
    client = TestClient(TestServer(app))
    await client.start_server()
    yield Ctx(relay, client, changes)
    await relay.close_all()
    await client.close()


async def until(cond, timeout=2.0):
    for _ in range(int(timeout / 0.02)):
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("條件逾時")


async def recv_text(ws, timeout=2.0):
    msg = await ws.receive(timeout=timeout)
    assert msg.type == WSMsgType.TEXT, msg
    return json.loads(msg.data)


async def test_phone_online_and_viewer_counts(ctx):
    phone = await ctx.phone()
    assert ctx.relay.info == {"online": True, "via": "區網"}
    assert ctx.changes[-1]["online"] is True
    viewer = await ctx.viewer()
    assert ctx.relay.viewer_count == 1
    # 手機收到觀看人數 + 要求關鍵影格
    assert await recv_text(phone) == {"t": "viewers", "n": 1}
    assert await recv_text(phone) == {"t": "key"}
    await viewer.close()
    assert await recv_text(phone) == {"t": "viewers", "n": 0}
    assert ctx.relay.viewer_count == 0
    await phone.close()


async def test_viewer_waits_for_keyframe(ctx):
    phone = await ctx.phone()
    viewer = await ctx.viewer()
    await recv_text(phone)
    await recv_text(phone)
    await phone.send_bytes(frame(False, 1))      # 非關鍵影格：新觀看端不該收到
    await phone.send_bytes(b"\x01short")         # 太短：丟掉
    await phone.send_bytes(frame(True, 2))
    await phone.send_bytes(frame(False, 3))
    m1 = await viewer.receive(timeout=2)
    m2 = await viewer.receive(timeout=2)
    assert m1.type == WSMsgType.BINARY and m1.data == frame(True, 2)
    assert m2.data == frame(False, 3)
    await phone.close()
    await viewer.close()


async def test_info_sanitized_and_broadcast(ctx):
    phone = await ctx.phone()
    viewer = await ctx.viewer()
    await phone.send_str(json.dumps({"t": "info", "name": "N" * 200, "w": 1080, "h": "big", "vw": True,
                                     "vh": 2400, "control": "yes", "evil": "<script>"}))
    msg = await recv_text(viewer)
    assert msg == {"t": "phone", "online": True, "via": "區網", "name": "N" * 64, "w": 1080, "vh": 2400}
    await phone.send_str("not json")
    await phone.send_str(json.dumps([1, 2]))
    await phone.send_str(json.dumps({"t": "info", "control": True}))
    msg = await recv_text(viewer)
    assert msg["control"] is True
    assert ctx.changes[-1]["control"] is True
    await phone.close()
    await viewer.close()


async def test_control_forwarding_whitelist(ctx):
    phone = await ctx.phone()
    viewer = await ctx.viewer()
    await recv_text(phone)
    await recv_text(phone)
    sent = [
        {"t": "evil", "cmd": "rm"},                                       # 擋
        {"t": "gesture", "pts": [[0.1, 0.2, 0], [0.3, 0.4, 120]]},
        {"t": "global", "action": "shutdown"},                           # 擋
        {"t": "global", "action": "home"},
        {"t": "gesture", "pts": [["x", 1, 2]]},                          # 擋
        {"t": "scroll", "x": 0.5, "y": 0.5, "dy": -1},
        {"t": "text", "text": "中文" * 400},
        {"t": "keypress", "k": "Delete"},                                # 擋
        {"t": "keypress", "k": "Enter"},
        {"t": "viewers", "n": 99},                                       # 擋 (觀看端不能偽造)
        {"t": "key"},
    ]
    for m in sent:
        await viewer.send_str(json.dumps(m))
    got = [await recv_text(phone) for _ in range(6)]
    assert got[0] == {"t": "gesture", "pts": [[0.1, 0.2, 0.0], [0.3, 0.4, 120.0]]}
    assert got[1] == {"t": "global", "action": "home"}
    assert got[2] == {"t": "scroll", "x": 0.5, "y": 0.5, "dy": -1}
    assert got[3]["t"] == "text" and len(got[3]["text"]) == 500
    assert got[4] == {"t": "keypress", "k": "Enter"}
    assert got[5] == {"t": "key"}
    await phone.close()
    await viewer.close()


async def test_phone_disconnect(ctx):
    phone = await ctx.phone()
    viewer = await ctx.viewer()
    await phone.close()
    assert await recv_text(viewer) == {"t": "phone", "online": False}
    await until(lambda: ctx.relay.info == {"online": False})
    assert ctx.changes[-1] == {"online": False}
    await viewer.close()


async def test_new_phone_replaces_old(ctx):
    old = await ctx.phone("區網")
    new = await ctx.phone("外網 (Cloudflare 通道)")
    msg = await old.receive(timeout=2)
    assert msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED)
    await asyncio.sleep(0.1)
    # 舊手機結束不應把狀態改成離線
    assert ctx.relay.info == {"online": True, "via": "外網 (Cloudflare 通道)"}
    await new.close()
    await until(lambda: not ctx.relay.info["online"])


async def test_queue_overflow_requests_keyframe():
    sent = []

    class FakeWS:
        closed = False

        async def send_str(self, s):
            sent.append(json.loads(s))

    relay = PhoneRelay(queue_max=2)
    relay._phone = FakeWS()
    from pocketdesk.phone_relay import _Viewer
    v = _Viewer(2)
    relay._viewers[object()] = v
    relay._relay_frame(frame(True, 1))
    relay._relay_frame(frame(False, 2))
    assert v.q.qsize() == 2 and not v.need_key
    relay._relay_frame(frame(False, 3))           # 滿了 → 清空並等關鍵影格
    assert v.q.qsize() == 0 and v.need_key
    relay._relay_frame(frame(False, 4))
    assert v.q.qsize() == 0
    await asyncio.sleep(0.01)
    assert {"t": "key"} in sent
    relay._relay_frame(frame(True, 5))
    assert v.q.qsize() == 1


async def test_close_phone_and_close_all(ctx):
    phone = await ctx.phone()
    viewer = await ctx.viewer()
    await ctx.relay.close_phone()
    msg = await phone.receive(timeout=2)
    while msg.type == WSMsgType.TEXT:            # 先收完排隊中的 viewers / key
        msg = await phone.receive(timeout=2)
    assert msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED)
    await until(lambda: not ctx.relay.info["online"])
    assert ctx.relay.viewer_count == 1               # 觀看端保留
    await ctx.relay.close_all()
    await until(lambda: ctx.relay.viewer_count == 0)
    await viewer.close()


def test_clean_helpers():
    assert clean_info({"name": 5, "w": -1, "h": 10**9, "control": 1}) == {}
    assert clean_control({"t": "gesture", "pts": []}) is None
    assert clean_control({"t": "gesture", "pts": [[0, float("nan"), 0]]}) is None
    assert clean_control({"t": "gesture", "pts": [[True, 0, 0]]}) is None
    big = clean_control({"t": "gesture", "pts": [[0.5, 0.5, i] for i in range(1000)]})
    assert len(big["pts"]) == 400 and big["pts"][-1][2] == 999
    assert clean_control({"t": "scroll", "x": 0.1, "y": 0.2, "dy": 1e9}) == {"t": "scroll", "x": 0.1, "y": 0.2, "dy": 10}
    assert clean_control({"t": "text", "text": ""}) is None
    assert clean_control({"t": "text", "text": ["a"]}) is None
    assert clean_control({"t": "global"}) is None
    assert clean_control({"t": "key", "extra": 1}) == {"t": "key"}


async def test_backlog_drop_rate_limits_key_requests(monkeypatch):
    """v2.3：積壓時丟非關鍵影格；要求關鍵影格限流 (KEY_GAP 內最多一次)；關鍵影格清掉舊積壓。"""
    from pocketdesk import phone_relay
    from pocketdesk.phone_relay import _Viewer
    sent = []

    class FakeWS:
        closed = False

        async def send_str(self, s):
            sent.append(json.loads(s))

    now = [100.0]
    monkeypatch.setattr(phone_relay, "_now", lambda: now[0])
    relay = PhoneRelay(queue_max=phone_relay.QUEUE_MAX)
    assert relay.queue_max == 5
    relay._phone = FakeWS()
    v1, v2 = _Viewer(5), _Viewer(5)
    relay._viewers[object()] = v1
    relay._viewers[object()] = v2
    relay._relay_frame(frame(True, 0))
    for i in range(1, 5):
        relay._relay_frame(frame(False, i))
    assert v1.q.qsize() == v2.q.qsize() == 5
    relay._relay_frame(frame(False, 5))           # 兩個觀看端都滿 → 只送一次 key
    await asyncio.sleep(0.01)
    assert sent.count({"t": "key"}) == 1 and v1.need_key and v2.need_key
    assert relay.dropped == 12
    now[0] += 0.1                                  # 0.3 秒內再積壓也不重送
    v1.need_key = v2.need_key = False
    for i in range(6, 12):
        relay._relay_frame(frame(False, i))
    await asyncio.sleep(0.01)
    assert sent.count({"t": "key"}) == 1
    now[0] += phone_relay.KEY_GAP                  # 過了限流間隔才再要求
    v1.need_key = False
    for i in range(12, 18):
        relay._relay_frame(frame(False, i))
    await asyncio.sleep(0.01)
    assert sent.count({"t": "key"}) == 2
    # 關鍵影格：清掉舊積壓，從最新開始
    relay._relay_frame(frame(False, 18))
    relay._relay_frame(frame(True, 19))
    assert v1.q.qsize() == v2.q.qsize() == 1 and not v1.need_key and not v2.need_key
    assert v1.q.get_nowait()[0] & 1
    # 關鍵影格到了 (要求已滿足)：緊接著再積壓也要立刻要求，不被 KEY_GAP 擋住而凍結到 KEY_RETRY
    before = sent.count({"t": "key"})
    for i in range(20, 26):
        relay._relay_frame(frame(False, i))
    await asyncio.sleep(0.01)
    assert v1.need_key and sent.count({"t": "key"}) == before + 1


async def test_wait_sent_drains_write_buffer():
    """v2.3：每格等觀看端寫入緩衝清空才送下一格 (積壓留在會丟格的佇列，不藏在 asyncio 緩衝)。"""
    from types import SimpleNamespace

    from pocketdesk.phone_relay import _wait_sent
    sizes = [5000, 1200, 0]

    class Tr:
        def get_write_buffer_size(self):
            return sizes.pop(0) if sizes else 0

    ws = SimpleNamespace(closed=False, _writer=SimpleNamespace(transport=Tr()))
    await asyncio.wait_for(_wait_sent(ws), 1)
    assert sizes == []
    await asyncio.wait_for(_wait_sent(SimpleNamespace(closed=False)), 1)           # 沒有 writer：直接返回
    sizes[:] = [10**6] * 1000
    closed = SimpleNamespace(closed=True, _writer=SimpleNamespace(transport=Tr()))
    await asyncio.wait_for(_wait_sent(closed), 1)                                  # 已關閉：不等


# ---------------------------------------------------------------- v2.4 聲音

def audio_pkt(n: int) -> bytes:
    return bytes([2]) + struct.pack(">Q", n) + bytes([n % 256]) * 30


async def next_where(ws, pred, timeout=2.0):
    """跳過不符合的訊息，回傳第一個 pred(msg) 為真的 WSMessage。"""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while True:
        msg = await ws.receive(timeout=max(0.05, end - loop.time()))
        if pred(msg):
            return msg


def is_audio_cmd(on):
    return lambda m: m.type == WSMsgType.TEXT and json.loads(m.data) == {"t": "audio", "on": on}


async def test_audio_only_to_viewers_who_asked(ctx):
    phone = await ctx.phone()
    v1, v2 = await ctx.viewer(), await ctx.viewer()
    await phone.send_bytes(audio_pkt(1))                  # 沒人開喇叭：誰都不給 (舊觀看頁會把它當畫面解)
    await v1.send_str(json.dumps({"t": "audio", "on": True}))
    await next_where(phone, is_audio_cmd(True))           # 彙總後告訴手機開始擷取
    await phone.send_bytes(audio_pkt(2))
    msg = await next_where(v1, lambda m: m.type == WSMsgType.BINARY)
    assert msg.data == audio_pkt(2)
    await phone.send_bytes(frame(True, 3))                # 視訊照常
    msg = await next_where(v2, lambda m: m.type == WSMsgType.BINARY)
    assert msg.data == frame(True, 3)                     # v2 沒收到聲音封包
    await v2.send_str(json.dumps({"t": "audio", "on": True}))
    await v1.send_str(json.dumps({"t": "audio", "on": False}))
    await v2.send_str(json.dumps({"t": "audio", "on": False}))
    await next_where(phone, is_audio_cmd(False))          # 最後一個關掉才叫手機停
    await v1.close()
    await v2.close()
    await phone.close()


async def test_audio_does_not_touch_video_drop_logic(ctx):
    phone = await ctx.phone()
    v = await ctx.viewer()
    await v.send_str(json.dumps({"t": "audio", "on": True}))
    await next_where(phone, is_audio_cmd(True))
    for i in range(20):                                   # 一大堆聲音封包：不觸發丟格 / 關鍵格要求
        await phone.send_bytes(audio_pkt(i))
    got = 0
    while got < 5:
        msg = await next_where(v, lambda m: m.type == WSMsgType.BINARY)
        assert msg.data[0] == 2
        got += 1
    assert ctx.relay.dropped == 0
    await v.close()
    await phone.close()


async def test_new_phone_told_audio_on(ctx):
    v = await ctx.viewer()
    await v.send_str(json.dumps({"t": "audio", "on": True}))
    await until(lambda: any(x.audio for x in ctx.relay._viewers.values()))
    phone = await ctx.phone()                             # 觀看端早就開著喇叭：手機一連上就要開
    await next_where(phone, is_audio_cmd(True))
    await v.close()
    await phone.close()


def test_clean_info_audio_fields():
    out = clean_info({"audio": "ok", "acodec": "aac", "acfg": "EhA="})
    assert out == {"audio": "ok", "acodec": "aac", "acfg": "EhA="}
    assert clean_info({"audio": "hack", "acodec": "mp3", "acfg": "<script>"}) == {}
