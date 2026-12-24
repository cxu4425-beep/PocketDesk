"""rtcnet 測試：掉封包、頻寬變化、斷訊恢復的調校 (不連外網)。"""
import asyncio
import time

import pytest
from aiortc import rtcrtpsender, rtcsctptransport
from aiortc.codecs import h264

from pocketdesk import rtcnet, webrtc


@pytest.fixture(scope="module", autouse=True)
def installed():
    rtcnet.install()


def test_patches_match_installed_aiortc():
    """aiortc 升級後內部函式改名時，這裡要先壞掉，而不是默默失去保護。"""
    S, T = rtcrtpsender.RTCRtpSender, rtcsctptransport.RTCSctpTransport
    for fn in (S._handle_rtcp_packet, S._run_rtp, S._retransmit, T._set_state, T._handle_data):
        assert fn.__module__ == "pocketdesk.rtcnet"
    from aioice import ice
    assert ice.server_reflexive_candidate.__module__ == "pocketdesk.rtcnet"
    assert rtcrtpsender.RTP_HISTORY_SIZE == rtcnet.HISTORY and 65536 % rtcnet.HISTORY == 0


# ---------------------------------------------------------------- 位元率


def test_loss_control_down_up_and_remb():
    c = rtcnet.LossControl(10_000_000, 500_000)
    assert not c.on_report(0.0, 1000, 0, 8_000_000)          # 第一次只當基準
    assert not c.on_report(0.3, 1100, 90, 8_000_000)         # 視窗不到 1 秒：不算
    assert c.on_report(1.0, 1500, 200, 8_000_000)            # 40% 掉包 → 8M × 0.8
    assert c.target() == pytest.approx(6_400_000)
    c.on_report(2.0, 2000, 225, 6_400_000)                   # 5%：不升不降
    assert c.target() == pytest.approx(6_400_000)
    c.on_report(3.0, 2500, 225, 6_400_000)                   # 沒掉包：慢慢回升
    assert c.target() == pytest.approx(6_400_000 * rtcnet.LOSS_UP)
    c.remb = 2_000_000
    assert c.target() == 2_000_000                           # 接收端估計比較低就聽它的


def test_loss_control_uses_rate_of_that_window():
    """掉包是用舊的高位元率送出來的：已經降下來之後不要再重複扣一次。"""
    c = rtcnet.LossControl(10_000_000, 500_000)
    c.on_report(0.0, 0, 0, 10_000_000)
    c.on_report(1.0, 1000, 500, 2_000_000)
    assert c.cap == pytest.approx(7_500_000)


def test_loss_control_limits():
    c = rtcnet.LossControl(10_000_000, 500_000)
    for i in range(30):
        c.on_report(float(i), i * 100, i * 90, int(c.cap))
    assert c.cap == 500_000
    c.on_report(100.0, 1 << 33, 0, 500_000)                  # 序號亂跳：忽略
    for i in range(40):
        c.on_loss(0.0, 0)
    assert c.cap == 10_000_000


def test_pacer():
    p = rtcnet.Pacer(0.0)
    assert p.wait_for(rtcnet.PACE_BURST, 1_000_000, 10.0) == 0         # 小的一次送完
    w = [p.wait_for(1300, 1_000_000, 10.0) for _ in range(20)]
    assert w[0] == pytest.approx(1300 * 8 / 2_500_000) and w == sorted(w)
    assert p.wait_for(10_000_000, 1_000_000, 10.0) == rtcnet.PACE_MAX_WAIT


def test_encoder_skips_when_over_budget(monkeypatch):
    enc = webrtc.FastH264Encoder()
    out = []
    monkeypatch.setattr(enc, "_encode_raw", lambda f, key: out.append(key) or b"\0" * 40_000)
    enc.target_bitrate = h264.MIN_BITRATE                    # 500 kbps：40 KB = 0.64 秒
    list(enc._encode_frame(None, True))
    list(enc._encode_frame(None, True))                      # 還塞著：不編碼，但記得要出關鍵格
    assert out == [True]
    enc._debt_at -= 1.0                                      # 一秒後網路消化完了
    list(enc._encode_frame(None, False))
    assert out == [True, True] and enc._key_due is False


# ---------------------------------------------------------------- 重傳


class _Enc:
    target_bitrate = 1_000_000


class _Pkt:
    def __init__(self, seq, n):
        self.sequence_number, self.payload = seq, b"\0" * n


async def test_retransmit_budget(monkeypatch):
    from types import SimpleNamespace
    s = SimpleNamespace(kind="video", _RTCRtpSender__encoder=_Enc(),
                        _RTCRtpSender__rtp_history={i: _Pkt(i, 1200) for i in range(100)})
    sent = []

    async def send(data):
        sent.append(data)
    monkeypatch.setattr(_Pkt, "serialize", lambda self, m: self.sequence_number, raising=False)
    s.transport = SimpleNamespace(_send_rtp=send)
    s._RTCRtpSender__rtx_payload_type = None
    s._RTCRtpSender__rtp_header_extensions_map = None
    s._RTCRtpSender__log_debug = lambda *a: None
    fn = rtcrtpsender.RTCRtpSender._retransmit
    await fn(s, 5000)
    assert not sent and s._pd_gone                           # 太舊：交給關鍵格
    for i in range(100):
        await fn(s, i)
    assert rtcnet.RTX_BURST // 1200 <= len(sent) <= rtcnet.RTX_BURST // 1200 + 2


# ---------------------------------------------------------------- SCTP / STUN


async def test_sctp_nudge_sends_sack_when_quiet(monkeypatch):
    T = rtcsctptransport.RTCSctpTransport
    monkeypatch.setattr(rtcnet, "SACK_IDLE", 0.05)
    monkeypatch.setattr(rtcnet, "SACK_EVERY", 0.02)
    sacks = []

    class Fake:
        State = T.State
        _association_state = T.State.CLOSED
        _data_channels = {}

        async def _send_sack(self):
            sacks.append(time.monotonic())

        async def _data_channel_flush(self):
            pass

        def _RTCSctpTransport__log_debug(self, *a):
            pass
    f = Fake()
    T._set_state(f, T.State.ESTABLISHED)
    await asyncio.sleep(0.2)
    assert sacks                                             # 沒收到手機資料 → 主動 SACK
    f._association_state = T.State.CLOSED
    await asyncio.sleep(0.05)
    assert f._pd_nudge.done()


async def test_stun_stops_waiting_for_dead_adapters(monkeypatch):
    from types import SimpleNamespace

    from aioice import ice
    monkeypatch.setattr(rtcnet, "STUN_EXTRA", 0.05)
    fn = ice.server_reflexive_candidate
    orig = fn.__closure__[[c for c in fn.__code__.co_freevars].index("orig")]
    real = orig.cell_contents

    async def fake(protocol, server):
        await asyncio.sleep(protocol.delay)
        return protocol.delay, None
    orig.cell_contents = fake
    try:
        conn = SimpleNamespace()
        t0 = time.monotonic()
        r = await asyncio.gather(*(fn(SimpleNamespace(receiver=conn, delay=d), None) for d in (0.02, 5)),
                                 return_exceptions=True)
        assert r[0] == (0.02, None) and isinstance(r[1], TimeoutError)
        assert time.monotonic() - t0 < 1
    finally:
        orig.cell_contents = real
