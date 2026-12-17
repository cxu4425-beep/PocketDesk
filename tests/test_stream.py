"""/api/stream/ws (PROTOCOL §9)：驗證、sid、kick、唯讀、事件轉送、關鍵格要求、背壓跳格、上限、AIMD 調速。
用 numpy 小畫面 + 真的 libx264 (不用硬體、不連網、不注入輸入)。"""
import asyncio
import json
import struct
import time

import aiohttp
import numpy as np
import pytest

from pocketdesk import h264, server as srv

SID = "stream-abcdefgh"
SID2 = "stream-ijklmnop"


class NpGrabber:
    """產生真的 BGR 畫面 (160x96)；push() 模擬擷取執行緒出新畫面。"""

    def __init__(self):
        self.frame = None
        self.frame_id = 0
        self.on_new_frame = None
        self.demands = 0

    def push(self):
        img = np.zeros((96, 160, 3), np.uint8)
        img[:, :, 1] = (np.arange(160)[None, :] + self.frame_id * 9) % 256
        self.frame = img
        self.frame_id += 1
        if self.on_new_frame:
            self.on_new_frame()

    def demand(self):
        self.demands += 1


@pytest.fixture
def g(env, monkeypatch):
    monkeypatch.setattr(h264, "_enc_name", "libx264")
    grabber = NpGrabber()
    env.server.grabber = grabber
    grabber.on_new_frame = env.server.notify_frame
    return grabber


def _url(env, sid=SID, key=None):
    return f"/api/stream/ws?key={key or env.key}&sid={sid}"


async def _recv_frame(ws, timeout=5.0):
    """跳過文字訊息，回傳 (flags, pts, annexb)。"""
    end = time.monotonic() + timeout
    while True:
        msg = await ws.receive(timeout=max(0.05, end - time.monotonic()))
        if msg.type == aiohttp.WSMsgType.BINARY:
            flags, pts = struct.unpack(">BQ", msg.data[:9])
            return flags, pts, msg.data[9:]
        if msg.type != aiohttp.WSMsgType.TEXT:
            raise AssertionError(f"unexpected {msg.type}")


async def _recv_json(ws, t, timeout=5.0):
    """收到指定 t 的文字訊息為止 (跳過影格與其他訊息)。"""
    end = time.monotonic() + timeout
    while True:
        msg = await ws.receive(timeout=max(0.05, end - time.monotonic()))
        if msg.type == aiohttp.WSMsgType.TEXT:
            obj = json.loads(msg.data)
            if isinstance(obj, dict) and obj.get("t") == t:
                return obj
        elif msg.type != aiohttp.WSMsgType.BINARY:
            raise AssertionError(f"unexpected {msg.type}")


async def _closed(ws, timeout=5.0):
    """收到關閉為止 (跳過其他訊息)。"""
    end = time.monotonic() + timeout
    while True:
        msg = await ws.receive(timeout=max(0.05, end - time.monotonic()))
        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
            return


async def _pusher(g, n=1000, fps=30):
    for _ in range(n):
        g.push()
        await asyncio.sleep(1 / fps)


async def _until(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timeout")
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------- 驗證 / sid / 上限


async def test_auth_origin_sid(make_client, env, g):
    c = await make_client(local=False)
    for url, status in ((_url(env, key="bad"), 401), (_url(env, sid="short"), 400),
                        (_url(env, sid="bad sid!!"), 400), (f"/api/stream/ws?key={env.key}", 400)):
        with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
            await c.ws_connect(url)
        assert ei.value.status == status, url
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await c.ws_connect(_url(env), headers={"Origin": "http://evil.example"})
    assert ei.value.status == 403
    r = await c.get(f"/api/stream/ws?sid={SID}", headers=env.h())      # 不是 WebSocket
    assert r.status == 400
    r = await c.get("/api/stream/ws?sid=x", headers=env.h())
    assert r.status == 400 and await r.json() == {"error": "session"}
    assert not env.server.sessions


async def test_registered_on_all_listeners(make_client, env, g):
    for kw in ({"local": True}, {"local": False, "via": "lan"}, {"local": False, "via": "tunnel"}):
        c = await make_client(**kw)
        ws = await c.ws_connect(_url(env), headers={"Origin": f"http://{c.host}:{c.port}"})
        assert json.loads((await ws.receive(timeout=5)).data)["t"] == "enc"
        await ws.close()
        await _until(lambda: SID not in env.server.sessions)


async def test_stream_frames_and_session(make_client, env, g):
    c = await make_client(local=False, via="tunnel")
    g.push()
    ws = await c.ws_connect(_url(env))
    first = await ws.receive(timeout=5)
    assert first.type == aiohttp.WSMsgType.TEXT
    assert json.loads(first.data) == {"t": "enc", "name": "libx264"}     # 第一則：編碼器
    sess = env.server.sessions[SID]
    assert sess.kind == "stream" and sess.via == "tunnel" and sess.stream is not None
    flags, pts0, data = await _recv_frame(ws)
    assert flags & 1 and {7, 8, 5} <= set(h264.nal_types(data))         # 第一格關鍵格 + SPS/PPS
    task = asyncio.ensure_future(_pusher(g))
    try:
        flags, pts1, data = await _recv_frame(ws)
        assert not flags & 1 and pts1 > pts0 and 7 not in h264.nal_types(data)
        await ws.send_str(json.dumps({"t": "key"}))                      # 要求關鍵格
        for _ in range(30):
            flags, _, data = await _recv_frame(ws)
            if flags & 1:
                break
        assert flags & 1 and 7 in h264.nal_types(data)
    finally:
        task.cancel()
    assert env.session_updates[-1][0]["kind"] == "stream"
    await ws.close()
    await _until(lambda: SID not in env.server.sessions)
    assert SID in env.controller.release_owners or None in env.controller.release_owners


async def test_events_ping_info_why(make_client, env, g):
    c = await make_client(local=False)
    ws = await c.ws_connect(_url(env))
    await ws.send_str(json.dumps([{"t": "ping", "ts": 123}, {"t": "rel", "dx": 3, "dy": 1}]))
    assert await _recv_json(ws, "pong") == {"t": "pong", "ts": 123}
    await _until(lambda: env.controller.events)
    assert env.controller.events == [{"t": "rel", "dx": 3, "dy": 1}] and env.controller.owners == [SID]
    await ws.send_str(json.dumps({"t": "info", "mode": "通道串流 (H.264)", "device": "Pixel‮ 8",
                                  "why": "ice_timeout\n"}))
    await ws.send_str(json.dumps({"t": "ping", "ts": 1}))
    await _recv_json(ws, "pong")
    sess = env.server.sessions[SID]
    assert (sess.route, sess.device, sess.note) == ("通道串流 (H.264)", "Pixel 8", "ice_timeout")
    d = sess.to_dict()
    assert d["note"] == "ice_timeout" and d["kind"] == "stream"
    assert env.events == [("裝置已連線", "Pixel 8（127.0.0.1）")]       # info 到了就通知
    st = sess.stream
    await ws.send_str(json.dumps({"t": "stats", "q": 2, "fps": 29.5}))
    await ws.send_str("not json")                                        # 忽略
    await ws.send_bytes(b"\x00\x01")                                     # 忽略
    await ws.send_str(json.dumps({"t": "stats", "q": True, "fps": "x"}))  # 型別不對：忽略
    await ws.send_str("[" * 60000)                                       # 巢狀太深 (RecursionError)：忽略
    await ws.send_str(json.dumps({"t": "ping", "ts": 2}))
    await _recv_json(ws, "pong")
    assert st.stats[1:] == (2.0, 29.5)
    await ws.close()


async def test_view_only(make_client, env, g):
    env.store.update(allow_control=False)
    c = await make_client(local=False)
    ws = await c.ws_connect(_url(env))
    await ws.send_str(json.dumps([{"t": "click"}, {"t": "ping", "ts": 7}]))
    assert (await _recv_json(ws, "pong"))["ts"] == 7                    # ping 照常
    assert env.controller.events == []                                    # 控制類事件忽略
    await ws.close()


async def test_kick(make_client, env, g):
    c = await make_client(local=True)
    ws = await c.ws_connect(_url(env))
    await _until(lambda: SID in env.server.sessions)
    r = await c.post("/api/admin/kick", json={"id": SID}, headers=env.h())
    assert r.status == 204
    assert await _recv_json(ws, "kicked") == {"t": "kicked"}
    await _closed(ws)
    assert SID not in env.server.sessions
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:            # 被踢的 sid 不能再連
        await c.ws_connect(_url(env))
    assert ei.value.status == 403
    r = await c.post("/api/input", json=[{"t": "click"}], headers=env.h(**{"X-PD-Session": SID}))
    assert r.status == 403


async def test_kick_all(make_client, env, g):
    c = await make_client(local=True)
    ws1 = await c.ws_connect(_url(env))
    ws2 = await c.ws_connect(_url(env, sid=SID2))
    await _until(lambda: len(env.server.sessions) == 2)
    await env.server.kick(None)
    for ws in (ws1, ws2):
        assert await _recv_json(ws, "kicked") == {"t": "kicked"}
    assert not env.server.sessions


async def test_cap_and_same_sid_replaces(make_client, env, g, monkeypatch):
    monkeypatch.setattr(srv, "MAX_STREAM", 1)
    c = await make_client(local=False)
    ws1 = await c.ws_connect(_url(env))
    await _until(lambda: SID in env.server.sessions)
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await c.ws_connect(_url(env, sid=SID2))
    assert ei.value.status == 503
    first = env.server.sessions[SID]
    ws1b = await c.ws_connect(_url(env))                                 # 同一個 sid 重連：取代舊的
    await _until(lambda: env.server.sessions.get(SID) not in (None, first))
    await _closed(ws1)
    assert len(env.server.sessions) == 1
    await ws1b.close()


async def test_fallback_session_upgraded_to_stream(make_client, env, g):
    c = await make_client(local=False)
    await c.post("/api/input", json=[{"t": "info", "mode": "通道備援"}], headers=env.h(**{"X-PD-Session": SID}))
    assert env.server.sessions[SID].kind == "fallback"
    ws = await c.ws_connect(_url(env))
    await _until(lambda: env.server.sessions.get(SID) is not None and env.server.sessions[SID].kind == "stream")
    # 串流 session 的 HTTP 輸入 (X-PD-Session) 不會再變回 fallback
    r = await c.post("/api/input", json=[{"t": "ping", "ts": 1}], headers=env.h(**{"X-PD-Session": SID}))
    assert r.status == 204 and env.server.sessions[SID].kind == "stream"
    await ws.close()


async def test_backpressure_skips_frames(make_client, env, g, monkeypatch):
    full = [True]
    monkeypatch.setattr(srv._Stream, "buffered", lambda self: srv.STREAM_BUF_SKIP + 1 if full[0] else 0)
    c = await make_client(local=False)
    ws = await c.ws_connect(_url(env))
    await ws.receive(timeout=5)                                          # enc
    task = asyncio.ensure_future(_pusher(g))
    try:
        await _until(lambda: SID in env.server.sessions and env.server.sessions[SID].stream.skipped > 3)
        st = env.server.sessions[SID].stream
        assert st.frames == 0                                            # 緩衝滿：一格都不編
        full[0] = False
        flags, _, _ = await _recv_frame(ws)
        assert flags & 1                                                 # 解除後送的是最新畫面 (關鍵格)
        assert st.frames >= 1
    finally:
        task.cancel()
    await ws.close()


async def test_static_screen_stops_after_refine(make_client, env, g, monkeypatch):
    monkeypatch.setattr(srv, "STREAM_REFINE_S", 0.3)
    c = await make_client(local=False)
    g.push()
    ws = await c.ws_connect(_url(env))
    await _recv_frame(ws)
    await asyncio.sleep(0.8)
    st = env.server.sessions[SID].stream
    n = st.frames
    assert 1 < n <= 1 + 0.3 * 30                                         # 補畫質的重複格 (放慢送)
    await asyncio.sleep(0.4)
    assert st.frames == n                                                # 之後畫面沒變就不送
    g.push()
    await _until(lambda: st.frames > n)                                  # 有新畫面馬上送
    await ws.close()


async def test_sweep_removes_closed_stream(make_client, env, g):
    c = await make_client(local=False)
    ws = await c.ws_connect(_url(env))
    await _until(lambda: SID in env.server.sessions)
    st = env.server.sessions[SID].stream

    class Closed:
        closed = True
    st.ws = Closed()
    await env.server._sweep()
    assert SID not in env.server.sessions
    await ws.close()


# ---------------------------------------------------------------- AIMD (直接測 _Stream)


class FakeWS:
    def __init__(self):
        self.closed = False
        self.sent = []

    async def send_str(self, s):
        self.sent.append(json.loads(s))

    async def close(self, **kw):
        self.closed = True


def _stream(env, quality="balanced"):
    env.store.update(quality=quality)
    sess = srv.Session(id=SID, kind="stream")
    st = srv._Stream(env.server, sess, FakeWS(), None)
    st._apply_preset(env.store.settings)
    return st


async def test_aimd_decrease_floor_and_key(env):
    st = _stream(env)
    assert st.bitrate == 6_000_000 and st.max_bitrate == 10_000_000
    big = srv.STREAM_BUF_SKIP
    t = 100.0
    st.adapt(t, big)                                  # 剛偏高：還不算 (可能只是一個關鍵格)
    assert st.bitrate == 6_000_000
    st.adapt(t + 0.15, big)
    assert st.bitrate == 4_500_000                    # ×0.75
    st.adapt(t + 0.5, big)
    assert st.bitrate == 4_500_000                    # 一秒內最多降一次
    for i in range(2, 20):
        st.adapt(t + 0.15 + i * 1.0, big)
    assert st.bitrate == srv.STREAM_MIN_BITRATE       # 下限 800 kbps
    st.force_key = False
    st.adapt(t + 30, 0)                               # 壅塞超過 2 秒後解除 → 強制關鍵格
    assert st.force_key
    await asyncio.sleep(0)
    assert st.ws.sent and st.ws.sent[-1] == {"t": "rate", "kbps": 800}


async def test_aimd_increase_needs_clean_and_traffic(env):
    st = _stream(env)
    st._set_bitrate(4_000_000)
    t = 1000.0
    st.adapt(t, 0)
    st.adapt(t + 5.1, 0)
    assert st.bitrate == 4_000_000                    # 沒在送 (畫面靜止) 不往上試
    st.adapt(t + 8.0, 0)
    assert st.bitrate == 4_000_000                    # 還沒滿 5 秒
    st.sent_times.extend(t + 9 + i * 0.02 for i in range(60))
    st.adapt(t + 10.3, 0)
    assert st.bitrate == 4_400_000                    # 連續順暢 5 秒 ×1.10
    st._set_bitrate(9_900_000)
    st.sent_times.extend(t + 14 + i * 0.02 for i in range(60))
    st.adapt(t + 15.5, 0)
    assert st.bitrate == 10_000_000                   # 上限 = 畫質 max_bitrate


def _stats(st, sent, fps, q=0, period=1.0):
    """模擬經過 period 秒、送出 sent 格後收到用戶端 stats。"""
    st.stats_mark = (time.monotonic() - period, st.frames)
    st.frames += sent
    st.on_stats({"t": "stats", "q": q, "fps": fps})


async def test_client_stats_backlog_and_hold(env):
    st = _stream(env, "sharp")
    _stats(st, 60, 30)                                # 送 60 格、用戶端只顯示 30：路上排了約 30 格
    assert st.stats_congested and st.backlog == pytest.approx(30, abs=1)
    assert st.holding() and st.hold_until - time.monotonic() <= srv.STREAM_HOLD_MAX
    assert st.congested(time.monotonic(), 0)
    _stats(st, 0, 30)                                 # 暫停期間用戶端消化掉
    assert st.backlog == 0 and not st.stats_congested
    st.hold_until = 0
    for _ in range(30):                               # 計數誤差 (60 vs 58) 不會累積成假的排隊
        _stats(st, 60, 58)
    assert st.backlog == 0 and not st.holding() and not st.congested(time.monotonic(), 0)
    for _ in range(2):                                # 稍微超過頻寬 (60 vs 54)：慢慢累積 → 壅塞 (降速)
        _stats(st, 60, 54)
    assert st.backlog == pytest.approx(12, abs=1) and st.stats_congested and not st.holding()
    _stats(st, 60, 54)                                # 排隊估計 > 0.25 秒 → 暫停送出
    assert st.holding()
    _stats(st, 60, 0.5)                               # fps < 1 (背景分頁)：不判斷
    assert not st.stats_congested
    _stats(st, 60, 20, period=30)                     # 太久沒回報：重新起算
    assert not st.stats_congested
    st.stats = (time.monotonic(), 5, 30)              # 用戶端解碼佇列 > 3
    assert st.congested(time.monotonic(), 0)
    st.stats = (time.monotonic() - 10, 5, 30)         # 太舊的 stats 不算
    st.high_since = None
    assert not st.congested(time.monotonic(), 0)


async def test_hold_skips_frames(make_client, env, g):
    c = await make_client(local=False)
    ws = await c.ws_connect(_url(env))
    task = asyncio.ensure_future(_pusher(g))
    try:
        await _recv_frame(ws)
        st = env.server.sessions[SID].stream
        st.hold_until = time.monotonic() + 0.5        # 估計路上排隊太多：暫停送出
        await asyncio.sleep(0.1)
        n = st.frames
        await asyncio.sleep(0.3)
        assert st.frames == n and st.skipped > 0
        await _until(lambda: st.frames > n)           # 時間到恢復
    finally:
        task.cancel()
    await ws.close()


async def test_quality_change_resets_bitrate(env):
    st = _stream(env, "balanced")
    st._set_bitrate(3_000_000)
    env.store.update(quality="smooth")
    st._apply_preset(env.store.settings)
    assert (st.bitrate, st.max_bitrate) == (2_500_000, 4_000_000)


async def test_key_request_rate_limited(env):
    st = _stream(env)
    st.force_key = False
    st.request_key()
    assert st.force_key and not st.key_pending
    st.request_key()                                  # 關鍵格還沒送出：同一格就能滿足
    assert not st.key_pending
    st.force_key = False                              # (已送出)
    st.request_key()                                  # 0.3 秒內再要：延後，不丟掉
    assert not st.force_key and st.key_pending
    now = time.monotonic()
    assert 0 < st._key_wait(now, 0.5) <= srv.STREAM_KEY_MIN
    st._promote_key(now)
    assert not st.force_key                           # 時間還沒到
    st._promote_key(st.key_at + srv.STREAM_KEY_MIN + 0.01)
    assert st.force_key and not st.key_pending


async def test_key_request_clears_backlog_and_hold(env):
    st = _stream(env)
    _stats(st, 60, 30)
    assert st.holding() and st.backlog > 0
    st.force_key = False
    st.request_key()                                  # 用戶端清空了解碼佇列：不再暫停
    assert st.force_key and st.backlog == 0 and not st.holding()


async def test_backlog_drains_after_client_drops(env):
    """用戶端自己丟掉的格 (解碼器重置) 不會再顯示：暫停一次之後估計要歸零，不能每秒都暫停、降到底。"""
    st = _stream(env, "sharp")
    _stats(st, 60, 47)                                # 解碼器重置丟了 13 格
    assert st.backlog == pytest.approx(13, abs=0.5) and st.holding()
    holds = 0
    for _ in range(5):                                # 之後用戶端顯示的格數 = 送出的格數
        st.hold_until = time.monotonic() - 0.01       # (上次暫停已結束)
        _stats(st, 40, 40)
        holds += st.holding()
    assert st.backlog == 0 and holds == 0 and not st.stats_congested


async def test_backlog_real_queue_not_double_counted(env):
    st = _stream(env, "sharp")
    _stats(st, 60, 40)                                # 路上真的排了 20 格
    assert st.holding()
    st.hold_until = time.monotonic() - 0.01
    _stats(st, 40, 60)                                # 暫停期間用戶端把排隊的顯示掉
    assert st.backlog == 0 and st.hold_drain == 0


async def test_backlog_capped_and_reset_when_idle(env):
    st = _stream(env, "sharp")
    _stats(st, 600, 30, period=5)                     # 估計值有上限
    assert st.backlog <= 30 * srv.STREAM_BACKLOG_MAX_S
    _stats(st, 0, 0)                                  # 畫面靜止 / 背景分頁：歸零
    assert st.backlog == 0


async def test_skipped_counts_frames_not_polls(make_client, env, g, monkeypatch):
    monkeypatch.setattr(srv._Stream, "buffered", lambda self: srv.STREAM_BUF_SKIP + 1)
    c = await make_client(local=False)
    ws = await c.ws_connect(_url(env))
    task = asyncio.ensure_future(_pusher(g))
    try:
        await _until(lambda: SID in env.server.sessions)
        st = env.server.sessions[SID].stream
        await asyncio.sleep(1.0)
        fps = srv.effective_fps(env.store.settings)
        assert 10 <= st.skipped <= fps * 1.3 + 3          # 一秒約 fps 格 (不是每 10ms 算一次的 ~100)
    finally:
        task.cancel()
    await ws.close()


async def test_hold_does_not_block_forced_key(make_client, env, g):
    c = await make_client(local=False)
    ws = await c.ws_connect(_url(env))
    task = asyncio.ensure_future(_pusher(g))
    try:
        await _recv_frame(ws)
        st = env.server.sessions[SID].stream
        st.hold_until = time.monotonic() + 5
        await asyncio.sleep(0.2)
        st.force_key = True                           # (例如壅塞解除後強制關鍵格)
        for _ in range(30):
            flags, _, _ = await _recv_frame(ws, timeout=2)
            if flags & 1:
                break
        assert flags & 1                              # 暫停期間關鍵格照送
    finally:
        task.cancel()
    await ws.close()


async def test_kicked_stream_input_ignored(make_client, env, g):
    c = await make_client(local=False)
    ws = await c.ws_connect(_url(env))
    await _until(lambda: SID in env.server.sessions)
    st = env.server.sessions[SID].stream
    env.server._kicked[SID] = time.monotonic() + 60   # kick() 已標記、還在送 kicked / 關閉中
    await st.on_text(json.dumps([{"t": "rel", "dx": 1, "dy": 1}, {"t": "key"}]))
    st.closing = True
    env.server._kicked.pop(SID)
    await st.on_text(json.dumps([{"t": "rel", "dx": 1, "dy": 1}]))
    assert env.controller.events == []
    st.closing = False
    await ws.close()


async def test_encoder_released_and_cycle_broken(make_client, env, g, monkeypatch):
    closed = []
    real_close = h264.StreamEncoder.close
    monkeypatch.setattr(h264.StreamEncoder, "close", lambda self: (closed.append(self), real_close(self)))
    c = await make_client(local=False)
    g.push()
    ws = await c.ws_connect(_url(env))
    await _recv_frame(ws)
    sess = env.server.sessions[SID]
    st = sess.stream
    await ws.close()
    await _until(lambda: SID not in env.server.sessions)
    await _until(lambda: st.task.done())
    assert st.enc in closed and st.enc.codec is None  # 不等 GC：NVENC session 立刻放掉
    assert sess.stream is None                        # Session ↔ _Stream 不再互相參考
