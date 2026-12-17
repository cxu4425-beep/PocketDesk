"""v2.4 電腦聲音分享：AudioHub 訂閱/停止、LoopbackTrack、Opus、/api/stream/ws 交錯音訊格、總開關。
用假的擷取來源 (不錄真的聲音、不連網)。"""
import asyncio
import json
import struct
import time

import aiohttp
import av
import numpy as np
import pytest

from pocketdesk import audio, h264
from pocketdesk.overlay import describe

from test_stream import NpGrabber, _recv_json, _until, _url


class FakeRec:
    """假的 soundcard recorder：每次 record() 睡 20ms 回 960 格正弦波。"""

    def __init__(self, log):
        self.log = log
        self.t = 0

    def __enter__(self):
        self.log.append("open")
        return self

    def __exit__(self, *a):
        self.log.append("close")

    def record(self, numframes):
        time.sleep(0.02)
        n = np.arange(self.t, self.t + numframes)
        self.t += numframes
        x = (0.3 * np.sin(2 * np.pi * 440 * n / audio.RATE)).astype(np.float32)
        return np.stack([x, x], axis=1)


def fake_hub():
    log = []
    hub = audio.AudioHub(opener=lambda: ("fake", FakeRec(log)))
    hub.log = log
    return hub


def test_to_s16_shapes():
    mono = np.full((4,), 0.5, np.float32)
    assert audio.to_s16(mono).shape == (4, 2)
    six = np.full((4, 6), 2.0, np.float32)            # 超過範圍被夾住、只留前兩聲道
    out = audio.to_s16(six)
    assert out.shape == (4, 2) and out.dtype == np.int16 and out.max() == 32767


def test_hub_starts_on_demand_and_stops():
    hub = fake_hub()
    assert not hub.active and hub.log == []           # 沒人訂閱：不開錄音
    got = []
    tok = hub.subscribe(lambda pcm, t: got.append(pcm))
    deadline = time.monotonic() + 3
    while len(got) < 5 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(got) >= 5 and got[0].shape == (audio.FRAME, 2) and got[0].dtype == np.int16
    hub.unsubscribe(tok)
    deadline = time.monotonic() + 3
    while "close" not in hub.log and time.monotonic() < deadline:
        time.sleep(0.02)
    assert hub.log == ["open", "close"] and not hub.active   # 最後一個人走了就停止擷取
    hub.close()


def test_opus_roundtrip():
    enc = audio.OpusEncoder()
    pcm = (np.sin(np.arange(audio.FRAME) / 10) * 8000).astype(np.int16)
    pkts = []
    for _ in range(10):
        pkts += enc.encode(np.stack([pcm, pcm], axis=1))
    assert pkts and all(0 < len(p) < 1500 for p in pkts)
    dec = av.CodecContext.create("libopus", "r")
    dec.sample_rate, dec.layout = 48000, "stereo"
    n = sum(f.samples for p in pkts for f in dec.decode(av.Packet(p)))
    assert n >= audio.FRAME * 8


async def test_loopback_track_silence_until_enabled():
    hub = fake_hub()
    allowed = {"v": True}
    tr = audio.LoopbackTrack(hub, lambda: allowed["v"])
    f = await tr.recv()
    assert f.samples == audio.FRAME and f.sample_rate == audio.RATE
    assert not np.any(f.to_ndarray()) and hub.log == []          # 沒開：靜音、不擷取
    tr.set_enabled(True)
    loud = False
    for _ in range(40):
        f = await tr.recv()
        if np.any(f.to_ndarray()):
            loud = True
            break
    assert loud and hub.active
    allowed["v"] = False                                         # 控制台關掉總開關：下一格就退訂
    await tr.recv()
    assert not hub.active
    tr.stop()
    hub.close()


def test_has_audio():
    from pocketdesk import webrtc
    assert webrtc.has_audio("v=0\r\nm=video 9 UDP\r\nm=audio 9 UDP\r\n")
    assert not webrtc.has_audio("v=0\r\nm=video 9 UDP\r\n")


def test_overlay_mentions_audio():
    assert describe([{"device": "Pixel", "audio": False}]) == "Pixel 正在遠端連線"
    assert describe([{"device": "Pixel", "audio": True}]) == "Pixel 正在遠端連線（含聲音）"


# ---------------------------------------------------------------- /api/stream/ws

@pytest.fixture
def g(env, monkeypatch):
    monkeypatch.setattr(h264, "_enc_name", "libx264")
    grabber = NpGrabber()
    env.server.grabber = grabber
    grabber.on_new_frame = env.server.notify_frame
    return grabber


async def _audio_frames(ws, n, timeout=5.0):
    end = time.monotonic() + timeout
    out = []
    while len(out) < n:
        msg = await ws.receive(timeout=max(0.05, end - time.monotonic()))
        if msg.type == aiohttp.WSMsgType.BINARY and msg.data[0] & 2:
            out.append(msg.data)
    return out


async def test_stream_audio_only_when_requested(make_client, env, g):
    hub = env.server.audio_hub = fake_hub()
    c = await make_client(local=False)
    cfg = await (await c.get("/api/config", headers=env.h())).json()
    assert cfg["audio"] is True
    g.push()
    ws = await c.ws_connect(_url(env))
    await ws.send_str(json.dumps({"t": "ping", "ts": 1}))
    await _recv_json(ws, "pong")
    assert hub.log == []                                         # 沒要聲音：不擷取 (舊用戶端也不會收到 0x02)
    await ws.send_str(json.dumps({"t": "audio", "on": True}))
    pkts = await _audio_frames(ws, 5)
    flags, pts = struct.unpack(">BQ", pkts[0][:9])
    assert flags == 2 and len(pkts[0]) > 9
    sess = env.server.sessions["stream-abcdefgh"]
    assert sess.audio and sess.to_dict()["audio"] is True
    await ws.send_str(json.dumps({"t": "audio", "on": False}))
    await _until(lambda: not hub.active)
    await ws.close()
    hub.close()


async def test_share_audio_off_stops_capture(make_client, env, g):
    hub = env.server.audio_hub = fake_hub()
    c = await make_client(local=False)
    g.push()
    ws = await c.ws_connect(_url(env))
    await ws.send_str(json.dumps({"t": "audio", "on": True}))
    await _audio_frames(ws, 2)
    env.store.update(share_audio=False)
    env.server.sync_audio()                                      # host 在設定改變時呼叫
    await _until(lambda: not hub.active)
    cfg = await (await c.get("/api/config", headers=env.h())).json()
    assert cfg["audio"] is False
    await ws.send_str(json.dumps({"t": "audio", "on": True}))   # 總開關關著：要也不給
    await ws.send_str(json.dumps({"t": "ping", "ts": 2}))
    await _recv_json(ws, "pong")
    assert not hub.active
    await ws.close()
    hub.close()
