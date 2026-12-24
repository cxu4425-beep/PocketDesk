"""webrtc：ScreenTrack 共用 I420、畫質/fps、ICE 合併、H.264 編碼器偵測/替換/退回 (不連網)。"""
import asyncio
import fractions

import aiortc.codecs as aio_codecs
import aiortc.rtcrtpsender as aio_sender
import av
import numpy as np
import pytest
from aiortc import RTCPeerConnection
from aiortc.rtcrtpparameters import RTCRtpCodecParameters

from pocketdesk import config, webrtc
from pocketdesk import h264 as pdh264


class Grabber:
    def __init__(self):
        self.frame = np.zeros((90, 160, 3), np.uint8)
        self.frame_id = 1

    def demand(self):
        pass


@pytest.fixture
def media_state(monkeypatch):
    """還原 webrtc 模組層級狀態與 aiortc 的 patch。"""
    for name in ("_preset_fps", "_fps_override", "_track_fps", "_installed", "_orig_get_encoder"):
        monkeypatch.setattr(webrtc, name, getattr(webrtc, name))
    monkeypatch.setattr(pdh264, "_enc_name", pdh264._enc_name)     # 編碼器選擇 (2.2 起在 h264.py，串流共用)
    for mod in (webrtc.h264, webrtc.vpx):
        monkeypatch.setattr(mod, "DEFAULT_BITRATE", mod.DEFAULT_BITRATE)
        monkeypatch.setattr(mod, "MAX_BITRATE", mod.MAX_BITRATE)
    monkeypatch.setattr(aio_codecs, "get_encoder", aio_codecs.get_encoder)
    monkeypatch.setattr(aio_sender, "get_encoder", aio_sender.get_encoder)
    video = aio_codecs.CODECS["video"]
    saved = list(video)
    yield
    video[:] = saved


async def test_i420_shared_between_tracks(monkeypatch):
    calls = []
    real = webrtc.cv2.cvtColor

    def counting(img, code):
        calls.append(code)
        return real(img, code)

    monkeypatch.setattr(webrtc.cv2, "cvtColor", counting)
    g = Grabber()
    tracks = [webrtc.ScreenTrack(g, lambda: 30) for _ in range(4)]
    frames = await asyncio.gather(*(t.recv() for t in tracks))
    assert len(calls) == 1                       # 4 個觀看者只轉一次
    assert all((f.width, f.height) == (160, 90) for f in frames)
    g.frame_id = 2
    g.frame = np.full((90, 160, 3), 255, np.uint8)
    await asyncio.gather(*(t.recv() for t in tracks))
    assert len(calls) == 2
    for t in tracks:
        t.stop()


# ---------------------------------------------------------------- 畫質 / fps

def test_apply_quality_sets_bitrate_and_fps(media_state):
    webrtc._track_fps = None
    webrtc.apply_quality(config.QUALITY_PRESETS["balanced"])
    assert webrtc.h264.DEFAULT_BITRATE == 6_000_000 and webrtc.h264.MAX_BITRATE == 10_000_000
    assert webrtc._preset_fps == 60 and webrtc.current_fps() == 60
    webrtc.apply_quality(config.QUALITY_PRESETS["sharp"], fps=20)
    assert webrtc._preset_fps == 30 and webrtc._fps_override == 20 and webrtc.current_fps() == 20


async def test_track_fps_zero_follows_preset(media_state):
    webrtc.apply_quality(config.QUALITY_PRESETS["balanced"])
    g = Grabber()

    def fresh():                              # 每次都有新畫面：不進 _wait_fresh，免得等待時間觸發時間戳重新對時
        g.frame_id += 1

    g.demand = fresh
    t = webrtc.ScreenTrack(g, lambda: 0)
    f1 = await t.recv()
    f2 = await t.recv()
    assert f2.pts - f1.pts == 90000 // 60 and webrtc.current_fps() == 60
    t.fps_getter = lambda: 15                 # 進階覆寫
    f3 = await t.recv()
    assert f3.pts - f2.pts == 6000 and webrtc.current_fps() == 15
    t.fps_getter = lambda: (_ for _ in ()).throw(RuntimeError())
    f4 = await t.recv()
    assert f4.pts - f3.pts == 1500            # 讀不到 → 跟隨畫質
    t.stop()


# ---------------------------------------------------------------- ICE

def test_ice_servers_merge():
    s = config.Settings(turn_url="turn:1.2.3.4:3478", turn_user="u", turn_pass="p")
    cf = [{"urls": ["turn:turn.cloudflare.com:3478?transport=udp"], "username": "cu", "credential": "cc"},
          {"urls": ["http://bad"]}, "junk", {"urls": "stun:stun.cloudflare.com:3478"}]
    ice = webrtc.ice_servers(s, cf)
    assert ice[0] == {"urls": webrtc.STUN_SERVERS}
    assert ice[1] == {"urls": ["turn:1.2.3.4:3478"], "username": "u", "credential": "p"}
    assert ice[2]["username"] == "cu" and ice[3] == {"urls": ["stun:stun.cloudflare.com:3478"]}
    assert len(ice) == 4
    assert webrtc.ice_servers({}) == [{"urls": webrtc.STUN_SERVERS}]
    assert webrtc.ice_servers(config.Settings(), None) == [{"urls": webrtc.STUN_SERVERS}]


# ---------------------------------------------------------------- 編碼器

def _frame(w=320, h=240, i=0, fps=30):
    img = np.zeros((h * 3 // 2, w), np.uint8)
    img[:h, :] = (np.arange(w)[None, :] + i * 7) % 256
    f = av.VideoFrame.from_ndarray(img, format="yuv420p")
    f.pts = i * (90000 // fps)
    f.time_base = fractions.Fraction(1, 90000)
    return f


def test_install_order_and_patch(media_state, monkeypatch):
    monkeypatch.delenv("PD_ENCODER", raising=False)
    tried = []
    monkeypatch.setattr(webrtc, "_probe", lambda n: tried.append(n) or n == "h264_amf")
    pdh264._enc_name = None
    assert webrtc.install_encoder() == "h264_amf"
    assert tried == ["h264_nvenc", "h264_qsv", "h264_amf"]
    assert webrtc.encoder_name() == "h264_amf"
    assert webrtc.install_encoder() == "h264_amf" and len(tried) == 3      # 只偵測一次
    h = RTCRtpCodecParameters(mimeType="video/H264", clockRate=90000, payloadType=99)
    assert isinstance(aio_codecs.get_encoder(h), webrtc.FastH264Encoder)
    assert isinstance(aio_sender.get_encoder(h), webrtc.FastH264Encoder)
    vp8 = RTCRtpCodecParameters(mimeType="video/VP8", clockRate=90000, payloadType=97)
    assert not isinstance(aio_sender.get_encoder(vp8), webrtc.FastH264Encoder)
    # level 4.2 排在 42e01f 前面，payload type 不重複
    video = aio_codecs.CODECS["video"]
    levels = [c.parameters.get("profile-level-id") for c in video if c.mimeType.lower() == "video/h264"]
    assert levels.index("42e02a") < levels.index("42e01f")
    pts = [c.payloadType for c in video]
    assert len(pts) == len(set(pts))
    webrtc._add_level42()                      # 重複呼叫不會再加
    assert [c.payloadType for c in video] == pts


def test_install_forced_env(media_state, monkeypatch):
    monkeypatch.setattr(webrtc, "_probe", lambda n: False)
    monkeypatch.setenv("PD_ENCODER", "h264_nvenc")
    pdh264._enc_name = None
    assert webrtc.install_encoder() == "libx264"            # 指定的不能用 → libx264
    pdh264._enc_name = None
    monkeypatch.setenv("PD_ENCODER", "libx264")
    monkeypatch.setattr(webrtc, "_probe", lambda n: (_ for _ in ()).throw(AssertionError("不需偵測")))
    assert webrtc.install_encoder() == "libx264"


def test_encoder_name_before_install(media_state):
    pdh264._enc_name = None
    assert webrtc.encoder_name() == "libx264"
    webrtc._orig_get_encoder = aio_codecs.get_encoder
    h = RTCRtpCodecParameters(mimeType="video/H264", clockRate=90000, payloadType=99)
    assert not isinstance(webrtc._patched_get_encoder(h), webrtc.FastH264Encoder)


async def test_answer_declares_level42(media_state, monkeypatch):
    monkeypatch.setenv("PD_ENCODER", "libx264")
    pdh264._enc_name = None
    webrtc.install_encoder()
    client = RTCPeerConnection()
    client.addTransceiver("video", direction="recvonly")
    await client.setLocalDescription(await client.createOffer())
    track = webrtc.ScreenTrack(Grabber(), lambda: 0)
    pc, ans = await webrtc.answer({"sdp": client.localDescription.sdp, "type": "offer"}, track, [])
    try:
        assert "profile-level-id=42e02a" in ans["sdp"]
    finally:
        track.stop()
        await pc.close()
        await client.close()


def test_libx264_encoder_keyframes_and_reopen(media_state):
    pdh264._enc_name = "libx264"
    webrtc._track_fps = 30
    enc = webrtc.FastH264Encoder()
    enc._skip = lambda now: False                          # 測試連續編碼，不是真的塞車
    payloads, ts = enc.encode(_frame(i=0))
    assert payloads and ts == 0
    assert enc.codec.framerate == 30 and enc.codec.gop_size == 300 and enc.codec.max_b_frames == 0
    first = enc.codec
    enc.encode(_frame(i=1))
    assert enc.codec is first
    payloads, _ = enc.encode(_frame(i=2), force_keyframe=True)
    # 強制關鍵格：STAP-A (24，內含 SPS/PPS) 或 IDR (5)
    assert {p[0] & 0x1F for p in payloads} & {5, 7, 24}
    webrtc._track_fps = 60                                 # fps 改變 → 重開
    enc.encode(_frame(i=3, fps=60))
    assert enc.codec is not first and enc.codec.framerate == 60
    second = enc.codec
    enc._rate_at -= 100                                    # 距上次調整夠久
    enc.target_bitrate = enc.target_bitrate * 2            # libx264 位元率大改 → 重開
    enc.encode(_frame(i=4, fps=60))
    assert enc.codec is not second
    third = enc.codec
    enc.encode(_frame(640, 360, i=5, fps=60))              # 解析度改變 → 重開
    assert enc.codec is not third and enc.codec.width == 640


class FakeCodec:
    def __init__(self, name, w, h, br, fps):
        self.name, self.width, self.height, self.bit_rate, self.fps = name, w, h, br, fps
        self.frames = []

    def encode(self, frame):
        self.frames.append(frame.pict_type)
        return [b"\x00\x00\x00\x01\x65" + b"\x11" * 20]


def test_nvenc_bitrate_change_without_reopen(media_state, monkeypatch):
    opened = []

    def fake_open(name, w, h, br, fps, gop=None):
        c = FakeCodec(name, w, h, br, fps)
        opened.append(c)
        return c
    monkeypatch.setattr(webrtc, "_open_codec", fake_open)
    monkeypatch.setattr(webrtc.h264, "MAX_BITRATE", 10_000_000)
    pdh264._enc_name = "h264_nvenc"
    webrtc._track_fps = 60
    enc = webrtc.FastH264Encoder()
    enc.target_bitrate = 6_000_000
    enc.encode(_frame(i=0))
    enc._rate_at -= 100
    enc.target_bitrate = 9_000_000
    enc.encode(_frame(i=1))
    assert len(opened) == 1 and opened[0].bit_rate == 9_000_000     # 動態改位元率，不重開
    assert opened[0].frames[0] == av.video.frame.PictureType.I      # 新 context 第一格是關鍵格
    assert opened[0].frames[1] == av.video.frame.PictureType.NONE
    enc._rate_at -= 100
    enc.target_bitrate = 1_000_000                                  # 降很多：重開，VBV 才會跟著變小
    enc.encode(_frame(i=2))
    assert len(opened) == 2 and opened[1].bit_rate == 1_000_000


def test_runtime_hw_failure_falls_back(media_state, monkeypatch):
    real_open = webrtc._open_codec

    def flaky_open(name, *a, **kw):
        if name == "h264_nvenc":
            raise av.FFmpegError(1, "NVENC session limit")
        return real_open(name, *a, **kw)
    monkeypatch.setattr(webrtc, "_open_codec", flaky_open)
    pdh264._enc_name = "h264_nvenc"
    webrtc._track_fps = 30
    enc = webrtc.FastH264Encoder()
    payloads, _ = enc.encode(_frame(i=0))
    assert payloads
    assert webrtc.encoder_name() == "libx264" and enc._name == "libx264"
    enc2 = webrtc.FastH264Encoder()                        # 之後的新連線也直接用 libx264
    assert enc2.encode(_frame(i=1))[0]


def test_libx264_failure_raises(media_state, monkeypatch):
    monkeypatch.setattr(webrtc, "_open_codec",
                        lambda *a, **kw: (_ for _ in ()).throw(av.FFmpegError(1, "boom")))
    pdh264._enc_name = "libx264"
    webrtc._track_fps = 30
    with pytest.raises(av.FFmpegError):
        webrtc.FastH264Encoder().encode(_frame())


def test_probe():
    assert webrtc._probe("libx264") is True
    assert webrtc._probe("no_such_encoder") is False


def test_tune_ice_shortens_gather_timeout():
    import inspect

    from aioice import ice as aice
    webrtc.tune_ice()
    fn = aice.Connection.get_component_candidates
    webrtc.tune_ice()                    # 只套用一次 (不會一層包一層)
    assert aice.Connection.get_component_candidates is fn
    assert inspect.signature(fn).parameters["timeout"].default == webrtc.ICE_GATHER_TIMEOUT < 5


def test_bitrate_hysteresis():
    due = webrtc._bitrate_due
    assert due(0, 6_000_000, 0)                       # 尚未設定
    assert not due(6_000_000, 6_500_000, 100)         # 小幅上升不改 (改了會出關鍵格)
    assert not due(6_000_000, 5_500_000, 100)         # 小幅下降不改
    assert due(6_000_000, 4_000_000, 1.5)             # 大幅下降：馬上套用
    assert not due(6_000_000, 4_000_000, 0.2)         # 但兩次調整至少隔 1 秒
    assert not due(4_000_000, 6_000_000, 2)           # 大幅上升也要等 5 秒
    assert due(4_000_000, 6_000_000, 6)


def test_nvenc_small_remb_changes_keep_codec(media_state, monkeypatch):
    opened = []

    def fake_open(name, w, h, br, fps, gop=None):
        c = FakeCodec(name, w, h, br, fps)
        opened.append(c)
        return c
    monkeypatch.setattr(webrtc, "_open_codec", fake_open)
    monkeypatch.setattr(webrtc.h264, "MAX_BITRATE", 10_000_000)
    pdh264._enc_name = "h264_nvenc"
    webrtc._track_fps = 60
    enc = webrtc.FastH264Encoder()
    enc.encode(_frame(i=0))
    br = opened[0].bit_rate
    for i, t in enumerate((int(br * 1.12), int(br * 0.9), int(br * 1.25)), 1):
        enc.target_bitrate = t
        enc.encode(_frame(i=i))
    assert len(opened) == 1 and opened[0].bit_rate == br      # 沒動 → 不會產生關鍵格


class SlowGrabber:
    """第一張畫面要等一段時間才出來 (模擬開啟 DXGI)。"""
    def __init__(self, delay):
        self.frame = None
        self.frame_id = 0
        self._delay = delay
        self._asked = None

    def demand(self):
        import time as _t
        if self._asked is None:
            self._asked = _t.monotonic()
        elif self.frame is None and _t.monotonic() - self._asked >= self._delay:
            self.frame = np.zeros((90, 160, 3), np.uint8)
            self.frame_id = 1


async def test_track_no_burst_after_slow_start(media_state):
    import time as _t
    webrtc.apply_quality(config.QUALITY_PRESETS["balanced"])
    t = webrtc.ScreenTrack(SlowGrabber(0.3), lambda: 60)
    await t.recv()
    t0 = _t.monotonic()
    for _ in range(6):
        await t.recv()
    # 不補送啟動期間的影格：6 格約需 100ms，不會在幾毫秒內一口氣送完
    assert _t.monotonic() - t0 > 0.06
    t.stop()


async def test_track_skips_ahead_after_stall(media_state):
    t = webrtc.ScreenTrack(Grabber(), lambda: 60)
    f1 = await t.recv()
    await asyncio.sleep(0.2)                     # 卡住 200ms
    f2 = await t.recv()
    f3 = await t.recv()
    assert f2.pts - f1.pts >= 0.15 * 90000       # 時間戳直接跳到現在
    assert f3.pts - f2.pts == 1500               # 之後照常每格 1/60 秒
    t.stop()


async def test_track_waits_for_fresh_frame_while_moving(media_state):
    """畫面正在動時，取樣剛好早於擷取執行緒一點點：等新畫面，不送重複格。"""
    g = Grabber()
    t = webrtc.ScreenTrack(g, lambda: 30)
    await t.recv()                               # 記下 frame_id=1 與換畫面時間

    async def publish_later():
        await asyncio.sleep(0.005)
        g.frame = np.full((90, 160, 3), 50, np.uint8)
        g.frame_id = 2

    asyncio.get_running_loop().create_task(publish_later())
    t._pts = -3000                               # 下一格立刻到期 (不等節奏)
    f2 = await t.recv()
    assert t._fid == 2                           # 拿到的是新畫面
    assert f2.to_ndarray(format="yuv420p")[0, 0] > 30
    t.stop()


async def test_track_no_fresh_wait_when_static(media_state):
    import time as _t
    g = Grabber()
    t = webrtc.ScreenTrack(g, lambda: 30)
    await t.recv()
    t._fid_at -= 1.0                             # 一秒沒換畫面 = 靜止
    t._pts = -3000
    t0 = _t.monotonic()
    await t.recv()
    assert _t.monotonic() - t0 < 0.012           # 不等新畫面 (最多等半格 = 16ms)
    t.stop()
