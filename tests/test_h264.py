"""h264：編碼器選擇 (PD_ENCODER / 偵測順序)、StreamEncoder (關鍵格、Annex-B 內嵌 SPS/PPS、
尺寸/fps 變更重開、位元率調整、硬體失敗退回 libx264)。不連網；NVENC 測試在沒有 NVIDIA 顯示卡時略過。"""
import av
import numpy as np
import pytest

from pocketdesk import h264

SPS, PPS, IDR, SLICE = 7, 8, 5, 1


@pytest.fixture
def enc_state(monkeypatch):
    """還原模組層級的編碼器選擇。"""
    monkeypatch.setattr(h264, "_enc_name", h264._enc_name)
    monkeypatch.delenv("PD_ENCODER", raising=False)


def _yuv(w=320, h=240, i=0):
    img = np.zeros((h * 3 // 2, w), np.uint8)
    img[:h, :] = (np.arange(w)[None, :] + i * 7) % 256
    img[h:, :] = 128
    return img


def _decode(chunks):
    """用 PyAV 軟體解碼 Annex-B，確認位元流合法；回傳解出的 (寬, 高) 清單。"""
    dec = av.CodecContext.create("h264", "r")
    out = []
    for data in [*chunks, None]:                       # None = 清出 parser 裡最後一格
        for pkt in dec.parse(data):
            out.extend((f.width, f.height) for f in dec.decode(pkt))
    for f in dec.decode(None):
        out.append((f.width, f.height))
    return out


# ---------------------------------------------------------------- 選擇


def test_select_order_probe_param(enc_state):
    tried = []
    h264._enc_name = None
    assert h264.select_encoder(probe=lambda n: tried.append(n) or n == "h264_qsv") == "h264_qsv"
    assert tried == ["h264_nvenc", "h264_qsv"]
    assert h264.select_encoder(probe=lambda n: 1 / 0) == "h264_qsv"       # 只偵測一次
    assert h264.encoder_name() == "h264_qsv"


def test_select_forced(enc_state, monkeypatch):
    h264._enc_name = None
    monkeypatch.setenv("PD_ENCODER", "h264_amf")
    assert h264.select_encoder(probe=lambda n: False) == "libx264"       # 指定的不能用 → libx264
    h264._enc_name = None
    monkeypatch.setenv("PD_ENCODER", "libx264")
    assert h264.select_encoder(probe=lambda n: 1 / 0) == "libx264"       # libx264 不需偵測


def test_fallback_is_permanent(enc_state):
    h264._enc_name = "h264_nvenc"
    h264._fallback("h264_nvenc", RuntimeError("x"))
    assert h264.encoder_name() == "libx264"


def test_nal_types():
    data = b"\x00\x00\x00\x01\x67aa\x00\x00\x01\x68b\x00\x00\x01\x65ccc"
    assert h264.nal_types(data) == [SPS, PPS, IDR]
    assert h264.nal_types(b"") == []


# ---------------------------------------------------------------- StreamEncoder (libx264，真的編)


def test_stream_keyframe_annexb_sps_pps(enc_state):
    h264._enc_name = "libx264"
    enc = h264.StreamEncoder(lambda: 30, 2_000_000)
    key, data = enc.encode(_yuv(i=0))
    assert key and data.startswith((b"\x00\x00\x00\x01", b"\x00\x00\x01"))
    assert {SPS, PPS, IDR} <= set(h264.nal_types(data))           # 第一格：關鍵格 + SPS/PPS
    assert enc.codec.gop_size == 30 * h264.STREAM_GOP_SECONDS and enc.codec.max_b_frames == 0
    chunks = [data]
    for i in range(1, 5):
        key, data = enc.encode(_yuv(i=i))
        assert not key and data and SPS not in h264.nal_types(data)
        chunks.append(data)
    key, data = enc.encode(_yuv(i=5), force_key=True)               # 用戶端要求關鍵格
    assert key and {SPS, PPS, IDR} <= set(h264.nal_types(data))
    chunks.append(data)
    assert _decode(chunks) == [(320, 240)] * 6
    assert enc.name == "libx264"


def test_stream_reopen_on_size_and_fps(enc_state):
    h264._enc_name = "libx264"
    fps = [30]
    enc = h264.StreamEncoder(lambda: fps[0], 2_000_000)
    enc.encode(_yuv())
    first = enc.codec
    enc.encode(_yuv(i=1))
    assert enc.codec is first
    key, data = enc.encode(_yuv(640, 360, i=2))                     # 解析度改變 → 重開、關鍵格
    assert enc.codec is not first and enc.codec.width == 640 and key and SPS in h264.nal_types(data)
    second = enc.codec
    fps[0] = 60                                                     # fps 改變 → 重開
    key, _ = enc.encode(_yuv(640, 360, i=3))
    assert enc.codec is not second and enc.codec.framerate == 60 and key
    fps[0] = 0                                                      # 不合法 → 30
    enc.encode(_yuv(640, 360, i=4))
    assert enc.codec.framerate == 30


def test_stream_libx264_bitrate(enc_state):
    h264._enc_name = "libx264"
    enc = h264.StreamEncoder(lambda: 30, 4_000_000)
    enc.encode(_yuv())
    first = enc.codec
    enc.set_bitrate(3_000_000)                                      # 往下：直接改，不出關鍵格
    key, _ = enc.encode(_yuv(i=1))
    assert enc.codec is first and first.bit_rate == 3_000_000 and not key and enc.bitrate == 3_000_000
    enc.set_bitrate(3_900_000)                                      # 開啟時的範圍內往上：直接改
    enc.encode(_yuv(i=2))
    assert enc.codec is first
    enc.set_bitrate(5_000_000)                                      # 超過開啟時的位元率 (maxrate 改不了) → 重開
    key, _ = enc.encode(_yuv(i=3))
    assert enc.codec is not first and key and enc.codec.bit_rate == 5_000_000
    second = enc.codec
    enc.set_bitrate(2_000_000)                                      # 低於 60% → 重開 (VBV 跟著縮小)
    enc.encode(_yuv(i=4))
    assert enc.codec is not second


class FakeCodec:
    def __init__(self, name, w, h, br, fps, gop=None):
        self.name, self.width, self.height, self.bit_rate, self.fps, self.gop = name, w, h, br, fps, gop
        self.types = []

    def encode(self, frame):
        self.types.append(frame.pict_type)
        return [FakePacket(frame.pict_type == av.video.frame.PictureType.I)]


class FakePacket:
    def __init__(self, key):
        self.is_keyframe = key
        self._data = b"\x00\x00\x00\x01" + (b"\x65" if key else b"\x41") + b"\x11" * 10

    def __bytes__(self):
        return self._data


def test_stream_nvenc_dynamic_bitrate(enc_state, monkeypatch):
    opened = []

    def fake_open(name, w, h, br, fps, gop=None):
        opened.append(FakeCodec(name, w, h, br, fps, gop))
        return opened[-1]
    monkeypatch.setattr(h264, "_open_codec", fake_open)
    h264._enc_name = "h264_nvenc"
    enc = h264.StreamEncoder(lambda: 60, 6_000_000)
    assert enc.encode(_yuv())[0]
    assert opened[0].gop == 60 * h264.STREAM_GOP_SECONDS
    for br in (4_500_000, 9_000_000, 12_000_000):                   # 0.6~2 倍內：不重開 (NVENC 自己出關鍵格)
        enc.set_bitrate(br)
        enc.encode(_yuv())
        assert len(opened) == 1 and opened[0].bit_rate == br
    enc.set_bitrate(13_000_000)                                     # 超過 2 倍 → 重開
    enc.encode(_yuv())
    assert len(opened) == 2 and opened[1].bit_rate == 13_000_000
    assert opened[1].types[0] == av.video.frame.PictureType.I       # 新 context 第一格強制關鍵格
    enc.set_bitrate(7_000_000)                                      # 低於 60% → 重開
    enc.encode(_yuv())
    assert len(opened) == 3


def test_stream_other_hw_reopens_on_bitrate(enc_state, monkeypatch):
    opened = []
    monkeypatch.setattr(h264, "_open_codec",
                        lambda *a, **k: opened.append(FakeCodec(*a, **k)) or opened[-1])
    h264._enc_name = "h264_amf"
    enc = h264.StreamEncoder(lambda: 30, 6_000_000)
    enc.encode(_yuv())
    enc.set_bitrate(5_500_000)
    enc.encode(_yuv())
    assert len(opened) == 2


def test_stream_hw_failure_falls_back(enc_state, monkeypatch):
    real_open = h264._open_codec

    def flaky_open(name, *a, **k):
        if name == "h264_nvenc":
            raise av.FFmpegError(1, "NVENC session limit")
        return real_open(name, *a, **k)
    monkeypatch.setattr(h264, "_open_codec", flaky_open)
    h264._enc_name = "h264_nvenc"
    enc = h264.StreamEncoder(lambda: 30, 2_000_000)
    key, data = enc.encode(_yuv())
    assert key and SPS in h264.nal_types(data)                      # 退回後第一格就是帶 SPS 的關鍵格
    assert enc.name == "libx264"
    assert h264.encoder_name() == "h264_nvenc"                       # 開不起來 (session 上限) 只影響這條串流
    enc.set_bitrate(1_000_000)
    assert enc.encode(_yuv())[1] and enc.name == "libx264"          # 之後重開也不再試硬體
    enc2 = h264.StreamEncoder(lambda: 30, 2_000_000)
    assert enc2.encode(_yuv())[1] and enc2.name == "libx264"


def test_stream_close_releases_codec(enc_state):
    h264._enc_name = "libx264"
    enc = h264.StreamEncoder(lambda: 30, 2_000_000)
    enc.encode(_yuv())
    assert enc.codec is not None
    enc.close()
    assert enc.codec is None
    enc.encode(_yuv())                                              # 編碼中被 close()：編完也不留 codec
    assert enc.codec is None


def test_stream_hw_failure_mid_stream(enc_state, monkeypatch):
    class Boom(FakeCodec):
        def encode(self, frame):
            raise av.FFmpegError(1, "device lost")
    real = h264._open_codec
    monkeypatch.setattr(h264, "_open_codec",
                        lambda name, *a, **k: Boom(name, *a, **k) if name != "libx264" else real(name, *a, **k))
    h264._enc_name = "h264_nvenc"
    enc = h264.StreamEncoder(lambda: 30, 2_000_000)
    key, data = enc.encode(_yuv())                    # 開得起來、編的時候才失敗 → 同一格改用 libx264
    assert key and data and enc.name == "libx264" and h264.encoder_name() == "libx264"


def test_stream_libx264_failure_raises(enc_state, monkeypatch):
    monkeypatch.setattr(h264, "_open_codec", lambda *a, **k: (_ for _ in ()).throw(av.FFmpegError(1, "boom")))
    h264._enc_name = "libx264"
    with pytest.raises(av.FFmpegError):
        h264.StreamEncoder(lambda: 30, 1_000_000).encode(_yuv())


# ---------------------------------------------------------------- 硬體 (有才測)


@pytest.mark.parametrize("name", ["h264_nvenc"])
def test_stream_real_hw(enc_state, name):
    if not h264._probe(name):
        pytest.skip(f"{name} 不可用")
    h264._enc_name = name
    enc = h264.StreamEncoder(lambda: 60, 6_000_000)
    chunks = []
    for i in range(6):
        key, data = enc.encode(_yuv(1280, 720, i))
        assert key == (i == 0)
        if i == 0:
            assert {SPS, PPS, IDR} <= set(h264.nal_types(data))
        chunks.append(data)
    enc.set_bitrate(4_000_000)                       # NVENC 動態調位元率：出一個帶 SPS 的關鍵格
    key, data = enc.encode(_yuv(1280, 720, 6))
    assert key and SPS in h264.nal_types(data)
    chunks.append(data)
    assert _decode(chunks) == [(1280, 720)] * 7
    assert h264.encoder_name() == name               # 沒有退回
